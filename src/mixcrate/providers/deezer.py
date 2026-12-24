"""Deezer track, album, playlist and artist links, read from its public API."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import ClassVar
from urllib.parse import unquote, urlsplit

from ..errors import AcquisitionUnavailable, ProviderError, UnsupportedURL
from ..http import Http
from ..models import Resolved, TrackIntent
from .base import Extractor
from .ytdlp import Downloader

API = "https://api.deezer.com"
# An item as any address names it: with or without www, and after a language part such as /en/ or /us/.
ITEM = r"deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?P<kind>track|album|playlist|artist)/(?P<id>\d+)"
ITEM_LINK = rf"https?://(?:www\.)?{ITEM}"
SHARE_URL = r"https?://(?:link\.deezer\.com|deezer\.page\.link)/"
SHARE_HINT = "Open it in a browser and paste the deezer.com address it lands on."
PAGE = 100  # rows asked for in one list request
MAX_PAGES = 100  # pages read from one list
RELEASE_CAP = 50  # releases read for one artist link, two requests each
TOP_TRACKS = 25  # tracks listed for an artist whose releases could not be read
DETAIL_CAP = 100  # extra requests one link makes for fields its list leaves out
GIVE_UP = 3  # failures in a row before the releases, or the lookups, that follow are left alone
RELEASE_TYPES = {"album": "album", "ep": "ep", "single": "single", "compile": "compilation"}
# Error codes Deezer sends inside an HTTP 200 answer.
QUOTA, PRIVATE, BUSY, NO_DATA = 4, (200, 300), 700, 800
QUOTA_WAIT = 5.0  # Deezer counts requests over five seconds
BULKY = ("tracks", "available_countries")  # parts of an answer that are not kept once it is read


def _text(v) -> str | None:
    """A string with something in it, or None."""
    return v.strip() or None if isinstance(v, str) else None


def _count(v) -> int | None:
    """A whole number above zero, or None."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _data(page) -> list[dict]:
    """The rows of a list answer."""
    rows = page.get("data") if isinstance(page, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _name(artist) -> str | None:
    return _text(artist.get("name")) if isinstance(artist, dict) else None


def _album_id(track: dict) -> int | None:
    album = track.get("album")
    return _count(album.get("id")) if isinstance(album, dict) else None


def _date(v) -> str | None:
    """A full date. Deezer writes one it does not know as zeros."""
    v = _text(v) or ""
    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) and not v.startswith("0000") else None


def _cover(album: dict) -> str | None:
    """The largest cover given. An album with no picture gets a stock one, whose address has an empty name."""
    url = next((u for k in ("cover_xl", "cover_big", "cover_medium") if (u := _text(album.get(k)))), None)
    return None if url is None or "/cover//" in url else url


def _title(t: dict) -> str:
    """The title with its version, such as (Radio Edit), in brackets.

    Deezer gives the version on its own as well, and most answers already carry it in the title.
    """
    title = _text(t.get("title")) or _text(t.get("title_short")) or ""
    version = _text(t.get("title_version")) or ""
    words = version.strip("()[] ")
    if words and not re.search(rf"(?<!\w){re.escape(words)}(?!\w)", title, re.I):
        title = f"{title} {version if version[0] in '([' else f'({words})'}".strip()
    return title


def _is_track(row: dict) -> bool:
    """A row that names a track: it has an id and a title."""
    tid = row.get("id")
    return isinstance(tid, int) and not isinstance(tid, bool) and tid != 0 and bool(_title(row))


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


class _Gone(ProviderError):
    """Deezer answered that it holds nothing under this id."""


@dataclass
class _Spend:
    """The extra requests one link can still make for fields its list leaves out, and how they went."""

    left: int
    partial: bool = False  # the listing itself came back short of what Deezer holds
    short: bool = False  # a lookup was skipped
    failed: int = 0
    streak: int = 0  # lookups in a row that failed for another reason than Deezer holding no such item


class DeezerProvider(Extractor):
    name: ClassVar[str] = "deezer"
    _VALID_URL = ITEM_LINK

    def __init__(self, http: Http, downloader: Downloader | None = None):
        super().__init__(http)
        self.downloader = downloader
        # An album summary or a single track reads the same every time, so each is asked for once.
        self._known = lru_cache(maxsize=2048)(self._summary)

    def can_download(self, intent: TrackIntent) -> bool:
        return self.downloader is not None

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        """Deezer's public API lists tracks but supplies no full-length audio file."""
        if self.downloader is None:
            raise AcquisitionUnavailable(
                "Deezer provides metadata; no file was found in your crate folders.",
                "Enable downloading with --download or download.enabled: true; mixcrate web enables it automatically.")
        return self.downloader.fetch(intent, dest, quality, progress)

    @classmethod
    def suitable(cls, url: str) -> bool:
        # Share links are answered here too, so they never reach the page crawler.
        return any(re.match(pattern, url, re.I) for pattern in (cls._VALID_URL, SHARE_URL))

    def _api(self, path: str) -> dict:
        """One answer from the API. Deezer reports errors inside an HTTP 200 body, so the body is checked."""
        url = path if path.startswith(("http://", "https://")) else f"{API}/{path}"
        if not url.startswith(API + "/"):  # `next` links come from the answer before
            raise ProviderError("Deezer returned an unexpected paging link.")
        for attempt in (1, 2):
            data = self._download_json(url)
            if not isinstance(data, dict):
                raise ProviderError("Deezer answered in a shape that could not be read.")
            error = data.get("error")
            if not error:
                return data
            if not isinstance(error, dict):
                error = {"message": str(error)}
            if error.get("code") != QUOTA or attempt == 2:
                break
            self.http.sleep(QUOTA_WAIT)  # one more try once the count has started again
        raise self._failure(error, url)

    @staticmethod
    def _failure(error: dict, url: str) -> ProviderError:
        """One of Deezer's error objects in plain words."""
        kind, _, rest = urlsplit(url).path.strip("/").partition("/")
        item, code = f"{kind} {rest.partition('/')[0]}".strip(), error.get("code")
        if code == QUOTA:
            return ProviderError("Deezer is limiting requests from this address.",
                                 "Wait a minute, then try again.")
        if code == BUSY:
            return ProviderError("Deezer is busy.", "Try again in a minute.")
        if kind == "playlist" and (code in PRIVATE or error.get("type") == "OAuthException"):
            return ProviderError(f"Deezer says {item} is private.",
                                 "Set it to public in Deezer, then paste the link again.")
        if kind == "playlist" and code == NO_DATA:
            return _Gone(f"Deezer has no {item}, or it is private.",
                         "Check the link, or set the playlist to public in Deezer.")
        if code == NO_DATA:
            return _Gone(f"Deezer has no {item}.", "Check the link.")
        reason = (_text(error.get("message")) or "no reason given").rstrip(".")
        numbered = f" (code {code})" if code else ""
        return ProviderError(f"Deezer could not answer for {item}: {reason}{numbered}.")

    def _summary(self, path: str) -> dict:
        """An album or a track without its bulky parts. An answer that names no item counts as a failure."""
        found = {k: v for k, v in self._api(path).items() if k not in BULKY}
        if not _count(found.get("id")):
            raise ProviderError("Deezer answered in a shape that could not be read.")
        return found

    def _look(self, path: str, spend: _Spend) -> dict:
        """An album summary or a single track, or {} when the link's lookups are over or this one fails."""
        if spend.left <= 0 or spend.streak >= GIVE_UP:
            spend.short = True
            return {}
        spend.left -= 1
        try:
            found = self._known(path)
        except ProviderError as e:
            spend.failed += 1
            # 'No such item' is still an answer. Only failures of another kind count towards giving up.
            spend.streak = 0 if isinstance(e, _Gone) else spend.streak + 1
            return {}
        spend.streak = 0
        return found

    def _rows(self, path: str) -> tuple[list[dict], int, str]:
        """A paged list read to its end: its rows, how many Deezer counts, and what cut the read short.

        The last value is empty when the end was reached. A first page that fails raises; after that the
        rows already read are kept.
        """
        rows: list[dict] = []
        total, asked, url = 0, set(), f"{API}/{path}?limit={PAGE}"
        while url:
            if url in asked:
                return rows, total, "Deezer pointed back at a page already read"
            if len(asked) >= MAX_PAGES:
                return rows, total, f"stopped at {_plural(MAX_PAGES, 'page')}, the most read from one list"
            asked.add(url)
            try:
                page = self._api(url)
            except ProviderError as e:
                if not rows:
                    raise
                return rows, total, f"the next page did not load ({e.message.rstrip('.')})"
            rows += _data(page)
            total = max(total, _count(page.get("total")) or 0, len(rows))
            url = _text(page.get("next"))
        return rows, total, ""

    def _link(self, url: str) -> tuple[str, str]:
        """The kind and id an item link names, or those of the item a share link stands for."""
        m = re.match(ITEM_LINK, url, re.I)
        if not m and re.match(SHARE_URL, url, re.I):
            m = self._shared(url)
        if not m:
            raise UnsupportedURL(f"Not a Deezer track, album, playlist or artist link: {url}")
        return m["kind"].lower(), m["id"]

    def _shared(self, url: str) -> re.Match:
        """The item a share link stands for: one request reads where the link points, or the page it shows."""
        try:
            r = self.http.request("GET", url, follow_redirects=False)
        except ProviderError as e:
            raise ProviderError(f"That Deezer share link could not be opened ({e.message.rstrip('.')}).",
                                SHARE_HINT) from e
        if r.is_error:
            answer = f"{urlsplit(url).netloc} returned HTTP {r.status_code}"
            raise ProviderError(f"That Deezer share link could not be opened ({answer}).", SHARE_HINT)
        # Sent on to an item, or answered with a landing page whose first item link is the one shared.
        told = unquote(r.headers["location"]) if r.has_redirect_location else r.text.replace("\\/", "/")
        if m := re.search(ITEM, told, re.I):
            return m
        raise UnsupportedURL("That Deezer share link did not lead to a track, album, playlist or artist "
                             f"(HTTP {r.status_code}).", SHARE_HINT)

    def _real_extract(self, url: str) -> Resolved:
        kind, did = self._link(url)
        spend = _Spend(DETAIL_CAP)
        read = {"track": self._track, "album": self._album, "playlist": self._playlist,
                "artist": self._artist}[kind]
        title, intents, warnings = read(did, spend)
        return Resolved(kind=kind, key=f"deezer:{kind}:{did}", title=title,
                        url=f"https://www.deezer.com/{kind}/{did}", intents=intents,
                        warnings=warnings + self._gaps(title, intents, spend), partial=spend.partial)

    def _track(self, did: str, spend: _Spend) -> tuple[str, list[TrackIntent], list[str]]:
        row = self._known(f"track/{did}")
        if not _is_track(row):
            raise ProviderError("Deezer answered in a shape that could not be read.")
        intents = self._intents([row], spend)
        return intents[0].label, intents, []

    def _album(self, did: str, spend: _Spend) -> tuple[str, list[TrackIntent], list[str]]:
        head = self._api(f"album/{did}")
        rows, warnings = self._listed("album", did, head, spend)
        return _text(head.get("title")) or f"Deezer album {did}", self._intents(rows, spend, head), warnings

    def _playlist(self, did: str, spend: _Spend) -> tuple[str, list[TrackIntent], list[str]]:
        head = self._api(f"playlist/{did}")
        rows, warnings = self._listed("playlist", did, head, spend)
        return _text(head.get("title")) or f"Deezer playlist {did}", self._intents(rows, spend), warnings

    def _artist(self, did: str, spend: _Spend) -> tuple[str, list[TrackIntent], list[str]]:
        name = _text(self._api(f"artist/{did}").get("name")) or f"Deezer artist {did}"
        intents, warnings, why = self._releases(did, name, spend)
        if intents:
            return name, intents, warnings
        # No release could be read, so the artist's most played tracks stand in.
        spend.partial = True
        try:
            top = self._api(f"artist/{did}/top?limit={TOP_TRACKS}")
        except ProviderError as e:
            raise ProviderError(f"Nothing could be read for {name} on Deezer: {why}, and the top tracks did "
                                f"not load ({e.message.rstrip('.')}).", e.hint) from e
        intents = self._intents([r for r in _data(top) if _is_track(r)], spend)
        if not intents:
            return name, [], [f"{name}: {why}, and the list of top tracks is empty."]
        return name, intents, [f"{name}: {why}. Listed instead: the top {_plural(len(intents), 'track')}."]

    def _releases(self, did: str, name: str, spend: _Spend) -> tuple[list[TrackIntent], list[str], str]:
        """Albums, EPs and singles, newest first, each read the way its own link is.

        A recording on two releases is listed once, under the newer one. The last value says why no track
        was read, when none was.
        """
        try:
            listed, total, cut = self._rows(f"artist/{did}/albums")
        except ProviderError as e:
            return [], [], f"the release list did not load ({e.message.rstrip('.')})"
        wanted = [r for r in listed if _count(r.get("id")) and r.get("record_type") != "compile"]
        wanted.sort(key=lambda r: _date(r.get("release_date")) or "", reverse=True)
        if not wanted:
            return [], [], "Deezer lists no albums, EPs or singles"
        intents: list[TrackIntent] = []
        warnings: list[str] = []
        failed: list[str] = []
        seen: set[str] = set()
        streak = tried = 0
        for release in wanted[:RELEASE_CAP]:
            tried += 1
            try:
                _, tracks, notes = self._album(str(release["id"]), spend)
            except ProviderError as e:
                failed.append(_text(release.get("title")) or str(release["id"]))
                streak = 0 if isinstance(e, _Gone) else streak + 1
                if streak == GIVE_UP:  # Deezer has most likely stopped answering, so the rest would fail too
                    break
                continue
            streak = 0
            warnings += notes
            for t in tracks:
                if (ident := (t.isrc or "").upper() or t.platform_id) not in seen:
                    seen.add(ident)
                    intents.append(t.model_copy(update={"order": len(intents) + 1}))
        if not intents:
            return [], [], f"no track could be read from the {_plural(tried, 'release')} tried"
        unread = []
        if failed:
            names = ", ".join(failed[:5]) + (f" and {len(failed) - 5} more" if len(failed) > 5 else "")
            unread.append(f"{len(failed)} did not load ({names})")
        if left := len(wanted) - tried:
            why = (f"{GIVE_UP} in a row did not load" if streak == GIVE_UP else
                   f"the read stops at {_plural(RELEASE_CAP, 'release')} for one link")
            unread.append(f"{_plural(left, 'older release')} left unread because {why}")
        if compilations := sum(r.get("record_type") == "compile" for r in listed):
            unread.append(f"{_plural(compilations, 'compilation')} left out")
        if cut:
            unread.append(f"the release list was read up to {len(listed)} of {total} entries, then {cut}")
        if failed or cut or len(wanted) > tried:
            spend.partial = True
        if unread:
            warnings.append(f"{name}: read {tried - len(failed)} of {_plural(len(wanted), 'release')}, "
                            f"newest first; {'; '.join(unread)}.")
        return intents, warnings, ""

    def _listed(self, kind: str, did: str, head: dict, spend: _Spend) -> tuple[list[dict], list[str]]:
        """The tracks of an album or playlist, and a warning when some of them could not be read.

        The summary carries a track list of its own, which stands in when the full one does not load or
        holds no tracks.
        """
        name = _text(head.get("title")) or f"Deezer {kind} {did}"
        count = _count(head.get("nb_tracks")) or 0
        error = None
        try:
            rows, total, cut = self._rows(f"{kind}/{did}/tracks")
            why = "held no tracks"
        except ProviderError as e:
            rows, total, cut, error, why = [], 0, "", e, f"did not load ({e.message.rstrip('.')})"
        rows, total = [r for r in rows if _is_track(r)], max(total, count)
        if not rows:
            rows = [r for r in _data(head.get("tracks")) if _is_track(r)]
            if rows:
                spend.partial = spend.partial or count > len(rows)
                holds = f"{len(rows)} of {count} tracks" if count > len(rows) else _plural(len(rows), "track")
                return rows, [f"{name}: the full track list {why}, so the list inside the {kind} summary is "
                              f"used, which holds {holds}."]
            if error:
                raise error
        if cut:
            spend.partial = True
            read = f"{len(rows)} of {total} tracks" if total > len(rows) else _plural(len(rows), "track")
            return rows, [f"{name}: read {read}, then {cut}."]
        if len(rows) < total:
            spend.partial = True
            return rows, [f"{name}: Deezer counts {total} tracks, and {len(rows)} of them could be read."]
        return rows, []

    def _intents(self, rows: list[dict], spend: _Spend, album: dict | None = None) -> list[TrackIntent]:
        """One intent per track, each with its album summary.

        Only an album's own list carries track numbers, and no list carries the release type, release date
        or album artist. Album summaries are looked up first, then single tracks, in list order.
        """
        albums = {} if album else {aid: self._look(f"album/{aid}", spend)
                                   for aid in dict.fromkeys(map(_album_id, rows)) if aid}
        out = []
        for n, row in enumerate(rows, 1):
            head = album or albums.get(_album_id(row)) or {}
            if not (row.get("isrc") and row.get("track_position")):
                if row.get("isrc") and head.get("nb_tracks") == 1:
                    row = row | {"track_position": 1, "disk_number": 1}  # the only track of its release
                elif _count(row.get("id")):
                    more = self._look(f"track/{row['id']}", spend)
                    row = row | {k: v for k, v in more.items() if k not in ("id", "link")}
            out.append(self._intent(row, head, n))
        return out

    def _intent(self, t: dict, album: dict, order: int) -> TrackIntent:
        """One track. `album` is its album summary, or {} when that was not read and the short album entry
        inside the track has to do."""
        stub = t.get("album") if isinstance(t.get("album"), dict) else {}
        credits = t.get("contributors") if isinstance(t.get("contributors"), list) else []
        named = [a for a in map(_name, [t.get("artist"), *credits]) if a]
        artists = list(dict.fromkeys(named)) or ["Unknown Artist"]
        kind = RELEASE_TYPES.get(_text(album.get("record_type")) or "")
        if not kind:  # no summary, or a kind this table does not know
            kind = "album" if (_count(album.get("nb_tracks")) or 1) > 1 else "single"
        explicit, seconds = t.get("explicit_lyrics"), _count(t.get("duration"))
        return TrackIntent(
            source_platform=self.name, platform_id=str(t["id"]),
            source_url=_text(t.get("link")) or f"https://www.deezer.com/track/{t['id']}",
            title=_title(t), primary_artist=artists[0], all_artists=artists,
            album=_text(album.get("title")) or _text(stub.get("title")),
            album_artist=_name(album.get("artist")), release_type=kind,
            release_date=(_date(album.get("release_date")) or _date(stub.get("release_date"))
                          or _date(t.get("release_date"))),
            disc_number=_count(t.get("disk_number")), track_number=_count(t.get("track_position")),
            duration=float(seconds) if seconds else None, isrc=_text(t.get("isrc")),
            explicit=explicit if isinstance(explicit, bool) else None,
            artwork_url=_cover(album) or _cover(stub), order=order)

    @staticmethod
    def _gaps(name: str, intents: list[TrackIntent], spend: _Spend) -> list[str]:
        """The warning for fields that stayed empty, with counts taken from the tracks themselves."""
        if spend.short and spend.streak >= GIVE_UP:
            why = [f"the lookups ended after {GIVE_UP} in a row failed"]
        else:
            why = [f"the lookups stop at {DETAIL_CAP} for one link"] if spend.short else []
            why += [f"{_plural(spend.failed, 'lookup')} failed"] if spend.failed else []
        # Without its album summary a track has no album artist, and its release type is only the default.
        lacking = {"a track number": sum(not i.track_number for i in intents),
                   "a release date": sum(not i.release_date for i in intents),
                   "an album artist or release type" if why else "an album artist":
                       sum(not i.album_artist for i in intents),
                   "an ISRC": sum(not i.isrc for i in intents)}
        gaps = [f"{n} without {what}" for what, n in lacking.items() if n]
        if not gaps:
            return []
        reason = (f"Those fields take one more request for each album or track, and {' and '.join(why)}."
                  if why else "Deezer's answers left those fields empty.")
        return [f"{name}: {_plural(len(intents), 'track')} read, {', '.join(gaps)}. {reason}"]
