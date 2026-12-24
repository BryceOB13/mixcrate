"""SoundCloud metadata: the OAuth API when an app is registered, the web client's own API otherwise."""
from __future__ import annotations

import re
import threading
import time
from itertools import islice
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from ..config import OAuthCredentials
from ..errors import AcquisitionUnavailable, ConfigError, ProviderError, UnsupportedURL
from ..http import Http
from ..models import Resolved, TrackIntent
from . import public
from .base import AUDIO_EXTS, Extractor, split_title
from .streams import audio_extension, download_hls
from .ytdlp import Downloader

API = "https://api.soundcloud.com"
# The catalogue the web player itself reads. Its pages hand out a client id for it.
V2 = "https://api-v2.soundcloud.com"
HOME = "https://soundcloud.com/"
SHORT_HOST = "on.soundcloud.com"  # share links, each one redirect away from the page it stands for
SHORT_HINT = "Check the link, or open it in a browser and paste the soundcloud.com link it lands on."
# Profile tabs by the name their link uses. The app API keeps albums and other playlists in one list.
SECTIONS = {"likes": "likes/tracks", "reposts": "reposts/tracks", "tracks": "tracks",
            "albums": "playlists", "sets": "playlists"}
PUBLIC_SECTIONS = {"likes": "users/{user}/likes", "reposts": "stream/users/{user}/reposts",
                   "tracks": "users/{user}/tracks", "albums": "users/{user}/albums",
                   "sets": "users/{user}/playlists_without_albums",
                   "popular-tracks": "users/{user}/toptracks"}
TAB_TITLES = {"sets": "playlists", "popular-tracks": "popular tracks"}
SET_TABS = {"albums", "sets"}  # these list whole sets, and the tracks are read out of each one
NO_TRACK_TABS = {"following", "followers", "comments"}
BATCH = 50  # track ids per request; the web API was seen to answer this many at once
RETRIED = 10  # tracks a batch passed over that are still worth one request each
PREVIEW = 31_000  # milliseconds; a preview-only track streams its first 30 seconds
NAMED = 10  # sets a warning names before it only counts the rest
APP_HINT = ("Register an app at https://soundcloud.com/you/apps and set MIXCRATE_SOUNDCLOUD_CLIENT_ID and "
            "MIXCRATE_SOUNDCLOUD_CLIENT_SECRET.")


class _BadRequest(ProviderError):
    """HTTP 400: the API turned down a parameter of the request, not the item it asked for."""


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _sized(playlist: dict) -> str:
    """A playlist's title, with its track count when it gives one."""
    size = f" ({_count(playlist['track_count'], 'track')})" if playlist.get("track_count") else ""
    return f"{playlist.get('title') or 'untitled'}{size}"


class SoundCloudProvider(Extractor):
    name: ClassVar[str] = "soundcloud"
    _VALID_URL = (r"https?://(?:www\.|m\.|on\.)?soundcloud\.com/(?P<id>[\w-]+)"
                  r"(?:/(?P<rest>[\w/-]+))?/?(?:[?#].*)?$")

    def __init__(self, http: Http, creds: OAuthCredentials, downloader: Downloader | None = None):
        super().__init__(http)
        self.creds = creds
        self.downloader = downloader
        self._token, self._expires = creds.access_token, float("inf") if creds.access_token else 0.0
        self._client: str | None = None
        self._client_expires = 0.0
        self._lock = threading.Lock()

    @property
    def anonymous(self) -> bool:
        return not self.creds.configured

    @property
    def base(self) -> str:
        return V2 if self.anonymous else API

    def _client_id(self) -> str:
        """The id the web player uses, which every public page ships in its hydration payload."""
        with self._lock:
            if not self._client or time.time() >= self._client_expires:
                client = public.soundcloud_client(self.http.get(HOME).text)
                if not client:
                    raise ConfigError("SoundCloud stopped publishing a web client id.", APP_HINT)
                self._client, self._client_expires = client, time.time() + 3600
            return self._client

    def _headers(self) -> dict:
        if self.anonymous:
            return {}  # the public client id travels as a query parameter instead of a token
        with self._lock:
            if time.time() >= self._expires:
                r = self.http.request("POST", "https://secure.soundcloud.com/oauth/token",
                                      data={"grant_type": "client_credentials"},
                                      auth=(self.creds.client_id, self.creds.client_secret))
                if r.is_error:
                    raise ProviderError(f"SoundCloud rejected the credentials (HTTP {r.status_code}).")
                body = r.json()
                self._token = body["access_token"]
                self._expires = time.time() + body.get("expires_in", 3600) - 60
        return {"Authorization": f"OAuth {self._token}"}

    def _api(self, path: str, **params):
        if path.startswith(("http://", "https://")):  # `next_href` links come back absolute
            url = path
            if urlsplit(url).hostname not in {urlsplit(API).hostname, urlsplit(V2).hostname}:
                raise ProviderError("SoundCloud returned an unexpected API URL.")
        else:  # some hrefs are relative, with or without the leading slash
            url = self.base + "/" + path.lstrip("/")
        if self.anonymous and "client_id=" not in url:
            params |= {"client_id": self._client_id()}
        parts = urlsplit(url)
        if parts.query and params:  # httpx replaces an existing query when `params` is supplied
            query = dict(parse_qsl(parts.query)) | params
            url, params = urlunsplit(parts._replace(query=urlencode(query))), {}
        r = self.http.request("GET", url, headers=self._headers(), params=params or None)
        if r.status_code in (401, 403) and self.anonymous:
            self._client_expires = 0.0  # the id rotated; the next call picks up a fresh one
            raise ProviderError(f"SoundCloud refused the public client id (HTTP {r.status_code}).", APP_HINT)
        if r.status_code == 404:
            raise ProviderError("SoundCloud has no such item, or it is private.",
                                "Check the link; private tracks need MIXCRATE_SOUNDCLOUD_ACCESS_TOKEN.")
        if r.is_error:
            error = _BadRequest if r.status_code == 400 else ProviderError
            raise error(f"SoundCloud returned HTTP {r.status_code} for {urlsplit(url).path}.")
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError("SoundCloud returned something other than JSON.") from e

    def _pages(self, path: str, stopped: list[str] | None = None):
        """The rows of a list, page by page. With `stopped`, a later page that fails ends the list there and
        the reason is noted; the rows already read are kept."""
        try:  # a full first page; each `next_href` after it is followed as given
            page = self._api(path, limit=200, linked_partitioning="true")
        except _BadRequest:  # this list turned the page size down, so it is read at its own, still in pages
            page = self._api(path, linked_partitioning="true")
        seen = set()
        while page:
            if not isinstance(page, dict):
                raise ProviderError("SoundCloud returned a list in a form that could not be read.")
            yield from page.get("collection") or page.get("tracks") or []
            href = page.get("next_href")
            if not href:
                return
            if href in seen:
                raise ProviderError("SoundCloud repeated a page link instead of advancing the collection.")
            seen.add(href)
            try:
                page = self._api(href)
            except ProviderError as e:
                if stopped is None:
                    raise
                stopped.append(e.message.rstrip("."))
                return

    @staticmethod
    def classify(url: str) -> tuple[str, str]:
        """Return (kind, canonical_url); kind is user, a profile tab's name, playlist or track."""
        parts = [p for p in urlsplit(url).path.split("/") if p]
        base = "https://soundcloud.com/"
        if len(parts) == 1:
            return "user", base + parts[0]
        if parts[1] == "sets" and len(parts) >= 3:
            return "playlist", base + "/".join(parts[:4])  # a 4th part is a private share token
        tab = parts[1].lower()
        if tab in PUBLIC_SECTIONS:
            return tab, f"{base}{parts[0]}/{tab}"
        if tab in NO_TRACK_TABS:
            raise UnsupportedURL(f"SoundCloud's {tab} tab holds no tracks.",
                                 "Use the profile link, or its tracks, popular-tracks, albums, sets, likes "
                                 "or reposts tab.")
        return "track", base + "/".join(parts[:3])

    @staticmethod
    def _preview_only(t: dict) -> bool:
        played, whole = t.get("duration") or 0, t.get("full_duration") or 0
        clipped = any(c.get("snipped") for c in (t.get("media") or {}).get("transcodings") or [])
        return t.get("policy") == "SNIP" or clipped or 0 < played <= PREVIEW < whole

    def _intent(self, t: dict, order: int, album: dict | None = None) -> TrackIntent:
        user = (t.get("user") or {}).get("username") or "Unknown Artist"
        artist, title = split_title(t["title"], t.get("metadata_artist") or user)
        if t.get("metadata_artist"):
            artist = t["metadata_artist"]
        date = None
        if t.get("release_date"):
            date = str(t["release_date"])[:10]
        elif t.get("release_year"):
            date = f"{t['release_year']:04d}-{t.get('release_month') or 1:02d}-{t.get('release_day') or 1:02d}"
        elif t.get("created_at"):
            date = t["created_at"][:10].replace("/", "-")
        art = t.get("artwork_url") or (t.get("user") or {}).get("avatar_url")
        # A preview-only track gives the preview's length as `duration`, the recording's as `full_duration`.
        # Every other track is as long as its stream, whatever `full_duration` says.
        played, whole = t.get("duration") or 0, t.get("full_duration") or 0
        preview = self._preview_only(t)
        length = whole if preview and whole else played or whole
        return TrackIntent(
            source_platform=self.name, platform_id=str(t.get("urn") or t.get("id")),
            source_url=t.get("permalink_url") or "", title=title, primary_artist=artist, all_artists=[artist],
            album=album["title"] if album else None,
            album_artist=(album.get("user") or {}).get("username") if album else artist,
            release_type=album["playlist_type"] if album else "single",
            release_date=date, track_number=order if album else None, disc_number=1 if album else None,
            duration=length / 1000 if length else None, preview_only=preview,
            isrc=t.get("isrc") or (t.get("publisher_metadata") or {}).get("isrc") or None,
            artwork_url=re.sub(r"-large(\.\w+)", r"-t500x500\1", art) if art else None, order=order,
            genre=t.get("genre") or None, purchase_url=t.get("purchase_url") or None,
            download_url=t.get("download_url") if t.get("downloadable") else None,
        )

    @staticmethod
    def _unwrap(item: dict) -> dict:
        """Reposts arrive wrapped around the track they point at."""
        return item.get("track") or item.get("playlist") or item

    @staticmethod
    def _release_type(item: dict) -> str | None:
        kind = (item.get("playlist_type") or item.get("set_type") or "").lower()
        if kind in {"album", "ep", "single", "compilation"}:
            return kind
        return "album" if item.get("is_album") else None

    def _album(self, item: dict) -> dict | None:
        """User-made playlists are not releases, so their tracks stay singles."""
        kind = self._release_type(item)
        return item | {"playlist_type": kind} if kind else None

    def _collection(self, kind: str, user: dict, stopped: list[str]) -> tuple[list[dict], list[dict], int]:
        """One profile tab as (tracks, sets, rows that are neither)."""
        if not self.anonymous and kind not in SECTIONS:
            raise UnsupportedURL(f"SoundCloud's app API has no {TAB_TITLES.get(kind, kind)} list.",
                                 "Use the profile link, which lists every upload.")
        items = (self._pages(PUBLIC_SECTIONS[kind].format(user=user["id"]), stopped) if self.anonymous
                 else self._pages(f"/users/{user['urn']}/{SECTIONS[kind]}", stopped))
        rows = [self._unwrap(i) for i in items]
        # Likes and reposts mix in whole playlists, and removed uploads arrive as shells with no title.
        tracks = [t for t in rows if t.get("title") and t.get("kind") in (None, "track")]
        sets = [s for s in rows if s.get("kind") == "playlist"]
        other = len(rows) - len(tracks) - len(sets)
        if kind in SET_TABS and not self.anonymous:  # the app API's one list feeds both tabs
            sets = [s for s in sets if bool(self._release_type(s)) == (kind == "albums")]
        return tracks, sets, other

    def _real_extract(self, url: str) -> Resolved:
        self._match_id(url)
        if urlsplit(url).hostname == SHORT_HOST:
            url = self._full_link(url)
        kind, canonical = self.classify(url)
        warnings: list[str] = []
        stopped: list[str] = []  # why a list ended before its last page, when it did
        if kind in PUBLIC_SECTIONS or kind == "user":
            user = self._api("/resolve", url="/".join(canonical.split("/")[:4]))
            title = user["username"] + ("" if kind == "user" else f" {TAB_TITLES.get(kind, kind)}")
            tracks, sets, other = self._collection("tracks" if kind == "user" else kind, user, stopped)
            if stopped:
                rows = len(tracks) + len(sets) + other
                warnings.append(f"Read the first {_count(rows, 'row')} of this list, then the next page did "
                                f"not load ({stopped[0]}).")
            groups = self._grouped(sets) if kind in SET_TABS else [(None, tracks)]
            if sets and kind not in SET_TABS:
                warnings.append(self._left_out(kind, sets))
            if other:
                warnings.append(f"{_count(other, 'row')} that {'is' if other == 1 else 'are'} not a track "
                                "or a playlist, or no longer on SoundCloud, "
                                f"{'was' if other == 1 else 'were'} left out.")
            # Albums, playlists and popular tracks are views of one profile, so they share its kind.
            kind = kind if kind in ("likes", "reposts", "tracks") else "user"
        else:
            item = self._item(canonical)
            if item.get("kind") == "playlist":
                kind, title = "playlist", item["title"]
                tracks = self._complete(item.get("tracks") or [], canonical)
                if not tracks and item.get("urn"):
                    tracks = list(self._pages(f"/playlists/{item['urn']}/tracks"))
                groups = [(item, tracks)]
            elif item.get("kind") == "track":
                kind, title, groups = "track", item["title"], [(None, [item])]
            else:
                raise ProviderError(f"SoundCloud resolved that link to an unsupported {item.get('kind')}.")
        unread = self._unread(groups)
        return Resolved(kind=kind, key=f"soundcloud:{kind}:{urlsplit(canonical).path.strip('/')}",
                        title=title, url=canonical, intents=self._intents(groups), warnings=warnings + unread,
                        partial=bool(unread or stopped))

    def _full_link(self, short: str) -> str:
        """The page a short link stands for: one request reads where it points, and tracking parameters go."""
        short = re.sub(r"^http:", "https:", short)  # over http the link only points at its own https address
        try:
            r = self.http.request("GET", short, follow_redirects=False)
        except ProviderError as e:
            raise ProviderError(f"That SoundCloud short link could not be opened ({e.message.rstrip('.')}).",
                                SHORT_HINT) from e
        try:
            target = urlsplit(urljoin(short, r.headers["location"]) if r.has_redirect_location else "")
        except ValueError:  # a location that cannot be read as a link
            target = urlsplit("")
        link = urlunsplit(target._replace(query="", fragment=""))
        if target.hostname == SHORT_HOST or not self.suitable(link):
            raise ProviderError(f"That SoundCloud short link did not lead to a track, playlist or profile "
                                f"(HTTP {r.status_code}).", SHORT_HINT)
        return link

    def _grouped(self, sets: list[dict]) -> list[tuple[dict, list[dict]]]:
        """Each set with its own tracks, after the shells of all the sets are filled together."""
        filled = iter(self._complete([t for s in sets for t in s.get("tracks") or []]))
        return [(s, list(islice(filled, len(s.get("tracks") or [])))) for s in sets]

    def _intents(self, groups: list[tuple[dict | None, list[dict]]]) -> list[TrackIntent]:
        """A group is a set, or None for loose tracks, and its tracks, which are numbered inside it."""
        out: list[TrackIntent] = []
        for item, tracks in groups:
            album = self._album(item) if item else None
            out += [self._intent(t, n, album) for n, t in enumerate(tracks, 1) if t.get("title")]
        if len(groups) > 1:  # several sets in one listing: `order` runs on through all of them
            out = [i.model_copy(update={"order": n}) for n, i in enumerate(out, 1)]
        return out

    @staticmethod
    def _unread(groups: list[tuple[dict | None, list[dict]]]) -> list[str]:
        """One warning that counts, set by set, the tracks a set lists but gave no details for."""
        gaps = []
        for item, tracks in groups:
            listed = max(len(tracks), (item or {}).get("track_count") or 0)
            read = sum(1 for t in tracks if t.get("title"))
            if item and read < listed:
                gaps.append(f"{listed - read} of {listed} in {item.get('title') or 'an untitled set'}")
        more = f", and some in {_count(len(gaps) - NAMED, 'more set')}" if len(gaps) > NAMED else ""
        text = f"Tracks that could not be read were left out: {', '.join(gaps[:NAMED])}{more}."
        return [text] if gaps else []

    @staticmethod
    def _left_out(kind: str, sets: list[dict]) -> str:
        """Likes and reposts list whole playlists among the tracks; say how many stay out, and which."""
        what = {"likes": "liked ", "reposts": "reposted "}.get(kind, "") + "playlist"
        more = f" and {len(sets) - NAMED} more" if len(sets) > NAMED else ""
        return (f"{_count(len(sets), what)} {'was' if len(sets) == 1 else 'were'} left out: "
                f"{', '.join(_sized(s) for s in sets[:NAMED])}{more}. "
                "Paste a playlist's own link to read its tracks.")

    def _complete(self, tracks: list[dict], canonical: str | None = None) -> list[dict]:
        """A logged-out payload inlines the first few tracks in full and then leaves id-only shells."""
        ids = list(dict.fromkeys(str(t["id"]) for t in tracks if self._shell(t) and t.get("id")))
        if not ids:
            return tracks
        full, single = {}, ids
        if self.anonymous:  # batches are untried on the app API, so it keeps asking for one track at a time
            full, single = self._batches(ids)
            passed_over = [i for i in ids if i not in full and i not in single]
            if len(passed_over) <= RETRIED:
                single += passed_over
        if single:
            full |= self._singly(single, canonical)
        # Back into the set's own order, whichever order the answers came in.
        return [full.get(str(t.get("id")), t) if self._shell(t) else t for t in tracks]

    def _batches(self, ids: list[str]) -> tuple[dict[str, dict], list[str]]:
        """Tracks by id, BATCH to a request, and the ids of any request that failed."""
        full: dict[str, dict] = {}
        failed: list[str] = []
        for n in range(0, len(ids), BATCH):
            chunk = ids[n:n + BATCH]
            try:
                rows = self._api("/tracks", ids=",".join(chunk))
            except ProviderError:
                rows = None
            if isinstance(rows, list):
                full |= self._by_id(rows)
            else:
                failed += chunk
        return full, failed

    def _singly(self, ids: list[str], canonical: str | None) -> dict[str, dict]:
        """The slower way: what the set's own page inlines, then one request for each track still missing."""
        full = self._by_id((self._hydrated(canonical) or {}).get("tracks") or []) if canonical else {}
        for i in ids:
            if i not in full and isinstance(track := self._track(i), dict):
                full[i] = track
        return full

    @staticmethod
    def _by_id(rows: list) -> dict[str, dict]:
        """The complete tracks among some rows, by id; rows of any other shape are passed over."""
        return {str(t["id"]): t for t in rows if isinstance(t, dict) and t.get("title") and t.get("id")}

    @staticmethod
    def _shell(track: dict) -> bool:
        return not track.get("title")

    def _track(self, track_id) -> dict | None:
        try:
            return self._api(f"/tracks/{track_id}") if track_id else None
        except ProviderError:
            return None

    def _item(self, canonical: str) -> dict:
        """The API's answer, or the page's own hydration payload when the API refuses to give one."""
        try:
            return self._api("/resolve", url=canonical)
        except ProviderError as api_error:
            item = self._hydrated(canonical)
            if item is None:
                raise api_error from None
            return item

    def _hydrated(self, canonical: str) -> dict | None:
        try:
            page = public.soundcloud_hydration(self.http.get(canonical).text)
        except ProviderError:
            return None
        item = page.get("sound") or page.get("playlist")
        return item if isinstance(item, dict) else None

    def search(self, query: str, limit: int = 10) -> list[TrackIntent]:
        path = "/search/tracks" if self.anonymous else "/tracks"
        page = self._api(path, q=query, limit=limit, linked_partitioning="true")
        return [self._intent(t, n) for n, t in enumerate(page["collection"], 1)]

    def can_download(self, intent: TrackIntent) -> bool:
        return bool(intent.download_url) or self.downloader is not None

    def no_audio(self, intent: TrackIntent) -> str:
        return "Not found in your crate folders, and the track has no download."

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        if not intent.download_url:
            return self._stream(intent, dest, quality, progress)
        if not intent.download_url.startswith(API + "/"):  # never send the token elsewhere
            raise ProviderError("SoundCloud returned an unexpected download URL.")
        raw = self.http.download(intent.download_url, dest.with_name(dest.name + ".download"), self._headers(),
                                 progress)
        from ..audio import probe  # the API does not state the original file type

        info = probe(raw)
        if info.ext not in AUDIO_EXTS:
            raw.unlink()
            raise ProviderError(f"SoundCloud returned an unsupported file type ({info.ext}).")
        if quality == "lossless" and not info.lossless:
            raw.unlink()
            raise AcquisitionUnavailable("The uploader's file is lossy.", "Set quality: best to accept it.")
        return raw.replace(dest.with_name(f"{dest.name}.{info.ext}"))

    def native_download(self, url: str, dest: Path, quality: str = "best", progress=None) -> Path:
        """Fetch the public stream SoundCloud's own web player uses, without an external extractor."""
        if quality == "lossless":
            raise AcquisitionUnavailable("SoundCloud streams are lossy, so there is no lossless copy to fetch.",
                                         "Set quality: best to accept the lossy stream.")
        kind, canonical = self.classify(url)
        if kind != "track":
            raise ProviderError("The native SoundCloud downloader accepts one track at a time.")
        track = self._item(canonical)
        if self._preview_only(track):
            raise AcquisitionUnavailable(
                "SoundCloud offers only a preview of this track, not the full recording.",
                f"Buy it: {track['purchase_url']}" if track.get("purchase_url") else None)
        transcodings = [t for t in (track.get("media") or {}).get("transcodings") or []
                        if isinstance(t, dict) and t.get("url") and not t.get("snipped")]
        if not transcodings:
            raise ProviderError("SoundCloud offers no full-length public stream for this track.",
                                f"Buy it: {track['purchase_url']}" if track.get("purchase_url") else None)

        def rank(t: dict) -> tuple[int, int]:
            preset = str(t.get("preset") or "")
            m = re.search(r"(?:^|_)(\d+)k(?:\D|$)", preset)
            return (int(m[1]) if m else 0, (t.get("format") or {}).get("protocol") == "progressive")

        last = None
        for transcoding in sorted(transcodings, key=rank, reverse=True):
            try:
                answered = self._api(transcoding["url"])
                stream = answered.get("url") if isinstance(answered, dict) else None
                if not stream:
                    raise ProviderError("SoundCloud returned no URL for its audio stream.")
                fmt = transcoding.get("format") or {}
                ext = audio_extension(fmt.get("mime_type") or "", stream)
                raw = dest.with_name(f"{dest.name}.{ext}")
                protocol = str(fmt.get("protocol") or "").lower()
                if protocol == "progressive":
                    return self.http.download(stream, raw, progress=progress)
                if protocol == "hls":
                    return download_hls(self.http, stream, raw, progress)
                raise ProviderError(f"SoundCloud's {protocol or 'unknown'} stream protocol is not supported.")
            except ProviderError as e:
                last = e
        raise last or ProviderError("SoundCloud offered no stream the native downloader can read.")

    def _stream(self, intent: TrackIntent, dest: Path, quality: str, progress=None) -> Path:
        """No official download, so pull the public stream instead."""
        if self.downloader is None:
            raise AcquisitionUnavailable("This track has no download.",
                                         f"Buy it: {intent.purchase_url}" if intent.purchase_url else None)
        if not intent.source_url:
            raise AcquisitionUnavailable("This track has no download and no page to stream from.",
                                         f"Buy it: {intent.purchase_url}" if intent.purchase_url else None)
        try:
            return self.downloader.download(intent.source_url, dest, quality, progress)
        except AcquisitionUnavailable:
            if quality == "lossless":
                raise
        except ProviderError:
            pass
        # A preview, a removed upload or a blocked stream gets another upload's turn.
        return self.downloader.fetch(intent, dest, quality, progress,
                                     avoid=frozenset({intent.platform_id, intent.source_url}))
