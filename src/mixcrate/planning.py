"""Order tracks into a set, and match a reference mix."""
from __future__ import annotations

import time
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
WEIGHTS = {"bpm": 3.0, "key": 1.6, "energy": 4.0, "vocal": 0.7, "blend": 0.4, "artist": 1.2, "double": 0.3,
           "ends": 0.6}
MOVES = 40  # passes of polishing; sets settle long before this
PATIENCE = 2.0  # seconds of polishing at most, which only very long sets reach
MOST = 3000  # tracks compared with each other at once


class PlanStep(BaseModel):
    position: int
    track: LibraryTrack
    rationale: str
    cost: float
    note: str = ""  # why a model chose this track, when one planned the set


class Plan(BaseModel):
    curve: str
    steps: list[PlanStep]
    skipped: list[str] = []
    title: str = ""  # what a model called the set
    planner: str = "MixCrate"  # who chose the order
    message: str | None = None  # anything worth knowing about how it was planned


def bpm_gap(a: float, b: float) -> float:
    """Percent pitch change needed, allowing half and double time."""
    if not a or not b:
        return 10.0
    return min(abs(a / (b * m) - 1) * 100 for m in (0.5, 1, 2))


def _doubled(a: float, b: float) -> bool:
    """Whether the closest beatmatch is at half or double time."""
    return bool(a and b) and abs(a / b - 1) * 100 > bpm_gap(a, b) + 1e-9


def transition(a: Analysis, b: Analysis) -> tuple[float, str]:
    gap, dist = bpm_gap(a.bpm, b.bpm), camelot_distance(a.camelot, b.camelot)
    doubled = _doubled(a.bpm, b.bpm)
    tempo = max(0, gap - 1) / 7
    vocal = min(a.vocal_presence, b.vocal_presence)
    overlap = min(a.duration - a.outro_start, b.intro_end)
    cost = (WEIGHTS["bpm"] * tempo + WEIGHTS["key"] * max(0, dist - 1) / 5 + 0.1 * (dist == 1)
            + WEIGHTS["double"] * doubled + WEIGHTS["vocal"] * vocal + WEIGHTS["blend"] * (1 - min(overlap / 15, 1)))
    key = ("same key" if dist == 0 else "compatible key" if dist == 1 else f"key jump of {dist}")
    text = (f"{a.bpm:.1f} -> {b.bpm:.1f} BPM ({gap:.1f}% pitch{', half or double time' if doubled else ''}), "
            f"{a.camelot} -> {b.camelot} ({key}), energy {a.energy:.2f} -> {b.energy:.2f}")
    if overlap >= 15:
        text += f", {overlap:.0f}s outro/intro blend"
    if vocal > 0.4:
        text += ", watch for overlapping vocals"
    return cost, text


class Pairs:
    """Every possible transition between some tracks, worked out at once. Row to column."""

    def __init__(self, tracks: Sequence[LibraryTrack]):
        found = [t.analysis for t in tracks]

        def column(name: str) -> np.ndarray:
            return np.array([getattr(a, name) for a in found], dtype=np.float32)

        bpm = column("bpm")
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = bpm[:, None] / bpm[None, :]
            straight = np.abs(ratio - 1) * 100
            self.gap = np.minimum(straight, np.minimum(np.abs(ratio * 2 - 1), np.abs(ratio / 2 - 1)) * 100)
        unknown = bpm == 0
        self.gap[unknown, :] = self.gap[:, unknown] = 10
        doubled = (straight > self.gap + 1e-4) & ~unknown[:, None] & ~unknown[None, :]
        number = np.array([int(a.camelot[:-1]) for a in found])
        mode = np.array([a.camelot[-1] for a in found])
        steps = np.abs(number[:, None] - number[None, :])
        self.dist = np.minimum(steps, 12 - steps) + (mode[:, None] != mode[None, :])
        voice, intro = column("vocal_presence"), column("intro_end")
        outro = column("duration") - column("outro_start")
        artist = np.array([t.intent.primary_artist.casefold() for t in tracks])
        self.cost = (
            WEIGHTS["bpm"] * np.maximum(0, self.gap - 1) / 7
            + WEIGHTS["key"] * np.maximum(0, self.dist - 1) / 5 + 0.1 * (self.dist == 1)
            + WEIGHTS["double"] * doubled
            + WEIGHTS["vocal"] * np.minimum(voice[:, None], voice[None, :])
            + WEIGHTS["blend"] * (1 - np.minimum(np.minimum(outro[:, None], intro[None, :]) / 15, 1))
            + WEIGHTS["artist"] * (artist[:, None] == artist[None, :]))
        np.fill_diagonal(self.cost, 0)

    def grades(self) -> list[str]:
        """How each pair mixes, one digit per pair: 3 x key + tempo, each 0 (smooth), 1 (careful) or 2 (clash)."""
        key = np.digitize(self.dist, [2, 3])
        tempo = np.digitize(self.gap, [3, 6])
        return ["".join(map(str, row)) for row in (3 * key + tempo).tolist()]


def analyzed(tracks: Sequence[LibraryTrack]) -> tuple[list[LibraryTrack], list[str]]:
    """The tracks a set can use, each once, and the labels of those with no analysis."""
    ready = [t for t in {t.id: t for t in tracks}.values() if t.analysis]
    if not tracks:
        raise MixCrateError("There are no tracks to plan with.", "Add some music first.")
    if not ready:
        raise MixCrateError("None of those tracks are analyzed.", "Run: mixcrate analyze <library folder>")
    return ready, [t.intent.label for t in tracks if not t.analysis]


def in_order(order: Sequence[LibraryTrack], curve: str = "", **details) -> Plan:
    """A plan for tracks whose order is already decided, with each transition explained."""
    steps = []
    for pos, t in enumerate(order):
        a = t.analysis
        cost, why = transition(order[pos - 1].analysis, a) if pos else (
            0.0, f"Opens at {a.bpm:.1f} BPM, {a.camelot}, energy {a.energy:.2f}")
        steps.append(PlanStep(position=pos + 1, track=t, rationale=why, cost=round(cost, 3)))
    return Plan(curve=curve, steps=steps, **details)


def _levels(energy: np.ndarray) -> tuple[np.ndarray, float]:
    """Each track's place between the quietest and loudest here, and how much that should count.

    Half rank, so the curve spans whatever range these tracks have. Half true distance, so tracks
    that are nearly alike stay nearly alike. When the whole pool is alike, keys and tempos lead.
    """
    rank = np.array([((energy < e).sum() + (energy <= e).sum() - 1) / 2 for e in energy]) / max(len(energy) - 1, 1)
    low, high = np.percentile(energy, [5, 95])
    true = np.clip((energy - low) / (high - low), 0, 1) if high > low else np.full(len(energy), 0.5)
    spread = np.subtract(*np.percentile(energy, [90, 10]))
    return (rank + true) / 2, WEIGHTS["energy"] * min(1.0, spread / 0.25)


def plan_set(tracks: Sequence[LibraryTrack], curve: str = "rising", limit: int | None = None, beam: int = 24) -> Plan:
    if curve not in CURVES:
        raise MixCrateError(f"Unknown energy curve {curve!r}.", "Choose from: " + ", ".join(CURVES))
    ready, skipped = analyzed(tracks)
    message = None
    if len(ready) > MOST:  # an even spread from the quietest to the loudest
        ready.sort(key=lambda t: t.analysis.energy)
        chosen = {round(x) for x in np.linspace(0, len(ready) - 1, MOST)}
        if not limit or limit > MOST:
            message = f"A set holds up to {MOST:,} tracks, so {len(ready) - len(chosen):,} were left out."
        ready = [t for i, t in enumerate(ready) if i in chosen]
    n = min(limit or len(ready), len(ready))
    level, weight = _levels(np.array([t.analysis.energy for t in ready]))
    target = CURVES[curve](np.linspace(0, 1, n))
    trans = Pairs(ready).cost
    fit = weight * np.abs(level[None, :] - target[:, None])
    # A set opens and closes best on a track with room to mix, and opens best without a voice.
    fit[0] += [WEIGHTS["ends"] * (1 - min(t.analysis.intro_end / 15, 1) + t.analysis.vocal_presence) for t in ready]
    fit[-1] += [WEIGHTS["ends"] * (1 - min((t.analysis.duration - t.analysis.outro_start) / 15, 1)) for t in ready]
    if n > 500:
        beam = max(6, beam * 500 // n)
    last = np.argsort(fit[0], kind="stable")[:beam]
    costs, used, history = fit[0][last], np.zeros((len(last), len(ready)), dtype=bool), [(last, None)]
    used[np.arange(len(last)), last] = True
    for pos in range(1, n):
        step = costs[:, None] + trans[last] + fit[pos]
        step[used] = np.inf
        flat = step.ravel()
        best = np.argpartition(flat, beam)[:beam] if len(flat) > beam else np.arange(len(flat))
        best = best[np.lexsort((best, flat[best]))]
        best = best[np.isfinite(flat[best])]
        parent, last = np.divmod(best, len(ready))
        costs, used = flat[best], used[parent]
        used[np.arange(len(last)), last] = True
        history.append((last, parent))
    order, at = [], 0
    for tracks_here, parent in reversed(history):
        order.append(int(tracks_here[at]))
        at = at if parent is None else parent[at]
    order = _polish(order[::-1], trans, fit)
    return in_order([ready[i] for i in order], curve, skipped=skipped, message=message)


def _polish(order: list[int], trans: np.ndarray, fit: np.ndarray) -> list[int]:
    """Improve an order by moving short runs of tracks, and by trading tracks in from those left out.

    The search above fills a set from the front, which leaves the awkward tracks for the end.
    Each change here is kept only when the whole set gets better.
    """
    size, none = len(trans), len(trans)
    # One extra row and column that cost nothing stand for "before the first" and "after the last".
    link = np.zeros((size + 1, size + 1))
    link[:size, :size] = trans
    place = np.zeros((len(order), size + 1))
    place[:, :size] = fit
    spare = [i for i in range(size) if i not in set(order)]
    n = len(order)
    until = time.monotonic() + PATIENCE
    for _ in range(MOVES):
        moved = False
        for run in (1, 2, 3):
            for i in range(n - run + 1):
                if time.monotonic() > until:
                    return order
                o = np.array([none, *order, none])  # track at position p is o[p + 1]
                here = np.arange(n)
                block = o[i + 1:i + 1 + run]
                gained = link[o[i], o[i + 1 + run]] - link[o[i], block[0]] - link[block[-1], o[i + 1 + run]]
                was = place[np.arange(i, i + run), block].sum()
                best, to = -1e-6, None
                if i + run < n:  # later: the tracks after the run close up, and the run ends at position j
                    after = here[i + run:]
                    shift = np.cumsum(place[after - run, o[after + 1]] - place[after, o[after + 1]])
                    ends = np.array([place[after - run + 1 + k, block[k]] for k in range(run)]).sum(axis=0)
                    change = (gained + shift + ends - was + link[o[after + 1], block[0]]
                              + link[block[-1], o[after + 2]] - link[o[after + 1], o[after + 2]])
                    j = int(change.argmin())
                    if change[j] < best:
                        best, to = change[j], int(after[j]) - run + 1
                if i:  # earlier: the tracks between make room, and the run starts at position j
                    before = here[:i]
                    room = place[before + run, o[before + 1]] - place[before, o[before + 1]]
                    shift = np.cumsum(room[::-1])[::-1]
                    starts = np.array([place[before + k, block[k]] for k in range(run)]).sum(axis=0)
                    change = (gained + shift + starts - was + link[o[before], block[0]]
                              + link[block[-1], o[before + 1]] - link[o[before], o[before + 1]])
                    j = int(change.argmin())
                    if change[j] < best:
                        best, to = change[j], int(before[j])
                if to is not None:
                    taken = order[i:i + run]
                    del order[i:i + run]
                    order[to:to] = taken
                    moved = True
        for p in range(n if spare else 0):
            left, right = order[p - 1] if p else none, order[p + 1] if p + 1 < n else none
            pool = np.array(spare)
            change = (link[left, pool] + link[pool, right] + place[p, pool]
                      - link[left, order[p]] - link[order[p], right] - place[p, order[p]])
            j = int(change.argmin())
            if change[j] < -1e-6:
                order[p], spare[j] = spare[j], order[p]
                moved = True
        if not moved:
            break
    return order


def insert_best(order: list[LibraryTrack], extra: Sequence[LibraryTrack]) -> list[LibraryTrack]:
    """Add tracks to an order one by one, each where it disturbs the mix least."""
    order = list(order)
    for t in extra:
        cost = Pairs([*order, t]).cost
        n = len(order)
        change = [(cost[i - 1, n] if i else 0) + (cost[n, i] if i < n else 0)
                  - (cost[i - 1, i] if 0 < i < n else 0) for i in range(n + 1)]
        order.insert(int(np.argmin(change)), t)
    return order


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
