from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import httpx
import numpy as np
import pytest

from mixcrate.app import App
from mixcrate.config import Config
from mixcrate.models import TrackIntent
from mixcrate.tagging import write_tags

SR = 44100
ARTISTS = ["Artist One", "Artist Two", "Artist Three"]
# (bpm, tonic semitone from A, minor)
SPECS = [(120, 0, True), (121, 7, True), (122, 3, False), (123, 5, True), (124, 0, True),
         (125, 2, True), (126, 9, True), (127, 7, True), (128, 0, True), (174, 4, True)]


def synth(bpm: float, tonic: int = 0, minor: bool = True, bars: int = 24, seed: int = 0) -> np.ndarray:
    """Four-on-the-floor with hats, a triad and quieter kick-less first and last sections."""
    beat = 60 / bpm
    n = int(bars * 4 * beat * SR)
    t = np.arange(n) / SR
    rng = np.random.default_rng(seed)
    y = np.zeros(n)
    for semi in (0, 3 if minor else 4, 7, 12):
        y += 0.06 * np.sin(2 * np.pi * 220 * 2 ** ((tonic + semi) / 12) * t)
    kt = np.arange(int(0.2 * SR)) / SR
    kick = np.sin(2 * np.pi * (50 * kt + 6 * (1 - np.exp(-kt * 30)))) * np.exp(-kt * 18)
    hat = rng.normal(size=int(0.03 * SR)) * np.exp(-np.arange(int(0.03 * SR)) / SR * 150)
    for b in range(bars * 4):
        i = int(b * beat * SR)
        body = 8 <= b // 4 < bars - 8
        k = kick * ((0.8 if b % 4 == 0 else 0.6) if body else 0.12)
        y[i:i + len(k)] += k[: n - i]
        j = i + int(beat / 2 * SR)
        y[j:j + len(hat)] += 0.12 * hat[: max(0, n - j)]
    return np.clip(y, -1, 1).astype(np.float32)


def encode(y: np.ndarray, path: Path, *args: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-", *args, str(path)],
                   input=y.tobytes(), check=True)
    return path


def spotify_track(n: int) -> dict:
    a = ARTISTS[(n - 1) % 3]
    return {"type": "track", "id": f"track{n:017d}", "name": f"Song Number {n}", "artists": [{"name": a}],
            "duration_ms": 48000, "explicit": False, "track_number": n, "disc_number": 1,
            "external_ids": {"isrc": f"USTST26000{n:02d}"},
            "album": {"name": f"{a} Album", "album_type": "album", "total_tracks": 10, "release_date": "2024-05-01",
                      "artists": [{"name": a}], "images": [{"url": "https://img.test/c.jpg", "width": 640}]}}


@pytest.fixture(scope="session")
def songs(tmp_path_factory) -> Path:
    """Ten tagged files: 1-5 FLAC, 6-10 MP3. Track 3 has no ISRC, so it must match on metadata."""
    root = tmp_path_factory.mktemp("songs")
    for n, (bpm, tonic, minor) in enumerate(SPECS, 1):
        p = encode(synth(bpm, tonic, minor, seed=n), root / f"{n:02d}.{'flac' if n <= 5 else 'mp3'}",
                   *([] if n <= 5 else ["-b:a", "192k"]))
        a = ARTISTS[(n - 1) % 3]
        write_tags(p, TrackIntent(source_platform="x", title=f"Song Number {n}", primary_artist=a, all_artists=[a],
                                  isrc=None if n == 3 else f"USTST26000{n:02d}"))
    return root


@pytest.fixture(scope="session")
def jpeg(tmp_path_factory) -> bytes:
    p = tmp_path_factory.mktemp("img") / "c.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", str(p)], check=True)
    return p.read_bytes()


class FakeWeb:
    """Mock of every remote service. Any unregistered URL fails the test."""

    def __init__(self):
        self.routes: list[tuple[str, object]] = []
        self.calls: list[httpx.Request] = []

    def add(self, pattern: str, reply) -> None:
        self.routes.insert(0, (pattern, reply))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        for pattern, reply in self.routes:
            if re.search(pattern, str(request.url)):
                if callable(reply):
                    return reply(request)
                return httpx.Response(200, content=reply) if isinstance(reply, bytes) else httpx.Response(200, json=reply)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    def count(self, text: str) -> int:
        return sum(text in str(c.url) for c in self.calls)


@pytest.fixture
def web(jpeg) -> FakeWeb:
    w = FakeWeb()
    w.playlist = list(range(1, 11))
    w.add(r"accounts\.spotify\.com/api/token", {"access_token": "t", "expires_in": 3600})
    w.add(r"/v1/playlists/\w+\?", {"name": "Friday / Warmup"})

    def items(request):
        offset = int(request.url.params.get("offset", 0))
        nums = w.playlist[offset:offset + 6]
        nxt = f"https://api.spotify.com/v1/playlists/x/items?offset={offset + 6}" if len(w.playlist) > offset + 6 else None
        return httpx.Response(200, json={"items": [{"item": spotify_track(n)} for n in nums], "next": nxt})

    w.add(r"/v1/playlists/\w+/items", items)
    w.add(r"img\.test", jpeg)
    return w


@pytest.fixture
def cfg(tmp_path, songs) -> Config:
    shutil.copytree(songs, tmp_path / "crate")
    return Config.model_validate({
        "library_path": tmp_path / "library", "layout": "artist", "crate_folders": [tmp_path / "crate"],
        "network": {"requests_per_second": 10000, "retries": 2}, "analysis": {"backend": "builtin"},
        "spotify": {"client_id": "i", "client_secret": "s"}, "soundcloud": {"client_id": "i", "client_secret": "s"},
        "youtube": {"api_key": "k"}})


@pytest.fixture
def app(cfg, web):
    a = App(cfg, transport=httpx.MockTransport(web))
    a.http.sleep = lambda s: None
    yield a
    a.close()
