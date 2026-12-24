"""Index of the folders where you already keep music."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigError
from .models import TrackIntent
from .providers.base import AUDIO_EXTS, LOSSLESS, split_title
from .store import Store
from .tagging import read_tags


@dataclass
class CrateFile:
    path: Path
    intent: TrackIntent
    quality: tuple


def intent_from_file(path: Path, tags: dict) -> TrackIntent:
    artist, title = split_title(path.stem.replace("_", " "), "Unknown Artist")
    artist, title = tags.get("artist") or artist, tags.get("title") or title
    return TrackIntent(source_platform="local", platform_id=str(path), source_url=str(path), title=title,
                       primary_artist=artist, all_artists=[artist], album=tags.get("album"),
                       album_artist=tags.get("albumartist"), release_type="album" if tags.get("album") else "single",
                       release_date=tags.get("date"), track_number=tags.get("track"), disc_number=tags.get("disc"),
                       duration=tags.get("duration"), isrc=tags.get("isrc"), genre=tags.get("genre"))


def audio_files(root: Path):
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for n in sorted(names):
            if not n.startswith(".") and n.rsplit(".", 1)[-1].lower() in AUDIO_EXTS:
                yield Path(folder) / n


class Crate:
    def __init__(self, folders: list[Path], store: Store, library: Path):
        self.folders, self.store, self.library = folders, store, library

    def scan(self) -> list[CrateFile]:
        out = []
        for root in self.folders:
            root = root.expanduser().resolve()
            if not root.is_dir():
                raise ConfigError(f"Crate folder not found: {root}", "Fix crate_folders in your config.")
            for p in audio_files(root):
                if p.is_relative_to(self.library):
                    continue
                st = p.stat()
                stamp = f"{st.st_mtime_ns}:{st.st_size}"
                tags = self.store.crate_get(str(p), stamp)
                if tags is None:
                    tags = read_tags(p)
                    self.store.crate_put(str(p), stamp, tags)
                bitrate = st.st_size * 8 / tags["duration"] if tags.get("duration") else 0
                ext = p.suffix.lstrip(".").lower()
                out.append(CrateFile(p, intent_from_file(p, tags), (ext in LOSSLESS, ext == "flac", bitrate)))
        return out
