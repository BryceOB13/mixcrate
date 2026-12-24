"""Score how well a candidate recording matches wanted metadata."""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from rapidfuzz import fuzz

from .errors import AcquisitionUnavailable
from .models import TrackIntent

VERSION_WORDS = {"remix", "live", "acoustic", "instrumental", "acapella", "cover", "karaoke", "slowed", "sped",
                 "nightcore", "reverb", "demo", "bootleg", "edit", "mashup", "dub", "rework", "vip", "extended",
                 "clean", "fast", "bass", "boosted", "chopped", "slopped", "screwed", "parody", "flip", "432hz"}
# A different recording can carry the same title and artist. Five seconds allows codec padding and small
# upload differences without accepting a remix, an extra verse, a video intro or a shortened edit.
MAX_DURATION_DIFFERENCE = 5.0
_DROP = re.compile(r"[\(\[]\s*(original mix|remaster(ed)?( \d{4})?|\d{4} remaster(ed)?|album version|explicit|clean)\s*[\)\]]"
                   r"|\s+-\s+(\d{4} )?remaster(ed)?( \d{4})?$", re.I)
_FEAT = re.compile(r"\s*[\(\[]?\b(feat\.?|ft\.?|featuring)\s+([^)\]]+)[\)\]]?", re.I)
# YouTube uploads shout their marketing in the title; it is not part of the recording's name.
_NOISE = re.compile(r"\b(officiel|official|music video|video|videoclip|audio|lyrics?|visuali[sz]er|hd|hq|uhd|"
                    r"[48]k|mv|clip|premiere)\b", re.I)


@dataclass
class Score:
    total: float
    reason: str


@lru_cache(100_000)
def slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c)).replace("&", " and ")
    return re.sub(r"[^\w]+", " ", text).strip()


@lru_cache(100_000)
def clean_title(title: str) -> str:
    return slug(_FEAT.sub("", _NOISE.sub(" ", _DROP.sub("", title))))


def norm_isrc(v: str | None) -> str:
    """The bare code, or "" for a placeholder such as '-' or 'N/A', which names no recording."""
    code = re.sub(r"[^A-Z0-9]", "", (v or "").upper())
    return code if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}\d{7}", code) else ""


def artists_of(t: TrackIntent) -> tuple[str, ...]:
    return _artists((t.primary_artist, *t.all_artists), t.title)


@lru_cache(100_000)
def _artists(credits: tuple[str, ...], title: str) -> tuple[str, ...]:
    names = [*credits]
    if m := _FEAT.search(title):
        names.append(m[2])
    parts = [p for n in names for p in re.split(r",|;|&|\bx\b|\band\b|\bfeat\.?|\bft\.?|\bvs\.?", n, flags=re.I)]
    return tuple(s for s in dict.fromkeys(map(slug, [*names, *parts])) if s)


def score(want: TrackIntent, got: TrackIntent) -> Score:
    if (code := norm_isrc(want.isrc)) and code == norm_isrc(got.isrc):
        return Score(100, "ISRC match")
    a, b = clean_title(want.title), clean_title(got.title)
    title = fuzz.token_sort_ratio(a, b)
    # Titles alone are not identity, so an unknown artist can only reach the threshold on a strong match.
    unknown = "unknown artist" in (slug(want.primary_artist), slug(got.primary_artist))
    artist = 70.0 if unknown else max(fuzz.ratio(x, y) for x in artists_of(want) for y in artists_of(got))
    total, weight = title * 0.5 + artist * 0.35, 0.85
    notes = [f"title {title:.0f}", f"artist {artist:.0f}"]
    if want.album and got.album:
        album = fuzz.token_set_ratio(slug(want.album), slug(got.album))
        total, weight = total + album * 0.05, weight + 0.05
        notes.append(f"album {album:.0f}")
    diff = None
    if want.duration and got.duration:
        diff = abs(want.duration - got.duration)
        total, weight = total + 100 * math.exp(-0.1 * diff) * 0.10, weight + 0.10
        notes.append(f"duration off by {diff:.0f}s")
    total /= weight
    wanted_versions = set(slug(want.title).split())
    got_versions = set(slug(got.title).split())
    if words := (wanted_versions ^ got_versions) & VERSION_WORDS:
        total -= 25
        notes.append("version differs: " + ", ".join(sorted(words)))
    if set(re.findall(r"\d+", a)) != set(re.findall(r"\d+", b)):  # Part 1 is not Part 2
        total = min(total, 60)
        notes.append("numbers differ")
    if diff is not None and diff > MAX_DURATION_DIFFERENCE:
        total = min(total, 60)
        notes.append("duration exceeds the five-second identity limit")
    if artist < 60 or title < 60:
        total = min(total, 60)
    return Score(round(max(total, 0), 1), ", ".join(notes))


def best(want: TrackIntent, candidates: list, threshold: float, quality=lambda c: 0):
    """candidates expose .intent. Returns (candidate, Score) or None."""
    if threshold > 60:  # score() caps an unlike title at 60, so skip the rest of the work for those
        title, isrc = clean_title(want.title), norm_isrc(want.isrc)
        candidates = [c for c in candidates if fuzz.token_sort_ratio(title, clean_title(c.intent.title)) >= 60
                      or (isrc and isrc == norm_isrc(c.intent.isrc))]
    scored = [(c, score(want, c.intent)) for c in candidates]
    scored = [x for x in scored if x[1].total >= threshold]
    if not scored:
        return None
    top = max(s.total for _, s in scored)
    return max((x for x in scored if x[1].total >= top - 3), key=lambda x: (quality(x[0]), x[1].total))


def ranked(want: TrackIntent, hits: list[TrackIntent], threshold: float) -> list[TrackIntent]:
    """Candidates good enough to try, best first. Raises when none of them is."""
    scored = [(h, score(want, h)) for h in hits]
    scored = [(h, s) for h, s in scored if s.total >= threshold]
    if not scored:
        raise AcquisitionUnavailable(
            f"Nothing matched {want.label} well enough to download.",
            f"No candidate scored {threshold:.0f} or better. Find it by hand with "
            f'mixcrate search "{want.label}".')
    return [h for h, _ in sorted(scored, key=lambda hs: hs[1].total, reverse=True)]
