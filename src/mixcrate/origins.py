"""How, when and where each track arrived, and the spreadsheet that lists it all."""
from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path

from .models import LibraryTrack, Origin, Resolved, TrackIntent

CATALOG = "MixCrate library.csv"
HOW = {"downloaded": "Downloaded", "imported": "Copied from this computer", "indexed": "Found in a folder"}
SOURCES = {"spotify": "Spotify", "soundcloud": "SoundCloud", "youtube": "YouTube", "deezer": "Deezer",
           "internetarchive": "Internet Archive", "direct": "Web page", "setlist": "Setlist", "upload": "This computer",
           "local": "This computer"}


def stamp(when: datetime | None = None) -> str:
    return (when or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now(i: TrackIntent, how: str, listing: Resolved | None = None, original: Path | None = None) -> Origin:
    """The record for a track that is being added at this moment."""
    grouped = listing and listing.kind not in ("track", "search")
    link = i.source_url if i.source_url.startswith(("http://", "https://")) else ""
    return Origin(added=stamp(), how=how, source=i.source_platform, link=link,
                  list=listing.title if grouped else "", list_link=listing.url if grouped else "",
                  original=str(original) if original else "", wanted=i.duration)


def of(t: LibraryTrack) -> Origin:
    """A track's record. One added before records were kept gets the date of its file."""
    if t.origin:
        return t.origin
    try:
        st = Path(t.path).stat()
        added = stamp(datetime.fromtimestamp(getattr(st, "st_birthtime", st.st_mtime), timezone.utc))
    except OSError:
        added = ""
    return now(t.intent, "").model_copy(update={"added": added, "wanted": None})


def source_name(platform: str) -> str:
    return SOURCES.get(platform, platform.replace("_", " ").title())


def _minutes(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else ""


def _cell(value) -> str:
    text = "" if value is None else str(value)
    # A spreadsheet runs a cell that starts like a formula, and titles come from anywhere.
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def catalog(root: Path, tracks: Iterable[LibraryTrack], lists: Mapping[int, list[str]]) -> bytes:
    """Every track as one row of a CSV file. `lists` holds the playlists each track is in."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Title", "Artist", "Album", "BPM", "Key", "Energy", "Length", "Length at source", "Genre", "Tags", "Quality", "Added", "How",
                "Source", "Link", "Came with", "Playlists", "Original file", "ISRC", "File"])
    for t in tracks:
        i, a, o, path = t.intent, t.analysis, of(t), Path(t.path)
        seconds = round(i.duration or (a.duration if a else 0) or 0)
        w.writerow(map(_cell, (
            i.title, ", ".join(i.all_artists) or i.primary_artist, i.album, a and f"{a.bpm:.1f}", a and a.camelot,
            a and f"{a.energy:.2f}", _minutes(seconds), _minutes(round(o.wanted or 0)), i.genre, ", ".join(i.tags),
            t.quality, o.added.replace("T", " ").rstrip("Z") + " UTC" if o.added else "", HOW.get(o.how, ""),
            source_name(o.source), o.link, o.list, ", ".join(lists.get(t.id, [])), o.original, i.isrc,
            path.relative_to(root) if path.is_relative_to(root) else path)))
    return out.getvalue().encode("utf-8-sig")  # the mark tells Excel the file is UTF-8
