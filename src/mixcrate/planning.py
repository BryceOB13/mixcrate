"""Order tracks into a set, and match a reference mix."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import numpy as np
from pydantic import BaseModel

from . import audio
from .analysis import Analyzer, camelot_distance
from .errors import MixCrateError
from .models import Analysis, LibraryTrack

CURVES = {
    "rising": lambda x: x,
    "falling": lambda x: 1 - x,
    "flat": lambda x: np.full_like(x, 0.5),
    "peak": lambda x: np.where(x < 0.7, x / 0.7, 1 - (x - 0.7) / 0.6),
    "wave": lambda x: 0.5 + 0.5 * np.sin(2 * np.pi * (1.5 * x - 0.25)),
}
WEIGHTS = {"bpm": 3.0, "key": 1.6, "energy": 4.0, "vocal": 0.7, "blend": 0.4}


class PlanStep(BaseModel):
    position: int
    track: LibraryTrack
    rationale: str
    cost: float


class Plan(BaseModel):
    curve: str
    steps: list[PlanStep]
    skipped: list[str] = []


def bpm_gap(a: float, b: float) -> float:
    """Percent pitch change needed, allowing half and double time."""
    if not a or not b:
        return 10.0
    return min(abs(a / (b * m) - 1) * 100 for m in (0.5, 1, 2))


def transition(a: Analysis, b: Analysis) -> tuple[float, str]:
    gap, dist = bpm_gap(a.bpm, b.bpm), camelot_distance(a.camelot, b.camelot)
    tempo = 0 if gap <= 1 else min((gap - 1) / 7, 1.5)
    vocal = min(a.vocal_presence, b.vocal_presence)
    overlap = min(a.duration - a.outro_start, b.intro_end)
    cost = (WEIGHTS["bpm"] * tempo + WEIGHTS["key"] * max(0, dist - 1) / 5 + 0.1 * (dist == 1)
            + WEIGHTS["vocal"] * vocal + WEIGHTS["blend"] * (1 - min(overlap / 15, 1)))
    key = ("same key" if dist == 0 else "compatible key" if dist == 1 else f"key jump of {dist}")
    text = (f"{a.bpm:.1f} -> {b.bpm:.1f} BPM ({gap:.1f}% pitch), {a.camelot} -> {b.camelot} ({key}), "
            f"energy {a.energy:.2f} -> {b.energy:.2f}")
    if overlap >= 15:
        text += f", {overlap:.0f}s outro/intro blend"
    if vocal > 0.4:
        text += ", watch for overlapping vocals"
    return cost, text


def plan_set(tracks: Sequence[LibraryTrack], curve: str = "rising", limit: int | None = None, beam: int = 24) -> Plan:
    if curve not in CURVES:
        raise MixCrateError(f"Unknown energy curve {curve!r}.", "Choose from: " + ", ".join(CURVES))
    ready = [t for t in {t.id: t for t in tracks}.values() if t.analysis]
    skipped = [t.intent.label for t in tracks if not t.analysis]
    if not ready:
        raise MixCrateError("None of those tracks are analyzed.", "Run: mixcrate analyze <library folder>")
    n = min(limit or len(ready), len(ready))
    energy = np.array([t.analysis.energy for t in ready])
    # Rank rather than raw energy, so the curve spans whatever range this set has.
    rank = energy.argsort(kind="stable").argsort() / max(len(ready) - 1, 1)
    target = CURVES[curve](np.linspace(0, 1, n))
    trans = np.array([[0 if a is b else transition(a.analysis, b.analysis)[0] for b in ready] for a in ready])
    fit = WEIGHTS["energy"] * np.abs(rank[None, :] - target[:, None])
    beams: list[tuple[float, tuple[int, ...]]] = sorted((fit[0][i], (i,)) for i in range(len(ready)))[:beam]
    for pos in range(1, n):
        options = []
        for cost, path in beams:
            step = cost + trans[path[-1]] + fit[pos]
            step[list(path)] = np.inf
            options += [(float(step[j]), (*path, int(j))) for j in np.argsort(step)[:beam] if np.isfinite(step[j])]
        beams = sorted(options)[:beam]
    order = [ready[i] for i in beams[0][1]]
    steps = []
    for pos, t in enumerate(order):
        a = t.analysis
        cost, why = transition(order[pos - 1].analysis, a) if pos else (
            0.0, f"Opens at {a.bpm:.1f} BPM, {a.camelot}, energy {a.energy:.2f}")
        steps.append(PlanStep(position=pos + 1, track=t, rationale=why, cost=round(cost, 3)))
    return Plan(curve=curve, steps=steps, skipped=skipped)


class MixWindow(BaseModel):
    start: float
    bpm: float
    camelot: str
    lufs: float
    energy: float


def analyze_mix(path: Path, analyzer: Analyzer, window: float = 180) -> list[MixWindow]:
    """BPM/key/level/energy progression of a recorded mix."""
    y, sr = audio.decode(path), audio.SAMPLE_RATE
    size = int(min(window, len(y) / sr) * sr)
    # ffmpeg gives the overall loudness; each window is offset from it by its RMS.
    overall = audio.loudness(path)[0]
    base = overall if overall is not None else -14.0
    total = np.sqrt((y**2).mean()) + 1e-9
    out = []
    for i in range(0, len(y) - size // 2, size):
        part = y[i:i + size]
        if np.abs(part).max() < 1e-4:
            continue
        lufs = float(base + 20 * np.log10((np.sqrt((part**2).mean()) + 1e-9) / total))
        a = analyzer.analyze_samples(part, sr, (lufs, None, None))
        out.append(MixWindow(start=round(i / sr, 1), bpm=a.bpm, camelot=a.camelot, lufs=round(lufs, 1), energy=a.energy))
    if not out:
        raise MixCrateError(f"{path.name} is silent.")
    return out


def emulate(windows: list[MixWindow], tracks: Sequence[LibraryTrack]) -> Plan:
    """Pick the closest unused library track for each part of a reference mix."""
    pool = [t for t in tracks if t.analysis]
    if not pool:
        raise MixCrateError("The library has no analyzed tracks.", "Run: mixcrate analyze <library folder>")
    steps: list[PlanStep] = []
    for w in windows:
        if not pool:
            break

        def cost(t: LibraryTrack, w: MixWindow = w) -> float:
            a = t.analysis
            level = abs(a.lufs - w.lufs) / 12 if a.lufs is not None else 0.5
            c = (min(bpm_gap(w.bpm, a.bpm) / 6, 2) + 0.25 * camelot_distance(w.camelot, a.camelot)
                 + 2 * abs(a.energy - w.energy) + 0.3 * level)
            return c + (0.3 * transition(steps[-1].track.analysis, a)[0] if steps else 0)

        t = min(pool, key=cost)
        a = t.analysis
        steps.append(PlanStep(position=len(steps) + 1, track=t, cost=round(cost(t), 3), rationale=(
            f"Reference at {int(w.start // 60)}:{int(w.start % 60):02d} is {w.bpm:.1f} BPM, {w.camelot}, "
            f"energy {w.energy:.2f}; this track is {a.bpm:.1f} BPM, {a.camelot}, energy {a.energy:.2f}")))
        pool.remove(t)
    return Plan(curve="reference", steps=steps)
