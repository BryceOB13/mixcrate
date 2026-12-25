from __future__ import annotations

import json
import os
import re
import threading
import uuid
from abc import ABC, abstractmethod
from pathlib import Path

from .config import Config
from .layouts import LOOSE, Layout, chosen
from .models import Analysis, Origin, TrackIntent
from .template import render, sanitize, translate


def write_atomic(path: Path, data: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # A name of its own for each write, so two tracks of one album never share a half-written file.
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data.encode() if isinstance(data, str) else data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def m3u8(path: Path, entries: list[tuple[Path, TrackIntent]]) -> str:
    lines = ["#EXTM3U"]
    for p, i in entries:
        try:
            ref = os.path.relpath(p, path.parent)
        except ValueError:  # different Windows drive
            ref = str(p)
        lines += [f"#EXTINF:{round(i.duration or -1)},{i.label}".replace("\n", " "), ref]
    return "\n".join(lines) + "\n"


class Organizer(ABC):
    @abstractmethod
    def path_for(self, intent: TrackIntent, ext: str, quality: str = "", analysis: Analysis | None = None,
                 playlist: str = "", origin: Origin | None = None) -> Path: ...

    @abstractmethod
    def write_metadata(self, path: Path, intent: TrackIntent, analysis: Analysis | None) -> None: ...

    @abstractmethod
    def write_playlist(self, path: Path, entries: list[tuple[Path, TrackIntent]]) -> None: ...


class LibraryOrganizer(Organizer):
    def __init__(self, cfg: Config, layout: Layout | None = None):
        self.root, self.layout = cfg.library, layout or chosen(cfg.layout, cfg.naming)
        self.per_track_folder = self.layout.per_track_folder
        self._lock = threading.RLock()  # sidecars are read, merged and rewritten

    @staticmethod
    def _values(i: TrackIntent, ext: str = "", quality: str = "", a: Analysis | None = None, playlist: str = "",
                origin: Origin | None = None) -> dict:
        compilation = i.release_type == "compilation" or (i.album_artist or "").lower() == "various artists"
        folder_artist = "Various Artists" if compilation else (i.album_artist or i.primary_artist)
        return {"primary_artist": folder_artist, "album_artist": folder_artist, "artist": i.primary_artist,
                "title": i.title, "album": i.album or i.title,
                "release_type": "compilation" if compilation else i.release_type, "year": i.year,
                "release_date": i.release_date, "disc": (i.disc_number or 1) if i.track_number else None,
                "track": i.track_number, "disc_number": i.disc_number, "track_number": i.track_number,
                "quality": quality, "ext": ext, "isrc": i.isrc, "genre": i.genre, "source": i.source_platform,
                "id": i.platform_id, "order": i.order, "playlist": playlist or LOOSE,
                "month": origin.added[:7] if origin else None,
                "bpm": round(a.bpm) if a and a.bpm else None, "camelot": a.camelot if a and a.bpm else None,
                "tempo": f"{int(round(a.bpm) // 10 * 10)}-{int(round(a.bpm) // 10 * 10) + 9}" if a and a.bpm else None}

    def path_for(self, intent: TrackIntent, ext: str, quality: str = "", analysis: Analysis | None = None,
                 playlist: str = "", origin: Origin | None = None) -> Path:
        """Where a track belongs. `playlist` is its folder's name when tracks are grouped that way."""
        values = self._values(intent, ext, quality, analysis, playlist, origin)
        name = render(self.layout.file, values)
        stem = sanitize(name.removesuffix(f".{ext}"), 180)
        folder = self.root.joinpath(*(sanitize(p) for p in render(self.layout.folder, values).split("/") if p not in ("", ".")))
        return (folder / stem if self.per_track_folder else folder) / f"{stem}.{ext}"

    def playlist_folder(self, name: str) -> Path | None:
        """The one folder that holds a whole playlist. None when a layout spreads it over several."""
        if not self.layout.grouped:
            return None
        whole = []
        for part in translate(self.layout.folder).split("/"):
            whole.append(part)
            if "{playlist" in part:
                break
        if re.search(r"\{(?!playlist)", "/".join(whole)):
            return None
        parts = render("/".join(whole), {"playlist": name}).split("/")
        return self.root.joinpath(*(sanitize(p) for p in parts if p not in ("", ".")))

    def beside(self, path: Path, mark: str) -> Path:
        """Another name for a track whose place is taken."""
        stem = f"{path.stem} ({mark})"
        return (path.parent.with_name(stem) if self.per_track_folder else path.parent) / (stem + path.suffix)

    def _merge(self, path: Path, name: str, value: dict | None) -> dict:
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
        except ValueError:
            data = {}
        if value is None and "tracks" not in data:
            return {}  # not one of ours
        tracks = data.get("tracks", {})
        if value is None:
            tracks.pop(name, None)
        else:
            tracks[name] = value
        tracks = {k: v for k, v in sorted(tracks.items()) if (path.parent / k).exists()}
        if tracks:
            write_atomic(path, json.dumps({"tracks": tracks}, indent=2, ensure_ascii=False))
        else:
            path.unlink(missing_ok=True)
        return tracks

    def _release_playlist(self, folder: Path, tracks: dict) -> None:
        playlist = folder / "playlist.m3u8"
        if not tracks:
            playlist.unlink(missing_ok=True)
            return
        entries = [(folder / n, TrackIntent.model_validate(v)) for n, v in tracks.items()]
        entries.sort(key=lambda e: (e[1].disc_number or 1, e[1].track_number or 9999, e[0].name))
        self.write_playlist(playlist, entries)

    def write_metadata(self, path: Path, intent: TrackIntent, analysis: Analysis | None) -> None:
        with self._lock:
            if not path.is_relative_to(self.root):  # other folders only get analysis.json
                if analysis:
                    self._merge(path.parent / "analysis.json", path.name, analysis.model_dump())
                return
            if not self.layout.extras:
                return
            # Download URLs can carry short-lived tokens.
            meta = intent.model_dump(exclude_none=True, exclude={"download_url"})
            tracks = self._merge(path.parent / "metadata.json", path.name, meta)
            if analysis:
                self._merge(path.parent / "analysis.json", path.name, analysis.model_dump())
            self._release_playlist(path.parent, tracks)

    def write_lyrics(self, path: Path, lyrics: str) -> None:
        if self.layout.extras:
            write_atomic(path.parent / "lyrics.lrc" if self.per_track_folder else path.with_suffix(".lrc"), lyrics)

    def write_cover(self, path: Path, jpeg: bytes) -> None:
        cover = path.parent / "cover.jpg"
        if self.layout.extras and not cover.exists():
            write_atomic(cover, jpeg)

    def write_playlist(self, path: Path, entries: list[tuple[Path, TrackIntent]]) -> None:
        write_atomic(path, m3u8(path, entries))

    def remove(self, path: Path) -> None:
        """Delete a library track, its sidecar entries, and folders left holding only generated files."""
        path = path.resolve()
        if not path.is_relative_to(self.root):
            raise ValueError(f"{path} is outside the library")
        with self._lock:
            path.unlink(missing_ok=True)
            self.tidy(path)

    def tidy(self, path: Path) -> None:
        """Clean up around a track that is gone from `path`: what was generated for it, and folders left empty."""
        with self._lock:
            folder = path.parent
            if not folder.is_dir():
                return
            had = (folder / "metadata.json").exists()
            if had:
                path.with_suffix(".lrc").unlink(missing_ok=True)
                tracks = self._merge(folder / "metadata.json", path.name, None)
                self._merge(folder / "analysis.json", path.name, None)
                if not (folder / "metadata.json").exists() or tracks:
                    self._release_playlist(folder, tracks)
            extra = {"cover.jpg", "lyrics.lrc", ".DS_Store"} if had else {".DS_Store"}
            if folder != self.root and {p.name for p in folder.iterdir()} <= extra:
                for p in folder.iterdir():
                    p.unlink()
            while folder != self.root and folder.is_dir() and {p.name for p in folder.iterdir()} <= {".DS_Store"}:
                (folder / ".DS_Store").unlink(missing_ok=True)
                folder.rmdir()
                folder = folder.parent
