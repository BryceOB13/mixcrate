"""Signal features built on numpy only."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

HOP, N_FFT = 512, 2048


@dataclass
class Features:
    fps: float
    onset: np.ndarray      # spectral flux per frame
    low_onset: np.ndarray  # flux below 150 Hz
    rms: np.ndarray
    low: np.ndarray        # energy below 150 Hz
    mid: np.ndarray        # 300-3400 Hz share
    centroid: np.ndarray   # Hz
    flatness: np.ndarray   # mid band; low means tonal
    chroma: np.ndarray     # 12 x frames


def _norm(x: np.ndarray) -> np.ndarray:
    s = x.std()
    return (x - x.mean()) / s if s > 1e-12 else np.zeros_like(x)


def features(y: np.ndarray, sr: int) -> Features:
    y = np.pad(y, N_FFT // 2)
    n = 1 + (len(y) - N_FFT) // HOP
    freqs = np.fft.rfftfreq(N_FFT, 1 / sr)
    window = np.hanning(N_FFT).astype(np.float32)
    edges = np.geomspace(30, sr / 2, 41)  # log-spaced bands keep hats from drowning out kicks
    bank = np.stack([(freqs >= a) & (freqs < b) for a, b in zip(edges, edges[1:])]).astype(np.float32)
    bank = bank[bank.sum(1) > 0]
    bank /= bank.sum(1, keepdims=True)
    centers = bank @ freqs
    pitched = (freqs > 100) & (freqs < 2000)
    pcs = np.round(12 * np.log2(freqs[pitched] / 440) + 9).astype(int) % 12
    to_chroma = np.zeros((12, pitched.sum()), np.float32)
    to_chroma[pcs, np.arange(pitched.sum())] = 1
    low, mid = freqs < 150, (freqs >= 300) & (freqs < 3400)
    cols: dict[str, list] = {k: [] for k in ("bands", "rms", "low", "mid", "cent", "flat", "chroma")}
    for i in range(0, n, 2048):  # chunked so long mixes do not exhaust memory
        idx = np.arange(i, min(i + 2048, n))[:, None] * HOP + np.arange(N_FFT)
        frames = y[idx]
        mag = np.abs(np.fft.rfft(frames * window)).astype(np.float32)
        power, total = mag**2, (mag**2).sum(1) + 1e-10
        cols["bands"].append(np.log1p(100 * mag @ bank.T / N_FFT))
        cols["rms"].append(np.sqrt((frames**2).mean(1)))
        cols["low"].append(power[:, low].sum(1))
        cols["mid"].append(power[:, mid].sum(1) / total)
        cols["cent"].append((power * freqs).sum(1) / total)
        m = power[:, mid] + 1e-10
        cols["flat"].append(np.exp(np.log(m).mean(1)) / m.mean(1))
        # Local peaks only: broadband drums would otherwise smear every pitch class.
        p = mag[:, pitched]
        peak = np.zeros_like(p)
        peak[:, 1:-1] = np.where((p[:, 1:-1] > p[:, :-2]) & (p[:, 1:-1] > p[:, 2:]), p[:, 1:-1], 0)
        cols["chroma"].append(peak @ to_chroma.T)
    c = {k: np.concatenate(v) for k, v in cols.items()}
    flux = np.maximum(np.diff(c["bands"], axis=0, prepend=c["bands"][:1]), 0)
    return Features(sr / HOP, flux.mean(1), flux[:, centers < 150].mean(1), c["rms"], c["low"], c["mid"], c["cent"],
                    c["flat"], c["chroma"].T)


def tempo(onset: np.ndarray, fps: float, lo: float, hi: float) -> tuple[float, float]:
    """Autocorrelation tempo with a gentle preference for typical dance tempi."""
    x = _norm(onset)
    if not x.any():
        return 0.0, 0.0
    size = 2 ** int(np.ceil(np.log2(2 * len(x))))
    ac = np.fft.irfft(np.abs(np.fft.rfft(x, size)) ** 2)[: len(x)]
    ac /= ac[0]
    lags = np.arange(len(ac))
    bpms = np.arange(lo, hi + 0.01, 0.1)
    period = 60 * fps / bpms
    score = np.zeros(len(bpms))
    for mult, weight in ((1, 1.0), (2, 0.6), (4, 0.5), (8, 0.3)):
        ok = period * mult < len(ac) - 1
        score[ok] += weight * np.interp(period[ok] * mult, lags, ac)
    prior = np.exp(-0.5 * (np.log2(bpms / 124) / 0.9) ** 2)
    best = int(np.argmax(score * prior))
    return float(bpms[best]), float(np.clip(score[best] / 2.4, 0, 1))


def track_beats(onset: np.ndarray, fps: float, bpm: float, tightness: float = 400) -> np.ndarray:
    """Dynamic-programming beat tracking (Ellis 2007). Returns beat times in seconds."""
    if bpm <= 0:
        return np.array([])
    x = np.maximum(_norm(onset), 0)
    period = 60 * fps / bpm
    window = np.arange(-round(2 * period), -round(period / 2))
    cost = -tightness * np.log(-window / period) ** 2
    score, back = x.copy(), np.full(len(x), -1)
    for t in range(len(x)):
        prev = t + window
        ok = prev >= 0
        if ok.any():
            s = score[prev[ok]] + cost[ok]
            k = int(np.argmax(s))
            if s[k] > 0:
                score[t] += s[k]
                back[t] = prev[ok][k]
    tail = max(1, round(period))
    t = len(score) - tail + int(np.argmax(score[-tail:]))
    beats = []
    while t >= 0:
        beats.append(t)
        t = back[t]
    return np.array(beats[::-1]) / fps


def fit_grid(beats: np.ndarray, onset: np.ndarray, fps: float, duration: float) -> tuple[float, np.ndarray, float]:
    """Fit a constant-tempo grid. Returns (bpm, beats, steadiness 0-1).

    Produced music has a fixed tempo, so a straight-line fit removes frame quantization. If the
    beats drift from the line, the tracked positions are kept.
    """
    if len(beats) < 8:
        return 0.0, beats, 0.0
    n = np.arange(len(beats))
    keep = np.ones(len(beats), bool)
    for _ in range(3):
        slope, start = np.polyfit(n[keep], beats[keep], 1)
        err = np.abs(beats - (start + slope * n))
        keep = err < max(0.03, 2 * np.median(err))
        if keep.sum() < 8:
            break
    steady = float((err < 0.04).mean())
    bpm = 60 / slope
    if steady < 0.8:
        return 60 / float(np.median(np.diff(beats))), beats, steady
    if abs(bpm - round(bpm)) < 0.04:
        bpm = float(round(bpm))
        slope = 60 / bpm
        start = float(np.median(beats[keep] - slope * n[keep]))
    first = start - np.floor(start / slope + 1e-6) * slope
    grid = np.arange(first, duration, slope)
    # Drop grid beats before the audio starts.
    level = np.interp(grid, np.arange(len(onset)) / fps, np.convolve(onset, np.ones(9) / 9, "same"))
    loud = np.flatnonzero(level > 0.1 * np.percentile(level, 75))
    return bpm, grid[loud[0]:] if len(loud) else grid, steady


def at_beats(x: np.ndarray, beats: np.ndarray, fps: float) -> np.ndarray:
    """Mean of x between consecutive beats."""
    idx = np.clip((np.append(beats, beats[-1] + np.median(np.diff(beats))) * fps).astype(int), 0, len(x) - 1)
    return np.array([x[a:max(b, a + 1)].mean() for a, b in zip(idx, idx[1:])])


def downbeat_phase(beats: np.ndarray, f: Features) -> int:
    """Which of the four beat positions starts the bar: strongest kick, harmonic and level change."""
    if len(beats) < 8:
        return 0
    idx = np.clip(np.round(beats * f.fps).astype(int), 0, len(f.onset) - 1)
    kick = _norm(np.array([f.low_onset[max(i - 2, 0):i + 3].max() for i in idx]))
    chroma = np.stack([at_beats(c, beats, f.fps) for c in f.chroma])
    chroma /= np.linalg.norm(chroma, axis=0) + 1e-9
    change = _norm(np.append(0, 1 - (chroma[:, 1:] * chroma[:, :-1]).sum(0)))
    level = _norm(np.abs(np.diff(np.log(at_beats(f.low, beats, f.fps) + 1e-6), prepend=0)))
    s = kick + change + level
    return int(np.argmax([s[p::4].mean() for p in range(4)]))
