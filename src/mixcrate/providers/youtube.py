"""YouTube metadata: the Data API when a key is configured, the public pages otherwise."""
from __future__ import annotations

import re
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

from ..config import YouTubeCredentials
from ..errors import AcquisitionUnavailable, ConfigError, ProviderError, UnsupportedURL
from ..http import Http
from ..models import Resolved, TrackIntent
from . import public
from .base import Extractor, split_title
from .ytdlp import Downloader

API = "https://www.googleapis.com/youtube/v3"
WATCH = "https://www.youtube.com/watch?v={}"
PLAYLIST = "https://www.youtube.com/playlist?list={}"
CHANNEL = {"channel": "https://www.youtube.com/channel/{}/videos",
           "handle": "https://www.youtube.com/{}/videos",
           "username": "https://www.youtube.com/user/{}/videos"}
PAGE_LIMIT = 100
KEY_HINT = "Create one in Google Cloud Console and set MIXCRATE_YOUTUBE_API_KEY."


def parse_duration(iso: str) -> float | None:
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", iso or "")
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return float(d * 86400 + h * 3600 + mi * 60 + s) or None


class YouTubeProvider(Extractor):
    name: ClassVar[str] = "youtube"
    _VALID_URL = r"https?://(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)/(?P<id>.+)"

    def __init__(self, http: Http, creds: YouTubeCredentials, downloader: Downloader | None = None):
        super().__init__(http)
        self.creds = creds
        self.downloader = downloader

    @staticmethod
    def classify(url: str) -> tuple[str, str]:
        u = urlsplit(url)
        q, parts = parse_qs(u.query), [p for p in u.path.split("/") if p]
        if u.netloc.endswith("youtu.be") and parts:
            return "video", parts[0]
        if parts[:1] == ["watch"] and "v" in q:  # a video opened from a playlist is still one video
            return "video", q["v"][0]
        if "list" in q:
            return "playlist", q["list"][0]
        if parts and parts[0] in {"shorts", "live", "embed"} and len(parts) > 1:
            return "video", parts[1]
        if parts and parts[0] == "channel" and len(parts) > 1:
            return "channel", parts[1]
        if parts and parts[0].startswith("@"):
            return "handle", parts[0]
        if parts and parts[0] == "user" and len(parts) > 1:
            return "username", parts[1]
        raise UnsupportedURL(f"Unrecognized YouTube link: {url}", "Use a video, playlist, channel or @handle link.")

    def can_download(self, intent: TrackIntent) -> bool:
        return self.downloader is not None

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        if self.downloader is None:
            raise AcquisitionUnavailable("YouTube provides metadata; no file was found in your crate folders.",
                                         'Install the download extra: pip install "mixcrate[download]"')
        url = intent.source_url or WATCH.format(intent.platform_id)
        try:
            return self.downloader.download(url, dest, quality, progress)
        except AcquisitionUnavailable:
            raise
        except ProviderError:
            # Taken down, blocked or region-locked, so the same recording gets another upload's turn.
            return self.downloader.fetch(intent, dest, quality, progress,
                                         avoid=frozenset({intent.platform_id, intent.source_url}))

    def _api(self, path: str, **params) -> dict:
        if not self.creds.api_key:
            raise ConfigError("A YouTube Data API key is not configured.", KEY_HINT)
        return self._download_json(f"{API}/{path}", params=params, headers={"X-Goog-Api-Key": self.creds.api_key})

    def _videos(self, ids: list[str], album: str | None = None) -> list[TrackIntent]:
        found = {}
        for i in range(0, len(ids), 50):
            page = self._api("videos", part="snippet,contentDetails", id=",".join(ids[i:i + 50]), maxResults=50)
            found |= {v["id"]: v for v in page["items"]}
        out = []
        for n, vid in enumerate(ids, 1):
            if not (v := found.get(vid)):  # private or deleted
                continue
            s = v["snippet"]
            artist, title = split_title(s["title"], s["channelTitle"])
            thumbs = sorted((s.get("thumbnails") or {}).values(), key=lambda t: t.get("width") or 0)
            out.append(TrackIntent(
                source_platform=self.name, platform_id=vid, source_url=WATCH.format(vid),
                title=title, primary_artist=artist, all_artists=[artist], album=album, album_artist=artist,
                release_type="album" if album else "single", release_date=s["publishedAt"][:10],
                track_number=n if album else None, disc_number=1 if album else None,
                duration=parse_duration(v["contentDetails"]["duration"]),
                artwork_url=thumbs[-1]["url"] if thumbs else None, order=n))
        return out

    def _playlist_ids(self, playlist_id: str) -> list[str]:
        ids, token = [], None
        while True:
            params = {"part": "contentDetails", "playlistId": playlist_id, "maxResults": 50}
            page = self._api("playlistItems", **params, **({"pageToken": token} if token else {}))
            ids += [i["contentDetails"]["videoId"] for i in page["items"]]
            if not (token := page.get("nextPageToken")):
                return ids

    def _real_extract(self, url: str) -> Resolved:
        kind, vid = self.classify(url)
        if not self.creds.api_key:
            return self._public(kind, vid)
        if kind == "video":
            intents = self._videos([vid])
            if not intents:
                raise ProviderError("That YouTube video is private or does not exist.")
            return Resolved(kind="track", key=f"youtube:video:{vid}", title=intents[0].label,
                            url=intents[0].source_url, intents=intents)
        if kind == "playlist":
            items = self._api("playlists", part="snippet", id=vid)["items"]
            if not items:
                raise ProviderError("That YouTube playlist is private or does not exist.")
            title = items[0]["snippet"]["title"]
            # OLAK5uy_ ids are auto-generated album playlists; the rest are ordinary playlists.
            album = re.sub(r"^Album - ", "", title) if vid.startswith("OLAK5uy_") else None
            return Resolved(kind="album" if album else "playlist", key=f"youtube:playlist:{vid}", title=title,
                            url=PLAYLIST.format(vid), intents=self._videos(self._playlist_ids(vid), album))
        param = {"channel": "id", "handle": "forHandle", "username": "forUsername"}[kind]
        items = self._api("channels", part="snippet,contentDetails", **{param: vid}).get("items")
        if not items:
            raise ProviderError("That YouTube channel does not exist.")
        c = items[0]
        return Resolved(kind="user", key=f"youtube:channel:{c['id']}", title=c["snippet"]["title"],
                        url=f"https://www.youtube.com/channel/{c['id']}",
                        intents=self._videos(self._playlist_ids(c["contentDetails"]["relatedPlaylists"]["uploads"])))

    def _public(self, kind: str, vid: str) -> Resolved:
        """No key configured, so read the page YouTube renders for logged-out visitors."""
        if kind == "video":
            return self._public_video(vid)
        page = PLAYLIST.format(vid) if kind == "playlist" else CHANNEL[kind].format(vid)
        html = self.http.get(page).text
        try:
            tree = public.youtube_initial_data(html)
        except ProviderError:
            tree = {}
        entries = public.youtube_entries(tree)
        title = self._page_title(tree) or ("YouTube playlist" if kind == "playlist" else "YouTube channel")
        if not entries:
            entries = self._flat_entries(page)
        if kind != "playlist":  # a channel's videos all belong to the channel it sits on
            entries = [e | {"author": e.get("author") or title} for e in entries]
        warnings = []
        if not entries:
            raise ProviderError(f"YouTube served no videos for {page}.",
                                "The page may be private, region-locked or behind a consent wall.")
        if len(entries) >= PAGE_LIMIT or len(entries) % 30 == 0:
            warnings.append(f"{title}: YouTube's public page lists only part of it; a Data API key "
                            "returns the whole thing.")
        intents = [self._intent(e, n, album=title if kind == "playlist" and vid.startswith("OLAK5uy_") else None)
                   for n, e in enumerate(entries, 1)]
        if kind == "playlist":
            album = re.sub(r"^Album - ", "", title) if vid.startswith("OLAK5uy_") else None
            return Resolved(kind="album" if album else "playlist", key=f"youtube:playlist:{vid}", title=title,
                            url=PLAYLIST.format(vid), intents=intents, warnings=warnings)
        return Resolved(kind="user", key=f"youtube:channel:{vid}", title=title, url=page, intents=intents,
                        warnings=warnings)

    def _public_video(self, vid: str) -> Resolved:
        html = self.http.get(WATCH.format(vid)).text
        details = public.youtube_player(html).get("videoDetails") or {}
        if not details.get("videoId"):
            raise ProviderError(f"YouTube served no player data for {vid}.",
                                "Use a Data API key, or download the video directly with yt-dlp.")
        artist, title = split_title(details.get("title") or "", details.get("author") or "Unknown Artist")
        thumbs = sorted(((details.get("thumbnail") or {}).get("thumbnails") or []),
                        key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
        micro = (public.youtube_player(html).get("microformat") or {}).get("playerMicroformatRenderer") or {}
        intent = TrackIntent(
            source_platform=self.name, platform_id=vid, source_url=WATCH.format(vid),
            title=title, primary_artist=artist, all_artists=[artist],
            release_type="single", release_date=(micro.get("publishDate") or "")[:10] or None,
            disc_number=1, duration=float(details["lengthSeconds"]) if details.get("lengthSeconds") else None,
            artwork_url=thumbs[-1]["url"] if thumbs else None, order=1)
        return Resolved(kind="track", key=f"youtube:video:{vid}", title=intent.label,
                        url=intent.source_url, intents=[intent])

    @staticmethod
    def _page_title(tree: dict) -> str | None:
        for renderer in ("playlistMetadataRenderer", "channelMetadataRenderer"):
            for node in public.walk(tree, renderer):
                if isinstance(node, dict) and node.get("title"):
                    return node["title"]
        return None

    def _flat_entries(self, page: str) -> list[dict]:
        """Last resort: let yt-dlp list the page when the markup has moved on."""
        if self.downloader is None:
            return []
        try:
            info = self.downloader.extract(page, flat=True)
        except ProviderError:
            return []
        return [{"id": e.get("id"), "title": e.get("title") or "",
                 "author": e.get("uploader") or e.get("channel") or "", "duration": e.get("duration"),
                 "thumbnail": e.get("thumbnail")} for e in info.get("entries") or [] if (e or {}).get("id")]

    def _intent(self, entry: dict, order: int, album: str | None = None) -> TrackIntent:
        artist, title = split_title(entry.get("title") or "", entry.get("author") or "Unknown Artist")
        return TrackIntent(
            source_platform=self.name, platform_id=entry["id"], source_url=WATCH.format(entry["id"]),
            title=title, primary_artist=artist, all_artists=[artist], album=album, album_artist=artist,
            release_type="album" if album else "single",
            track_number=order if album else None, disc_number=1 if album else None,
            duration=entry.get("duration"), artwork_url=entry.get("thumbnail"), order=order)
