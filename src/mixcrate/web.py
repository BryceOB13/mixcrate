"""Local web UI."""
from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .app import App
from .cli import track_row
from .errors import MixCrateError
from .models import Event
from .setlists import parse_profiles

LOCAL = {"127.0.0.1", "localhost", "::1", "testserver"}


class PullRequest(BaseModel):
    url: str
    prune: bool = False


class PlanRequest(BaseModel):
    playlist: Optional[str] = None
    curve: str = "rising"
    limit: Optional[int] = None


class Job:
    def __init__(self, title: str):
        self.id, self.title, self.state, self.error = uuid.uuid4().hex, title, "running", None
        self.items: dict[str, dict] = {}
        self.report: dict | None = None

    def on_event(self, e: Event) -> None:
        item = self.items.setdefault(e.key, {"label": e.label, "status": "working", "percent": None, "detail": ""})
        if e.kind == "progress" and e.total:
            item["percent"] = round(100 * e.done / e.total)
        elif e.kind == "done":
            item |= {"status": e.status, "detail": e.detail, "percent": None}

    def view(self) -> dict:
        return {"id": self.id, "title": self.title, "state": self.state, "error": self.error,
                "items": list(self.items.copy().values()), "report": self.report}


def create_app(mix: App) -> FastAPI:
    api = FastAPI(title="MixCrate")
    jobs: dict[str, Job] = {}
    busy = threading.Lock()  # one pull at a time; each already runs tracks in parallel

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
        return FileResponse(Path(__file__).with_name("index.html"))

    @api.post("/api/preview")
    def preview(req: PullRequest):
        resolved = mix.registry.resolve(req.url)
        report = mix.pipeline.pull(resolved, dry_run=True)
        return {"title": resolved.title, "kind": resolved.kind, "items": [r.model_dump() for r in report.results]}

    @api.post("/api/jobs")
    def start(req: PullRequest):
        job = Job(req.url)
        jobs[job.id] = job

        def run():
            with busy:
                try:
                    resolved = mix.registry.resolve(req.url)
                    job.title = resolved.title
                    r = mix.pipeline.pull(resolved, prune=req.prune, on_event=job.on_event, tags=mix.artist_tags())
                    job.report, job.state = r.model_dump() | {"counts": r.counts}, "done"
                except MixCrateError as e:
                    job.error, job.state = str(e), "failed"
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
