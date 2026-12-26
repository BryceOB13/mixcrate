"""Local web UI."""
from __future__ import annotations

import sqlite3
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from mutagen import MutagenError
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import desktop
from .advisor import BUILT_IN
from .app import App
from .cli import track_row
from .config import Naming, save_setting
from .errors import MixCrateError
from .layouts import READY, Layout, own
from .models import Event, Origin, Resolved, TrackIntent
from .organizer import LibraryOrganizer
from .pipeline import Report, Result
from .planning import Pairs, Plan
from .providers.base import AUDIO_EXTS
from .setlists import parse_profiles
from .tagging import read_art
from .template import DEFAULT_FILE, translate

LOCAL = {"127.0.0.1", "localhost", "::1", "testserver"}

# The page: one HTML file, one stylesheet, and a script for each part of it. No build step.
UI = Path(__file__).with_name("ui")
ASSETS = {"app.css": "text/css"} | {f"{name}.js": "text/javascript" for name in ("app", "parts", "library", "set")}
SOUND = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
         ".wav": "audio/wav", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg", ".webm": "audio/webm",
         ".aif": "audio/aiff", ".aiff": "audio/aiff"}
PICTURES = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png", b"GIF8": "image/gif", b"RIFF": "image/webp"}
FRESH = {"Cache-Control": "no-cache"}  # the browser checks for a newer copy on every load


def _sample(title: str, artist: str, album: str, number: int, genre: str, bpm: float, camelot: str,
            playlist: str, month: str) -> dict:
    """An invented track, for showing what a folder structure looks like."""
    intent = TrackIntent(source_platform="spotify", title=title, primary_artist=artist, all_artists=[artist], album=album,
                         release_type="album", release_date="2024", track_number=number, genre=genre, isrc="QZABC2400001",
                         platform_id="1a2b3c", order=number)
    analysis = SimpleNamespace(bpm=bpm, camelot=camelot)
    return {"intent": intent, "ext": "mp3", "quality": "320kbps", "analysis": analysis, "playlist": playlist,
            "origin": Origin(added=f"{month}-24T20:00:00Z")}


# Every structure splits these four differently, so the page can show them moving from one to the next.
SAMPLES = [_sample("Night Bus", "Dex Ferro", "Last Stop", 3, "House", 124, "8A", "Friday Warmup", "2026-12"),
           _sample("Glasshouse", "Nadia Quill", "Rooms", 1, "Garage", 131, "9A", "Friday Warmup", "2026-12"),
           _sample("Slow Orbit", "Dex Ferro", "Last Stop", 5, "Garage", 126, "9A", "Late Room", "2026-12"),
           _sample("Tidewater", "Nadia Quill", "Rooms", 4, "House", 128, "4B", "Late Room", "2026-11")]


class PullRequest(BaseModel):
    url: str
    prune: bool = False


class FolderRequest(BaseModel):
    path: Optional[str] = None


class LayoutRequest(BaseModel):
    layout: str = "custom"
    folder: Optional[str] = Field(None, max_length=300)  # the rest is for a layout of your own
    file: Optional[str] = Field(None, max_length=300)
    extras: Optional[bool] = None


class PlanRequest(BaseModel):
    playlist: Optional[str] = None
    curve: str = "rising"
    limit: Optional[int] = Field(None, ge=1)
    ids: Optional[list[int]] = Field(None, max_length=10_000)  # plan with these library tracks
    planner: str = BUILT_IN
    brief: str = Field("", max_length=1000)


class SetRequest(BaseModel):
    ids: list[int] = Field(max_length=10_000)


class SaveRequest(SetRequest):
    name: str = Field(max_length=200)
    replace: Optional[str] = None  # the file this set was saved to before


def shown(plan: Plan) -> dict:
    """A plan as the page shows it, with a grade for every pair so tracks can be moved without asking again."""
    return {"title": plan.title, "planner": plan.planner, "message": plan.message, "curve": plan.curve,
            "skipped": plan.skipped, "grades": Pairs([s.track for s in plan.steps]).grades() if plan.steps else [],
            "steps": [track_row(s.track) | {"position": s.position, "rationale": s.rationale, "note": s.note}
                      for s in plan.steps]}


def cover(path: Path) -> bytes | None:
    """A track's picture: the one inside the file, or the one in its folder."""
    beside = path.with_name("cover.jpg")
    return read_art(path) or (beside.read_bytes() if beside.is_file() else None)


class Stopped(Exception):
    """The user stopped a job."""


class Job:
    def __init__(self, title: str):
        self.id, self.title, self.state, self.error = uuid.uuid4().hex, title, "running", None
        self.queued, self.hint, self.cancelled = True, None, False
        self.items: dict[str, dict] = {}
        self.report: dict | None = None

    def on_event(self, e: Event) -> None:
        if self.cancelled and e.kind == "start":  # tracks already under way finish cleanly
            raise Stopped
        item = self.items.setdefault(e.key, {"key": e.key, "label": e.label, "status": "working", "percent": None, "detail": ""})
        if e.kind == "progress" and e.total:
            item["percent"] = round(100 * e.done / e.total)
        elif e.kind == "done":
            item |= {"status": e.status, "detail": e.detail, "percent": None}

    def view(self) -> dict:
        return {"id": self.id, "title": self.title, "state": self.state, "error": self.error,
                "queued": self.queued, "hint": self.hint,
                "items": list(self.items.copy().values()), "report": self.report}


def describe(resolved: Resolved, results: list[Result]) -> dict:
    """A resolved link as the page shows it: the source, and each track with its status."""
    intents = {i.key: i for i in resolved.intents}
    items = []
    for r in results:
        i = intents[r.key]
        items.append(r.model_dump() | {"title": i.title, "artist": ", ".join(i.all_artists) or i.primary_artist,
                                       "duration": i.duration})
    return {"title": resolved.title, "kind": resolved.kind, "key": resolved.key, "url": resolved.url,
            "artwork": next((i.artwork_url for i in resolved.intents if i.artwork_url), None),
            "warnings": resolved.warnings, "items": items}


def create_app(mix: App, config_file: Path | None = None) -> FastAPI:
    """config_file is where a new library folder is remembered; None keeps the change to this run."""
    api = FastAPI(title="MixCrate")
    jobs: dict[str, Job] = {}
    busy = threading.Lock()  # one pull at a time; each already runs tracks in parallel
    switching = threading.Lock()
    scanning = threading.Lock()  # several links are looked up at once, but one folder scan serves them all
    mix.pipeline.skip_owned = True

    @api.middleware("http")
    async def local_only(request: Request, call_next):
        origin = request.headers.get("origin")
        if request.url.hostname not in LOCAL or (origin and urlsplit(origin).hostname not in LOCAL):
            return JSONResponse({"error": "Open MixCrate at http://127.0.0.1"}, 403)
        return await call_next(request)

    @api.exception_handler(MixCrateError)
    async def failed(_, e: MixCrateError):
        return JSONResponse({"error": e.message, "hint": e.hint}, 400)

    @api.get("/")
    def index():
        return FileResponse(UI / "index.html", headers=FRESH)

    @api.get("/ui/{name}")
    def asset(name: str):
        if name not in ASSETS:
            raise HTTPException(404)
        return FileResponse(UI / name, media_type=ASSETS[name], headers=FRESH)

    @api.post("/api/preview")
    def preview(req: PullRequest):
        try:
            urlsplit(req.url)
        except ValueError as e:
            raise MixCrateError("That is not a valid link.", "Copy it again from the address bar.") from e
        resolved = mix.registry.resolve(req.url)
        with scanning:
            report = mix.pipeline.pull(resolved, dry_run=True)
        return describe(resolved, report.results)

    def short(p: Path) -> str:
        return str(Path("~") / p.relative_to(Path.home())) if p.is_relative_to(Path.home()) else str(p)

    @api.get("/api/setup")
    def setup():
        return {"app": "mixcrate", "id": mix.store.id, "library": short(mix.cfg.library), "picker": desktop.can_pick(),
                "formats": sorted(AUDIO_EXTS), "home": str(Path.home()),
                "checks": [short(p.expanduser()) for p in mix.cfg.crate_folders],
                "tracks": mix.store.count(), "layout": mix.pipeline.organizer.layout.id,
                "layouts": [{"id": x.id, "name": x.name, "about": x.about, "folder": x.folder, "file": x.file,
                             "extras": x.extras, "example": examples(x)} for x in [*READY.values(), own(mix.cfg.naming)]]}

    def examples(layout: Layout) -> list[str]:
        """What a layout makes of some invented tracks."""
        return [str(LibraryOrganizer(mix.cfg, layout).path_for(**x).relative_to(mix.cfg.library)) for x in SAMPLES]

    def written(req: LayoutRequest) -> Naming:
        """The naming settings for a layout someone put together in the page."""
        old = mix.cfg.naming
        try:
            naming = Naming(folder=(old.folder if req.folder is None else req.folder).strip().strip("/") or ".",
                          file=(old.file if req.file is None else req.file).strip() or DEFAULT_FILE,
                          per_track_folder=False, extras=old.extras if req.extras is None else req.extras)
        except ValidationError as e:
            said = str(e.errors()[0]["msg"]).removeprefix("Value error, ")
            raise MixCrateError(said[:1].upper() + said[1:] + ".") from e
        if "{playlist" in translate(naming.file) and "{playlist" not in translate(naming.folder):
            raise MixCrateError("Playlist can be used in the name when it is in the folders too.")
        return naming

    def chosen(req: FolderRequest, prompt: str, start: Path) -> Path | None:
        if not req.path:
            folder = desktop.pick_folder(start, prompt)
            return folder and folder.resolve()
        try:
            folder = Path(req.path.strip()).expanduser()
            if not folder.is_absolute():
                raise ValueError
            return folder.resolve()
        except (ValueError, RuntimeError, OSError) as e:
            raise MixCrateError("Use the folder's full path.", "For example ~/Downloads/MixCrate") from e

    def change(key: str, value: Path | list[Path] | str, **more: BaseModel) -> dict:
        """Use a new folder or layout from now on, and remember it in the config file."""
        nonlocal mix
        with switching:
            if any(j.state == "running" for j in jobs.values()):
                raise MixCrateError("MixCrate is still working on your library.",
                                    "Wait for it to finish, or stop it, then try again.")
            try:
                # The old App stays open: a preview may still be using it.
                mix = mix.with_settings(**{key: value}, **more)
                mix.pipeline.skip_owned = True
            except (OSError, sqlite3.Error) as e:
                raise MixCrateError(
                    f"MixCrate cannot save to {mix.cfg.library if key != 'library_path' else value}.", "Choose a folder you can write to.") from e
            note = None
            if config_file:
                try:
                    for name, model in more.items():
                        save_setting(config_file, name, model.model_dump())
                    save_setting(config_file, key, [str(p) for p in value] if isinstance(value, list) else str(value))
                except (OSError, MixCrateError) as e:
                    note = f"This is in use now, but it could not be remembered for next time.\n{e}"
        return setup() | {"note": note}

    @api.post("/api/library-folder")
    def library_folder(req: FolderRequest):
        folder = chosen(req, "Save music to", mix.cfg.library)
        if folder is None:
            return setup() | {"cancelled": True}
        return change("library_path", folder)

    @api.post("/api/layout")
    def layout(req: LayoutRequest):
        if req.layout == "custom":
            naming = written(req)
            examples(own(naming))  # says what is wrong with it before it is used
            return change("layout", "custom", naming=naming)
        if req.layout not in READY:
            raise MixCrateError("There is no folder structure with that name.")
        return change("layout", req.layout)

    @api.post("/api/layout/preview")
    def layout_preview(req: LayoutRequest):
        return {"example": examples(own(written(req)))}

    @api.post("/api/arrange")
    def arrange():
        """Move what is already saved into the layout in use. Followed like a download."""
        job = Job("Library")
        with switching:
            jobs[job.id] = job

        def work():
            job.title = "Library"
            return mix.pipeline.arrange(job.on_event)

        run_job(job, work)
        return {"id": job.id}

    @api.post("/api/check-folders")
    def check_folder(req: FolderRequest):
        folder = chosen(req, "Check this folder for songs you already have", Path.home() / "Downloads")
        if folder is None:
            return setup() | {"cancelled": True}
        if not folder.is_dir():
            raise MixCrateError(f"There is no folder at {short(folder)}.")
        if folder in [p.expanduser().resolve() for p in mix.cfg.crate_folders]:
            return setup()
        return change("crate_folders", [*mix.cfg.crate_folders, folder])

    @api.post("/api/check-folders/remove")
    def uncheck_folder(req: FolderRequest):
        return change("crate_folders", [p for p in mix.cfg.crate_folders if short(p.expanduser()) != req.path])

    @api.post("/api/reveal")
    def reveal(req: FolderRequest):
        try:
            target = Path(req.path).resolve() if req.path else mix.cfg.library
        except (ValueError, OSError) as e:
            raise MixCrateError("That file is not in the library any more.") from e
        if not target.is_relative_to(mix.cfg.library) or not target.exists():
            raise MixCrateError("That file is not in the library any more.")
        desktop.reveal(target)
        return {}

    @api.get("/api/tracks/{track_id}/file")
    def track_file(track_id: int):
        track = mix.store.by_id(track_id)
        if not track or not Path(track.path).is_file():
            raise HTTPException(404)
        return FileResponse(track.path, filename=Path(track.path).name)

    @api.get("/api/tracks/{track_id}/audio")
    def track_audio(track_id: int):
        """The file for the page's player, which asks for the parts it needs."""
        track = mix.store.by_id(track_id)
        if not track:
            raise HTTPException(404)
        kind = SOUND.get(Path(track.path).suffix.lower(), "application/octet-stream")
        return FileResponse(track.path, media_type=kind, headers={"X-Content-Type-Options": "nosniff"} | FRESH)

    @api.get("/api/tracks/{track_id}/cover")
    def track_cover(track_id: int):
        track = mix.store.by_id(track_id)
        try:
            art = cover(Path(track.path)) if track else None
        except (OSError, ValueError, MutagenError):  # a damaged file still gets a row, just no picture
            art = None
        kind = art and next((k for start, k in PICTURES.items() if art.startswith(start)), None)
        headers = {"Cache-Control": "private, max-age=600", "X-Content-Type-Options": "nosniff"}
        return Response(art, media_type=kind, headers=headers) if kind else Response(status_code=204, headers=headers)

    @api.post("/api/jobs")
    def start(req: PullRequest):
        job = Job(req.url)
        with switching:
            jobs[job.id] = job

        def work():
            resolved = mix.registry.resolve(req.url)
            job.title = resolved.title
            return mix.pipeline.pull(resolved, prune=req.prune, on_event=job.on_event, tags=mix.artist_tags())

        run_job(job, work)
        return {"id": job.id}

    def run_job(job: Job, work: Callable[[], Report]) -> None:
        def run():
            with busy:
                job.queued = False
                try:
                    if job.cancelled:
                        raise Stopped
                    r = work()
                    job.report, job.state = r.model_dump() | {"counts": r.counts}, "done"
                except Stopped:
                    job.state = "stopped"
                except MixCrateError as e:
                    job.error, job.hint, job.state = e.message, e.hint, "failed"
                except Exception as e:  # keep the page informed rather than leaving the job "running"
                    job.error, job.state = f"Unexpected error: {type(e).__name__}", "failed"
                    raise

        threading.Thread(target=run, daemon=True).start()

    @api.get("/api/jobs/{job_id}")
    def status(job_id: str):
        if job_id not in jobs:
            raise HTTPException(404)
        return jobs[job_id].view()

    @api.post("/api/jobs/{job_id}/stop")
    def stop(job_id: str):
        if job_id not in jobs:
            raise HTTPException(404)
        job = jobs[job_id]
        job.cancelled = True
        if job.queued:
            job.state = "stopped"
        return job.view()

    @api.post("/api/profiles")
    async def profiles(file: UploadFile):
        raw = await file.read(1_000_001)
        if len(raw) > 1_000_000:
            raise MixCrateError("That profile file is larger than 1 MB.")
        parsed = parse_profiles(raw.decode("utf-8-sig", "replace"), Path(file.filename or "").suffix.lower())
        await run_in_threadpool(mix.import_artists, parsed)
        return [p.model_dump() for p in parsed]

    @api.get("/api/artists")
    def artists():
        return mix.store.artists()

    @api.get("/api/library")
    def library(q: str = "", bpm_min: Optional[float] = None, bpm_max: Optional[float] = None,
                key: Annotated[Optional[str], "Camelot"] = None, energy_min: Optional[float] = None,
                energy_max: Optional[float] = None):
        return [track_row(t) for t in mix.store.search(q, bpm_min, bpm_max, key or None, energy_min, energy_max)]

    @api.get("/api/planners")
    def planners():
        return mix.advisor.choices()

    @api.get("/api/playlists")
    def playlists():
        """Every list pulled so far, with the library tracks in it."""
        found = []
        for key, title in mix.store.collections():
            ids, name = [t.id for t in mix.store.collection_tracks(key)], mix.store.folder(key)
            folder = mix.pipeline.organizer.playlist_folder(name) if name else None
            if len(ids) > 1 or name:
                found.append({"key": key, "title": title, "ids": ids,
                              "folder": str(folder) if folder and folder.is_dir() else None})
        return found

    @api.get("/api/missing")
    def missing():
        """Songs on those lists that are not in the library, with what happened the last time."""
        return mix.missing()

    @api.post("/api/plan")
    def plan(req: PlanRequest):
        return shown(mix.plan(req.playlist or None, req.curve, req.limit, planner=req.planner, brief=req.brief, ids=req.ids))

    @api.post("/api/plan/check")
    def check(req: SetRequest):
        """How a set mixes in the order given, after tracks were moved or taken out."""
        return shown(mix.sequence(req.ids)) | {"library": mix.store.id}

    @api.post("/api/plan/save")
    def save(req: SaveRequest):
        try:
            return {"path": str(mix.save_set(req.name, req.ids, Path(req.replace) if req.replace else None))}
        except OSError as e:
            raise MixCrateError("That set could not be saved.", e.strerror) from e

    return api
