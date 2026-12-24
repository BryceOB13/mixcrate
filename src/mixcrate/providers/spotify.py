"""Spotify metadata: the Web API when an app is registered, the public pages otherwise."""
from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

from ..config import OAuthCredentials
from ..errors import AcquisitionUnavailable, ConfigError, ProviderError, UnsupportedURL
from ..http import Http
from ..models import Resolved, TrackIntent
from . import public
from .base import Extractor
from .ytdlp import Downloader

API = "https://api.spotify.com/v1"
# Any public track seeds an anonymous session; Spotify hands one to every embed page.
BOOTSTRAP = "https://open.spotify.com/embed/track/4cOdK2wGLETKBW3PvgPWqT"
EMBED = "https://open.spotify.com/embed/{kind}/{sid}"
# The item's ordinary page adds what its embed leaves out: sizes, dates, disc numbers, an artist's releases.
PAGE = "https://open.spotify.com/{kind}/{sid}"
PLAYLIST_ROWS = 100  # the most tracks an embed lists for a playlist
ARTIST_TOP = 10
ARTIST_RELEASES = 40  # one request each, so an artist link stays bounded
RELEASE_TYPES = {"ALBUM": "album", "SINGLE": "single", "EP": "ep", "COMPILATION": "compilation"}
WEB = r"https?://open\.spotify\.com/(?:intl-[\w-]+/)?"
SHARE_URL = r"https?://spotify(?:\.app)?\.link/"
PODCAST_URL = rf"(?:{WEB}(?:embed/)?|spotify:)(?P<kind>episode|show)[/:]"
ITEM_LINK = rf"{WEB}(?:track|album|playlist|artist|episode|show)/[A-Za-z0-9]{{10,}}"
# What reading a payload raises when it is in a shape not seen before, and how a warning words that.
NEW_SHAPE = (AttributeError, LookupError, TypeError, ValueError)
ODD = "its contents were not in the expected form"


class SpotifyProvider(Extractor):
    name: ClassVar[str] = "spotify"
    # Older playlist links name a user first: /user/NAME/playlist/ID and spotify:user:NAME:playlist:ID.
    _VALID_URL = (rf"(?:{WEB}(?:embed/)?(?:user/[^/?#]+/)?|spotify:(?:user:[^:]+:)?)"
                  r"(?P<kind>track|album|playlist|artist)[/:](?P<id>[A-Za-z0-9]{10,})")

    def __init__(self, http: Http, creds: OAuthCredentials, downloader: Downloader | None = None):
        super().__init__(http)
        self.creds = creds
        self.downloader = downloader
        self._token: str | None = creds.access_token
        self._expires = float("inf") if creds.access_token else 0.0
        self._anonymous = False
        self._lock = threading.Lock()

    def _auth(self) -> dict:
        if not self.creds.configured:
            return {"Authorization": f"Bearer {self._anonymous_token()}"}
        with self._lock:
            if time.time() >= self._expires:
                r = self.http.request("POST", "https://accounts.spotify.com/api/token",
                                      data={"grant_type": "client_credentials"},
                                      auth=(self.creds.client_id, self.creds.client_secret))
                if r.is_error:
                    raise ProviderError(f"Spotify rejected the credentials (HTTP {r.status_code}).",
                                        "Check the client id and secret in the Spotify dashboard.")
                body = r.json()
                self._token, self._expires = body["access_token"], time.time() + body["expires_in"] - 60
        return {"Authorization": f"Bearer {self._token}"}

    def _anonymous_token(self) -> str:
        """The token Spotify puts in every embed page for logged-out visitors."""
        with self._lock:
            if time.time() >= self._expires:
                _, session = public.spotify_embed(self.http.get(BOOTSTRAP).text)
                token = session.get("accessToken")
                if not token:
                    raise ConfigError("Spotify no longer hands out an anonymous session.",
                                      "Create an app at https://developer.spotify.com/dashboard and set "
                                      "MIXCRATE_SPOTIFY_CLIENT_ID and MIXCRATE_SPOTIFY_CLIENT_SECRET.")
                self._token, self._anonymous = token, True
                expires = (session.get("accessTokenExpirationTimestampMs") or 0) / 1000
                self._expires = min(expires - 60, time.time() + 1800) if expires else time.time() + 600
            return self._token

    def _api(self, path: str, **params) -> dict:
        url = path if path.startswith("https://") else API + path
        if not url.startswith(API + "/"):  # `next` links come from the response
            raise ProviderError("Spotify returned an unexpected pagination URL.")
        r = self.http.request("GET", url, headers=self._auth(), params=params or None)
        if r.status_code == 429:
            raise ProviderError("Spotify is rate limiting this IP.",
                                "Wait a few minutes, or set MIXCRATE_SPOTIFY_CLIENT_ID and "
                                "MIXCRATE_SPOTIFY_CLIENT_SECRET to search under your own quota.")
        if r.status_code in (401, 403):
            if self._anonymous:
                self._expires = 0.0
                raise ProviderError(f"Spotify refused the anonymous session (HTTP {r.status_code}).",
                                    "Private playlists need MIXCRATE_SPOTIFY_ACCESS_TOKEN from a user login "
                                    "with the playlist-read-private scope.")
            raise ProviderError(f"Spotify refused access (HTTP {r.status_code}).",
                                "Private playlists need MIXCRATE_SPOTIFY_ACCESS_TOKEN from a user login with the "
                                "playlist-read-private scope. The app owner also needs Spotify Premium.")
        if r.status_code == 404:
            raise ProviderError("Spotify has no such item, or it is private or generated by Spotify.",
                                "Check the link, or copy the tracks into a playlist you own.")
        if r.is_error:
            raise ProviderError(f"Spotify returned HTTP {r.status_code}.")
        return r.json()

    def _pages(self, page: dict):
        while page:
            yield from page.get("items") or []
            page = self._api(page["next"]) if page.get("next") else None

    @staticmethod
    def _release_type(album: dict) -> str:
        kind = album.get("album_type") or "single"
        # Spotify files EPs under "single"; four or more tracks is the usual EP cutoff.
        return "ep" if kind == "single" and (album.get("total_tracks") or 1) >= 4 else kind

    def _intent(self, t: dict, album: dict | None = None, order: int | None = None) -> TrackIntent:
        album = album or t.get("album") or {}
        artists = [a["name"] for a in t.get("artists") or [] if a.get("name")] or ["Unknown Artist"]
        images = sorted(album.get("images") or [], key=lambda i: i.get("width") or 0)
        kind = self._release_type(album)
        album_artists = [a["name"] for a in album.get("artists") or [] if a.get("name")]
        return TrackIntent(
            source_platform=self.name, platform_id=t["id"],
            source_url=f"https://open.spotify.com/track/{t['id']}",
            title=t["name"], primary_artist=artists[0], all_artists=artists,
            album=album.get("name"), release_type=kind, release_date=album.get("release_date"),
            album_artist="Various Artists" if kind == "compilation" else (album_artists or artists)[0],
            disc_number=t.get("disc_number"), track_number=t.get("track_number"),
            duration=t["duration_ms"] / 1000 if t.get("duration_ms") else None,
            isrc=(t.get("external_ids") or {}).get("isrc"), explicit=t.get("explicit"),
            artwork_url=images[-1]["url"] if images else None, order=order,
        )

    def _album(self, album_id: str) -> tuple[dict, list[TrackIntent]]:
        album = self._api(f"/albums/{album_id}")
        ids = [t["id"] for t in self._pages(album["tracks"]) if t.get("id")]
        out: list[TrackIntent] = []
        # Album listings omit ISRCs, so fetch full tracks in batches.
        for i in range(0, len(ids), 50):
            full = self._api("/tracks", ids=",".join(ids[i:i + 50]))["tracks"]
            out += [self._intent(t, album) for t in full if t]
        return album, [t.model_copy(update={"order": n}) for n, t in enumerate(out, 1)]

    @classmethod
    def suitable(cls, url: str) -> bool:
        # Share links and podcast links are answered here, so they never reach the page crawler.
        return any(re.match(pattern, url) for pattern in (cls._VALID_URL, SHARE_URL, PODCAST_URL))

    def _shared(self, url: str) -> str:
        """Where a spotify.link share link points: one request, then its final address or its landing page."""
        hint = "Open it in a browser and paste the open.spotify.com address it lands on."
        try:
            r = self.http.get(url)
        except ProviderError as e:
            raise ProviderError(f"That Spotify share link could not be opened ({e.message.rstrip('.')}).",
                                hint) from e
        landed = str(r.url)
        if not re.match(SHARE_URL, landed) and self.suitable(landed):
            return landed
        # Not sent on to Spotify, so this is a landing page, and its first link to an item or a podcast
        # is the one shared.
        if not re.match(WEB, landed) and (m := re.search(ITEM_LINK, r.text)):
            return m[0]
        raise UnsupportedURL("That Spotify share link did not lead to a track, album, playlist or artist.",
                             hint)

    def _real_extract(self, url: str) -> Resolved:
        if re.match(SHARE_URL, url):
            url = self._shared(url)
        if m := re.match(PODCAST_URL, url):
            what = "a podcast episode" if m["kind"] == "episode" else "a podcast"
            raise UnsupportedURL(f"That link is {what} on Spotify. Spotify links are read as tracks, albums, "
                                 "playlists or artists.",
                                 "Paste the podcast's feed address to read its episodes.")
        m = re.match(self._VALID_URL, url)
        if not m:
            raise UnsupportedURL(f"Not a Spotify track, album, playlist or artist link: {url}")
        kind, sid = m["kind"], m["id"]
        if not self.creds.configured:
            return self._public(kind, sid)
        canonical = f"https://open.spotify.com/{kind}/{sid}"
        if kind == "track":
            intents = [self._intent(self._api(f"/tracks/{sid}"), order=1)]
            title = intents[0].label
        elif kind == "album":
            album, intents = self._album(sid)
            title = album["name"]
        elif kind == "playlist":
            title = self._api(f"/playlists/{sid}", fields="name")["name"]
            intents = []
            for n, row in enumerate(self._pages(self._api(f"/playlists/{sid}/items", limit=50)), 1):
                t = row.get("item") or row.get("track") or {}
                if t.get("type") == "track" and t.get("id"):  # skips episodes and local files
                    intents.append(self._intent(t, order=n))
        else:
            title = self._api(f"/artists/{sid}")["name"]
            seen: set[str] = set()
            intents = []
            for a in self._pages(self._api(f"/artists/{sid}/albums", include_groups="album,single")):
                for t in self._album(a["id"])[1]:
                    ident = t.isrc or t.platform_id
                    if ident not in seen:
                        seen.add(ident)
                        intents.append(t.model_copy(update={"order": len(intents) + 1}))
        return Resolved(kind=kind, key=f"spotify:{kind}:{sid}", title=title, url=canonical, intents=intents)

    def _embed(self, kind: str, sid: str) -> dict:
        """The item as the embed page Spotify renders for everyone describes it."""
        entity, _ = public.spotify_embed(self.http.get(EMBED.format(kind=kind, sid=sid)).text)
        if (entity.get("id") or sid) != sid:
            raise ProviderError(f"Spotify's embed page for {sid} describes a different item.",
                                "Check the link.")
        return entity

    def _page(self, kind: str, sid: str, read: Callable[[str, str], Any]) -> tuple[Any, str]:
        """(what the item's own page adds to its embed, why it could not be fetched). Never fatal."""
        try:
            return read(self.http.get(PAGE.format(kind=kind, sid=sid)).text, f"spotify:{kind}:{sid}"), ""
        except ProviderError as e:
            return None, e.message.rstrip(".")
        except NEW_SHAPE:
            return None, ODD

    def _rows(self, entity: dict, album: bool) -> list[TrackIntent]:
        return [self._embed_intent(t, entity, n, album=album)
                for n, t in enumerate(entity.get("trackList") or [], 1)
                if str(t.get("uri") or "").startswith("spotify:track:")]

    def _public(self, kind: str, sid: str) -> Resolved:
        """No app registered, so read the pages Spotify renders for everyone. Only the embed is required."""
        entity = self._embed(kind, sid)
        name = entity.get("name") or sid
        warnings: list[str] = []
        short = False
        if kind == "track":
            intents = [self._embed_intent(entity, entity, 1, album=False)]
        elif kind == "album":
            intents = self._public_album(sid, entity, name, warnings)
        elif kind == "playlist":
            intents, short = self._public_playlist(sid, entity, name, warnings)
        else:
            intents = self._public_artist(sid, entity, name, warnings)
        return Resolved(kind=kind, key=f"spotify:{kind}:{sid}", title=name,
                        url=f"https://open.spotify.com/{kind}/{sid}", intents=intents, warnings=warnings,
                        partial=short or kind == "artist")  # an artist page shows only some releases

    def _public_album(self, sid: str, entity: dict, name: str, warnings: list[str]) -> list[TrackIntent]:
        details, why = self._page("album", sid, public.spotify_album)
        if not details or not any(details.values()):
            details = {}
            warnings.append(f"{name}: Spotify's album page could not be read "
                            f"({why or 'it carried no album details'}), so its tracks have no release date "
                            "and are numbered in running order on one disc.")
        return self._album_rows(entity, details, name, warnings)

    def _album_rows(self, entity: dict, details: dict, name: str, warnings: list[str]) -> list[TrackIntent]:
        """Album rows with the date, type and numbers found for them. A row with no number counts on."""
        rows, numbers = self._rows(entity, album=True), details.get("numbers")
        # What was not found stays as the embed has it.
        given: dict[str, Any] = {"release_date": details["date"]} if details.get("date") else {}
        if kind := RELEASE_TYPES.get(details.get("type")):
            # Spotify lists some longer releases as singles, so the EP cutoff used with an app applies too.
            given["release_type"] = self._release_type({"album_type": kind, "total_tracks": len(rows)})
        known, disc, track = 0, 1, 0
        out: list[TrackIntent] = []
        for i in rows:
            if at := (numbers or {}).get(f"spotify:track:{i.platform_id}"):
                (disc, track), known = at, known + 1
            else:
                track += 1
            out.append(i.model_copy(update=given | {"disc_number": disc, "track_number": track}))
        if numbers is not None and known < len(out):
            warnings.append(f"{name}: Spotify's album page gave disc and track numbers for {known} of "
                            f"{len(out)} tracks; the other {len(out) - known} are numbered in running order, "
                            "with no further disc breaks.")
        return out

    def _public_playlist(self, sid: str, entity: dict, name: str,
                         warnings: list[str]) -> tuple[list[TrackIntent], bool]:
        """The playlist's tracks, and whether it holds, or may hold, more of them."""
        intents, listed = self._rows(entity, album=False), len(entity.get("trackList") or [])
        page, why = self._page("playlist", sid, public.spotify_playlist)
        total = (page or {}).get("total")
        if total is None:
            more = (f"; the public page lists at most {PLAYLIST_ROWS}, so there may be more"
                    if listed >= PLAYLIST_ROWS else "")
            warnings.append(f"{name}: read {len(intents)} tracks. The playlist's size could not be checked "
                            f"({why or 'its page carried no track count'}){more}.")
        elif total > listed:
            warnings.append(f"{name}: read {len(intents)} of {total} tracks, which is all Spotify's public "
                            "page lists; the rest need a registered app.")
        # The first rows of the playlist page carry each track's own cover.
        covers = (page or {}).get("covers") or {}
        short = listed >= PLAYLIST_ROWS if total is None else total > listed
        return [i.model_copy(update={"artwork_url": covers.get(f"spotify:track:{i.platform_id}")})
                for i in intents], short

    def _public_artist(self, sid: str, entity: dict, name: str, warnings: list[str]) -> list[TrackIntent]:
        """Every release the artist's page lists, each read like an album link. A failed read ends it."""
        releases, why = self._page("artist", sid, public.spotify_releases)
        releases, read = releases or [], 0
        found: dict[str, TrackIntent] = {}
        heard: dict[tuple, list[float]] = {}
        for release in releases[:ARTIST_RELEASES]:
            try:
                rows = self._album_rows(self._embed("album", release["id"]), release, name, warnings)
            except (ProviderError, *NEW_SHAPE) as e:
                reason = e.message.rstrip(".") if isinstance(e, ProviderError) else ODD
                why = f"reading stopped at {release['name'] or release['id']}: {reason}"
                break
            for t in rows:
                # One recording on a single and on its album has two track ids, so names and length decide.
                name_of = (t.title.casefold(), tuple(a.casefold() for a in t.all_artists))
                lengths = heard.setdefault(name_of, [])
                if t.platform_id in found or any(abs((t.duration or 0) - d) <= 2 for d in lengths):
                    continue
                found[t.platform_id] = t
                lengths.append(t.duration or 0)
            read += 1
        if not found:
            why = why or ("its releases listed no tracks" if releases else "it listed none")
            warnings.append(f"{name}: no releases could be read from Spotify's artist page ({why}), so only "
                            f"the top {ARTIST_TOP} tracks from the public page are listed.")
            return self._rows(entity, album=False)
        if not why and len(releases) > ARTIST_RELEASES:
            why = f"the read stops at {ARTIST_RELEASES} releases"
        warnings.append(f"{name}: read {read} of the {len(releases)} release{'' if len(releases) == 1 else 's'} shown on Spotify's public "
                        f"artist page, {len(found)} track{'' if len(found) == 1 else 's'}{'; ' + why if why else ''}. The page shows the "
                        "first few releases of each kind. Each is read as one disc and dated to the year; "
                        "a registered app reads every album and single in full.")
        return [t.model_copy(update={"order": n}) for n, t in enumerate(found.values(), 1)]

    def _embed_intent(self, rec: dict, entity: dict, order: int, album: bool) -> TrackIntent:
        """One trackList entry, or the entity itself for a single track."""
        uri = str(rec.get("uri") or "")
        pid = uri.rsplit(":", 1)[-1] if uri.startswith("spotify:track:") else str(entity.get("id") or "")
        if rec.get("artists"):
            artists = [a["name"] for a in rec["artists"] if a.get("name")] or ["Unknown Artist"]
        else:
            # Spotify joins artists with a comma and a non-breaking space. A plain comma is part of a name.
            artists = [a.strip() for a in (rec.get("subtitle") or "").split(",\u00a0") if a.strip()]
            artists = artists or ["Unknown Artist"]
        released = (entity.get("releaseDate") or {}).get("isoString") or ""
        return TrackIntent(
            source_platform=self.name, platform_id=pid,
            source_url=f"https://open.spotify.com/track/{pid}" if pid else "",
            title=rec.get("title") or rec.get("name") or "",
            primary_artist=artists[0], all_artists=artists,
            album=entity.get("name") if album else None,
            album_artist=entity.get("subtitle") if album else None,
            release_type="album" if album else "single",
            release_date=released[:10] or None,
            track_number=order if album else None, disc_number=1 if album else None,
            duration=(rec.get("duration") or 0) / 1000 or None, explicit=rec.get("isExplicit"), order=order,
            # A playlist cover or an artist photo is not the cover of the tracks listed with it.
            artwork_url=public.spotify_artwork(entity) if album or rec is entity else None,
        )

    def search(self, query: str, limit: int = 10) -> list[TrackIntent]:
        try:
            page = self._api("/search", q=query, type="track", limit=min(limit, 10))
        except ProviderError as e:
            if self.creds.configured:
                raise
            raise ConfigError("Spotify will not search without a registered app.",
                              f"{e.message} Searching SoundCloud instead works with no setup.") from None
        return [self._intent(t, order=n) for n, t in enumerate(page["tracks"]["items"], 1) if t]

    def can_download(self, intent: TrackIntent) -> bool:
        return self.downloader is not None

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        """Spotify hosts no audio, so find the recording elsewhere and fetch that."""
        if self.downloader is None:
            raise AcquisitionUnavailable(
                "Spotify provides metadata; no file was found in your crate folders.",
                "Enable downloading with --download or download.enabled: true; mixcrate web enables it automatically.")
        return self.downloader.fetch(intent, dest, quality, progress)
