"""Local web UI."""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from . import desktop
from .app import App
from .cli import track_row
from .config import save_setting
from .errors import MixCrateError
from .models import Event, Resolved
from .pipeline import Result
from .providers.base import AUDIO_EXTS
from .setlists import parse_profiles
from .template import sanitize

LOCAL = {"127.0.0.1", "localhost", "::1", "testserver"}

# The page: one HTML file, one stylesheet, one script. No build step.
UI = Path(__file__).with_name("ui")
ASSETS = {"app.css": "text/css", "app.js": "text/javascript"}
FRESH = {"Cache-Control": "no-cache"}  # the browser checks for a newer copy on every load


class PullRequest(BaseModel):
    url: str
    prune: bool = False


class FolderRequest(BaseModel):
    path: Optional[str] = None


class PlanRequest(BaseModel):
    playlist: Optional[str] = None
    curve: str = "rising"
    limit: Optional[int] = None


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
    adding = threading.Lock()  # one upload at a time, so the same file sent twice is caught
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
        return {"app": "mixcrate", "library": short(mix.cfg.library), "picker": desktop.can_pick(),
                "formats": sorted(AUDIO_EXTS), "home": str(Path.home()),
                "checks": [short(p.expanduser()) for p in mix.cfg.crate_folders]}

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

    def change(key: str, value: Path | list[Path]) -> dict:
        """Use new folders from now on, and remember them in the config file."""
        nonlocal mix
        with switching:
            if any(j.state == "running" for j in jobs.values()):
                raise MixCrateError("MixCrate is still adding music.",
                                    "Wait for it to finish, or stop it, then change the folder.")
            try:
                # The old App stays open: a preview may still be using it.
                mix = mix.with_settings(**{key: value})
                mix.pipeline.skip_owned = True
            except (OSError, sqlite3.Error) as e:
                raise MixCrateError(f"MixCrate cannot save to {mix.cfg.library if key != 'library_path' else value}.", "Choose a folder you can write to.") from e
            note = None
            if config_file:
                try:
                    save_setting(config_file, key, str(value) if isinstance(value, Path) else [str(p) for p in value])
                except (OSError, MixCrateError) as e:
                    note = f"This is in use now, but it could not be remembered for next time.\n{e}"
        return setup() | {"note": note}

    @api.post("/api/library-folder")
    def library_folder(req: FolderRequest):
        folder = chosen(req, "Save music to", mix.cfg.library)
        if folder is None:
            return setup() | {"cancelled": True}
        return change("library_path", folder)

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

    @api.post("/api/upload")
    def upload(file: UploadFile):
        name = Path((file.filename or "").replace("\\", "/"))
        ext = name.suffix.lower()
        if ext.lstrip(".") not in AUDIO_EXTS:
            raise MixCrateError("That is not an audio file MixCrate can use.", f"Use {', '.join(sorted(AUDIO_EXTS))}.")
        job = Job(name.name)
        with switching:  # counts as work in progress, so the library folder stays put until it is done
            jobs[job.id], here = job, mix
        try:
            incoming = here.cfg.library / ".mixcrate" / "incoming"
            incoming.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=incoming) as tmp:
                path = Path(tmp) / (sanitize(name.stem) + ext)
                with path.open("wb") as out:
                    shutil.copyfileobj(file.file, out)
                with adding:
                    return here.pipeline.add_file(path, here.artist_tags())
        except OSError as e:
            raise MixCrateError("That file could not be saved.", e.strerror) from e
        finally:
            del jobs[job.id]

    @api.get("/api/tracks/{track_id}/file")
    def track_file(track_id: int):
        track = mix.store.by_id(track_id)
        if not track or not Path(track.path).is_file():
            raise HTTPException(404)
        return FileResponse(track.path, filename=Path(track.path).name)

    @api.post("/api/jobs")
    def start(req: PullRequest):
        job = Job(req.url)
        with switching:
            jobs[job.id] = job

        def run():
            with busy:
                job.queued = False
                try:
                    if job.cancelled:
                        raise Stopped
                    resolved = mix.registry.resolve(req.url)
                    job.title = resolved.title
                    r = mix.pipeline.pull(resolved, prune=req.prune, on_event=job.on_event, tags=mix.artist_tags())
                    job.report, job.state = r.model_dump() | {"counts": r.counts}, "done"
                except Stopped:
                    job.state = "stopped"
                except MixCrateError as e:
                    job.error, job.hint, job.state = e.message, e.hint, "failed"
                except Exception as e:  # keep the page informed rather than leaving the job "running"
                    job.error, job.state = f"Unexpected error: {type(e).__name__}", "failed"
                    raise

        threading.Thread(target=run, daemon=True).start()
        return {"id": job.id}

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

    @api.post("/api/plan")
    def plan(req: PlanRequest):
        p = mix.plan(req.playlist or None, req.curve, req.limit)
        return {"skipped": p.skipped, "steps": [track_row(s.track) | {"position": s.position, "rationale": s.rationale}
                                                for s in p.steps]}

    return api
