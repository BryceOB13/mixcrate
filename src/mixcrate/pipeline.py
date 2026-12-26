"""Resolve -> dedupe -> acquire -> organize -> tag -> analyze -> index."""
from __future__ import annotations

import filecmp
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel, Field

from . import audio, matching, origins
from .analysis import Analyzer
from .config import Config
from .crate import IN_CLOUD, Crate, CrateFile, audio_files, intent_from_file
from .errors import AcquisitionUnavailable, MissingDependency, MixCrateError
from .http import Http
from .models import Event, LibraryTrack, Origin, Resolved, TrackIntent
from .layouts import LOOSE
from .organizer import LibraryOrganizer, write_atomic
from .providers.base import AUDIO_EXTS, LOSSLESS
from .providers.registry import Registry
from .store import Store
from .tagging import read_art, read_tags, write_tags
from .template import sanitize

Listener = Callable[[Event], None]
log = logging.getLogger(__name__)
COVERS = 8  # covers kept while a pull runs; the tracks of one release come one after another
# The tag inside a file that can stand in for each field a reader may have had to guess.
OWN_TAGS = {"title": "title", "primary_artist": "artist", "album_artist": "albumartist", "album": "album"}
# Tag values that name nothing: 'Track 01', 'Unknown Artist', 'Untitled', a bare number, a site address.
PLACEHOLDER = re.compile(
    r"(audio[\s_-]*)?track[\s_.#-]*\d*|[\W\d_]*|n/a|none|null|undefined|(https?://|www\.)\S*"
    r"|(unknown|untitled)([\s_-]+(artist|album|title|track|song|name|performer))?[\s_.#-]*\d*", re.I)


def temp_name(key: str) -> str:
    """Name of a track's file while it is incoming: a readable start, then a hash of the whole key.

    The same key always gives the same name, so an interrupted download resumes on the next run.
    The hash keeps two long keys that start alike from sharing one file.
    """
    return f"{sanitize(key.replace('/', '_'), 60)}-{hashlib.sha256(key.encode()).hexdigest()[:12]}"


def real_name(value) -> str | None:
    """A tag value that names something, with its spacing tidied. None for an empty value or a placeholder."""
    text = " ".join(str(value or "").split())
    return None if PLACEHOLDER.fullmatch(text.strip("<>[](){}\"' ")) else text


def own_names(i: TrackIntent, tags: dict) -> dict:
    """What the file's own tags say for the fields the reader could only guess. Placeholders are left out."""
    found = {field: name for field, tag in OWN_TAGS.items()
             if field in i.guessed and (name := real_name(tags.get(tag)))}
    if "primary_artist" in found:
        found["all_artists"] = [found["primary_artist"]]
    return found


def unexpected(e: Exception) -> str:
    """One line for an error nothing was written to handle. The type stays in, so it can be traced."""
    text = " ".join(str(e).split())[:200]
    return f"Unexpected error: {type(e).__name__}" + (f": {text}" if text else "")


class _Cover:
    """One cover, fetched once. Tracks that share its address wait on the lock for it."""

    def __init__(self):
        self.lock, self.done, self.jpeg = threading.Lock(), False, None


class Result(BaseModel):
    key: str
    label: str
    status: str  # skipped | duplicate | owned | imported | downloaded | missing | failed | would_import | would_download
    detail: str = ""
    path: str | None = None


class Report(BaseModel):
    title: str
    collection: str
    results: list[Result] = Field(default_factory=list)
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    pruned: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    playlist: str | None = None
    folder: str | None = None  # the folder that holds just this list, when there is one

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(r.status for r in self.results))


class Pipeline:
    def __init__(self, cfg: Config, store: Store, http: Http, registry: Registry, organizer: LibraryOrganizer,
                 crate: Crate, analyzer: Analyzer):
        self.cfg, self.store, self.http, self.registry = cfg, store, http, registry
        self.organizer, self.crate, self.analyzer = organizer, crate, analyzer
        self._place = threading.Lock()
        self._covers: dict[str, _Cover] = {}  # by address, newest last
        self._covers_guard = threading.Lock()
        self.skip_owned = False  # True: a track found in the crate folders is left there, not copied in

    def pull(self, resolved: Resolved, dry_run=False, prune=False, on_event: Listener = lambda e: None,
             tags: dict[str, list[str]] | None = None) -> Report:
        """tags maps a lower-case artist name to extra tags from imported profiles."""
        report = Report(title=resolved.title, collection=resolved.key)
        # A source that could only show part of itself says so before anything is fetched.
        report.warnings.extend(resolved.warnings)
        # The same recording can appear twice in one playlist; process it once.
        intents = list({i.key: i for i in resolved.intents}.values())
        if tags:
            intents = [i.model_copy(update={"tags": sorted({*i.tags, *tags.get(i.primary_artist.lower(), [])})})
                       for i in intents]
        if not dry_run:
            audio.tool("ffmpeg"), audio.tool("ffprobe")
            self._repoint()
        crate, library = self.crate.scan(self.skip_owned), self.store.tracks()
        folder = "" if dry_run else self._folder_of(resolved, intents)
        claimed: dict[str, threading.Lock] = {}
        guard = threading.Lock()

        def work(i: TrackIntent) -> Result:
            on_event(Event(kind="start", key=i.key, label=i.label))
            # Two entries for one ISRC wait for each other instead of both downloading.
            with guard:
                lock = claimed.setdefault(matching.norm_isrc(i.isrc) or i.key, threading.Lock())
            with lock:
                try:
                    r = self._one(i, crate, library, dry_run, on_event, folder, resolved)
                    if r.status in ("imported", "downloaded") and (t := self.store.by_key(i.key)):
                        with self._place:
                            library.append(t)  # the same song under a second link in this list is found here
                except MissingDependency:
                    raise
                except AcquisitionUnavailable as e:
                    r = Result(key=i.key, label=i.label, status="missing", detail=e.message)
                except (MixCrateError, OSError) as e:
                    r = Result(key=i.key, label=i.label, status="failed", detail=str(e))
                except Exception as e:  # one bad track costs one track; the rest of the pull carries on
                    log.exception("Unexpected error while adding %s (%s)", i.label, i.key)
                    r = Result(key=i.key, label=i.label, status="failed", detail=unexpected(e))
            if not dry_run and resolved.kind != "search":
                self._note(resolved, i, r)
            on_event(Event(kind="done", key=i.key, label=i.label, status=r.status, detail=r.detail))
            return r

        try:
            with ThreadPoolExecutor(self.cfg.network.concurrency) as pool:
                report.results = list(pool.map(work, intents))
        finally:
            with self._covers_guard:
                self._covers.clear()  # covers are shared within one pull, then let go
        if dry_run:
            return report
        if resolved.kind == "search":
            return report
        if not intents:
            report.warnings.append("The source returned no tracks, so nothing was marked as removed.")
            return report
        report.added, removed = self.store.update_collection(resolved.key, resolved.title, resolved.url, intents,
                                                             partial=resolved.partial)
        if resolved.partial and prune:
            report.warnings.append("Only part of the source could be read, so nothing was marked as removed.")
        report.removed = [self.store.item_label(resolved.key, k) for k in removed]
        if prune:
            for key in removed:
                self._prune(resolved.key, key, report)
        if folder:
            owned = [(Path(r.detail), i, i.key) for r, i in zip(report.results, intents, strict=True) if r.status == "owned"]
            self._gather(resolved.key, folder, report, owned)
            whole = self.organizer.playlist_folder(folder)
            if whole and whole.is_dir():
                report.folder = str(whole)
        self._repoint()
        if resolved.kind != "track":
            tracks = self.store.collection_tracks(resolved.key)
            name = sanitize(resolved.title)
            # Two lists can share a title, such as 'Favorites'. The later one gets a mark of its own.
            if self.store.title_shared(resolved.key, lambda t: sanitize(t).casefold() == name.casefold()):
                name += f" ({hashlib.sha256(resolved.key.encode()).hexdigest()[:6]})"
            path = self.cfg.library / "playlists" / f"{name}.m3u8"
            self.organizer.write_playlist(path, [(Path(t.path), t.intent) for t in tracks])
            report.playlist = str(path)
        self._catalog(report)
        return report

    def _note(self, resolved: Resolved, i: TrackIntent, r: Result) -> None:
        """Keep a song's outcome at once, so the reason is still there if this pull is stopped or closed."""
        try:
            if r.status in ("missing", "failed", "owned"):
                detail = self.store.linked_from(r.detail) if r.status == "owned" else r.detail
                self.store.save_outcome(resolved.key, resolved.title, i, r.status, detail, origins.stamp())
            else:
                self.store.clear_outcome(i.key)
        except sqlite3.Error:
            log.warning("Could not note how %s went", i.label, exc_info=True)

    def _catalog(self, report: Report) -> None:
        """Bring the spreadsheet of everything in the library up to date."""
        try:
            write_atomic(self.cfg.library / origins.CATALOG,
                         origins.catalog(self.cfg.library, self.store.tracks(), self.store.lists()))
        except OSError as e:  # open in a program that locks it, for example
            report.warnings.append(f"{origins.CATALOG} could not be updated: {e.strerror}.")

    # playlist folders
    def _folder_of(self, resolved: Resolved, intents: list[TrackIntent]) -> str:
        """The folder this list has to itself in the playlist layout. Empty in the other layouts, and for loose tracks."""
        if not self.organizer.layout.grouped or resolved.kind in ("track", "search") or not intents:
            return ""
        artist = intents[0].album_artist or intents[0].primary_artist
        named = resolved.kind != "album" or artist.casefold() in resolved.title.casefold()
        return self._claim(resolved.key, resolved.title if named else f"{artist} - {resolved.title}")

    def _claim(self, collection: str, title: str) -> str:
        name = sanitize(title)
        spare = f"{name} ({hashlib.sha256(collection.encode()).hexdigest()[:6]})"
        return self.store.claim_folder(collection, name, spare, {LOOSE.casefold(), "playlists"})

    def _gather(self, collection: str, folder: str, report: Report,
                owned: list[tuple[Path, TrackIntent, str | None]] | None = None) -> None:
        """Complete a playlist's folder with the tracks of it that live elsewhere.

        They are linked in, so a song in five playlists still takes its space once. Where a disk has no
        links, library tracks are copied. Songs found in other folders on this computer are linked or left out.
        """
        there = [(source, track_id) for path, source, track_id in self.store.also(collection) if path.is_file()]
        have, tracks = {s for s, _ in there}, {t for _, t in there}
        for t in self.store.collection_tracks(collection):
            home = Path(t.path)
            if t.id in tracks or not home.is_file() or not home.is_relative_to(self.cfg.library):
                continue
            to = self._home(t, folder)
            if home.parent != to.parent:
                try:
                    self._repeat(home, to, collection, t.id, copy=True)
                except OSError as e:
                    report.warnings.append(f"{t.intent.label} could not be added to {folder}: {e.strerror or e}.")
        for source, intent, key in owned or []:
            try:
                if source.is_file() and source not in have and not getattr(source.stat(), "st_flags", 0) & IN_CLOUD:
                    to = self.organizer.path_for(intent, source.suffix.lstrip("."), playlist=folder,
                                                 origin=origins.now(intent, "imported"))
                    if source.parent != to.parent:
                        self._repeat(source, to, collection, None, copy=False, key=key)
            except OSError:
                continue

    def _home(self, t: LibraryTrack, folder: str) -> Path:
        """Where the layout puts a track that is already in the library."""
        return self.organizer.path_for(t.intent, Path(t.path).suffix.lstrip("."), t.quality, t.analysis, folder, origins.of(t))

    def _repeat(self, source: Path, to: Path, collection: str, track_id: int | None, copy: bool,
                key: str | None = None) -> None:
        with self._place:
            to = self._free(to, source)
            if to is None:
                return
            to.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source, to)
            except OSError:
                if not copy:
                    return
                part = to.with_name(f".{to.name}.part")  # a copy that is cut short never looks like a song
                try:
                    shutil.copy2(source, part)
                    part.replace(to)
                finally:
                    part.unlink(missing_ok=True)
            self.store.add_also(to, collection, source, track_id, key)

    def _free(self, path: Path, source: Path) -> Path | None:
        """`path`, or the nearest name to it that is not taken. None when the file there already is `source`."""
        first, n = path, 1
        while path.exists():
            if path.samefile(source):
                return None
            n += 1
            path = self.organizer.beside(first, str(n))
        return path

    def _leave(self, collection: str, track: LibraryTrack, report: Report) -> None:
        """Take a track out of one playlist's folder. It stays in the folders of the others."""
        for path, _, _ in self.store.also(collection, track.id):
            self._drop_repeat(path, Path(track.path), report)
        folder = self.store.folder(collection)
        home = Path(track.path)
        others = [p for p, _, _ in self.store.also(track_id=track.id) if p.is_file()]
        if folder and others and self.organizer.layout.grouped and home.parent == self._home(track, folder).parent:
            self.store.move_track(track.id, others[0])
            self.organizer.remove(home)
            self._repoint()

    def _drop_repeat(self, path: Path, source: Path, report: Report) -> bool:
        """Delete a repeated file, only while the one it repeats is still there. True if it was deleted.

        A copy that was changed since, with cue points or tags of its own, is kept.
        """
        same = path != source and path.is_file() and source.is_file()
        if same and path.samefile(source):
            same = path.stat().st_nlink > 1  # two names for one file, not one name spelled two ways
        elif same:
            same = filecmp.cmp(path, source, shallow=False)
            if not same:
                report.warnings.append(f"Kept {path.relative_to(self.cfg.library)}: it was edited after it was added.")
        if same:
            self.organizer.remove(path)
        if same or not path.exists():
            self.store.drop_also(path)
        return same

    def arrange(self, on_event: Listener = lambda e: None, dry_run=False) -> Report:
        """Move the whole library into the layout that is set now, and point its playlists at the new places."""
        report, root = Report(title="Library", collection="library"), self.cfg.library
        grouped = self.organizer.layout.grouped
        lists = self.store.collections()
        folder_of: dict[int, str] = {}
        if grouped:
            for key, title in lists:
                members = self.store.collection_tracks(key)
                # A link to one song is a list of one with that song's name; it goes with the loose tracks.
                if not members or (not self.store.folder(key) and len(members) == 1 and members[0].intent.title.casefold() in title.casefold()):
                    continue
                name = self.store.folder(key) or (sanitize(title) if dry_run else self._claim(key, title))
                for t in members:
                    folder_of.setdefault(t.id, name)
        linked = {key: self.store.linked(key) for key, _ in lists} if grouped and not dry_run else {}
        try:
            if not dry_run:
                self._repoint()
                for track_id in {t for _, _, t in self.store.also() if t}:
                    self.store.by_id(track_id)  # a track whose own file is gone takes over one of the others
                homes = {t.id: Path(t.path) for t in self.store.tracks()}
                for path, source, track_id in self.store.also():
                    self._drop_repeat(path, homes.get(track_id, source), report)
            for t in self.store.tracks():
                old = Path(t.path)
                if not old.is_relative_to(root) or not old.is_file():
                    continue
                on_event(Event(kind="start", key=str(t.id), label=t.intent.label))
                r = self._rehome(t, folder_of.get(t.id, ""), dry_run)
                report.results.append(r)
                on_event(Event(kind="done", key=str(t.id), label=t.intent.label, status=r.status, detail=r.detail))
        finally:  # stopped or not, whatever moved is followed
            if not dry_run:
                self._repoint()
                for key, _ in lists if grouped else ():
                    if name := self.store.folder(key):
                        self._gather(key, name, report, [(s, intent_from_file(s, read_tags(s)), k)
                                                         for _, s, k in linked[key] if s.is_file()])
                self._catalog(report)
        return report

    def _rehome(self, t: LibraryTrack, folder: str, dry_run: bool) -> Result:
        """Move one track to where the layout wants it."""
        old, new = Path(t.path), None
        r = Result(key=str(t.id), label=t.intent.label, status="skipped", path=str(old))
        try:
            right = self._home(t, folder)
            with self._place:
                # A track that shares its name with another, and so carries a mark, is in the right place already.
                marked = right.exists() and not right.samefile(old) and re.fullmatch(
                    re.escape(right.stem) + r" \(\w+\)", old.stem) and (
                    old.parent == right.parent or old == self.organizer.beside(right, old.stem[len(right.stem) + 2:-1]))
                new = None if marked else self._free(right, old)
                if new and not dry_run:
                    new.parent.mkdir(parents=True, exist_ok=True)
                    old.rename(new)
                    try:
                        self.store.move_track(t.id, new)
                    except sqlite3.Error:
                        new.rename(old)
                        raise
        except (MixCrateError, OSError) as e:
            return r.model_copy(update={"status": "failed", "detail": str(e)})
        except Exception as e:  # one bad track costs one track
            log.exception("Unexpected error while moving %s", old)
            return r.model_copy(update={"status": "failed", "detail": unexpected(e)})
        if not new:
            return r
        if not dry_run:
            try:
                self.organizer.tidy(old)
                self._companions(new, t)
            except Exception:  # the song itself is in place
                log.exception("The files beside %s could not be written", new)
        return r.model_copy(update={"status": "moved", "path": str(new), "detail": str(new.relative_to(self.cfg.library))})

    def _companions(self, path: Path, t: LibraryTrack) -> None:
        """The files that sit beside a track in the layouts that have them."""
        if not self.organizer.layout.extras:
            return
        if art := read_art(path):
            self.organizer.write_cover(path, art)
        if lyrics := read_tags(path).get("lyrics"):
            self.organizer.write_lyrics(path, lyrics)
        self.organizer.write_metadata(path, t.intent, t.analysis)

    def _repoint(self) -> None:
        """Follow moved tracks in every playlist and saved set, including moves left over from last time."""
        last, moved = self.store.moves()
        if not last or not self.cfg.library.is_dir():
            return
        folder = self.cfg.library / "playlists"
        for playlist in folder.rglob("*.m3u8") if moved and folder.is_dir() else ():
            lines = playlist.read_text(encoding="utf-8", errors="surrogateescape").split("\n")
            fresh = []
            for line in lines:
                target = None if not line or line.startswith("#") else moved.get(Path(os.path.normpath(playlist.parent / line)))
                fresh.append(os.path.relpath(target, playlist.parent) if target else line)
            if fresh != lines:
                write_atomic(playlist, "\n".join(fresh).encode("utf-8", "surrogateescape"))
        self.store.forget_moves(last)

    def _prune(self, collection: str, key: str, report: Report) -> None:
        label = self.store.item_label(collection, key)
        track = self.store.by_key(key)
        if track and self.store.used_elsewhere(track.id, collection, key):
            self._leave(collection, track, report)
            report.warnings.append(f"Kept {label}: another playlist uses it.")
            if not self.store.key_listed(collection, key):
                self.store.unarchive(key)
        elif track and (track.intent.source_platform in ("upload", "local") or self.store.held_alone(track.id)):
            report.warnings.append(f"Kept {label}: you added this file yourself.")
            self.store.unarchive(key)
        elif track and not Path(track.path).is_relative_to(self.cfg.library):
            report.warnings.append(f"Kept {label}: its file is outside the library.")
        elif track:
            for path, _, _ in self.store.also(track_id=track.id):
                self._drop_repeat(path, Path(track.path), report)
            self.organizer.remove(Path(track.path))
            self.store.delete_track(track.id)
            report.pruned.append(label)
        elif any([self._drop_repeat(path, source, report) for path, source, k in self.store.linked(collection) if k == key]):
            report.pruned.append(label)
        self.store.forget_item(collection, key)

    def _one(self, i: TrackIntent, crate: list[CrateFile], library: list[LibraryTrack], dry: bool,
             emit: Listener, folder: str = "", listing: Resolved | None = None) -> Result:
        def result(status: str, detail="", path=None):
            return Result(key=i.key, label=i.label, status=status, detail=detail, path=str(path) if path else None)

        if t := self.store.by_key(i.key):
            return result("skipped", "already in library", t.path)
        threshold = self.cfg.match_threshold
        existing = self.store.by_isrc(i.isrc)
        detail = "same ISRC"
        if not existing and i.source_platform == "setlist" and i.source_url:
            existing, detail = self.store.by_path(Path(i.source_url)), "same file"
        # A setlist row that gives the path of an audio file on this computer means that file. When the row
        # has no names of its own, the file's tags say what it is.
        own = self._listed(i)
        tags = read_tags(own) if own and i.guessed else {}
        named = i.model_copy(update=own_names(i, tags) | {"duration": i.duration or tags.get("duration")})
        nameless = own and "primary_artist" in i.guessed and named.primary_artist == i.primary_artist
        if not existing and not nameless:
            with self._place:
                have = [*library]
            hit = matching.best(named, [t for t in have if Path(t.path).is_file()], threshold)
            if hit:
                existing, detail = hit[0], hit[1].reason
        if existing:
            if not dry:
                self.store.archive(i.key, existing.id)
            return result("duplicate", detail, existing.path)

        if own:
            if self.skip_owned:
                return result("owned", str(own))
            return result("would_import", own.name) if dry else self._import(i, own, own.name, folder, listing)
        if self.skip_owned:
            if hit := matching.best(i, crate, threshold, quality=lambda c: c.quality):
                return result("owned", str(hit[0].path))
            crate = []
        files = [c for c in crate if c.quality[0]] if self.cfg.quality == "lossless" else crate
        if hit := matching.best(i, files, threshold, quality=lambda c: c.quality):
            source, why = hit
            if dry:
                return result("would_import", f"{source.path.name} ({why.total:.0f}: {why.reason})")
            return self._import(i, source.path, f"{source.path.name} ({why.total:.0f})", folder, listing)

        provider = self.registry.for_intent(i)
        if provider is None:
            raise AcquisitionUnavailable("Not found in your crate folders.")
        if not provider.can_download(i):
            raise AcquisitionUnavailable(provider.no_audio(i))
        if dry:
            return result("would_download", i.source_url)
        # Stable name, so an interrupted download resumes on the next run; one name per track key.
        stem = self._tmp() / temp_name(i.key)
        got = provider.download(i, stem, self.cfg.quality, lambda done, total: emit(
            Event(kind="progress", key=i.key, label=i.label, done=done, total=total)))
        try:
            return self._finish(i, got, "downloaded", i.source_url, folder=folder,
                                origin=origins.now(i, "downloaded", listing))
        finally:
            got.unlink(missing_ok=True)

    def add_file(self, src: Path, tags: dict[str, list[str]] | None = None) -> Result:
        """Organize one file into the library. The file itself is used up; its name fills in for missing tags."""
        i = intent_from_file(src, read_tags(src))
        i = i.model_copy(update={"source_platform": "upload", "platform_id": audio.packet_hash(src), "source_url": "",
                                 "tags": sorted({*i.tags, *(tags or {}).get(i.primary_artist.lower(), [])})})
        return self._finish(i, src, "imported", src.name)

    def _listed(self, i: TrackIntent) -> Path | None:
        """The audio file a setlist row points at, when the row gives the path of one that exists."""
        if i.source_platform != "setlist" or not i.source_url:
            return None
        try:
            p = Path(i.source_url).expanduser().resolve()
            ext = p.suffix.lstrip(".").lower()
            if ext not in AUDIO_EXTS or not p.is_file():
                return None
        except (OSError, ValueError, RuntimeError):  # not a path at all, for example a very long link
            return None
        if self.skip_owned:
            return p
        # Imported the way a crate match is: from outside the library, and lossless if that is the setting.
        wanted = self.cfg.quality != "lossless" or ext in LOSSLESS
        return p if wanted and not p.is_relative_to(self.cfg.library) else None

    def _import(self, i: TrackIntent, source: Path, detail: str, folder: str = "",
                listing: Resolved | None = None) -> Result:
        """File a copy of one of the user's own files. The original is only read."""
        with tempfile.TemporaryDirectory(dir=self._tmp()) as tmp:
            copy = Path(shutil.copy2(source, tmp))
            return self._finish(i, copy, "imported", detail, self._sidecar(source), folder,
                                origins.now(i, "imported", listing, source))

    def _tmp(self) -> Path:
        d = self.cfg.library / ".mixcrate" / "incoming"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _sidecar(path: Path) -> str | None:
        lrc = path.with_suffix(".lrc")
        return lrc.read_text(errors="replace") if lrc.is_file() else None

    def _finish(self, i: TrackIntent, src: Path, status: str, detail: str, lyrics: str | None = None,
                folder: str = "", origin: Origin | None = None) -> Result:
        origin = origin or origins.now(i, "imported", original=Path(src.name))
        digest = audio.packet_hash(src)
        if t := self.store.by_hash(digest):
            self.store.archive(i.key, t.id)
            return Result(key=i.key, label=i.label, status="duplicate", detail="identical audio", path=t.path)
        info, tags, art = audio.probe(src), read_tags(src), read_art(src)
        # Only lossless sources are converted: re-encoding a lossy file would just lower its quality.
        if self.cfg.quality == "mp3-320" and info.lossless:
            src = audio.to_mp3(src, src.with_name(f"{src.stem}.320.mp3"))
            info = audio.probe(src)
        key, label = i.key, i.label  # the row keeps the name its source gave it, whatever the file's tags say
        # Fields the reader could only guess give way to the file's own tags. The rest stay as given.
        own = own_names(i, tags)
        # A file's track number counts within the file's album, so it is used only when that album is.
        album_stays = i.album and "album" not in own
        i = i.model_copy(update=own | {"guessed": []})
        i = i.model_copy(update={
            "duration": info.duration, "isrc": i.isrc or tags.get("isrc"), "genre": i.genre or tags.get("genre"),
            "album": i.album or tags.get("album"), "release_date": i.release_date or tags.get("date"),
            "track_number": i.track_number or (tags.get("track") if not album_stays else None)})
        if i.label != label:
            detail += f"; filed as {i.label}"
        lyrics = lyrics or tags.get("lyrics")
        jpeg = audio.to_jpeg(art) if art else self._artwork(i)
        audio_hash = audio.packet_hash(src)
        analysis, warning = None, ""
        if self.cfg.analysis.enabled:
            try:
                analysis = self.analyzer.analyze(src, audio_hash)
            except MixCrateError as e:
                warning = f"; not analyzed: {e.message}"
        if not write_tags(src, i, analysis, jpeg, lyrics, origin):
            warning += "; tags not written: the file was kept as it is"
        with self._place:
            if t := self.store.by_hash(digest):  # another track of this pull brought the same audio meanwhile
                self.store.archive(key, t.id)
                return Result(key=key, label=label, status="duplicate", detail="identical audio", path=t.path)
            path = self.organizer.path_for(i, info.ext, info.quality, analysis, folder, origin)
            if path.exists():
                path = self.organizer.beside(path, digest[:8])
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(src, path)
            track_id = self.store.add_track(path, i, digest, audio_hash, info.quality)
            self.store.save_origin(track_id, origin)
            self.store.archive(key, track_id)
            if jpeg:
                self.organizer.write_cover(path, jpeg)
        if analysis:
            self.store.save_analysis(analysis)
        if lyrics:
            self.organizer.write_lyrics(path, lyrics)
        self.organizer.write_metadata(path, i, analysis)
        return Result(key=key, label=label, status=status, detail=detail + warning, path=str(path))

    def _artwork(self, i: TrackIntent) -> bytes | None:
        url = i.artwork_url
        if not url:
            return None
        with self._covers_guard:
            cover = self._covers.pop(url, None) or _Cover()
            self._covers[url] = cover
            while len(self._covers) > COVERS:
                del self._covers[next(iter(self._covers))]
        with cover.lock:  # tracks that share a cover wait here for one download
            if not cover.done:
                try:
                    cover.jpeg = audio.to_jpeg(self.http.get(url).content)
                except MixCrateError:
                    cover.jpeg = None  # a missing cover should not fail the track; it is asked for once
                cover.done = True
        return cover.jpeg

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
                    track_id = self.store.add_track(p, intent, digest, digest, audio.probe(p).quality)
                    self.store.save_origin(track_id, origins.now(intent, "indexed"))
                self.store.save_analysis(a)
                if not known or not cached:
                    self.organizer.write_metadata(p, intent, a)
                r = Result(key=str(p), label=p.name, status="cached" if cached else "analyzed", path=str(p),
                           detail=f"{a.bpm:.1f} BPM, {a.camelot}, energy {a.energy:.2f}")
            except MissingDependency:
                raise
            except (MixCrateError, OSError) as e:
                r = Result(key=str(p), label=p.name, status="failed", detail=str(e))
            except Exception as e:  # one bad file costs one file
                log.exception("Unexpected error while analyzing %s", p)
                r = Result(key=str(p), label=p.name, status="failed", detail=unexpected(e))
            on_event(Event(kind="done", key=str(p), label=p.name, status=r.status, detail=r.detail))
            return r

        repeats = {path for path, _, _ in self.store.also()}
        with ThreadPoolExecutor(min(4, self.cfg.network.concurrency)) as pool:
            report.results = list(pool.map(work, (p for p in audio_files(root) if p not in repeats)))
        return report
