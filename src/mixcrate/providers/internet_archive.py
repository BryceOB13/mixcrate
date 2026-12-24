"""Internet Archive items, collections and searches: netlabels, live recordings and archives."""
from __future__ import annotations

import re
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, quote, unquote, urlsplit

from pydantic import ValidationError

from ..errors import AcquisitionUnavailable, ProviderError
from ..http import Http
from ..models import Format, Resolved, TrackIntent
from .base import AUDIO_EXTS, LOSSLESS, Extractor, split_title

SEARCH = "https://archive.org/services/search/v1/scrape"
AUDIO_ITEMS = "mediatype:(audio OR etree)"  # studio releases and concert recordings
ITEM_CAP = 100  # items read from one collection or search, each of them a request of its own
GIVE_UP = 3  # items in a row that fail to load before the rest are left alone
KEEP_ITEMS = ITEM_CAP + 20  # items whose file list is kept while their tracks are pulled
JUST_READ = 300  # seconds an answer stands for a link read again, as when it is shown and then pulled
COVER_MAX = 10 * 1024 * 1024  # bytes; a larger picture is passed over
LENGTHS_AGREE = 2.0  # seconds that two uploads of one recording may differ by
IMAGES = {"jpg", "jpeg", "png"}
PACKED = {"zip", "rar", "7z", "tar", "tgz"}
UNKNOWN = "Unknown Artist"
MEMBER = "That link is an Internet Archive member page, which lists everything one member uploaded."
MEMBER_HINT = ("Paste the link of one of the uploads (archive.org/details/<name>), a collection link, "
               "or a search link (archive.org/search?query=<words>).")
# The parts of a file entry that are read here. The rest is not kept.
KEPT = ("name", "source", "original", "format", "title", "artist", "creator", "album", "track", "length",
        "size", "bitrate", "genre", "private")
# What reading a list raises when it came back in a new shape.
SHAPE = (AttributeError, KeyError, TypeError)
# '_64kb' and '_vbr' at the end of a name mark a smaller copy of the same recording.
COPY = re.compile(r"(?:_(?:\d{2,3}kb?|vbr))+$", re.I)
# Pictures the Archive draws itself, told by their name or by the format they are listed under.
DRAWN = re.compile(r"(?:^|/)__ia_thumb\.|_thumb\.\w+$|_spectrogram\.\w+$", re.I)
DRAWN_FORMATS = {"Item Tile", "JPEG Thumb", "Thumbnail", "Spectrogram"}
# What uploaders call the scans of a sleeve: its face, and the sides that are not the cover.
FRONT = re.compile(r"front|cover|folder|artwork", re.I)
OTHER_SIDE = re.compile(r"back|rear|inside|inlay|tray|thumb", re.I)
# 'd2t03' in a concert file name is disc 2, track 3. 'CD2' or 'disc 2' names the disc alone.
DISC_TRACK = re.compile(r"(?<![a-z])d(\d{1,2})[\s._-]?t(\d{1,3})(?!\d)", re.I)
DISC = re.compile(r"(?<![a-z])(?:cd|dis[ck])[\s._-]*(\d{1,2})(?!\d)", re.I)
# A label's catalogue tag in front of an item title: '[xy012] ' always, 'xy012 - ' when another dash follows.
TAG = re.compile(r"^\s*(?:\[[^\]]{1,24}\]\s*(?:[-\u2013\u2014:]\s*)?"
                 r"|(?=\S*\d\d)\w+(?:[.-]\w+)?\s+[-\u2013\u2014]\s+(?=.*\s[-\u2013\u2014]\s))")
CATALOGUE = re.compile(r"[\[(]?(?=\S*\d\d)\w+(?:[.-]\w+)?[\])]?")
VARIOUS = re.compile(r"various(?:\s+artists?)?|v\.?\s?/?\s?a\.?", re.I)
# The number in front of '03 Song', '03. Song' and '03 - Song'.
NUMBERED = re.compile(r"(\d{1,3})(?:\s*\.\s+|\s*[-\u2013\u2014]\s+|\s+)(?=\S)")
# What joins the parts of a file name: spaces, dots, underscores and dashes of any length.
JOIN = r"[\s._\u2013\u2014-]+"


def _text(v) -> str | None:
    """One clean string from a field that may be missing, a number, or a list when the field repeats."""
    if isinstance(v, list):
        v = next((x for x in v if _text(x)), None)
    return str(v).strip() or None if isinstance(v, (str, int, float)) else None


def _texts(v) -> list[str]:
    """Every value of a field that may repeat."""
    return [t for x in (v if isinstance(v, list) else [v]) if (t := _text(x))]


def _true(v) -> bool:
    return (_text(v) or "").lower() == "true"


def _seconds(v) -> float | None:
    """'3:25' or '205.49' as seconds."""
    try:
        total = 0.0
        for part in (_text(v) or "").split(":"):
            total = total * 60 + float(part)
    except ValueError:
        return None
    return total if 0 < total < 360000 else None


def _int(v) -> int | None:
    m = re.match(r"\d{1,15}", _text(v) or "")
    return int(m[0]) if m else None


def _track(v) -> int | None:
    """A track number from '3', '03' or '3/12'. Zero and longer numbers say nothing."""
    n = _int(v)
    return n if n and n < 1000 else None


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower()


def _date(*values) -> str | None:
    """YYYY, YYYY-MM or YYYY-MM-DD from the first value that holds a year a recording can have."""
    for v in values:
        m = re.search(r"(?<!\d)(\d{4})(?!\d)(?:-(\d{1,2})(?:-(\d{1,2}))?)?", _text(v) or "")
        if not m or not 1860 <= int(m[1]) <= date.today().year + 1:
            continue
        found = m[1]
        for part, top in ((m[2], 12), (m[3], 31)):
            if not part or not 1 <= int(part) <= top:
                break
            found += f"-{int(part):02d}"
        return found
    return None


def _from_title(title: str) -> tuple[str, str] | None:
    """(artist, album) from an item title such as '[xy012] Artist - Album'. None when it names no artist."""
    artist, album = split_title(TAG.sub("", title, count=1), "")
    return None if artist == UNKNOWN or not album or CATALOGUE.fullmatch(artist) else (artist, album)


def _lead(words: str) -> str:
    """A pattern for a name at the start of a file name, however its words are joined there."""
    return r"[\W_]*".join(map(re.escape, re.findall(r"[^\W_]+", words))) + JOIN + r"(?=\S)"


def _from_name(stem: str, item: str, artist: str | None, tracks: int) -> tuple[str, int | None]:
    """A title and a track number from a file name such as 'item-Artist-03-Some_Song'."""
    spaced = bool(re.search(r"\s", stem))
    text, number = " ".join(COPY.sub("", stem).replace("_", " ").split()), None
    for lead in (item, artist):
        if lead and re.search(r"[^\W_]", lead) and (m := re.match(_lead(lead), text, re.I)):
            text = text[m.end():]
        m = re.match(rf"(\d{{1,3}})(?:{JOIN}|(?=[A-Z][a-z]))(?=\S)", text)
        # '07' is a position. A bare '7' is one only when the item has that many tracks.
        if m and number is None and (m[1][0] == "0" or 0 < int(m[1]) <= tracks):
            text, number = text[m.end():], int(m[1]) or None
    if not spaced:  # 'some-song' uses dashes for spaces, 'Some Song - Live' does not
        text = text.replace("-", " ")
    return " ".join(text.split()).strip(" -_\u2013\u2014") or stem, number


def _plain(title: str, numbers: set[int | None]) -> str:
    """'03 - Song' is 'Song' on track 3. Any other number in front is part of the name."""
    m = NUMBERED.match(title)
    return title[m.end():] if m and int(m[1]) in numbers else title


def _audio(data: dict) -> list[dict]:
    """The public audio files of an item."""
    return [f for f in data["files"] if _ext(f["name"]) in AUDIO_EXTS and not _true(f.get("private"))]


def _slot(name: str) -> tuple[str, str]:
    """Folder and bare name. Uploads of one recording in several formats share both."""
    folder, _, base = name.rpartition("/")
    return folder.casefold(), COPY.sub("", base.rsplit(".", 1)[0]).casefold()


def _rank(name: str) -> tuple:
    """Puts first the upload a recording is named after: lossless, then full size, then FLAC."""
    return _ext(name) not in LOSSLESS, bool(COPY.search(name.rsplit(".", 1)[0])), _ext(name) != "flac", name


def _length(files: list[dict]) -> float | None:
    """How long a recording runs, from the first of its files that says."""
    return next((s for f in files if (s := _seconds(f.get("length")))), None)


def _agree(a: float | None, b: float | None) -> bool:
    return a is None or b is None or abs(a - b) <= LENGTHS_AGREE


def _formats(item: str, files: list[dict]) -> list[Format]:
    """What can be fetched for one recording. A lossy copy made from a lossy upload is left out: a copy
    of a copy never sounds better than its source. A FLAC made from a WAV upload stays."""
    lossy = {f["name"] for f in files
             if _ext(f["name"]) not in LOSSLESS and _text(f.get("source")) == "original"}
    formats = []
    for f in files:
        ext, size, secs = _ext(f["name"]), _int(f.get("size")), _seconds(f.get("length"))
        made = _text(f.get("source")) == "derivative"
        if ext not in LOSSLESS and made and _text(f.get("original")) in lossy:
            continue
        # The file's own bitrate where the Archive lists one, else what size and length work out to.
        rate = _int(f.get("bitrate")) or (int(size * 8 / secs / 1000) if size and secs else None)
        formats.append(Format(url=f"https://archive.org/download/{item}/{quote(f['name'])}", ext=ext,
                              codec=_text(f.get("format")) or "", size=size, lossless=ext in LOSSLESS,
                              bitrate=rate))
    return formats


def _face(f: dict) -> tuple:
    """Ranks an item's pictures: one named as the front or cover, then one named as no other side, and
    the largest of those."""
    base = f["name"].rpartition("/")[2]
    other = bool(OTHER_SIDE.search(base))
    return bool(FRONT.search(base)) and not other, not other, _int(f.get("size")) or 0


def _cover(item: str, data: dict) -> str:
    """Where an item's picture is: the best of the images its uploader added, else the Archive's
    thumbnail."""
    own = [f for f in data["files"] if _ext(f["name"]) in IMAGES and _text(f.get("source")) == "original"
           and not _true(f.get("private")) and not DRAWN.search(f["name"])
           and _text(f.get("format")) not in DRAWN_FORMATS and (_int(f.get("size")) or 0) <= COVER_MAX]
    if not own:
        return f"https://archive.org/services/img/{item}"
    return f"https://archive.org/download/{item}/{quote(max(own, key=_face)['name'])}"


def _some(names: list[str], most: int) -> str:
    """The first few of a list of names, and how many more there are."""
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _empty(data: dict) -> str:
    """What to say about an item with no audio to read: what it holds instead."""
    packed = [f["name"] for f in data["files"]
              if _ext(f["name"]) in PACKED and _text(f.get("source")) == "original"]
    if packed:
        return (f"That Internet Archive item holds {len(packed)} packed file{'s' * (len(packed) > 1)} "
                f"({_some(packed, 3)}) and no audio files beside {'them' if len(packed) > 1 else 'it'}.")
    kind = _text(data["metadata"].get("mediatype"))
    told = f" Its media type is {kind}." if kind and kind not in {"audio", "etree"} else ""
    return "That Internet Archive item has no public audio files." + told


@dataclass
class _Recording:
    """One recording of an item: the upload it is named after, its files, and where it sits."""
    name: str
    files: list[dict]
    title: str = ""
    named: bool = False  # the title was made from the file name
    listed: int | None = None  # the track number on the file's own entry
    track: int | None = None
    disc: int = 0

    def all(self, key: str) -> list[str]:
        """Every value of a field, from the first of the files that has one."""
        return next((v for f in self.files if (v := _texts(f.get(key)))), [])

    def one(self, key: str) -> str | None:
        return next(iter(self.all(key)), None)

    @property
    def artists(self) -> list[str]:
        return self.all("artist") or self.all("creator")

    @property
    def folder(self) -> str:
        return self.name.rpartition("/")[0]


def _release(item: str, md: dict, rows: list[_Recording]) -> tuple[str, str, set[str]]:
    """Album and album artist of an item, and which of the two are guesses.

    The artist is the item's creator. Without one it is the artist every file names, then the one the item
    title starts with. The album is the one every file names, else the item title.
    """
    title, creator = _text(md.get("title")) or item, _text(md.get("creator"))
    named = {r.artists[0].casefold() for r in rows if r.artists}
    agreed = rows[0].artists[0] if len(named) == 1 and all(r.artists for r in rows) else None
    guess = None if creator else _from_title(title)
    if guess and agreed and guess[0].casefold() != agreed.casefold():
        guess = None  # the files name someone else, and they are the ones that know
    albums = {a.casefold() for r in rows if (a := r.one("album"))}
    if len(albums) == 1 and all(r.one("album") for r in rows):
        album, guessed = rows[0].one("album"), set()
    else:
        album, guessed = (guess[1], {"album"}) if guess else (title, set())
    if creator or agreed:
        return album, creator or agreed, guessed
    return album, guess[0] if guess else UNKNOWN, guessed | {"album_artist"}


def _place(rows: list[_Recording]) -> None:
    """Give each recording its disc and its number on that disc, then put them in playing order."""
    for r in rows:
        both, disc = DISC_TRACK.search(r.name), DISC.search(r.name)
        if both:
            r.disc, r.track = int(both[1]), _track(both[2]) or r.track
        elif disc:
            r.disc = int(disc[1])
    folders = sorted({r.folder for r in rows})
    numbered = {(r.folder, r.track) for r in rows if r.track}
    if not any(r.disc for r in rows) and len({n for _, n in numbered}) < len(numbered):
        for r in rows:  # the numbers start again in each folder, so each folder is a disc
            r.disc = folders.index(r.folder) + 1
    for r in rows:
        r.disc = r.disc or 1
    rows.sort(key=lambda r: (r.disc, r.track or 999, r.name))


def _kind(by: str, rows: list[_Recording]) -> str:
    """single, album or compilation. A compilation has a 'various artists' creator, or most of its tracks
    name an artist other than the creator and they do not all name the same one."""
    if len(rows) == 1:
        return "single"
    mine = by.casefold()
    # 'Creator feat. Someone' is still the creator's own track.
    others = [a for r in rows if r.artists and mine not in (a := r.artists[0].casefold()) and a not in mine]
    if VARIOUS.fullmatch(by) or (len(others) * 2 > len(rows) and len(set(others)) > 1):
        return "compilation"
    return "album"


class InternetArchiveProvider(Extractor):
    name: ClassVar[str] = "internet_archive"
    # An item, collection or member page, with or without a file part, or a search.
    _VALID_URL = (r"https?://(?:www\.)?archive\.org/(?:(?:details|download|embed)/(?P<id>@?[\w.-]+)"
                  r"|search(?:\.php)?/?\?)")

    def __init__(self, http: Http):
        super().__init__(http)
        self._items: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._lock = threading.Lock()

    def _item(self, item: str, link: bool = False) -> dict:
        """An item's metadata and files. Reading a link asks the Archive unless it answered moments ago,
        and the tracks pulled from that link share the answer, so an item costs one request however many
        tracks it holds."""
        with self._lock:  # held while asking, so tracks that start together wait for one answer
            kept = self._items.get(item)
            if kept is None or (link and time.monotonic() - kept[0] > JUST_READ):
                kept = self._items[item] = (time.monotonic(), self._load(item))
            self._items.move_to_end(item)
            while len(self._items) > KEEP_ITEMS:
                self._items.popitem(last=False)
            return kept[1]

    def _load(self, item: str) -> dict:
        data = self._download_json(f"https://archive.org/metadata/{item}")
        md = data.get("metadata") if isinstance(data, dict) else None
        if not md or not isinstance(md, dict):
            raise ProviderError(f"Internet Archive has no item called {item}.")
        files = data["files"] if isinstance(data.get("files"), list) else []
        return {"metadata": md, "files": [{k: f[k] for k in KEPT if k in f} | {"name": name} for f in files
                                          if isinstance(f, dict) and (name := _text(f.get("name")))]}

    @staticmethod
    def _groups(data: dict) -> dict[str, list[dict]]:
        """Each recording with every file that carries it, under the name of its best upload.

        A copy the Archive made points at its source. Uploads of one recording in several formats share a
        folder and a name, and run for the same time.
        """
        pointed: dict[str, list[dict]] = {}
        for f in _audio(data):
            source = _text(f.get("original")) if _text(f.get("source")) == "derivative" else None
            pointed.setdefault(source or f["name"], []).append(f)
        groups: dict[str, list[dict]] = {}
        slots: dict[tuple[str, str], list[str]] = {}
        for name in sorted(pointed, key=_rank):
            files = sorted(pointed[name], key=lambda f: f["name"] != name)
            twins = slots.setdefault(_slot(name), [])
            same = next((k for k in twins if _agree(_length(groups[k]), _length(files))), None)
            if same is None:
                twins.append(name)
                groups[name] = files
            else:
                groups[same] += files
        return groups

    def _real_extract(self, url: str) -> Resolved:
        try:
            return self._read(url)
        except ValidationError as e:  # a field in a shape no item has shown before
            raise ProviderError("The Internet Archive described that link in a way that could not be "
                                "read.") from e

    def _read(self, url: str) -> Resolved:
        link, item = urlsplit(url), self._match_id(url)
        if item is None:
            return self._search(url, " ".join(parse_qs(link.query).get("query", [])).strip())
        if item.startswith("@"):
            raise ProviderError(MEMBER, MEMBER_HINT)
        data = self._item(item, link=True)
        md, page = data["metadata"], f"https://archive.org/details/{item}"
        kind, title = _text(md.get("mediatype")), _text(md.get("title")) or item
        if kind == "account":
            raise ProviderError(MEMBER, MEMBER_HINT)
        if kind == "collection":
            return self._listing(f"collection:{item} AND {AUDIO_ITEMS}",
                                 f"internet_archive:collection:{item}", title, page)
        intents = self._tracks(item, data)
        parts = link.path.split("/", 3)
        wanted = unquote(parts[3]).strip("/") if len(parts) > 3 else ""
        if _ext(wanted) in AUDIO_EXTS:  # a link to one file is that one track
            return self._single(item, wanted, data, intents)
        return Resolved(kind="album", key=f"internet_archive:item:{item}", title=title, url=page,
                        intents=intents)

    def _tracks(self, item: str, data: dict) -> list[TrackIntent]:
        """One intent per recording of an item, in disc and track order."""
        md = data["metadata"]
        if _true(md.get("access-restricted-item")):
            raise AcquisitionUnavailable("This Internet Archive item has no public files.")
        rows = [_Recording(name, files) for name, files in self._groups(data).items()]
        if not rows:
            raise ProviderError(_empty(data))
        album, by, guessed = _release(item, md, rows)
        for r in rows:
            r.title, r.listed = r.one("title") or "", _track(r.one("track"))
            r.track = r.listed
            if not r.title:  # the file's entry has no title, so its name has to do
                artist = (r.artists or [by])[0]
                r.title, number = _from_name(Path(r.name).stem, item, None if artist == UNKNOWN else artist,
                                             len(rows))
                r.named, r.track = True, r.listed or number
        _place(rows)
        kind, cover, released = _kind(by, rows), _cover(item, data), _date(md.get("date"), md.get("year"))
        intents: list[TrackIntent] = []
        spot: Counter = Counter()
        for n, r in enumerate(rows, 1):
            spot[r.disc] += 1
            number, artists = r.track or spot[r.disc], r.artists or [by]
            # Fields the file's own tags may replace once it is here: they came from a name, not a field.
            marks = set(guessed) | ({"title"} if r.named else set())
            if not r.artists and "album_artist" in guessed:
                marks.add("primary_artist")
            if kind == "compilation":
                marks.discard("album_artist")
            intents.append(TrackIntent(
                source_platform=self.name, platform_id=f"{item}/{r.name}",
                source_url=f"https://archive.org/details/{item}",
                title=r.title if r.named else _plain(r.title, {number, r.listed}),
                primary_artist=artists[0], all_artists=artists, album=album,
                album_artist="Various Artists" if kind == "compilation" else by, release_type=kind,
                release_date=released, disc_number=r.disc, track_number=number, duration=_length(r.files),
                genre=r.one("genre"), order=n, artwork_url=cover, guessed=sorted(marks)))
        return intents

    def _single(self, item: str, wanted: str, data: dict, intents: list[TrackIntent]) -> Resolved:
        """The one track a link to a file names, whichever of the recording's files it points at."""
        holds = lambda files: any(f["name"].casefold() == wanted.casefold() for f in files)
        name = next((k for k, files in self._groups(data).items() if holds(files)), None)
        if name is None:
            raise ProviderError(f"That Internet Archive item has no audio file called {wanted}.",
                                f"Paste https://archive.org/details/{item} to read every track of the item.")
        one = next(i for i in intents if i.platform_id == f"{item}/{name}")
        return Resolved(kind="track", key=one.key, title=one.label,
                        url=f"https://archive.org/details/{item}/{quote(wanted)}", intents=[one])

    def _search(self, url: str, words: str) -> Resolved:
        """The audio items a search link finds, as one playlist."""
        if not words:
            raise ProviderError("That Internet Archive search link has no search words.",
                                "Paste the link of a search that shows results, a collection or an item.")
        return self._listing(f"({words}) AND {AUDIO_ITEMS}", f"internet_archive:search:{words}",
                             f"Internet Archive search: {words}", url)

    def _found(self, query: str) -> tuple[list[str], int | None, str]:
        """The names of the items a search finds, read a page at a time until there are enough, the count
        the Archive gives for the whole search, and what went wrong if a page did not load."""
        names: list[str] = []
        total = cursor = None
        while True:
            params = {"q": query, "fields": "identifier", "count": 100}
            params |= {"cursor": cursor} if cursor else {}
            try:
                page = self._download_json(SEARCH, params=params)
                found = [n for i in page["items"] if (n := _text(i.get("identifier")))]
            except ProviderError as e:
                return names, total, e.message
            except SHAPE:
                return names, total, "the answer came in a new shape"
            total = page["total"] if isinstance(page.get("total"), int) else total
            new = [n for n in dict.fromkeys(found) if n not in names]
            names += new
            cursor = _text(page.get("cursor"))
            if not cursor or not new or len(names) >= ITEM_CAP:  # a page with nothing new ends the list
                return names, total, ""

    def _listing(self, query: str, key: str, title: str, url: str) -> Resolved:
        """The audio items a search finds as one playlist, each item read the way its own link is."""
        names, total, why = self._found(query)
        if not names:
            raise ProviderError(f"{title}: the list of items did not load ({why})." if why
                                else f"{title}: the Internet Archive lists no audio items here.",
                                "Try again in a while, or paste the link of one item.")
        aimed, known = min(len(names), ITEM_CAP), max(total or 0, len(names))
        intents: list[TrackIntent] = []
        failed: list[str] = []  # items that did not load, or came in a shape that could not be read
        bare: list[str] = []  # items that loaded and hold no audio to take
        streak = tried = 0
        for name in names[:aimed]:
            tried += 1
            try:
                data = self._item(name, link=True)
            except ProviderError:
                failed.append(name)
                streak += 1
                if streak == GIVE_UP:  # the Archive has most likely stopped answering
                    break
                continue
            streak = 0
            try:
                tracks = self._tracks(name, data)
            except ProviderError:
                bare.append(name)
                continue
            except ValidationError:
                failed.append(name)
                continue
            intents += [i.model_copy(update={"order": len(intents) + n}) for n, i in enumerate(tracks, 1)]
        if not intents:
            raise ProviderError(f"{title}: none of the {tried} items tried held audio that could be read.",
                                "Try the link of one item on its own.")
        warnings = []
        if why or known > aimed:  # said only when the list holds more than was taken from it
            got = tried - len(failed)
            count = f"{got} of {known} items" if known > aimed else f"{got} item{'s' * (got != 1)}"
            if why:
                end = f", then the list stopped loading ({why})."
            elif aimed < ITEM_CAP:
                end = ", then the Archive's list ended."
            else:
                end = f". One link reads {ITEM_CAP} at most, and an item's own link reads any of the others."
            warnings.append(f"{title}: read {count}{end}")
        if failed:
            left = aimed - tried
            rest = f" After {GIVE_UP} in a row the reading stopped, with {left} more to go." if left else ""
            warnings.append(f"{title}: {len(failed)} of {tried} items could not be read "
                            f"({_some(failed, 5)}).{rest}")
        if bare:
            warnings.append(f"{title}: {len(bare)} of {tried} items held no public audio files "
                            f"({_some(bare, 5)}).")
        # Tracks of the items left unread may still be there, so the list is marked as read in part.
        return Resolved(kind="playlist", key=key, title=title, url=url, intents=intents, warnings=warnings,
                        partial=bool(why or known > aimed or failed))

    def extract_info(self, intent: TrackIntent) -> dict:
        item, name = intent.platform_id.split("/", 1)
        groups = self._groups(self._item(item))
        # A track saved before its formats were read as one recording may go by another of its files.
        files = groups.get(name) or next((g for g in groups.values() if any(f["name"] == name for f in g)),
                                         [])
        formats = [f.model_dump() for f in _formats(item, files)]
        return intent.model_dump(exclude_none=True) | {"formats": formats}

    def can_download(self, intent: TrackIntent) -> bool:
        return True

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        return self._fetch(intent, dest, quality, progress)
