"""Read CSV, M3U, PLS and plain text setlists, and artist profile manifests."""
from __future__ import annotations

import codecs
import csv
import io
import json
import re
from itertools import islice
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from .errors import MixCrateError
from .models import TrackIntent

# Header names as playlist exports and DJ software write them, in lower case, and the field each one fills.
COLUMNS = {name: field for field, names in {
    "title": ("title", "track name", "name", "song", "track title", "song title", "song name", "track"),
    "artist": ("artist", "artist name"),
    "artists": ("artists", "artist name(s)"),
    "album": ("album", "album name", "release"),
    "duration": ("duration", "length"),
    "time": ("time",),
    "ms": ("duration (ms)", "track duration (ms)", "duration ms"),
    "isrc": ("isrc",),
    "url": ("url",),
    "uri": ("track uri", "spotify uri", "uri"),
}.items() for name in names}
EXPECTED = {".csv": "CSV needs 'artist' and 'title' columns, or a 'url' column.",
            ".pls": "A PLS playlist names its tracks File1, File2 and so on.",
            ".txt": "A text list has one 'Artist - Title' per line."}
# '1. ', '2) ' and '03 ' are numbering wherever they stand, and '12:30 ' or '[1:02:03] ' is a time in a mix.
MARKED = re.compile(r"(?:\d+[.)]|0\d*|\[?\d{1,2}(?::\d{2}){1,2}\]?)\s+(?:-\s+)?")
TIMED = re.compile(r"\[?\d{1,2}(?::\d{2}){1,2}\]?\s+(?:-\s+)?")
LINK = re.compile(r"(?:https?://|spotify:)\S+", re.I)
COUNTED = re.compile(r"(\d+)\s+(?:-\s+)?")


class ArtistProfile(BaseModel):
    artist_name: str = Field(min_length=1)
    spotify_artist_url: str | None = None
    soundcloud_user_url: str | None = None
    youtube_channel_url: str | None = None
    tags: list[str] = Field(default_factory=list)
    priority: int = 0

    @field_validator("tags", mode="before")
    @classmethod
    def _tags(cls, v):
        return [t.strip() for t in re.split(r"[;,]", v) if t.strip()] if isinstance(v, str) else v or []

    @property
    def urls(self) -> list[str]:
        return [u for u in (self.spotify_artist_url, self.soundcloud_user_url, self.youtube_channel_url) if u]


def _read(path: Path) -> str:
    try:
        raw = path.expanduser().read_bytes()
    except OSError as e:
        raise MixCrateError(f"Cannot read {path}: {e}") from e
    # A byte-order mark names the encoding. Without one it is UTF-8, or Windows-1252 from older software.
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = raw.decode("utf-16", "replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", "replace")
    if "\x00" in text:  # audio or other data under a list's name, or UTF-16 saved without its mark
        raise MixCrateError(f"Cannot read {path}: it is not a text file.", "Save it as UTF-8 text.")
    return re.sub(r"\r\n?", "\n", text)


def parse_profiles(text: str, suffix: str) -> list[ArtistProfile]:
    try:
        if suffix == ".csv":
            data = [{k: v for k, v in row.items() if k and v} for row in csv.DictReader(text.splitlines())]
        else:
            data = json.loads(text) if suffix == ".json" else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError) as e:
        raise MixCrateError(f"The profile file could not be parsed: {e}") from e
    if isinstance(data, dict):
        data = data.get("artists")
    if not isinstance(data, list) or not data:
        raise MixCrateError("No artists found in the profile file.", "See examples/profiles.yaml for the format.")
    out = []
    for n, row in enumerate(data, 1):
        try:
            out.append(ArtistProfile.model_validate(row))
        except ValidationError as e:
            x = e.errors()[0]
            raise MixCrateError(f"Artist #{n}: {'.'.join(map(str, x['loc']))}: {x['msg']}") from e
    return sorted(out, key=lambda p: -p.priority)


def load_profiles(path: Path) -> list[ArtistProfile]:
    return parse_profiles(_read(path), path.suffix.lower())


def read_setlist(path: Path) -> list[TrackIntent]:
    """Tracks listed in a .csv, .pls or .txt file, numbered in file order. Any other file is read as M3U."""
    text, kind, base = _read(path), path.suffix.lower(), path.expanduser().parent
    if kind == ".csv":
        rows = _csv(text)
    elif kind == ".txt":
        rows = _txt(text)
    else:
        rows = _pls(text, base) if kind == ".pls" else _m3u(text, base)
    if not rows:
        raise MixCrateError(f"{path} contains no tracks.", _expected(kind, text))
    return rows


def _expected(kind: str, text: str) -> str:
    """What a setlist of this kind holds. For a CSV, the columns that were found come first."""
    hint = EXPECTED.get(kind, "An M3U playlist has one file or link per line.")
    seen = _cells(text)[:1] if kind == ".csv" else []
    if not seen:
        return hint
    if {"title", "url", "uri"} & set(_fields(seen[0])):
        hint = "No row under them has a title or a url."
    names = [c[:40] for c in seen[0] if c]
    more = f" and {len(names) - 12} more" if len(names) > 12 else ""
    return f"Columns found: {', '.join(names[:12])}{more}. {hint}"


def _delimiter(text: str) -> str:
    """Comma, semicolon or tab: the one that gives the first rows the same number of cells, and the most."""
    def shape(d: str) -> tuple[bool, int]:
        widths = [len(r) for r in islice(csv.reader(io.StringIO(text), delimiter=d), 20) if r]
        return len(set(widths)) == 1 and widths[0] > 1, widths[0] if widths else 0

    return max(",;\t", key=shape)


def _cells(text: str) -> list[list[str]]:
    """Rows of comma, semicolon or tab separated text, blank ones left out. A quoted cell may span lines."""
    # A first line 'sep=;' tells a spreadsheet which separator the file uses. It is not a row.
    if told := re.match(r"sep=([,;\t|])\n", text, re.I):
        text = text[told.end():]
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=told[1] if told else _delimiter(text)))
    except csv.Error as e:
        raise MixCrateError(f"That setlist could not be read as a table: {e}",
                            "Look for a quote mark that is never closed.") from e
    return [cells for r in rows if any(cells := [" ".join(c.split()) for c in r])]


def _fields(header: list[str]) -> list[str]:
    """The field each header cell fills, or '' for a column that is not read."""
    names = [" ".join(c.replace("_", " ").split()).lower() for c in header]
    # Two columns can fill one field, such as 'Name' beside 'Title': the name listed first in COLUMNS is read.
    first: dict[str, str] = {}
    for name in sorted(set(names) & COLUMNS.keys(), key=list(COLUMNS).index):
        first.setdefault(COLUMNS[name], name)
    return [COLUMNS[n] if first.get(COLUMNS.get(n, "")) == n else "" for n in names]


def _seconds(raw: str, scale: float = 1) -> float | None:
    """'3:45', '1:02:03' or a plain number of seconds (milliseconds with scale 0.001) -> seconds."""
    if re.fullmatch(r"\d+(:\d{1,2}){1,2}(\.\d+)?", raw):
        total = 0.0
        for part in raw.split(":"):
            total = total * 60 + float(part)
    elif re.fullmatch(r"\d+([.,]\d+)?", raw):
        total = float(raw.replace(",", ".")) * scale
    else:
        return None
    return total or None


def _duration(r: dict[str, str]) -> float | None:
    """A row's length in seconds, from a milliseconds column or from one that holds seconds or m:ss."""
    if secs := _seconds(r.get("ms", ""), 0.001):
        return secs
    raw = r.get("duration") or r.get("time", "")
    secs = _seconds(raw)
    # No track runs eight hours, so a plain number that large in a column with no unit is milliseconds.
    return secs / 1000 if secs and secs >= 30000 and ":" not in raw else secs


def _artists(raw: str, commas: bool = False) -> list[str]:
    """Names in one cell, split on ';'. With commas, a cell that has no ';' is split on ', ': that is for
    a column that holds a list of names. Any other cell is one name, which can have a comma in it."""
    if ";" in raw or not commas:
        parts = raw.split(";")
    else:  # 'Name, The' is one name, the way a music library sorts it
        parts = [raw] if raw.lower().endswith(", the") else raw.split(", ")
    return list(dict.fromkeys(p.strip() for p in parts if p.strip()))


def _csv(text: str) -> list[TrackIntent]:
    rows = _cells(text)
    if not rows:
        return []
    fields = _fields(rows[0])
    listed = {"title", "url", "uri"} & set(fields)
    # A two-column file with no header row is artist, title. One column name beside another word is a
    # header when it comes first, or is 'title' or a link column, as in 'Title,Notes' and 'Notes,URL'.
    # In second place any other name can be the title of the first track, such as 'Time' or 'Name'.
    if len(fields) == 2 and not all(fields) and not (
            fields[0] in listed or fields[1] in ("url", "uri") or rows[0][1].lower() == "title"):
        fields = ["artist", "title"]
    elif listed:
        rows = rows[1:]
    else:
        return []
    # A 'Time' column that only counts up or down holds times of day or places in a mix, not track lengths.
    if "time" in fields:
        at = fields.index("time")
        clock = [secs for row in rows if at < len(row) and (secs := _seconds(row[at]))]
        if len(set(clock)) > 2 and clock in (sorted(clock), sorted(clock, reverse=True)):
            fields[at] = ""
    # A column that holds a list of names parts them with ';' or with ', '. One ';' in it says which, so
    # a name with a comma in it stays whole in a file that uses ';'.
    commas = not any(";" in cell for row in rows for field, cell in zip(fields, row) if field == "artists")
    out = []
    for row in rows:
        r: dict[str, str] = {}
        for field, cell in zip(fields, row):
            if field and cell:
                r.setdefault(field, cell)
        title, uri = r.get("title", ""), r.get("uri", "")
        # A row with a title keeps its streaming id as a reference. One without is looked up by it.
        url = r.get("url", "") or ("" if title else uri)
        if url or title:
            named = _artists(r.get("artist", "")) or _artists(r.get("artists", ""), commas)
            artists = named or ["Unknown Artist"]
            guessed = [f for f, read in (("title", title), ("primary_artist", named)) if not read]
            out.append(TrackIntent(source_platform="setlist", source_url=url, platform_id=uri,
                                   title=title or url, primary_artist=artists[0], all_artists=artists,
                                   album=r.get("album") or None, isrc=r.get("isrc") or None,
                                   duration=_duration(r), order=len(out) + 1, guessed=guessed))
    return out


def _names(raw: str) -> tuple[str, str]:
    """'Artist - Title' -> (artist, title)."""
    from .providers.base import split_title  # imported here because the providers package imports this module

    return split_title(raw, "Unknown Artist")


def _file_path(address: str) -> str:
    """'file:///music/a%20b.mp3' or 'file://localhost/music/a%20b.mp3' -> '/music/a b.mp3'."""
    rest = unquote(address[len("file:"):])
    if rest.startswith("//"):
        host, slash, path = rest[2:].partition("/")
        if host.lower() in ("", "localhost"):
            rest = slash + path
    # 'file:///C:/music/a.mp3' is a Windows path with slashes in front of the drive letter.
    return rest.lstrip("/") if re.match(r"/+[A-Za-z]:[\\/]", rest) else rest


def _location(ref: str, base: Path) -> str:
    """Where a playlist entry points: a link as written, a file:// address as its path, a relative path
    under the playlist's folder."""
    if ref.startswith(("http://", "https://")):
        return ref
    if ref.lower().startswith("file:"):
        ref = _file_path(ref)
    # C:\music\a.mp3 or \\server\share\a.mp3 is already a full path, on the machine that wrote the playlist.
    if re.match(r"[A-Za-z]:[\\/]|\\\\", ref):
        return ref
    return str((base / ref).resolve())


def _stem(where: str) -> str:
    """The file name a location ends in, without folders or extension, for either kind of slash."""
    if where.startswith(("http://", "https://")):
        where = unquote(urlsplit(where).path)
    return PureWindowsPath(where).stem.replace("_", " ")


def _entry(ref: str, base: Path, info: str, secs: float | None, order: int) -> TrackIntent:
    """One playlist entry, named by its title text, or by its file name when it has none."""
    where = _location(ref, base)
    artist, title = _names(info or _stem(where) or where)
    guessed = [] if info else ["title"]
    if not info or artist == "Unknown Artist":
        guessed.append("primary_artist")
    return TrackIntent(source_platform="setlist", title=title, primary_artist=artist, all_artists=[artist],
                       source_url=where, duration=secs if secs and secs > 0 else None, order=order,
                       guessed=guessed)


def _m3u(text: str, base: Path) -> list[TrackIntent]:
    if re.search(r"^\s*#EXT-X-", text, re.M):
        raise MixCrateError("That playlist describes a stream (HLS), not a list of tracks.",
                            "Use a playlist that has one file or link per track.")
    out, info, secs = [], "", None
    for line in map(str.strip, text.splitlines()):
        if m := re.match(r"#EXTINF:\s*(-?\d+(?:\.\d+)?)[^,]*,(.*)", line):
            secs, info = float(m[1]), m[2].strip()
        elif line and not line.startswith("#"):
            out.append(_entry(line, base, info, secs, len(out) + 1))
            info, secs = "", None
    return out


def _pls(text: str, base: Path) -> list[TrackIntent]:
    """The FileN, TitleN and LengthN lines of a .pls playlist, in the order of N."""
    entries: dict[int, dict[str, str]] = {}
    for line in text.splitlines():
        if m := re.match(r"\s*(file|title|length)(\d+)\s*=(.*)", line, re.I):
            entries.setdefault(int(m[2]), {})[m[1].lower()] = m[3].strip()
    out = []
    for _, e in sorted(entries.items()):
        if e.get("file"):
            secs = _seconds(e.get("length", ""))
            out.append(_entry(e["file"], base, e.get("title", ""), secs, len(out) + 1))
    return out


def _txt(text: str) -> list[TrackIntent]:
    """One 'Artist - Title' per line. Blank lines and lines that start with # are skipped."""
    head = next((s for s in text.splitlines() if s.strip()), "")
    # DJ software and music players export a playlist as tab separated columns under a .txt name.
    columns = set(_fields(head.split("\t"))) - {""}
    if "title" in columns and len(columns) > 1:
        return _csv(text)
    lines = [s for s in map(str.strip, text.splitlines()) if s and not s.startswith("#")]
    # A bare number is numbering only when every line has one, counting up from 1: a name can start with one.
    numbers = [int(m[1]) for m in map(COUNTED.match, lines) if m]
    counted = len(lines) > 1 and numbers == list(range(1, len(lines) + 1))
    out = []
    for line in lines:
        if m := (COUNTED if counted else MARKED).match(line):
            line = line[m.end():]
        if m := TIMED.match(line):  # '1. [00:00] Artist - Title' has both a number and a time
            line = line[m.end():]
        if m := LINK.match(line):
            out.append(TrackIntent(source_platform="setlist", source_url=m[0], title=m[0],
                                   primary_artist="Unknown Artist", all_artists=["Unknown Artist"],
                                   order=len(out) + 1, guessed=["title", "primary_artist"]))
            continue
        artist, title = _names(line)
        if title:
            out.append(TrackIntent(source_platform="setlist", title=title, primary_artist=artist,
                                   all_artists=[artist], order=len(out) + 1,
                                   guessed=["primary_artist"] if artist == "Unknown Artist" else []))
    return out
