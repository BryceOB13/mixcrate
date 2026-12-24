from __future__ import annotations

from pathlib import Path
from typing import Protocol

import numpy as np

from .. import audio
from ..config import AnalysisOptions
from ..errors import AnalysisError, MissingDependency
from ..models import Analysis, CuePoint, Segment
from . import dsp, keys


class TagModel(Protocol):
    """Optional genre/instrumentation model, passed to Analyzer."""

    def predict(self, samples: np.ndarray, sample_rate: int) -> list[str]: ...


def _librosa():
    try:
        import librosa
        return librosa
    except ImportError:
        return None


class Analyzer:
    def __init__(self, cfg: AnalysisOptions, tag_model: TagModel | None = None):
        self.cfg, self.tag_model = cfg, tag_model

    def _backend(self):
        if self.cfg.backend == "builtin":
            return None
        lib = _librosa()
        if lib is None and self.cfg.backend == "librosa":
            raise MissingDependency("librosa is not installed.",
                                    'pip install ".[analysis]" in the project folder, or set analysis.backend: auto')
        return lib

    def analyze(self, path: Path, content_hash: str = "") -> Analysis:
        y = audio.decode(path)
        return self.analyze_samples(y, audio.SAMPLE_RATE, audio.loudness(path), content_hash)

    def analyze_samples(self, y: np.ndarray, sr: int, loud=(None, None, None), content_hash="") -> Analysis:
        if np.abs(y).max() < 1e-4:
            raise AnalysisError("The audio is silent.")
        lib = self._backend()
        duration = len(y) / sr
        f = dsp.features(y, sr)
        rough, confidence = dsp.tempo(f.onset, f.fps, self.cfg.min_bpm, self.cfg.max_bpm)
        chroma = f.chroma.mean(1)
        if lib and rough:
            _, frames = lib.beat.beat_track(onset_envelope=f.onset, sr=sr, hop_length=dsp.HOP, bpm=rough)
            tracked = np.asarray(frames) / f.fps
            chroma = lib.feature.chroma_cqt(y=y, sr=sr).mean(1)
        else:
            tracked = dsp.track_beats(f.onset, f.fps, rough)
        bpm, beats, steady = dsp.fit_grid(tracked, f.onset, f.fps, duration)
        if bpm <= 0:
            bpm, confidence = rough, 0.0
        confidence = round(confidence * (0.5 + 0.5 * steady), 3)
        downbeats = beats[dsp.downbeat_phase(beats, f)::4] if len(beats) else beats
        key, camelot, open_key, key_conf = keys.estimate(chroma)
        segments = self._segments(f, downbeats, duration)
        intro = segments[0].end if len(segments) > 1 and segments[0].label == "intro" else 0.0
        outro = segments[-1].start if len(segments) > 1 and segments[-1].label == "outro" else duration
        rms_db = 20 * np.log10(np.sqrt((y**2).mean()) + 1e-9)
        lufs = loud[0]
        level = np.clip(((lufs if lufs is not None else rms_db) + 24) / 18, 0, 1)
        bright = np.clip(np.average(f.centroid, weights=f.rms + 1e-9) / 4000, 0, 1)
        density = np.clip(f.onset.mean() / 0.15, 0, 1)
        pace = np.clip((bpm - 70) / 90, 0, 1)
        energy = 0.4 * level + 0.25 * density + 0.2 * bright + 0.15 * pace
        dance = confidence * 0.55 + 0.25 * steady + 0.2 * np.exp(-((bpm - 122) / 35) ** 2)
        valence = 0.45 * (not key.endswith("m")) + 0.3 * bright + 0.25 * pace
        return Analysis(
            content_hash=content_hash, backend="librosa" if lib else "builtin", duration=round(duration, 3),
            bpm=round(bpm, 2), bpm_confidence=confidence, beats=np.round(beats, 3).tolist(),
            downbeats=np.round(downbeats, 3).tolist(), key=key, camelot=camelot, open_key=open_key,
            key_confidence=key_conf, energy=round(float(energy), 3), danceability=round(float(np.clip(dance, 0, 1)), 3),
            valence=round(float(valence), 3), vocal_presence=round(self._vocals(f), 3), lufs=lufs,
            loudness_range=loud[1], true_peak=loud[2],
            dynamic_range=round(float(20 * np.log10(np.abs(y).max() + 1e-9) - rms_db), 2), intro_end=round(intro, 3),
            outro_start=round(outro, 3), segments=segments, cues=self._cues(beats, downbeats, segments, intro, outro),
            genre_tags=self.tag_model.predict(y, sr) if self.tag_model else [])

    @staticmethod
    def _vocals(f: dsp.Features) -> float:
        """Tonal midrange whose level moves at syllable rate (2-8 Hz)."""
        env = f.mid * f.rms
        if env.std() < 1e-9:
            return 0.0
        spec = np.abs(np.fft.rfft(env - env.mean())) ** 2
        rate = np.fft.rfftfreq(len(env), 1 / f.fps)
        syllabic = spec[(rate > 2) & (rate < 8)].sum() / (spec[rate > 0.2].sum() + 1e-12)
        tonal = 1 - np.clip(np.average(f.flatness, weights=f.rms + 1e-9) * 4, 0, 1)
        return float(np.clip(np.average(f.mid, weights=f.rms + 1e-9), 0, 1) * tonal * np.clip(syllabic * 2, 0, 1))

    @staticmethod
    def _segments(f: dsp.Features, downbeats: np.ndarray, duration: float) -> list[Segment]:
        """Split at bars where the level of the next four bars differs from the last four."""
        if len(downbeats) < 12:
            return [Segment(start=0, end=round(duration, 3), label="main", energy=1.0)]
        edges = np.append(downbeats, duration)
        idx = np.clip((edges * f.fps).astype(int), 0, len(f.rms))

        def bars(x):
            v = np.array([x[a:max(b, a + 1)].mean() if a < len(x) else 0.0 for a, b in zip(idx, idx[1:])])
            return v / (np.percentile(v, 90) + 1e-12)

        level = 0.5 * np.clip(bars(f.rms), 0, 1.2) + 0.5 * np.clip(np.sqrt(bars(f.low)), 0, 1.2)
        change = np.zeros(len(level))
        for i in range(2, len(level) - 1):
            change[i] = abs(level[i:i + 4].mean() - level[max(0, i - 4):i].mean())
        picked: list[int] = []
        for i in np.argsort(-change, kind="stable"):  # strongest first, at least four bars apart
            if change[i] <= 0.15:
                break
            if all(abs(i - p) >= 4 for p in picked):
                picked.append(int(i))
        cuts = [0, *sorted(picked), len(level)]
        out: list[Segment] = []
        for n, (a, b) in enumerate(zip(cuts, cuts[1:])):
            e = float(level[a:b].mean())
            previous = float(level[cuts[n - 1]:a].mean()) if n else 0.0
            if n == 0 and e < 0.75:
                label = "intro"
            elif n == len(cuts) - 2 and n > 0 and e < 0.75:
                label = "outro"
            elif e >= 0.75:
                label = "drop" if n and e - previous > 0.25 else "main"
            else:
                label = "breakdown" if e < previous else "build"
            out.append(Segment(start=0.0 if n == 0 else round(float(edges[a]), 3), end=round(float(edges[b]), 3),
                               label=label, energy=round(min(e, 1.0), 3)))
        return out

    @staticmethod
    def _cues(beats, downbeats, segments, intro, outro) -> list[CuePoint]:
        cues = []

        def add(t, kind, label):
            cues.append(CuePoint(time=round(float(t), 3), type=kind, label=label))

        if len(beats):
            add(beats[0], "first_beat", "First beat")
        if len(downbeats):
            add(downbeats[0], "first_downbeat", "First downbeat")
            add(downbeats[0], "mix_in", "Mix in")
            # Count 8-bar phrases from the first section change, which nearly always starts one.
            anchor = int(np.argmin(np.abs(downbeats - segments[1].start))) % 8 if len(segments) > 1 else 0
            for n, t in enumerate(downbeats[anchor or 8::8], 2):
                add(t, "phrase", f"Phrase {n}")
            # Without a distinct outro, leave 16 bars to mix out.
            end = segments[-1].end
            add(outro if outro < end else downbeats[max(0, len(downbeats) - 16)], "mix_out", "Mix out")
        for s in segments:
            if s.label == "drop":
                add(s.start, "drop", "Drop")
        return sorted(cues, key=lambda c: c.time)
