"""Read CSV and M3U setlists, and artist profile manifests."""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from .errors import MixCrateError
from .models import TrackIntent
from .providers.base import split_title


class ArtistProfile(BaseModel):
    artist_name: str = Field(min_length=1)
    spotify_artist_url: str | None = None
    soundcloud_user_url: str | None = None
    youtube_channel_url: str | None = None
    tags: list[str] = Field(default_factory=list)
    priority: int = 0

    @field_validator("tags", mode="before")
    @classmethod
    def _tags(cls, v):
        return [t.strip() for t in re.split(r"[;,]", v) if t.strip()] if isinstance(v, str) else v or []

    @property
    def urls(self) -> list[str]:
        return [u for u in (self.spotify_artist_url, self.soundcloud_user_url, self.youtube_channel_url) if u]


def _read(path: Path) -> str:
    try:
        return path.expanduser().read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        raise MixCrateError(f"Cannot read {path}: {e}") from e


def parse_profiles(text: str, suffix: str) -> list[ArtistProfile]:
    try:
        if suffix == ".csv":
            data = [{k: v for k, v in row.items() if k and v} for row in csv.DictReader(text.splitlines())]
        else:
            data = json.loads(text) if suffix == ".json" else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError) as e:
        raise MixCrateError(f"The profile file could not be parsed: {e}") from e
    if isinstance(data, dict):
        data = data.get("artists")
    if not isinstance(data, list) or not data:
        raise MixCrateError("No artists found in the profile file.", "See examples/profiles.yaml for the format.")
    out = []
    for n, row in enumerate(data, 1):
        try:
            out.append(ArtistProfile.model_validate(row))
        except ValidationError as e:
            x = e.errors()[0]
            raise MixCrateError(f"Artist #{n}: {'.'.join(map(str, x['loc']))}: {x['msg']}") from e
    return sorted(out, key=lambda p: -p.priority)


def load_profiles(path: Path) -> list[ArtistProfile]:
    return parse_profiles(_read(path), path.suffix.lower())


def read_setlist(path: Path) -> list[TrackIntent]:
    text = _read(path)
    rows = _csv(text) if path.suffix.lower() == ".csv" else _m3u(text, path.parent)
    if not rows:
        raise MixCrateError(f"{path} contains no tracks.", "CSV needs 'artist' and 'title' columns, or a 'url' column.")
    return rows


def _csv(text: str) -> list[TrackIntent]:
    out = []
    for row in csv.DictReader(text.splitlines()):
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if isinstance(v, str)}
        url, title = r.get("url", ""), r.get("title", "")
        if url or title:
            artist = r.get("artist") or "Unknown Artist"
            out.append(TrackIntent(source_platform="setlist", source_url=url, title=title or url, primary_artist=artist,
                                   all_artists=[artist], album=r.get("album") or None, isrc=r.get("isrc") or None,
                                   order=len(out) + 1))
    return out


def _m3u(text: str, base: Path) -> list[TrackIntent]:
    out, info, secs = [], "", None
    for line in map(str.strip, text.splitlines()):
        if m := re.match(r"#EXTINF:\s*(-?[\d.]+)[^,]*,(.*)", line):
            secs, info = float(m[1]), m[2].strip()
        elif line and not line.startswith("#"):
            is_url = line.startswith(("http://", "https://"))
            artist, title = split_title(info or Path(line).stem, "Unknown Artist")
            out.append(TrackIntent(source_platform="setlist", title=title, primary_artist=artist, all_artists=[artist],
                                   source_url=line if is_url else str((base / line).resolve()),
                                   duration=secs if secs and secs > 0 else None, order=len(out) + 1))
            info, secs = "", None
    return out
