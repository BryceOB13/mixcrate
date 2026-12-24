from __future__ import annotations

import re
import unicodedata
from abc import ABC, abstractmethod
from pathlib import Path
from typing import ClassVar

from ..errors import AcquisitionUnavailable, UnsupportedURL
from ..http import Http, Progress
from ..models import Format, Resolved, TrackIntent

LOSSLESS = {"flac", "wav", "aiff", "aif", "alac"}
AUDIO_EXTS = LOSSLESS | {"mp3", "m4a", "aac", "ogg", "oga", "opus"}
CODEC_RANK = {"opus": 4, "aac": 3, "m4a": 3, "ogg": 2, "oga": 2, "mp3": 1}


def sort_formats(formats: list[Format]) -> list[Format]:
    """Worst to best: lossless, then bitrate, then codec. FLAC beats WAV/AIFF because it carries tags."""
    return sorted(formats, key=lambda f: (f.lossless, f.ext == "flac" if f.lossless else 0,
                                          f.bitrate or 0, CODEC_RANK.get(f.ext, 0), f.size or 0))


def select_format(formats: list[Format], quality: str) -> Format:
    if quality == "lossless":
        formats = [f for f in formats if f.lossless]
        if not formats:
            raise AcquisitionUnavailable("No lossless version is offered.", "Set quality: best to accept lossy audio.")
    if not formats:
        raise AcquisitionUnavailable("No downloadable audio file was found.")
    return sort_formats(formats)[-1]


class Provider(ABC):
    name: ClassVar[str]

    @abstractmethod
    def can_handle(self, url: str) -> bool: ...

    @abstractmethod
    def resolve(self, url: str) -> Resolved: ...

    @abstractmethod
    def extract_info(self, intent: TrackIntent) -> dict: ...

    def can_download(self, intent: TrackIntent) -> bool:
        """Whether a file can be produced for this intent right now."""
        return False

    def no_audio(self, intent: TrackIntent) -> str:
        """What to tell the user when `can_download` is false."""
        return "Not found in your crate folders."

    def download(self, intent: TrackIntent, dest: Path, quality: str = "best",
                 progress: Progress | None = None) -> Path:
        """Write audio to `dest` plus the right extension and return the final path."""
        raise AcquisitionUnavailable(f"{self.name} provides metadata; no file was found in your crate folders.")

    def search(self, query: str, limit: int = 10) -> list[TrackIntent]:
        raise UnsupportedURL(f"{self.name} does not support search.")


class Extractor(Provider):
    """URL-pattern driven provider."""

    _VALID_URL: ClassVar[str]

    def __init__(self, http: Http):
        self.http = http

    @classmethod
    def suitable(cls, url: str) -> bool:
        return re.match(cls._VALID_URL, url) is not None

    @classmethod
    def _match_id(cls, url: str) -> str:
        m = re.match(cls._VALID_URL, url)
        if not m:
            raise UnsupportedURL(f"{cls.name} cannot handle {url}")
        return m["id"]

    def can_handle(self, url: str) -> bool:
        return self.suitable(url)

    def resolve(self, url: str) -> Resolved:
        return self._real_extract(url)

    @abstractmethod
    def _real_extract(self, url: str) -> Resolved: ...

    def extract_info(self, intent: TrackIntent) -> dict:
        return intent.model_dump(exclude_none=True) | {"formats": []}

    def _download_json(self, url: str, **kw):
        return self.http.json(url, **kw)

    def _download_webpage(self, url: str, **kw) -> str:
        return self.http.get(url, **kw).text

    def _fetch(self, intent: TrackIntent, dest: Path, quality: str, progress: Progress | None,
               headers: dict | None = None) -> Path:
        fmt = select_format([Format.model_validate(f) for f in self.extract_info(intent)["formats"]], quality)
        return self.http.download(fmt.url, dest.with_name(f"{dest.name}.{fmt.ext}"), headers, progress)


# In the patterns below \u2013 is the en dash and \u2014 the em dash, which titles use like a hyphen.
# (?<!\s) lets a pattern start only where a run of spaces starts, so a long run is walked once.
# What an uploader adds to say which upload this is. It is no part of the song's name.
_LABELS = (r"official|oficial|music video|performance video|lyrics?(?: video)?|lyrical|letra|audio"
           r"|visuali[sz]er|hd|hq|4k|m/?v(?=\s*[\)\]])|free (?:download|dl)|premiere")
_LABEL = re.compile(rf"\b(?:{_LABELS})\b", re.I)
# One bracketed group, as in ' (Official Video)'. No other bracket opens inside it, so a very long title
# with brackets left open is still read in one pass.
_BRACKETED = re.compile(r"(?<!\s)\s*[\(\[][^()\[\]]*[\)\]]")
# A bracket that also names another recording, as in '(Official Live Video)', stays in the title.
_RECORDING = re.compile(r"\b(?:remix|live|(?:en|ao) vivo|acoustic|instrumental|a ?capp?ella|cover|karaoke"
                        r"|edit|extended|dub|vip|bootleg|mashup|rework|demo|slowed|sped|nightcore|reverb|mix"
                        rf"|(?!(?:{_LABELS})\b)[^\W\d_]+ version)\b",
                        re.I)
# Outside brackets a label counts only as a whole phrase at the very end, where hashtags also sit.
_ENDINGS = (r"official\s+(?:(?:music|lyrics?|lyrical|performance)\s+)*(?:video|audio|visuali[sz]er|m/?v)"
            r"|(?:music|lyrics?|lyrical|performance)\s+video|(?:v[ií]deo|audio)\s+oficial|video\s+lyrics?")
_TAIL = re.compile(rf"(?:(?<!\s)\s+(?:#[^\W\d]\w*|m/v\b)"
                   rf"|(?<![\s\-\u2013\u2014|·:,])[\s\-\u2013\u2014|·:,]*\b(?:{_ENDINGS})\b)+$", re.I)
# 'Track 4 -' and '02 -' say where a track sits on a record, and so do 'B1.', '03', '1.' and 'Track 4:'
# in front of 'Artist - Title'. In front of a lone title a number stays: it can be part of the name, and
# it is what tells 'Mix 01' from 'Mix 02'.
_POSITION = re.compile(r"(?:(?:track\s*\d{1,3}|0\d)\s*[-\u2013\u2014]"
                       r"|(?:track\s*\d{1,3}\s*[.:)]|[a-h]{1,2}\d{1,2}\s*[.)]|0\d\s*[.)]?|\d{1,3}\s*[.)])"
                       r"(?=.*\s[-\u2013\u2014]\s))\s+(?![\d\-\u2013\u2014.)])", re.I)
_PIPE = re.compile(r"(?<!\s)(?:\s+\|\s*|\s*\|\s+)")
# The dash between two years, as in 'Mix 2005 - 2008', is part of the title.
_DASH = re.compile(r"(?<!\s)(?:(?<!(?:19|20)\d\d)\s+[-\u2013\u2014·]\s+"
                   r"|\s+[-\u2013\u2014·]\s+(?!\s*(?:19|20)\d\d\b)|(?<=\S)-(?=\s+))")
# 'Song - Original Mix': the right-hand side names a version of the song, so the left is the song.
_VERSION = re.compile(r"(?:(?:original|extended|radio|club|dub|vip|album|single|instrumental|acoustic|live)"
                      r"\s+)+(?:mix|edit|version|remix)|(?:\d{4}\s+)?(?:digital\s+)?remaster(?:ed)?"
                      r"(?:\s+\d{4})?(?:\s+version)?|remix|live|instrumental|acoustic|extended"
                      r"|a ?capp?ella", re.I)
# What a channel adds after the artist's name, as in 'SomeArtistVEVO' or 'Some Artist Official'.
_CHANNEL_WORDS = ("vevo", "official", "oficial", "music", "tv")
# Spaces and zero-width characters at either end, which some uploads carry after the last word.
_EDGES = re.compile(r"^[\s\u200b-\u200d\u2060\ufeff]+"
                    r"|(?<![\s\u200b-\u200d\u2060\ufeff])[\s\u200b-\u200d\u2060\ufeff]+$")


def _key(name: str) -> str:
    """A name reduced for comparing: 'SomeArtistVEVO' and 'Some Artist' give the same key."""
    text = "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if c.isalnum())
    end = len(text)
    while word := next((w for w in _CHANNEL_WORDS if text.endswith(w, 0, end)), None):
        end -= len(word)
    return text[:end] or text


def _is_uploader(side: str, uploader: str) -> bool:
    """True when one side of a title names the uploader, alone or first in a list of artists."""
    first = re.split(r"[,;&]|\s*[\(\[]|\b(?:x|feat\.?|ft\.?|vs\.?)(?!\w)",
                     side, maxsplit=1, flags=re.I)[0]
    key = _key(uploader)
    return bool(key) and key in (_key(side), _key(first))


def _unlabelled(group: re.Match) -> str:
    """What stays of a bracketed group: nothing when it holds a label and names no other recording."""
    return "" if _LABEL.search(group[0]) and not _RECORDING.search(group[0]) else group[0]


def _tidy(text: str, uploader: str) -> str:
    """Drop labels and hashtags from the end and a track position from the start, while a name is left."""
    cut = _TAIL.sub("", text)
    if cut and cut[0] != "#" and cut[-1] not in "-\u2013\u2014|·:([":
        text = cut
    m = _POSITION.match(text)
    if m and not _key(uploader).startswith(_key(m[0])):  # '03 Someone' keeps the number in their name
        text = text[m.end():]
    return text


def split_title(raw: str, fallback_artist: str) -> tuple[str, str]:
    """'Artist - Title (Official Video)' -> (artist, title). Remix/live qualifiers are kept.

    The uploader's name settles which side is the artist, so 'Title - Artist' on the artist's own channel
    reads the right way round, and a '- Topic' channel is the artist of every title it carries.
    """
    uploader, topic = re.subn(r"(?<!\s)\s+-\s+Topic$", "", fallback_artist)
    uploader = uploader.strip() or "Unknown Artist"
    raw = _EDGES.sub("", raw)
    clean = _BRACKETED.sub(_unlabelled, _BRACKETED.sub(_unlabelled, raw)).strip()  # twice: brackets can nest
    clean = re.sub(r"^\s*premiere\s*:\s*", "", clean, flags=re.I)
    clean = re.sub(r"(?<!\s)\s+[-\u2013\u2014|]$", "", clean) or raw  # a separator left where a label was
    if topic:  # these channels carry the track's own name, dashes and all
        return uploader, clean
    clean = _tidy(clean, uploader)
    main, bar, extras = clean, "", ""
    if m := _PIPE.search(clean):  # a pipe starts the extras: an album, a series, a venue
        main, bar, extras = clean[:m.start()], m[0], clean[m.end():]
    if extras and _is_uploader(main, uploader):  # 'Artist | Title' on the artist's own channel
        return main, extras
    parts = _DASH.split(main, maxsplit=1)
    if len(parts) == 2 and all(parts):
        left, right = parts[0].strip(), parts[1].strip()
        if _is_uploader(right, uploader) and not _is_uploader(left, uploader):  # 'Title - Artist'
            without_notes = _BRACKETED.sub("", right).strip()
            artist = without_notes if _key(without_notes) == _key(uploader) else right
            return artist, left + bar + extras
        if _is_uploader(left, uploader) or not _VERSION.fullmatch(right.strip("()[] ")):
            return left, right + bar + extras
    return uploader, clean
