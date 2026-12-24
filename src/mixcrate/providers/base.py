from __future__ import annotations

import re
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


def split_title(raw: str, fallback_artist: str) -> tuple[str, str]:
    """'Artist - Title (Official Video)' -> (artist, title). Remix/live qualifiers are kept."""
    noise = r"official|music video|lyrics?( video)?|audio|visuali[sz]er|hd|hq|4k|free (download|dl)|premiere"
    clean = re.sub(rf"\s*[\(\[][^)\]]*\b({noise})\b[^)\]]*[\)\]]", "", raw, flags=re.I).strip()
    clean = re.sub(r"^\s*premiere\s*:\s*", "", clean, flags=re.I) or raw
    parts = re.split(r"\s+[-–—|·]\s+", clean, maxsplit=1)
    if len(parts) == 2 and all(parts):
        return parts[0].strip(), parts[1].strip()
    return re.sub(r"\s+-\s+Topic$", "", fallback_artist).strip() or "Unknown Artist", clean
