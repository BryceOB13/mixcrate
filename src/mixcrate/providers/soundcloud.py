"""SoundCloud API client: tracks, playlists, users, likes and reposts."""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

from ..config import OAuthCredentials
from ..errors import AcquisitionUnavailable, ConfigError, ProviderError
from ..http import Http
from ..models import Resolved, TrackIntent
from .base import AUDIO_EXTS, Extractor, split_title
from .ytdlp import Downloader

API = "https://api.soundcloud.com"
SECTIONS = {"likes": "likes/tracks", "reposts": "reposts/tracks", "tracks": "tracks"}


class SoundCloudProvider(Extractor):
    name: ClassVar[str] = "soundcloud"
    _VALID_URL = (r"https?://(?:www\.|m\.)?soundcloud\.com/(?P<id>[\w-]+)"
                  r"(?:/(?P<rest>[\w/-]+))?/?(?:[?#].*)?$")

    def __init__(self, http: Http, creds: OAuthCredentials, downloader: Downloader | None = None):
        super().__init__(http)
        self.creds = creds
        self.downloader = downloader
        self._token, self._expires = creds.access_token, float("inf") if creds.access_token else 0.0
        self._lock = threading.Lock()

    def _auth(self) -> dict:
        if not self.creds.configured:
            raise ConfigError("SoundCloud credentials are not configured.",
                              "Register an app at https://soundcloud.com/you/apps and set "
                              "MIXCRATE_SOUNDCLOUD_CLIENT_ID and MIXCRATE_SOUNDCLOUD_CLIENT_SECRET.")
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
        url = path if path.startswith("https://") else API + path
        if not url.startswith(API + "/"):
            raise ProviderError("SoundCloud returned an unexpected API URL.")
        return self._download_json(url, headers=self._auth(), params=params or None)

    def _pages(self, path: str):
        page = self._api(path, limit=200, linked_partitioning="true")
        while page:
            yield from page.get("collection") or []
            page = self._api(page["next_href"]) if page.get("next_href") else None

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
        if t.get("release_year"):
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
            duration=t["duration"] / 1000 if t.get("duration") else None, isrc=t.get("isrc") or None,
            artwork_url=re.sub(r"-large(\.\w+)", r"-t500x500\1", art) if art else None, order=order,
            genre=t.get("genre") or None, purchase_url=t.get("purchase_url") or None,
            download_url=t.get("download_url") if t.get("downloadable") else None,
        )

    def _real_extract(self, url: str) -> Resolved:
        self._match_id(url)
        kind, canonical = self.classify(url)
        if kind in SECTIONS or kind == "user":
            user = self._api("/resolve", url="/".join(canonical.split("/")[:4]))
            section = SECTIONS.get(kind, "tracks")
            tracks = list(self._pages(f"/users/{user['urn']}/{section}"))
            title, album = user["username"] + ("" if kind == "user" else f" {kind}"), None
        else:
            item = self._api("/resolve", url=canonical)
            if item.get("kind") == "playlist":
                kind, title = "playlist", item["title"]
                tracks = list(self._pages(f"/playlists/{item['urn']}/tracks"))
                pt = (item.get("playlist_type") or item.get("type") or "").lower()
                # User-made playlists are not releases, so their tracks stay singles.
                album = item | {"playlist_type": pt} if pt in {"album", "ep", "single", "compilation"} else None
            elif item.get("kind") == "track":
                kind, title, tracks, album = "track", item["title"], [item], None
            else:
                raise ProviderError(f"SoundCloud resolved that link to an unsupported {item.get('kind')}.")
        intents = [self._intent(t, n, album) for n, t in enumerate(tracks, 1) if t.get("title")]
        return Resolved(kind=kind, key=f"soundcloud:{kind}:{urlsplit(canonical).path.strip('/')}",
                        title=title, url=canonical, intents=intents)

    def search(self, query: str, limit: int = 10) -> list[TrackIntent]:
        page = self._api("/tracks", q=query, limit=limit, linked_partitioning="true")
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
        raw = self.http.download(intent.download_url, dest.with_name(dest.name + ".download"), self._auth(), progress)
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
        return self.downloader.download(intent.source_url, dest, quality, progress)
