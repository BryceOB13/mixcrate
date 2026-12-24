"""SoundCloud metadata: the OAuth API when an app is registered, the web client's own API otherwise."""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..config import OAuthCredentials
from ..errors import AcquisitionUnavailable, ConfigError, ProviderError
from ..http import Http
from ..models import Resolved, TrackIntent
from . import public
from .base import AUDIO_EXTS, Extractor, split_title
from .ytdlp import Downloader

API = "https://api.soundcloud.com"
# The catalogue the web player itself reads. Its pages hand out a client id for it.
V2 = "https://api-v2.soundcloud.com"
HOME = "https://soundcloud.com/"
SECTIONS = {"likes": "likes/tracks", "reposts": "reposts/tracks", "tracks": "tracks"}
PUBLIC_SECTIONS = {"likes": "users/{user}/likes", "reposts": "stream/users/{user}/reposts",
                   "tracks": "users/{user}/tracks"}
APP_HINT = ("Register an app at https://soundcloud.com/you/apps and set MIXCRATE_SOUNDCLOUD_CLIENT_ID and "
            "MIXCRATE_SOUNDCLOUD_CLIENT_SECRET.")


class SoundCloudProvider(Extractor):
    name: ClassVar[str] = "soundcloud"
    _VALID_URL = (r"https?://(?:www\.|m\.)?soundcloud\.com/(?P<id>[\w-]+)"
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
            raise ProviderError(f"SoundCloud returned HTTP {r.status_code} for {urlsplit(url).path}.")
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError("SoundCloud returned something other than JSON.") from e

    def _pages(self, path: str):
        page = self._api(path, limit=200, linked_partitioning="true") if path.startswith("/") else self._api(path)
        seen = set()
        while page:
            yield from page.get("collection") or page.get("tracks") or []
            href = page.get("next_href")
            if not href:
                return
            if href in seen:
                raise ProviderError("SoundCloud repeated a page link instead of advancing the collection.")
            seen.add(href)
            page = self._api(href)

    @staticmethod
    def classify(url: str) -> tuple[str, str]:
        """Return (kind, canonical_url); kind is user, likes, reposts, tracks, playlist or track."""
        parts = [p for p in urlsplit(url).path.split("/") if p]
        base = "https://soundcloud.com/"
        if len(parts) == 1:
            return "user", base + parts[0]
        if parts[1] in SECTIONS:
            return parts[1], base + "/".join(parts[:2])
        if parts[1] == "sets" and len(parts) >= 3:
            return "playlist", base + "/".join(parts[:4])  # a 4th part is a private share token
        return "track", base + "/".join(parts[:3])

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
        return TrackIntent(
            source_platform=self.name, platform_id=str(t.get("urn") or t.get("id")),
            source_url=t.get("permalink_url") or "", title=title, primary_artist=artist, all_artists=[artist],
            album=album["title"] if album else None,
            album_artist=(album.get("user") or {}).get("username") if album else artist,
            release_type=album["playlist_type"] if album else "single",
            release_date=date, track_number=order if album else None, disc_number=1 if album else None,
            duration=t["duration"] / 1000 if t.get("duration") else None,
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

    def _collection(self, kind: str, user: dict) -> list[dict]:
        items = (self._pages(PUBLIC_SECTIONS[kind].format(user=user["id"])) if self.anonymous
                 else self._pages(f"/users/{user['urn']}/{SECTIONS[kind]}"))
        # Likes and reposts mix in whole playlists, and removed uploads arrive as shells with no title.
        return [t for t in (self._unwrap(i) for i in items)
                if t.get("title") and t.get("kind") in (None, "track")]

    def _real_extract(self, url: str) -> Resolved:
        self._match_id(url)
        kind, canonical = self.classify(url)
        if kind in SECTIONS or kind == "user":
            user = self._api("/resolve", url="/".join(canonical.split("/")[:4]))
            title, album = user["username"] + ("" if kind == "user" else f" {kind}"), None
            tracks = self._collection("tracks" if kind == "user" else kind, user)
        else:
            item = self._item(canonical)
            if item.get("kind") == "playlist":
                kind, title = "playlist", item["title"]
                album = self._album(item)
                tracks = self._complete(item.get("tracks") or [], canonical)
                if not tracks and item.get("urn"):
                    tracks = list(self._pages(f"/playlists/{item['urn']}/tracks"))
            elif item.get("kind") == "track":
                kind, title, tracks, album = "track", item["title"], [item], None
            else:
                raise ProviderError(f"SoundCloud resolved that link to an unsupported {item.get('kind')}.")
        intents = [self._intent(t, n, album) for n, t in enumerate(tracks, 1) if t.get("title")]
        return Resolved(kind=kind, key=f"soundcloud:{kind}:{urlsplit(canonical).path.strip('/')}",
                        title=title, url=canonical, intents=intents)

    def _complete(self, tracks: list[dict], canonical: str) -> list[dict]:
        """A logged-out payload inlines the first few tracks in full and then leaves id-only shells."""
        if not any(self._shell(t) for t in tracks):
            return tracks
        known = {t.get("id"): t for t in (self._hydrated(canonical) or {}).get("tracks") or []
                 if isinstance(t, dict) and t.get("title")}
        out = []
        for t in tracks:
            if not self._shell(t):
                out.append(t)
                continue
            full = known.get(t.get("id")) or self._track(t.get("id"))
            out.append(full or t)
        return out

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
            raise
        except ProviderError:
            # The original upload is gone or blocked, so look for the same recording somewhere else.
            return self.downloader.fetch(intent, dest, quality, progress,
                                         avoid=frozenset({intent.platform_id, intent.source_url}))
