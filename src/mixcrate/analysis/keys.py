"""Key estimation and Camelot / Open Key notation."""
from __future__ import annotations

import numpy as np

NOTES = ["C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def notation(tonic: int, minor: bool) -> tuple[str, str, str]:
    """(musical, Camelot, Open Key)"""
    major = (tonic + 3) % 12 if minor else tonic  # relative major shares the wheel position
    fifths = major * 7 % 12
    return (NOTES[tonic] + ("m" if minor else ""), f"{(fifths + 7) % 12 + 1}{'A' if minor else 'B'}",
            f"{fifths + 1}{'m' if minor else 'd'}")


def estimate(chroma: np.ndarray) -> tuple[str, str, str, float]:
    if chroma.std() < 1e-9:
        return *notation(0, False), 0.0
    scores = [(float(np.corrcoef(chroma, np.roll(p, k))[0, 1]), k, minor)
              for minor, p in ((False, _MAJOR), (True, _MINOR)) for k in range(12)]
    scores.sort(reverse=True)
    confidence = min(1.0, max(0.0, scores[0][0]) * 0.5 + (scores[0][0] - scores[1][0]) * 2)
    return *notation(scores[0][1], scores[0][2]), round(confidence, 3)


def camelot_distance(a: str, b: str) -> int:
    """Steps around the wheel, plus one for changing between A and B."""
    x, y = int(a[:-1]), int(b[:-1])
    d = abs(x - y)
    return min(d, 12 - d) + (a[-1] != b[-1])


def compatible(a: str, b: str) -> bool:
    return camelot_distance(a, b) <= 1
