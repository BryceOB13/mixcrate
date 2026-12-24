"""Generic fallback: direct audio files, podcast feeds, and pages that link to audio files."""
from __future__ import annotations

import hashlib
import re
from collections import deque
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import ClassVar
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from defusedxml import ElementTree

from ..config import Crawl
from ..errors import ConfigError, ProviderError, UnsupportedURL
from ..http import Http
from ..models import Format, Resolved, TrackIntent
from .base import AUDIO_EXTS, LOSSLESS, Extractor, split_title

TYPES = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/flac": "flac", "audio/x-flac": "flac", "audio/wav": "wav",
         "audio/x-wav": "wav", "audio/aiff": "aiff", "audio/x-aiff": "aiff", "audio/mp4": "m4a", "audio/x-m4a": "m4a",
         "audio/aac": "aac", "audio/ogg": "ogg", "audio/opus": "opus"}
# Hosts handled by the other providers.
BLOCKED = ("youtube.com", "youtu.be", "googlevideo.com", "spotify.com", "scdn.co", "spotifycdn.com", "soundcloud.com",
           "sndcdn.com", "soundcloud.cloud", "tidal.com", "deezer.com", "dzcdn.net", "music.apple.com")
MAX_PAGE = 5_000_000
FEED_TYPES = ("rss", "atom", "xml")
NO_AUDIO = "No downloadable audio files found at {}"


def _ext(url: str) -> str | None:
    e = Path(urlsplit(url).path).suffix.lstrip(".").lower()
    return e if e in AUDIO_EXTS else None


def _ctype(response) -> str:
    return response.headers.get("content-type", "").split(";")[0].strip().lower()


def _is_feed(ctype: str, text: str) -> bool:
    head = text.lstrip()[:200]
    return "xml" in ctype or head.startswith(("<?xml", "<rss", "<feed"))


def _is_html(ctype: str, text: str) -> bool:
    if "html" in ctype:
        return True
    head = text.lstrip()[:4000].lower()
    return ctype in {"", "text/plain"} and ("<html" in head or "<a " in head)


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _same_host(a: str, b: str) -> bool:
    """Subdomains of the seed host count as the same host."""
    host, seed = _host(a), _host(b)
    return bool(host) and (host == seed or host.endswith("." + seed))


def _patterns(patterns: list[str]) -> list[re.Pattern]:
    try:
        return [re.compile(p) for p in patterns]
    except re.error as e:
        raise ConfigError(f"Invalid crawl pattern {e.pattern!r}: {e}", "Fix crawl.include or crawl.exclude.") from e


def _normalise(base: str, ref: str) -> str:
    return urldefrag(urljoin(base, ref))[0]


def _feed_urls(item) -> list[str]:
    """Audio URLs of one RSS item or Atom entry, in document order."""
    urls = []
    for child in item:
        tag = child.tag.rsplit("}", 1)[-1].lower() if isinstance(child.tag, str) else ""
        rel = (child.get("rel") or "").lower()
        if tag == "enclosure" and child.get("url"):
            urls.append(child.get("url"))
        elif tag == "link" and rel == "enclosure" and child.get("href"):
            urls.append(child.get("href"))
        elif tag == "content" and child.get("url"):
            # media:content also carries images and video, so ask for audio.
            if _ext(child.get("url")) or (child.get("type") or "").lower().startswith("audio/"):
                urls.append(child.get("url"))
    return list(dict.fromkeys(urls))


def _feed_text(item, tag: str) -> str | None:
    return item.findtext(tag) or item.findtext(f"{{*}}{tag}")


def _feed_date(item) -> str | None:
    raw = _feed_text(item, "pubDate") or _feed_text(item, "published") or _feed_text(item, "updated") or ""
    try:
        return parsedate_to_datetime(raw).date().isoformat()
    except (TypeError, ValueError):
        pass
    head = raw.strip()[:10]
    return head if re.fullmatch(r"\d{4}-\d{2}-\d{2}", head) else None


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls: list[str] = []
        self.title, self._in_title = "", False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self._in_title = tag == "title"
        ref = None
        if tag == "a":
            ref = a.get("href")
        elif tag in {"audio", "source"}:
            ref = a.get("src")
        elif tag == "link" and self._follow(a):
            ref = a.get("href")
        if ref:
            self.urls.append(ref)

    @staticmethod
    def _follow(a: dict) -> bool:
        """pagination and feed autodiscovery; other alternates are language copies."""
        rel = (a.get("rel") or "").lower().split()
        if "next" in rel:
            return True
        return "alternate" in rel and any(t in (a.get("type") or "").lower() for t in FEED_TYPES)

    def handle_data(self, data):
        if self._in_title:
            self.title += data

    def handle_endtag(self, tag):
        self._in_title = False


class DirectProvider(Extractor):
    name: ClassVar[str] = "direct"
    _VALID_URL = r"https?://(?P<id>.+)"

    def __init__(self, http: Http, crawl: Crawl | None = None):
        super().__init__(http)
        self.crawl = crawl or Crawl()

    @classmethod
    def suitable(cls, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return super().suitable(url) and not any(host == b or host.endswith("." + b) for b in BLOCKED)

    def _intent(self, url: str, order: int, title: str | None = None, **kw) -> TrackIntent:
        raw = title or unquote(Path(urlsplit(url).path).stem).replace("_", " ")
        artist, name = split_title(raw, kw.pop("artist", None) or "Unknown Artist")
        return TrackIntent(source_platform=self.name, platform_id=hashlib.sha256(url.encode()).hexdigest()[:20],
                           source_url=url, download_url=url, title=name, primary_artist=artist,
                           all_artists=[artist], order=order, **kw)

    def _single(self, url: str) -> Resolved:
        i = self._intent(url, 1)
        return Resolved(kind="track", key=f"direct:{url.split('#')[0]}", title=i.label, url=url, intents=[i])

    def _real_extract(self, url: str) -> Resolved:
        if not self.suitable(url):
            raise UnsupportedURL("This link is not a direct audio file.",
                                 "Use the track's page link instead.")
        seed = urldefrag(url)[0]
        if _ext(seed):
            return self._single(url)
        head = self.http.request("HEAD", url)
        if _ctype(head) in TYPES:
            return self._single(url)
        if int(head.headers.get("content-length") or 0) > MAX_PAGE:
            raise UnsupportedURL(f"No audio found at {url}")
        body = self.http.get(url)
        ctype = _ctype(body)
        if ctype in TYPES or _ext(seed):
            return self._single(url)
        text = body.text
        if _is_feed(ctype, text):
            title, intents = self._feed(text)
            if not intents:
                raise UnsupportedURL(NO_AUDIO.format(url))
            return Resolved(kind="playlist", key=f"direct:{seed}", title=title, url=seed, intents=intents)
        if not _is_html(ctype, text):
            raise UnsupportedURL(f"No audio file, feed or web page at {url}",
                                 "Link to an audio file, a feed, or the page that lists the audio.")
        return self._crawl(url, body)

    def _crawl(self, url: str, seed_body) -> Resolved:
        """Breadth-first from the seed: every audio link found becomes an intent, nothing is fetched."""
        seed = urldefrag(url)[0]
        include, exclude = _patterns(self.crawl.include), _patterns(self.crawl.exclude)
        seen: set[str] = set()
        queue: deque[tuple[str, int]] = deque([(seed, 0)])
        intents: list[TrackIntent] = []
        page_title, pages = "", 0
        while queue and pages < self.crawl.max_pages:
            page, depth = queue.popleft()
            if page in seen:
                continue
            seen.add(page)
            if page == seed:
                body = seed_body
            else:
                try:
                    body = self.http.get(page)
                except ProviderError:
                    continue
            pages += 1
            ctype = _ctype(body)
            if ctype in TYPES or _ext(page):
                intents.append(self._intent(page, len(intents) + 1))
                continue
            text = body.text
            if _is_feed(ctype, text):
                intents += self._feed(text, strict=False)[1]
                continue
            if not _is_html(ctype, text):
                continue
            links = _Links()
            links.feed(text)
            if depth == 0:
                page_title = links.title.strip()
            for ref in links.urls:
                candidate = _normalise(str(body.url), ref)
                if not candidate.startswith(("http://", "https://")) or not self.suitable(candidate):
                    continue
                if candidate in seen:
                    continue
                if self.crawl.same_host and not _same_host(candidate, seed):
                    continue
                if any(p.search(candidate) for p in exclude):
                    continue
                if include and not any(p.search(candidate) for p in include):
                    continue
                if _ext(candidate):
                    intents.append(self._intent(candidate, len(intents) + 1))
                elif depth < self.crawl.depth:
                    queue.append((candidate, depth + 1))
        # One link can appear on several pages; keep the first and number them 1..n.
        found: dict[str, TrackIntent] = {}
        for i in intents:
            found.setdefault(i.source_url, i)
        intents = [i.model_copy(update={"order": n}) for n, i in enumerate(found.values(), 1)]
        if not intents:
            raise UnsupportedURL(NO_AUDIO.format(url),
                                 "Try a deeper --depth, --any-host, or check the page links directly.")
        return Resolved(kind="playlist", key=f"direct:crawl:{seed}", url=seed, intents=intents,
                        title=page_title or f"Crawl: {urlsplit(seed).hostname}")

    def _feed(self, text: str, strict: bool = True) -> tuple[str, list[TrackIntent]]:
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError as e:
            if strict:
                raise ProviderError("That feed is not valid XML.") from e
            return "", []
        title = root.findtext("./channel/title") or root.findtext("./{*}title") or "Feed"
        intents = []
        for item in (*root.iterfind(".//item"), *root.iterfind(".//{*}entry")):
            date = _feed_date(item)
            for ref in _feed_urls(item):
                if not self.suitable(ref):
                    continue
                intents.append(self._intent(ref, len(intents) + 1, _feed_text(item, "title"), artist=title,
                                            album=title, release_type="album", release_date=date))
        return title, intents

    def extract_info(self, intent: TrackIntent) -> dict:
        url = intent.download_url or intent.source_url
        ext = _ext(url)
        if not ext:
            ctype = self.http.request("HEAD", url).headers.get("content-type", "").split(";")[0].strip().lower()
            ext = TYPES.get(ctype)
        formats = [Format(url=url, ext=ext, lossless=ext in LOSSLESS).model_dump()] if ext else []
        return intent.model_dump(exclude_none=True) | {"formats": formats}

    def can_download(self, intent: TrackIntent) -> bool:
        return True

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        if not self.suitable(intent.download_url or intent.source_url):
            raise UnsupportedURL("This link is not a direct audio file.")
        return self._fetch(intent, dest, quality, progress)
