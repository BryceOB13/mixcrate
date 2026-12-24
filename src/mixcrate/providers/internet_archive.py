"""Internet Archive items: netlabels, live recordings and archives."""
from __future__ import annotations

import re
from pathlib import Path
from typing import ClassVar
from urllib.parse import quote

from ..errors import AcquisitionUnavailable, ProviderError
from ..models import Format, Resolved, TrackIntent
from .base import AUDIO_EXTS, LOSSLESS, Extractor


def _first(v):
    return v[0] if isinstance(v, list) and v else v


def _seconds(v: str | None) -> float | None:
    try:
        total = 0.0
        for part in str(v).split(":"):
            total = total * 60 + float(part)
        return total or None
    except ValueError:
        return None


def _int(v) -> int | None:
    m = re.match(r"\d+", str(v or ""))
    return int(m[0]) if m else None


class InternetArchiveProvider(Extractor):
    name: ClassVar[str] = "internet_archive"
    _VALID_URL = r"https?://(?:www\.)?archive\.org/(?:details|download)/(?P<id>[\w.-]+)"

    def _item(self, item: str) -> dict:
        data = self._download_json(f"https://archive.org/metadata/{item}")
        if not data.get("metadata"):
            raise ProviderError(f"Internet Archive has no item called {item}.")
        return data

    @staticmethod
    def _groups(data: dict) -> dict[str, list[dict]]:
        """Group each original recording with its derivatives."""
        groups: dict[str, list[dict]] = {}
        for f in data.get("files", []):
            if f["name"].rsplit(".", 1)[-1].lower() in AUDIO_EXTS and f.get("private") != "true":
                original = f.get("original") if f.get("source") == "derivative" else f["name"]
                groups.setdefault(_first(original) or f["name"], []).append(f)
        return groups

    def _real_extract(self, url: str) -> Resolved:
        item = self._match_id(url)
        data = self._item(item)
        md = data["metadata"]
        if md.get("access-restricted-item") == "true":
            raise AcquisitionUnavailable("This Internet Archive item has no public files.")
        groups = self._groups(data)
        creator, album = _first(md.get("creator")) or "Unknown Artist", _first(md.get("title")) or item
        intents = []
        for n, (name, files) in enumerate(sorted(groups.items(), key=lambda g: (_int(g[1][0].get("track")) or 999, g[0])), 1):
            meta = {k: v for f in reversed(files) for k, v in f.items()}
            artist = meta.get("artist") or meta.get("creator") or creator
            intents.append(TrackIntent(
                source_platform=self.name, platform_id=f"{item}/{name}",
                source_url=f"https://archive.org/details/{item}", title=meta.get("title") or Path(name).stem,
                primary_artist=artist, all_artists=[artist], album=album, album_artist=creator,
                release_type="single" if len(groups) == 1 else "album", release_date=_first(md.get("date")),
                disc_number=1, track_number=_int(meta.get("track")) or n, duration=_seconds(meta.get("length")),
                genre=meta.get("genre"), order=n,
                artwork_url=f"https://archive.org/services/img/{item}"))
        if not intents:
            raise ProviderError("That Internet Archive item has no public audio files.")
        return Resolved(kind="album", key=f"internet_archive:item:{item}", title=album,
                        url=f"https://archive.org/details/{item}", intents=intents)

    def extract_info(self, intent: TrackIntent) -> dict:
        item, name = intent.platform_id.split("/", 1)
        formats = []
        for f in self._groups(self._item(item)).get(name, []):
            ext, size, secs = f["name"].rsplit(".", 1)[-1].lower(), _int(f.get("size")), _seconds(f.get("length"))
            formats.append(Format(url=f"https://archive.org/download/{item}/{quote(f['name'])}", ext=ext,
                                  codec=f.get("format", ""), size=size, lossless=ext in LOSSLESS,
                                  bitrate=int(size * 8 / secs / 1000) if size and secs else None))
        return intent.model_dump(exclude_none=True) | {"formats": [f.model_dump() for f in formats]}

    def can_download(self, intent: TrackIntent) -> bool:
        return True

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        return self._fetch(intent, dest, quality, progress)
