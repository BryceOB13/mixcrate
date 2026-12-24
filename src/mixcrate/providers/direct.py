"""Generic fallback: direct audio files, podcast feeds, playlist files, and pages that link to audio files."""
from __future__ import annotations

import codecs
import hashlib
import heapq
import re
from collections import Counter
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import ClassVar
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from defusedxml import ElementTree

from ..config import Crawl
from ..errors import AcquisitionUnavailable, ConfigError, ProviderError, UnsupportedURL
from ..http import Http
from ..models import Format, Resolved, TrackIntent
from .base import AUDIO_EXTS, LOSSLESS, Extractor, sort_formats, split_title

TYPES = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/flac": "flac", "audio/x-flac": "flac", "audio/wav": "wav",
         "audio/x-wav": "wav", "audio/aiff": "aiff", "audio/x-aiff": "aiff", "audio/mp4": "m4a", "audio/x-m4a": "m4a",
         "audio/aac": "aac", "audio/ogg": "ogg", "audio/opus": "opus",
         # The same kinds under the other names that servers, feeds and players give them.
         "audio/x-mp3": "mp3", "audio/mpeg3": "mp3", "audio/x-mpeg": "mp3", "audio/x-mpeg-3": "mp3",
         "audio/mpg": "mp3", "audio/x-mpg": "mp3", "application/flac": "flac", "application/x-flac": "flac",
         "audio/wave": "wav", "audio/vnd.wave": "wav", "audio/m4a": "m4a", "audio/x-mp4": "m4a",
         "audio/mp4a-latm": "m4a", "audio/aacp": "aac", "audio/x-aac": "aac", "audio/x-hx-aac-adts": "aac",
         "application/ogg": "ogg", "audio/x-ogg": "ogg", "audio/vorbis": "ogg", "audio/x-vorbis+ogg": "ogg",
         "audio/x-opus+ogg": "opus"}
# Hosts handled by the other providers.
BLOCKED = ("youtube.com", "youtu.be", "youtube-nocookie.com", "googlevideo.com", "spotify.com", "spotify.link", "scdn.co", "spotifycdn.com", "soundcloud.com",
           "sndcdn.com", "soundcloud.cloud", "tidal.com", "deezer.com",
           "deezer.page.link", "dzcdn.net", "music.apple.com")
MAX_PAGE = 5_000_000
MAX_FEED = 50_000_000  # the feed of a long-running show is many times the size of a page
PEEK = 1_000_000  # asked for first: enough to tell what a link is, and the whole of most pages
SNIFF = 4096  # how much of a file is looked at to tell what kind it is
LONG_FEED = 200  # past this many episodes the count is given as a warning
FEED_TYPES = ("rss", "atom", "xml")
PLAYLISTS = {"audio/x-mpegurl", "audio/mpegurl", "application/x-mpegurl", "application/mpegurl",
             "application/vnd.apple.mpegurl", "audio/x-scpls", "audio/scpls"}
PLAYLIST_EXTS = {"m3u", "m3u8", "pls"}
# Types that say nothing about what a file is, so its first bytes are looked at.
VAGUE = {"", "application/octet-stream", "binary/octet-stream", "application/x-download", "application/download",
         "application/force-download", "text/plain"}
# A link that ends like this leads to a picture, a style sheet or script, an archive, a document, a text
# or checksum file, video or an installer. None of those is a page or audio, so the link is never opened.
SKIP_EXTS = frozenset(
    "jpg jpeg png gif webp svg ico bmp tif tiff avif heic css js mjs map zip rar 7z tar gz tgz bz2 xz zst "
    "pdf doc docx xls xlsx ppt pptx epub txt nfo cue log sfv md5 torrent mp4 m4v mov avi mkv webm wmv flv "
    "mpg mpeg ogv 3gp iso dmg exe msi apk deb rpm pkg".split())
RANGE_REFUSED = {400, 406, 416, 501}  # answers that can mean 'ask again without a range'
UNKNOWN = "Unknown Artist"
NO_AUDIO = "No downloadable audio files found at {}"
NO_AUDIO_HINT = "Paste the page that lists the files, or a link to one of the files."
WEB_PAGE = "That link opens a web page, not an audio file."
LIVE = "That link is a live stream, not a file."
# Why addresses were left out of a list: the two halves of the sentence that says how many.
BY_SETTINGS = ("audio link{s}", " by the include and exclude settings")
NOT_AUDIO = ("link{s} to video or other files that are not audio", "")
STREAMS = ("live stream{s}", "")
NOT_LINKS = ("line{s} with a file path instead of a link", "")
UNREAD = ("linked page{s} or feed{s} that could not be read", "")
# What people call the picture of a release: 'cover.jpg', 'folder.png', 'album-art.jpg'.
COVER = re.compile(r"(?:^|[\W_])(?:cover|folder|front|artwork|albumart|album[\W_]art)(?:$|[\W_])", re.I)
PICTURES = {"jpg", "jpeg", "png", "webp"}
# The sort links of a directory listing: the same listing in another order.
SORT_LINK = re.compile(r"\?C=[NMSD](?:;|&|&amp;)O=[AD]$")
# The same links in a Caddy listing. Shops use such links too, so there a link up ('..') has to sit beside one.
CADDY_SORT = re.compile(r"[?&]sort=(?:name|namedirfirst|size|time)(?:&|&amp;)order=(?:asc|desc)$")
# What can stand in front of a document's first element.
PREAMBLE = re.compile(r"(?:\s|\ufeff|<\?.*?\?>|<!--.*?-->)*", re.S)
# The encoding a page or a feed names for itself near its top.
ENCODING = re.compile(rb"""<(?:meta|\?xml)[^>]*?(?:charset|encoding)\s*=\s*["']?\s*([\w.:-]+)""", re.I)
LISTING = re.compile(r"^\s*(?:index of|directory listing for)\b\s*", re.I)
# Words a link uses to say what it does or what kind of file it leads to, not what the track is called.
FILLER = frozenset(
    "download downloads click here listen play stream streaming save link links file files audio track tracks "
    "song songs music episode show podcast free direct mirror get now this that the to as in of or and for "
    "all more open view info preview sample format version quality high low best hq hi res lossless original "
    "source full right size kbps kb mb gb khz hz bit vbr cbr torrent zip mp3 mp4 m4a aac ogg oga opus flac "
    "wav wave aiff aif alac".split())
# A track number in front of a name: a number padded with a zero ('03 Name', '03_Name', '03-Name'), a number
# and a dot or bracket ('3. Name', '3) Name'), or a number and a dash with spaces round it ('3 - Name').
NUMBERED = re.compile(r"(?:(0\d{1,2})[\s_.)\-\u2013\u2014]+|(\d{1,3})(?:\s*[.)]\s*|\s+[-\u2013\u2014]+\s+))(?=\D)")
# '7 Name', '7_Name' or '7-Name': a bare number, which can just as well be how a name starts.
MAYBE_NUMBERED = re.compile(r"(\d{1,3})[\s_\-]+(?=\D)")


def _path(url: str) -> str:
    """The path of an address, or '' when it is too malformed to have one."""
    try:
        return urlsplit(url).path
    except ValueError:
        return ""


def _join(base: str, ref: str) -> str:
    """`ref` read against `base`, or '' when what comes out is not an address at all."""
    try:
        url = urljoin(base, ref.strip())
        return url if urlsplit(url).port != 0 else ""  # reading the port raises on a malformed host or port
    except ValueError:
        return ""


def _ext(url: str) -> str | None:
    e = Path(_path(url)).suffix.lstrip(".").lower()
    return e if e in AUDIO_EXTS else None


def _suffix(url: str) -> str:
    """What a link's path ends in, lower case and without the dot: 'jpg', 'm3u', or '' for nothing."""
    return Path(_path(url)).suffix.lstrip(".").lower()


def _stem(url: str) -> str:
    """The file name a link ends in, without its extension."""
    return unquote(Path(_path(url)).stem)


def _type_ext(declared: str | None) -> str | None:
    """The audio extension a declared type stands for, as in an enclosure's or a <source> tag's `type`."""
    return TYPES.get((declared or "").split(";")[0].strip().lower())


def _declared(url: str) -> tuple[str, str | None]:
    """A download address, and the extension its source declared for it, which rides after '#.'."""
    address, _, mark = url.partition("#")
    return address, mark[1:] if mark[:1] == "." and mark[1:] in AUDIO_EXTS else None


def _sniff(head: bytes) -> str | None:
    """What the first bytes of a file say it is: an audio extension, 'page' for markup, or None."""
    if head[4:8] == b"ftyp":
        return "m4a"
    head = head.lstrip(b"\xef\xbb\xbf\x00 \t\r\n")
    if head[:1] == b"<":
        return "page"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"OggS":
        return "opus" if b"OpusHead" in head[:64] else "ogg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) > 2 and head[0] == 0xFF and (head[1] & 0xF6) == 0xF0:
        return "aac"  # ADTS: twelve sync bits, then the layer bits at zero
    # An MPEG audio frame: eleven sync bits, then a version, a layer (II or III), a bitrate and a sample
    # rate that all exist.
    if (len(head) > 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and (head[1] & 0x18) != 0x08
            and (head[1] & 0x06) in (0x02, 0x04) and (head[2] & 0xF0) != 0xF0 and (head[2] & 0x0C) != 0x0C):
        return "mp3"
    return None


def _may_be_audio(url: str, declared: str = "") -> bool:
    """False when a link's ending or its declared type says it is a playlist, video, a picture or a document."""
    if declared in PLAYLISTS or (_suffix(url) in PLAYLIST_EXTS and not _type_ext(declared)):
        return False
    if _ext(url) or _type_ext(declared) or declared.startswith("audio/"):
        return True
    return declared in VAGUE and _suffix(url) not in SKIP_EXTS


def _ctype(response) -> str:
    return response.headers.get("content-type", "").split(";")[0].strip().lower()


def _text(body) -> str:
    """A response as text: in the encoding its header names, else the one it names itself, else UTF-8, or
    Windows-1252 when that fits better, as older pages and playlists do."""
    raw = body.content
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", "replace")
    named = body.charset_encoding
    if not named and (m := ENCODING.search(raw[:SNIFF])):
        named = m[1].decode()
    try:
        if named and not codecs.lookup(named).name.startswith("utf"):
            return raw.decode(named, "replace")
    except LookupError:
        pass
    text = raw.decode("utf-8", "replace").lstrip("\ufeff")
    bad = text.count("\ufffd")
    if named or not bad or bad < sum(c > "\x7f" and c != "\ufffd" for c in text):
        return text
    return raw.decode("cp1252", "replace")


def _is_markup_page(text: str) -> bool:
    """True when the first thing after any XML declaration and comments is HTML."""
    head = text[PREAMBLE.match(text).end():][:14].lower()
    return head.startswith(("<!doctype html", "<html"))


def _is_feed(ctype: str, text: str) -> bool:
    if ctype == "application/xhtml+xml" or _is_markup_page(text):
        return False
    return "xml" in ctype or text.lstrip()[:200].startswith(("<?xml", "<rss", "<feed"))


def _is_html(ctype: str, text: str) -> bool:
    if "html" in ctype or _is_markup_page(text):
        return True
    head = text.lstrip()[:4000].lower()
    return ctype in {"", "text/plain"} and ("<html" in head or "<a " in head)


def _span(response) -> tuple[int | None, bool]:
    """How large the whole document behind a response is, when that is known, and whether the response
    stops short of its end."""
    got = len(response.content)
    if response.status_code != 206:
        if not response.extensions.get("cut"):
            return got, False
        length = "" if response.extensions.get("packed") else response.headers.get("content-length", "")
        return (int(length) if length.isdecimal() else None), True
    m = re.fullmatch(r"bytes\s+\d+-(\d+)/(\d+)", response.headers.get("content-range", "").strip())
    return (int(m[2]), int(m[1]) + 1 < int(m[2])) if m else (None, got >= PEEK)


def _live(response) -> bool:
    """True when audio is a broadcast: the server says so, or it goes on with no length, name or ranges."""
    h = response.headers
    return any(k.startswith("icy-") for k in h) or (bool(response.extensions.get("cut")) and not any(
        k in h for k in ("content-length", "content-range", "content-disposition", "accept-ranges")))


def _mb(size: int) -> int:
    """A size in whole megabytes, rounded up."""
    return -(-size // 1_000_000)


def _kind(url: str, response) -> str | None:
    """What a response is, from its declared type first and its first bytes second: an audio extension,
    'playlist', 'feed', 'page', or None for anything else."""
    ctype = _ctype(response)
    if ctype in TYPES:
        return TYPES[ctype]
    if ctype in PLAYLISTS:
        return "playlist"
    found = _sniff(response.content[:SNIFF]) if ctype in VAGUE or ctype.startswith("audio/") else None
    if found in AUDIO_EXTS:
        return found
    head = response.content[:2 * SNIFF]
    wide = head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    text = head.decode("utf-16" if wide else "utf-8", "replace")
    marked = "html" in ctype or "xml" in ctype
    if text.lstrip("\ufeff \t\r\n")[:10].lower().startswith(("#extm3u", "[playlist]")) or (
            _suffix(url) in PLAYLIST_EXTS and not marked):
        return "playlist"
    if _is_feed(ctype, text):
        return "feed"
    return "page" if _is_html(ctype, text) else None


def _served_name(response) -> str:
    """The file name a server gives for a download in Content-Disposition, or ''."""
    header = response.headers.get("content-disposition", "")
    if m := re.search(r"filename\*\s*=\s*[\w-]*'[^']*'([^;]+)", header, re.I):
        return unquote(m[1].strip())
    m = re.search(r'filename\s*=\s*"?([^";]+)', header, re.I)
    return m[1].strip() if m else ""


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _same_host(a: str, b: str) -> bool:
    """Subdomains of the seed host count as the same host."""
    host, seed = _host(a), _host(b)
    return bool(host) and (host == seed or host.endswith("." + seed))


def _under(url: str, base: str) -> bool:
    """True when `url` is on the host of `base` and inside the folder `base` is in."""
    folder = urlsplit(base).path.rsplit("/", 1)[0] + "/"
    return _host(url) == _host(base) and (urlsplit(url).path or "/").startswith(folder)


def _other_reader(url: str) -> str:
    """The host another reader handles that this address is on, or ''."""
    host = (urlsplit(url).hostname or "").lower()
    return next((b for b in BLOCKED if host == b or host.endswith("." + b)), "")


def _why_not(url: str, declared: str = "") -> tuple[str, str] | None:
    """Why an address stays out of a list of audio, as a reason for `_left_out`. None when it may go in."""
    if host := _other_reader(url):
        return f"audio link{{s}} on {host}", ""
    return None if _may_be_audio(url, declared) else NOT_AUDIO


def _left_out(left: list) -> list[str]:
    """One sentence for each reason addresses were left out, saying how many. An address counts once."""
    counts = Counter(why for why, _ in dict.fromkeys(left))
    return [f"{n} {what.format(s='' if n == 1 else 's')} {'was' if n == 1 else 'were'} left out{how}."
            for (what, how), n in counts.items()]


def _patterns(patterns: list[str]) -> list[re.Pattern]:
    try:
        return [re.compile(p) for p in patterns]
    except re.error as e:
        raise ConfigError(f"Invalid crawl pattern {e.pattern!r}: {e}", "Fix crawl.include or crawl.exclude.") from e


def _normalise(base: str, ref: str) -> str:
    return urldefrag(_join(base, ref))[0]


def _plain(text: str) -> str:
    """Text reduced for comparing a link's words with a file name: lower case, single spaces, no underscores."""
    return " ".join(text.replace("_", " ").lower().split())


def _names_something(text: str) -> bool:
    """True when text reads like a name, not like 'download', 'mp3', 'here' or a file size."""
    words = re.findall(r"[^\W_]+", text.lower())
    if not words or words[0] in {"download", "downloads"}:  # an instruction, whatever follows it
        return False
    return any(len(w) > 1 and w not in FILLER and not re.fullmatch(r"\d+(?:kbps|kb|mb|gb|khz|hz|bit|k|m)?", w)
               for w in words)


def _is_file_name(text: str, url: str) -> bool:
    """True when a link's text is only the file's own name or address, whole or cut short the way a
    directory listing shows a long one."""
    path = _plain(unquote(urlsplit(url).path))
    shown = _plain(re.sub(r"(?:\.\.>|\.\.\.|\u2026)$", "", text.strip()))
    return "://" in text or path.rsplit("/", 1)[-1].startswith(shown) or path.endswith(shown)


def _shown(link: _Link, url: str) -> str:
    """The name a page gives a link, in its text or its title attribute, or '' when neither reads like one."""
    for raw in (link.text, link.title):
        text = " ".join(raw.split())
        if not text or len(text) > 200 or _is_file_name(text, url):
            continue
        if _name_ext(text):  # a name written with the file's extension
            text = text.rsplit(".", 1)[0]
        if _names_something(text):
            return text
    return ""


def _saved(name: str | None) -> str:
    """A file name from a download attribute or from the server, kept when it reads like a name."""
    name = (name or "").strip()
    return name if _names_something(Path(name).stem) else ""


def _name_ext(name: str) -> str | None:
    """The audio extension a file name ends in, if it ends in one."""
    e = Path(name).suffix.lstrip(".").lower()
    return e if e in AUDIO_EXTS else None


def _lead(name: str, loose: bool = False) -> tuple[int | None, str]:
    """A leading track number and the name after it: '03 - Night Bus' gives (3, 'Night Bus').
    A bare number, as in '7 Days', is read as a track number only when `loose`."""
    name = name.strip()
    m = NUMBERED.match(name) or (MAYBE_NUMBERED.match(name) if loose else None)
    if not m or not name[m.end():].strip():
        return None, name
    return int(m[1] or m[2]) or None, name[m.end():].strip()


def _bare(url: str) -> str:
    """An address without its audio extension, which the formats of one track have in common."""
    ext = _ext(url)
    if not ext:
        return url
    parts = urlsplit(url)
    return parts._replace(path=parts.path[:-len(ext) - 1]).geturl()


def _twins(link: str, played: str) -> bool:
    """True when a plain link and a player's address stand for one file: the same path on another host, a
    page about the file ('File:Name.ogg'), or the file a converted copy was made from ('Name.ogg.mp3')."""
    a, b = urlsplit(link), urlsplit(played)
    if (a.path, a.query) == (b.path, b.query):
        return True
    one, two = (_plain(unquote(p.path.rsplit("/", 1)[-1])) for p in (a, b))
    space, colon, name = one.partition(":")
    page = bool(colon and space.isalpha())
    name = name.strip() if page else one
    return two.startswith(name + ".") or (page and two == name)


def _feed_urls(item) -> list[tuple[str, str]]:
    """Files of one RSS item or Atom entry in document order: each address with the type the feed declares."""
    found: dict[str, str] = {}
    for child in item:
        tag = child.tag.rsplit("}", 1)[-1].lower() if isinstance(child.tag, str) else ""
        rel = (child.get("rel") or "").lower()
        declared = (child.get("type") or "").split(";")[0].strip().lower()
        ref = None
        if tag == "enclosure" and child.get("url"):
            ref = child.get("url")
        elif tag == "link" and rel == "enclosure" and child.get("href"):
            ref = child.get("href")
        elif tag == "content" and child.get("url"):
            # media:content also carries images and video, so ask for audio.
            if _ext(child.get("url")) or declared.startswith("audio/") or declared in TYPES:
                ref = child.get("url")
        if ref and ref.strip():
            found[ref.strip()] = found.get(ref.strip()) or declared
    return list(found.items())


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


def _itunes(node, name: str) -> str:
    """The text of the iTunes element `name` of a channel or an item, or its href for an image. '' without one."""
    for child in node:
        tag = child.tag.lower() if isinstance(child.tag, str) else ""
        if "itunes" in tag and tag.endswith("}" + name):
            return " ".join(((child.text or "").strip() or child.get("href") or "").split())
    return ""


def _number(text: str, most: int = 9999) -> int | None:
    """An episode or season number: a whole number from 1 to `most`, else None."""
    return int(text) if text.isdecimal() and 0 < int(text) <= most else None


def _seconds(text: str) -> float | None:
    """A length in seconds from '3723', '62:03' or '1:02:03'."""
    parts = text.split(":")
    if len(parts) > 3 or not all(re.fullmatch(r"\d+(?:\.\d+)?", p) for p in parts):
        return None
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return total or None


def _guid(item) -> str:
    """The id a feed gives an episode: guid in RSS, id in Atom."""
    return (_feed_text(item, "guid") or _feed_text(item, "id") or "").strip()


def _m3u(text: str) -> tuple[str, list[tuple[str, str, float | None]]]:
    """The name of an M3U playlist and its entries: address, name and length in seconds from #EXTINF."""
    title, entries, name, length = "", [], "", None
    for line in text.splitlines():
        line = line.strip().lstrip("\ufeff")
        if line[:8].upper() == "#EXTINF:":
            head, _, name = line[8:].partition(",")
            m = re.match(r"-?\d+(?:\.\d+)?", head.strip())
            length = float(m[0]) if m else None
        elif line[:10].upper() == "#PLAYLIST:":
            title = line[10:].strip()
        elif line and not line.startswith("#"):
            entries.append((line, name.strip(), length))
            name, length = "", None
    return title, entries


def _pls(text: str) -> tuple[str, list[tuple[str, str, float | None]]]:
    """The entries of a PLS playlist in the order of their numbers: address from FileN, name from TitleN,
    length in seconds from LengthN. A PLS playlist has no name of its own."""
    rows: dict[int, dict[str, str]] = {}
    for line in text.splitlines():
        if m := re.match(r"\s*(file|title|length)(\d+)\s*=\s*(.*)", line, re.I):
            rows.setdefault(int(m[2]), {})[m[1].lower()] = m[3].strip()
    entries = []
    for _, row in sorted(rows.items()):
        length = row.get("length", "")
        if row.get("file"):
            entries.append((row["file"], row.get("title", ""),
                            float(length) if re.fullmatch(r"-?\d+(?:\.\d+)?", length) else None))
    return "", entries


@dataclass
class _Link:
    """One link on a page, with what the page says about it."""

    ref: str
    kind: str = "a"  # 'a' for a plain link, 'media' for <audio> and <source>, 'follow' for <link rel=next>
    text: str = ""
    title: str = ""  # the title attribute; for media, the title of the <audio> element
    download: str = ""
    type: str = ""
    player: int = 0  # which <audio> element it belongs to, counted from 1; -1 inside a <video>


@dataclass
class _Found:
    """One audio address a crawl came across, with what was said about it on the way."""

    url: str
    page: str = ""  # the page that links to it
    shown: str = ""  # the name the page gives it
    saved: str = ""  # the file name a download attribute or the server gives it
    ext: str | None = None  # from a declared type
    player: str = ""  # the <audio> element it is a source of
    media: bool = False

    @property
    def stem(self) -> str:
        """Its file name without the extension."""
        return Path(self.saved).stem if self.saved else _stem(self.url)


def _found(link: _Link, target: str, page: str) -> tuple[_Found, bool]:
    """What a page says about one of its links, and whether the link leads straight to an audio file."""
    declared = link.type.split(";")[0].strip().lower()
    ext = _type_ext(declared) or _name_ext(link.download)
    # A source inside an <audio> element is audio unless its ending or type says otherwise.
    audio = link.kind != "follow" and (bool(_ext(target) or ext)
                                       or (link.player > 0 and _may_be_audio(target, declared)))
    player = f"{page}#{link.player}" if link.player > 0 else ""
    return _Found(target, page, _shown(link, target), _saved(link.download), ext, player, link.kind == "media"), audio


def _prefer_players(here: list[_Found]) -> list[_Found]:
    """Drop a plain link when the same page also plays that file. The player's address is the file itself,
    while the plain link may open a page about it. A name the plain link gave is kept."""
    played = [f for f in here if f.media]
    kept = []
    for f in here:
        twin = None if f.media else next((m for m in played if _twins(f.url, m.url)), None)
        if twin is None:
            kept.append(f)
        else:
            twin.shown = twin.shown or f.shown
    return kept


def _merge(group: list[_Found]) -> _Found:
    """The one track several links stand for: the address of the best format, the first name any of them gave."""
    formats = [Format(url=f.url, ext=f.ext or _ext(f.url) or "", lossless=(f.ext or _ext(f.url)) in LOSSLESS)
               for f in group]
    best = group[formats.index(sort_formats(formats)[-1])]
    return _Found(best.url, group[0].page, next((f.shown for f in group if f.shown), ""),
                  best.saved or next((f.saved for f in group if f.saved), ""), best.ext)


class _Links(HTMLParser):
    """Collects a page's title and its links, each with what the page says about it."""

    def __init__(self):
        super().__init__()
        self.found: list[_Link] = []
        self.title, self._in_title, self._titled = "", False, False
        self.base = ""  # the address the page says its links are read against
        self.cover, self._named = "", False  # the picture that stands for the page, and whether its name says so
        self._open: _Link | None = None  # the <a> whose text is being read
        self._players, self._player, self._player_title = 0, 0, ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        # The first <title> names the page. A drawing further down may carry one of its own.
        self._in_title, self._titled = tag == "title" and not self._titled, self._titled or tag == "title"
        if tag in {"img", "a"} and not self._named:
            ref = (a.get("src") if tag == "img" else a.get("href")) or ""
            if _suffix(ref) in PICTURES and COVER.search(_stem(ref)):
                self.cover, self._named = ref, True
        elif tag == "meta" and not self.cover and (a.get("property") or "").lower() == "og:image":
            self.cover = a.get("content") or ""
        elif tag == "base" and not self.base:
            self.base = a.get("href") or ""
        if tag == "a":
            self._open = None
            if a.get("href"):
                self._open = _Link(a["href"], title=a.get("title") or "", download=a.get("download") or "",
                                   type=a.get("type") or "")
                self.found.append(self._open)
        elif tag == "audio":
            self._players += 1
            self._player, self._player_title = self._players, a.get("title") or ""
        elif tag == "video":
            self._player = -1
        if tag in {"audio", "source"} and a.get("src"):
            self.found.append(_Link(a["src"], "media", title=self._player_title, type=a.get("type") or "",
                                    player=self._player))
        elif tag == "link" and self._follow(a) and a.get("href"):
            self.found.append(_Link(a["href"], "follow"))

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
        elif self._open is not None:
            self._open.text += " " + data  # the words of one link can sit in several elements

    def handle_endtag(self, tag):
        self._in_title = False
        if tag == "a":
            self._open = None
        elif tag in {"audio", "video"}:
            self._player, self._player_title = 0, ""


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

    def _track(self, url: str, order: int, title: str, artist: str, ext: str | None = None,
               ident: str | None = None, **kw) -> TrackIntent:
        """One audio address as an intent. An extension its source declared rides on the download address
        after '#.', a part of an address that is never sent to a server, for the download step to use."""
        fetch = f"{urldefrag(url)[0]}#.{ext}" if ext and ext != _ext(url) else url
        return TrackIntent(source_platform=self.name, source_url=url, download_url=fetch, title=title,
                           platform_id=hashlib.sha256((ident or url).encode()).hexdigest()[:20],
                           primary_artist=artist, all_artists=[artist], order=order, **kw)

    def _intent(self, url: str, order: int, title: str | None = None, stem: str | None = None,
                ext: str | None = None, loose: bool = False, album: str | None = None, place: int | None = None,
                **kw) -> TrackIntent:
        """An intent for one audio address. `title` is a name its page or playlist gives it. Without one the
        name comes from the file name, `stem`, and is marked as a guess, so the file's own tags can replace
        it. `album` is a page's title standing in for an album, with `place` the track's position on the page."""
        number, rest = _lead(_stem(url) if stem is None else stem, loose)
        if title:
            lead, raw = _lead(title)
            number = number or lead
        else:
            raw = rest.replace("_", " ")
        artist, name = split_title(raw or _host(url), UNKNOWN)
        if number is None:
            number, name = _lead(name)  # 'Artist - 03 - Title'
        guessed = [] if title else ["title"]
        if not title or artist == UNKNOWN:
            guessed += ["primary_artist", "album_artist"]
        if album:
            kw |= {"album": album, "release_type": "album"}
            guessed.append("album")
            number = number or place
        return self._track(url, order, name, artist, ext, track_number=number, guessed=guessed, **kw)

    def _single(self, url: str, ext: str | None = None, saved: str = "") -> Resolved:
        i = self._intent(url, 1, stem=Path(saved).stem if _saved(saved) else None, ext=ext)
        return Resolved(kind="track", key=f"direct:{url.split('#')[0]}", title=i.label, url=url, intents=[i])

    def _peek(self, url: str):
        """One request for the start of whatever is at `url`: its type, its first bytes, and the whole of it
        when it is small. Of audio only the first few bytes are read, since a broadcast has no end."""
        def most(headers) -> int:
            return SNIFF if headers.get("content-type", "").split(";")[0].strip().lower() in TYPES else PEEK

        # gzip and deflate are named because a body in either can still be read when it is cut short.
        packing = {"Accept-Encoding": "gzip, deflate"}
        first = self.http.start(url, most, headers=packing | {"Range": f"bytes=0-{PEEK - 1}"})
        if first.status_code in RANGE_REFUSED:
            first = self.http.start(url, most, headers=packing)
        if first.is_error:
            raise ProviderError(f"{urlsplit(url).netloc} returned HTTP {first.status_code} for {urlsplit(url).path}")
        return first

    def _rest(self, url: str, first, limit: int, what: str):
        """All of a feed, playlist or page whose first part is in hand, and whether all of it was read.
        One larger than `limit` is not read: the message says how large it is."""
        size, cut = _span(first)
        if cut and (size is None or size <= limit):
            try:
                whole = self.http.start(url, lambda _: limit + 1)
                if whole.is_error:
                    raise ProviderError(f"{urlsplit(url).netloc} returned HTTP {whole.status_code} "
                                        f"for {urlsplit(url).path}")
                first, cut = whole, False
                size = _span(whole)[0] or limit + 1 if whole.extensions.get("cut") else len(whole.content)
            except ProviderError:
                if what != "page":  # half a feed cannot be read, while the first part of a page still has links
                    raise
        if size is not None and size > limit:
            raise UnsupportedURL(f"That {what} is too large to read: {_mb(size)} MB.",
                                 f"The largest {what} that is read is {_mb(limit)} MB.")
        return first, not cut

    def _real_extract(self, url: str) -> Resolved:
        if not self.suitable(url):
            raise UnsupportedURL("This link is not a direct audio file.",
                                 "Use the track's page link instead.")
        seed = urldefrag(url)[0]
        if _ext(seed):
            return self._single(url)
        # One request tells what the link is. Its type decides how much of it may be read.
        first = self._peek(seed)
        kind = _kind(seed, first)
        if kind in AUDIO_EXTS:
            if _live(first):
                raise UnsupportedURL(LIVE)
            return self._single(url, kind, _served_name(first))
        if kind == "page":
            return self._crawl(url, first)
        if kind == "feed":
            body = self._rest(seed, first, MAX_FEED, "feed")[0]
            title, intents, warnings = self._feed(_text(body), seed, str(body.url))
        elif kind == "playlist":
            body = self._rest(seed, first, MAX_PAGE, "playlist")[0]
            title, intents, left = self._playlist(_text(body), seed, str(body.url))
            if not intents and any(why == STREAMS for why, _ in left):
                raise UnsupportedURL(LIVE)
            warnings = _left_out(left)
        else:
            raise UnsupportedURL(f"No audio file, feed or web page at {url}",
                                 "Link to an audio file, a feed, or the page that lists the audio.")
        if not intents:
            raise UnsupportedURL(NO_AUDIO.format(url), " ".join(warnings) or None)
        return Resolved(kind="playlist", key=f"direct:{seed}", title=title, url=seed, intents=intents,
                        warnings=warnings)

    def _crawl(self, url: str, seed_body) -> Resolved:
        """Breadth-first from the seed, links under the seed's own folder first. An audio link becomes an
        intent without being opened, whatever host it is on. Other links are opened only when they can be
        pages, and only the start of one is asked for until its type says it is a page, a feed or a playlist."""
        seed = home = urldefrag(url)[0]
        include, exclude = _patterns(self.crawl.include), _patterns(self.crawl.exclude)
        queue: list[tuple[int, bool, int, str]] = [(0, False, 0, seed)]
        queued, linked = {seed}, {}
        promised: set[str] = set()  # links the page itself says are a feed or its next page
        rows: list[_Found | TrackIntent] = []
        titles: dict[str, str] = {}
        covers: dict[str, str | None] = {}
        left: list[tuple[tuple[str, str], str]] = []
        warnings: list[str] = []
        pages = cut = 0
        while queue and pages < self.crawl.max_pages:
            depth, _, _, page = heapq.heappop(queue)
            try:
                body = seed_body if page == seed else self._peek(page)
            except ProviderError:
                left.append((UNREAD, page))
                continue
            pages += 1
            kind = _kind(page, body)
            if kind in AUDIO_EXTS and _live(body):
                left.append((STREAMS, page))
                continue
            if kind in AUDIO_EXTS:  # a link with no file extension that turned out to be audio
                found = linked.get(page) or _Found(page)
                found.ext, found.saved = kind, found.saved or _saved(_served_name(body))
                rows.append(found)
            if kind not in {"feed", "playlist", "page"}:
                if kind is None and page in promised:  # said to be a feed or a next page, and is neither
                    left.append((UNREAD, page))
                continue
            try:
                body, whole = self._rest(page, body, MAX_FEED if kind == "feed" else MAX_PAGE, kind)
            except (UnsupportedURL, ProviderError):
                if page == seed:
                    raise
                left.append((UNREAD, page))
                continue
            if kind == "feed":
                try:
                    _, found, notes = self._feed(_text(body), page, str(body.url))
                except ProviderError:
                    left.append((UNREAD, page))
                    continue
                rows += found
                warnings += notes
                continue
            if kind == "playlist":
                _, found, out = self._playlist(_text(body), page, str(body.url))
                rows += found
                left += out
                continue
            cut += not whole
            links = _Links()
            links.feed(_text(body))
            titles[page] = " ".join(links.title.split())
            own = str(body.url)
            base = _join(own, links.base) or own
            covers[page] = self._cover(base, links.cover)
            home = own if page == seed else home
            # A directory listing links up to its parent and across to its other orderings. Only what is
            # inside the listed folder is followed.
            refs = [k.ref for k in links.found]
            listing = (bool(LISTING.match(titles[page])) or any(map(SORT_LINK.search, refs))
                       or (any(map(CADDY_SORT.search, refs)) and any(r.rstrip("/") == ".." for r in refs)))
            here: list[_Found] = []
            for link in links.found:
                target = _normalise(base, link.ref)
                if not target.startswith(("http://", "https://")):
                    continue
                found, audio = _found(link, target, page)
                wanted = (not any(p.search(target) for p in exclude)
                          and (not include or any(p.search(target) for p in include)))
                if audio:
                    why = _why_not(target) or (None if wanted else BY_SETTINGS)
                    if why:
                        left.append((why, target))
                    else:
                        here.append(found)
                elif (link.kind != "media" and wanted and target not in queued and self._opens(target, seed)
                      and depth < self.crawl.depth and (not listing or _under(target, own))):
                    queued.add(target)
                    linked[target] = found
                    if link.kind == "follow":
                        promised.add(target)
                    heapq.heappush(queue, (depth + 1, not _under(target, home), len(queued), target))
            rows += _prefer_players(here)
        intents = self._gather(rows, titles, covers, seed)
        warnings += _left_out(left)
        if cut:
            warnings.append(f"{cut} large page{' was' if cut == 1 else 's were'} read only in part, "
                            "so links further down may be missing.")
        if queue:
            warnings.append(f"The crawl stopped after {pages} pages, with {len(queue)} more "
                            f"link{'' if len(queue) == 1 else 's'} not opened.")
        if not intents:
            raise UnsupportedURL(NO_AUDIO.format(url), " ".join([*warnings, NO_AUDIO_HINT]))
        # Audio behind a page that was not read may still be there, so the list is marked as read in part.
        return Resolved(kind="playlist", key=f"direct:crawl:{seed}", url=seed, intents=intents, warnings=warnings,
                        title=titles.get(seed) or f"Crawl: {urlsplit(seed).hostname}",
                        partial=bool(cut or queue or any(why == UNREAD for why, _ in left)))

    def _opens(self, target: str, seed: str) -> bool:
        """True when a link may be opened as a page: on a host in scope, not one of a listing's sort links,
        and not ending like a file that is known not to be a page."""
        return (self.suitable(target) and (not self.crawl.same_host or _same_host(target, seed))
                and not SORT_LINK.search(target) and not CADDY_SORT.search(target)
                and _suffix(target) not in SKIP_EXTS)

    def _gather(self, rows: list, titles: dict[str, str], covers: dict[str, str | None],
                seed: str) -> list[TrackIntent]:
        """Intents for what a crawl found, in the order found. Links to one address are one track, and so are
        the sources of one player and files that differ only by extension: the best format is the one kept."""
        tracks: list = []
        slot: dict[str, int] = {}
        for row in rows:
            ready = isinstance(row, TrackIntent)  # from a feed or a playlist, with its fields already read
            keys = [row.source_url] if ready else [row.url, _bare(row.url), *([row.player] if row.player else [])]
            at = next((slot[k] for k in keys if k in slot), None)
            if at is None:
                at = len(tracks)
                tracks.append(row if ready else [row])
            elif not ready and isinstance(tracks[at], list):
                tracks[at].append(row)
            for k in keys:
                slot.setdefault(k, at)
        tracks = [t if isinstance(t, TrackIntent) else _merge(t) for t in tracks]
        found = [t for t in tracks if isinstance(t, _Found)]
        album = self._album(found, titles, seed)
        # '7 Days' is a name, but three files that each start with a number of their own are numbered tracks.
        numbers = [_lead(f.stem, True)[0] for f in found]
        loose = len(found) > 2 and None not in numbers and len(set(numbers)) == len(numbers)
        intents: list[TrackIntent] = []
        for t in tracks:
            if isinstance(t, _Found):
                t = self._intent(t.url, 0, t.shown or None, t.stem, t.ext, loose, album, found.index(t) + 1,
                                 artwork_url=covers.get(t.page))
            intents.append(t.model_copy(update={"order": len(intents) + 1}))
        return intents

    @staticmethod
    def _album(found: list[_Found], titles: dict[str, str], seed: str) -> str | None:
        """The album for several files that all come from one page or all sit in one folder: the page's
        title, or the folder's own name when the page is a directory listing or has no title."""
        pages = {f.page for f in found}
        folders = {(_host(f.url), urlsplit(f.url).path.rsplit("/", 1)[0]) for f in found}
        if len(found) < 2 or (len(pages) > 1 and len(folders) > 1):
            return None
        title = LISTING.sub("", titles.get(found[0].page if len(pages) == 1 else seed, ""))
        if not title or title.startswith("/"):
            path = title or (unquote(urlsplit(found[0].url).path).rsplit("/", 1)[0] if len(folders) == 1 else "")
            title = path.strip("/").rsplit("/", 1)[-1]
        return " ".join(title.split()) or None

    def _feed(self, text: str, address: str, base: str) -> tuple[str, list[TrackIntent], list[str]]:
        """Title, episodes and warnings of the feed at `address`, which answered from `base`. An episode title is kept whole:
        a dash in it is part of the name, and the artist is the author the feed gives."""
        try:
            root = ElementTree.fromstring(text.lstrip())
        except (ElementTree.ParseError, ValueError) as e:
            raise ProviderError("That feed is not valid XML.") from e
        channel = root.find("./channel")
        channel = root if channel is None else channel
        title = " ".join((root.findtext("./channel/title") or root.findtext("./{*}title") or "").split()) or "Feed"
        author, cover = _itunes(channel, "author"), _itunes(channel, "image") or channel.findtext("./image/url")
        items = [*root.iterfind(".//item"), *root.iterfind(".//{*}entry")]
        once = {g for g, n in Counter(map(_guid, items)).items() if g and n == 1}
        intents: list[TrackIntent] = []
        left: list[tuple[tuple[str, str], str]] = []
        for item in items:
            name, guid = " ".join((_feed_text(item, "title") or "").split()), _guid(item)
            fields = dict(album=title, album_artist=author or title, release_type="album",
                          release_date=_feed_date(item), track_number=_number(_itunes(item, "episode")),
                          disc_number=_number(_itunes(item, "season"), 999),
                          duration=_seconds(_itunes(item, "duration")),
                          artwork_url=self._cover(base, _itunes(item, "image") or cover))
            for n, (ref, declared) in enumerate(_feed_urls(item)):
                ref = _join(base, ref)
                why = _why_not(ref, declared) if ref.startswith(("http://", "https://")) else NOT_AUDIO
                if why:
                    left.append((why, ref))
                    continue
                # The guid names an episode for good, while its file's address changes with every tracking
                # parameter, so the guid is what the id is made from.
                ident = f"{address}\n{guid}" + (f"\n{n}" if n else "") if guid in once else None
                intents.append(self._track(ref, len(intents) + 1, name or _stem(ref).replace("_", " ") or title,
                                           _itunes(item, "author") or author or title, _type_ext(declared), ident,
                                           guessed=[] if name else ["title"], **fields))
        warnings = [f"{title}: {note}" for note in _left_out(left)]
        if len(intents) > LONG_FEED:
            warnings.append(f"{title}: this feed has {len(intents)} episodes, and all of them are listed.")
        return title, intents, warnings

    def _cover(self, base: str, ref: str | None) -> str | None:
        """A cover address from a feed or a page, made whole. One on a host another reader handles is left out."""
        url = _join(base, ref) if ref and ref.strip() else ""
        return url if self.suitable(url) else None

    def _playlist(self, text: str, address: str, base: str) -> tuple[str, list[TrackIntent], list]:
        """Title and tracks of the .m3u, .m3u8 or .pls file at `address`, and what was left out of it.
        Addresses are read against `base`, where the playlist answered from. A live stream is left out and counted."""
        if re.search(r"^\s*#EXT-X-", text, re.M | re.I):  # a stream cut into segments
            return "", [], [(STREAMS, address)]
        pls = text.lstrip("\ufeff \t\r\n")[:10].lower() == "[playlist]"
        title, entries = _pls(text) if pls else _m3u(text)
        intents: list[TrackIntent] = []
        left: list[tuple[tuple[str, str], str]] = []
        seen: set[str] = set()
        for ref, name, length in entries:
            target = _normalise(base, ref)
            timed = length is not None and length > 0
            if target in seen:
                continue
            seen.add(target)
            if not target.startswith(("http://", "https://")):
                left.append((NOT_LINKS, target))
            # A length of -1 in a PLS file means no end. An M3U entry with no file extension and no length
            # is a stream too: a file in a playlist nearly always shows one or the other.
            elif (pls and length == -1) or not (_ext(target) or timed):
                left.append((STREAMS, target))
            elif why := _why_not(target):
                left.append((why, target))
            else:
                intents.append(self._intent(target, len(intents) + 1, name or None,
                                            duration=length if timed else None))
        return title or _stem(address).replace("_", " ") or _host(address), intents, left

    def extract_info(self, intent: TrackIntent) -> dict:
        """The one format of a direct link. The type its source declared comes first, then the extension
        in its address. With neither, no format is listed and the download step reads the file's first bytes."""
        url, declared = _declared(intent.download_url or intent.source_url)
        ext = declared or _ext(url)
        formats = [Format(url=url, ext=ext, lossless=ext in LOSSLESS).model_dump()] if ext else []
        return intent.model_dump(exclude_none=True) | {"formats": formats}

    def can_download(self, intent: TrackIntent) -> bool:
        return True

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        url = _declared(intent.download_url or intent.source_url)[0]
        if not self.suitable(url):
            raise UnsupportedURL("This link is not a direct audio file.")
        if self.extract_info(intent)["formats"]:
            got = self._fetch(intent, dest, quality, progress)
        else:
            got = self.http.download(url, dest.with_name(dest.name + ".download"), None, progress)
        return self._settle(got, dest, quality)

    @staticmethod
    def _settle(got: Path, dest: Path, quality: str) -> Path:
        """Look at the first bytes of a downloaded file. A web page is turned away, and a file that came
        with no extension gets the one its bytes call for."""
        with got.open("rb") as f:
            kind = _sniff(f.read(SNIFF))
        if kind in AUDIO_EXTS and got.suffix == ".download" and (quality != "lossless" or kind in LOSSLESS):
            return got.replace(dest.with_name(f"{dest.name}.{kind}"))
        if kind != "page" and got.suffix != ".download":
            return got
        got.unlink(missing_ok=True)
        if kind == "page":
            raise ProviderError(WEB_PAGE)
        if kind is None:
            raise ProviderError("That link opens a file that is not a known kind of audio.")
        raise AcquisitionUnavailable("No lossless version is offered.", "Set quality: best to accept lossy audio.")
