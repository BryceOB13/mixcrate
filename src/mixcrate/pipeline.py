"""Resolve -> dedupe -> acquire -> organize -> tag -> analyze -> index."""
from __future__ import annotations

import shutil
import tempfile
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel, Field

from . import audio, matching
from .analysis import Analyzer
from .config import Config
from .crate import Crate, CrateFile, audio_files, intent_from_file
from .errors import AcquisitionUnavailable, MissingDependency, MixCrateError
from .http import Http
from .models import Event, LibraryTrack, Resolved, TrackIntent
from .organizer import LibraryOrganizer, write_atomic
from .providers.base import Provider
from .providers.registry import Registry
from .store import Store
from .tagging import read_art, read_tags, write_tags
from .template import sanitize

Listener = Callable[[Event], None]


class Result(BaseModel):
    key: str
    label: str
    status: str  # skipped | duplicate | imported | downloaded | missing | failed | would_import | would_download
    detail: str = ""
    path: str | None = None
    purchase_url: str | None = None


class Report(BaseModel):
    title: str
    collection: str
    results: list[Result] = Field(default_factory=list)
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    pruned: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    playlist: str | None = None

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(r.status for r in self.results))


class Pipeline:
    def __init__(self, cfg: Config, store: Store, http: Http, registry: Registry, organizer: LibraryOrganizer,
                 crate: Crate, analyzer: Analyzer):
        self.cfg, self.store, self.http, self.registry = cfg, store, http, registry
        self.organizer, self.crate, self.analyzer = organizer, crate, analyzer
        self._place = threading.Lock()

    def pull(self, resolved: Resolved, dry_run=False, prune=False, on_event: Listener = lambda e: None,
             tags: dict[str, list[str]] | None = None) -> Report:
        """tags maps a lower-case artist name to extra tags from imported profiles."""
        report = Report(title=resolved.title, collection=resolved.key)
        # The same recording can appear twice in one playlist; process it once.
        intents = list({i.key: i for i in resolved.intents}.values())
        if tags:
            intents = [i.model_copy(update={"tags": sorted({*i.tags, *tags.get(i.primary_artist.lower(), [])})})
                       for i in intents]
        if not dry_run:
            audio.tool("ffmpeg"), audio.tool("ffprobe")
        crate, library = self.crate.scan(), self.store.tracks()
        claimed: dict[str, threading.Lock] = {}
        guard = threading.Lock()

        def work(i: TrackIntent) -> Result:
            on_event(Event(kind="start", key=i.key, label=i.label))
            # Two entries for one ISRC wait for each other instead of both downloading.
            with guard:
                lock = claimed.setdefault(matching.norm_isrc(i.isrc) or i.key, threading.Lock())
            with lock:
                try:
                    r = self._one(i, crate, library, dry_run, on_event)
                except MissingDependency:
                    raise
                except AcquisitionUnavailable as e:
                    r = Result(key=i.key, label=i.label, status="missing", detail=e.message, purchase_url=i.purchase_url)
                except (MixCrateError, OSError) as e:
                    r = Result(key=i.key, label=i.label, status="failed", detail=str(e))
            on_event(Event(kind="done", key=i.key, label=i.label, status=r.status, detail=r.detail))
            return r

        with ThreadPoolExecutor(self.cfg.network.concurrency) as pool:
            report.results = list(pool.map(work, intents))
        if dry_run:
            return report
        if resolved.kind == "search":
            return report
        if not intents:
            report.warnings.append("The source returned no tracks, so nothing was marked as removed.")
            return report
        report.added, removed = self.store.update_collection(resolved.key, resolved.title, resolved.url, intents)
        report.removed = [self.store.item_label(resolved.key, k) for k in removed]
        if prune:
            for key in removed:
                self._prune(resolved.key, key, report)
        if resolved.kind != "track":
            tracks = self.store.collection_tracks(resolved.key)
            path = self.cfg.library / "playlists" / f"{sanitize(resolved.title)}.m3u8"
            self.organizer.write_playlist(path, [(Path(t.path), t.intent) for t in tracks])
            report.playlist = str(path)
        return report

    def _prune(self, collection: str, key: str, report: Report) -> None:
        label = self.store.item_label(collection, key)
        track = self.store.by_key(key)
        if track and self.store.used_elsewhere(track.id, collection, key):
            report.warnings.append(f"Kept {label}: another playlist uses it.")
        elif track and not Path(track.path).is_relative_to(self.cfg.library):
            report.warnings.append(f"Kept {label}: its file is outside the library.")
        elif track:
            self.organizer.remove(Path(track.path))
            self.store.delete_track(track.id)
            report.pruned.append(label)
        self.store.forget_item(collection, key)

    def _one(self, i: TrackIntent, crate: list[CrateFile], library: list[LibraryTrack], dry: bool,
             emit: Listener) -> Result:
        def result(status: str, detail="", path=None):
            return Result(key=i.key, label=i.label, status=status, detail=detail, path=str(path) if path else None,
                          purchase_url=i.purchase_url if status == "missing" else None)

        if t := self.store.by_key(i.key):
            return result("skipped", "already in library", t.path)
        threshold = self.cfg.match_threshold
        existing = self.store.by_isrc(i.isrc)
        detail = "same ISRC"
        if not existing and i.source_platform == "setlist" and i.source_url:
            existing, detail = self.store.by_path(Path(i.source_url)), "same file"
        if not existing:
            hit = matching.best(i, [t for t in library if Path(t.path).is_file()], threshold)
            if hit:
                existing, detail = hit[0], hit[1].reason
        if existing:
            if not dry:
                self.store.archive(i.key, existing.id)
            return result("duplicate", detail, existing.path)

        files = [c for c in crate if c.quality[0]] if self.cfg.quality == "lossless" else crate
        if hit := matching.best(i, files, threshold, quality=lambda c: c.quality):
            source, why = hit
            if dry:
                return result("would_import", f"{source.path.name} ({why.total:.0f}: {why.reason})")
            with tempfile.TemporaryDirectory(dir=self._tmp()) as tmp:
                copy = Path(shutil.copy2(source.path, tmp))
                return self._finish(i, copy, "imported", f"{source.path.name} ({why.total:.0f})",
                                    lyrics=self._sidecar(source.path))

        provider = self.registry.for_intent(i)
        if provider is None or type(provider).download is Provider.download:
            raise AcquisitionUnavailable("Not found in your crate folders.")
        if dry:
            if i.source_platform == "soundcloud" and not i.download_url:
                raise AcquisitionUnavailable("Not found in your crate folders, and the track has no download.")
            return result("would_download", i.source_url)
        # Stable name, so an interrupted download resumes on the next run.
        stem = self._tmp() / sanitize(i.key.replace("/", "_"), 100)
        got = provider.download(i, stem, self.cfg.quality, lambda done, total: emit(
            Event(kind="progress", key=i.key, label=i.label, done=done, total=total)))
        try:
            return self._finish(i, got, "downloaded", i.source_url)
        finally:
            got.unlink(missing_ok=True)

    def _tmp(self) -> Path:
        d = self.cfg.library / ".mixcrate" / "incoming"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _sidecar(path: Path) -> str | None:
        lrc = path.with_suffix(".lrc")
        return lrc.read_text(errors="replace") if lrc.is_file() else None

    def _finish(self, i: TrackIntent, src: Path, status: str, detail: str, lyrics: str | None = None) -> Result:
        digest = audio.packet_hash(src)
        if t := self.store.by_hash(digest):
            self.store.archive(i.key, t.id)
            return Result(key=i.key, label=i.label, status="duplicate", detail="identical audio", path=t.path)
        info, tags, art = audio.probe(src), read_tags(src), read_art(src)
        # Only lossless sources are converted: re-encoding a lossy file would just lower its quality.
        if self.cfg.quality == "mp3-320" and info.lossless:
            src = audio.to_mp3(src, src.with_name(f"{src.stem}.320.mp3"))
            info = audio.probe(src)
        i = i.model_copy(update={
            "duration": info.duration, "isrc": i.isrc or tags.get("isrc"), "genre": i.genre or tags.get("genre"),
            "album": i.album or tags.get("album"), "release_date": i.release_date or tags.get("date"),
            "track_number": i.track_number or (tags.get("track") if not i.album else None)})
        lyrics = lyrics or tags.get("lyrics")
        jpeg = audio.to_jpeg(art) if art else self._artwork(i)
        audio_hash = audio.packet_hash(src)
        analysis, warning = None, ""
        if self.cfg.analysis.enabled:
            try:
                analysis = self.analyzer.analyze(src, audio_hash)
            except MixCrateError as e:
                warning = f"; not analyzed: {e.message}"
        write_tags(src, i, analysis, jpeg, lyrics)
        with self._place:
            path = self.organizer.path_for(i, info.ext, info.quality)
            if path.exists():
                stem = path.stem + f" ({digest[:8]})"
                path = (path.parent.with_name(stem) if self.cfg.naming.per_track_folder else path.parent) / (stem + path.suffix)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(src, path)
            track_id = self.store.add_track(path, i, digest, audio_hash, info.quality)
            self.store.archive(i.key, track_id)
        if analysis:
            self.store.save_analysis(analysis)
        if jpeg and not (path.parent / "cover.jpg").exists():
            write_atomic(path.parent / "cover.jpg", jpeg)
        if lyrics:
            self.organizer.write_lyrics(path, lyrics)
        self.organizer.write_metadata(path, i, analysis)
        return Result(key=i.key, label=i.label, status=status, detail=detail + warning, path=str(path))

    def _artwork(self, i: TrackIntent) -> bytes | None:
        if not i.artwork_url:
            return None
        try:
            return audio.to_jpeg(self.http.get(i.artwork_url).content)
        except MixCrateError:
            return None  # a missing cover should not fail the track

    def analyze_folder(self, root: Path, on_event: Listener = lambda e: None, force=False) -> Report:
        """Analyze files in place, adding any inside the library that are not indexed yet."""
        root = root.expanduser().resolve()
        if not root.is_dir():
            raise MixCrateError(f"Folder not found: {root}")
        audio.tool("ffmpeg"), audio.tool("ffprobe")
        report = Report(title=str(root), collection=f"folder:{root}")

        def work(p: Path) -> Result:
            on_event(Event(kind="start", key=str(p), label=p.name))
            try:
                digest = audio.packet_hash(p)
                cached = None if force else self.store.analysis(digest)
                a = cached or self.analyzer.analyze(p, digest)
                known = self.store.by_path(p)
                intent = known.intent if known else intent_from_file(p, read_tags(p))
                if not known:
                    self.store.add_track(p, intent, digest, digest, audio.probe(p).quality)
                self.store.save_analysis(a)
                if not known or not cached:
                    self.organizer.write_metadata(p, intent, a)
                r = Result(key=str(p), label=p.name, status="cached" if cached else "analyzed", path=str(p),
                           detail=f"{a.bpm:.1f} BPM, {a.camelot}, energy {a.energy:.2f}")
            except MissingDependency:
                raise
            except (MixCrateError, OSError) as e:
                r = Result(key=str(p), label=p.name, status="failed", detail=str(e))
            on_event(Event(kind="done", key=str(p), label=p.name, status=r.status, detail=r.detail))
            return r

        with ThreadPoolExecutor(min(4, self.cfg.network.concurrency)) as pool:
            report.results = list(pool.map(work, audio_files(root)))
        return report
