"""Generic fallback: direct audio files, podcast feeds, and pages that link to audio files."""
from __future__ import annotations

import hashlib
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import ClassVar
from urllib.parse import unquote, urljoin, urlsplit

from defusedxml import ElementTree

from ..errors import ProviderError, UnsupportedURL
from ..models import Format, Resolved, TrackIntent
from .base import AUDIO_EXTS, LOSSLESS, Extractor, split_title

TYPES = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/flac": "flac", "audio/x-flac": "flac", "audio/wav": "wav",
         "audio/x-wav": "wav", "audio/aiff": "aiff", "audio/x-aiff": "aiff", "audio/mp4": "m4a", "audio/x-m4a": "m4a",
         "audio/aac": "aac", "audio/ogg": "ogg", "audio/opus": "opus"}
# Hosts handled by the other providers.
BLOCKED = ("youtube.com", "youtu.be", "googlevideo.com", "spotify.com", "scdn.co", "spotifycdn.com", "soundcloud.com",
           "sndcdn.com", "soundcloud.cloud", "tidal.com", "deezer.com", "dzcdn.net", "music.apple.com")
MAX_PAGE = 5_000_000


def _ext(url: str) -> str | None:
    e = Path(urlsplit(url).path).suffix.lstrip(".").lower()
    return e if e in AUDIO_EXTS else None


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls: list[str] = []
        self.title, self._in_title = "", False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self._in_title = tag == "title"
        if ref := a.get("href") if tag == "a" else a.get("src") if tag in {"audio", "source"} else None:
            self.urls.append(ref)

    def handle_data(self, data):
        if self._in_title:
            self.title += data

    def handle_endtag(self, tag):
        self._in_title = False


class DirectProvider(Extractor):
    name: ClassVar[str] = "direct"
    _VALID_URL = r"https?://(?P<id>.+)"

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

    def _real_extract(self, url: str) -> Resolved:
        if not self.suitable(url):
            raise UnsupportedURL("This link is not a direct audio file.",
                                 "Use the track's page link instead.")
        key = f"direct:{url.split('#')[0]}"
        if _ext(url):
            i = self._intent(url, 1)
            return Resolved(kind="track", key=key, title=i.label, url=url, intents=[i])
        head = self.http.request("HEAD", url)
        ctype = head.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype in TYPES:
            i = self._intent(url, 1)
            return Resolved(kind="track", key=key, title=i.label, url=url, intents=[i])
        if int(head.headers.get("content-length") or 0) > MAX_PAGE:
            raise UnsupportedURL(f"No audio found at {url}")
        body = self.http.get(url)
        text = body.text
        if "xml" in body.headers.get("content-type", "") or text.lstrip().startswith("<?xml"):
            title, intents = self._feed(text)
        else:
            p = _Links()
            p.feed(text)
            urls = dict.fromkeys(urljoin(str(body.url), u) for u in p.urls)
            title = p.title.strip() or url
            intents = [self._intent(u, n) for n, u in enumerate((u for u in urls if _ext(u) and self.suitable(u)), 1)]
        if not intents:
            raise UnsupportedURL(f"No downloadable audio files found at {url}")
        return Resolved(kind="playlist", key=key, title=title, url=url, intents=intents)

    def _feed(self, text: str) -> tuple[str, list[TrackIntent]]:
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError as e:
            raise ProviderError("That feed is not valid XML.") from e
        title = root.findtext("./channel/title") or "Feed"
        intents = []
        for item in root.iterfind(".//item"):
            enc = item.find("enclosure")
            if enc is None or not self.suitable(enc.get("url", "")):
                continue
            date = None
            try:
                date = parsedate_to_datetime(item.findtext("pubDate") or "").date().isoformat()
            except ValueError:
                pass
            intents.append(self._intent(enc.get("url"), len(intents) + 1, item.findtext("title"), artist=title,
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

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        if not self.suitable(intent.download_url or intent.source_url):
            raise UnsupportedURL("This link is not a direct audio file.")
        return self._fetch(intent, dest, quality, progress)
