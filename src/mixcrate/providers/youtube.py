"""YouTube metadata: the Data API when a key is configured, the public pages otherwise."""
from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

from ..config import YouTubeCredentials
from ..errors import AcquisitionUnavailable, ConfigError, ProviderError, UnsupportedURL
from ..http import Http
from ..models import Resolved, TrackIntent
from . import public
from .base import Extractor, split_title
from .streams import audio_extension
from .ytdlp import COOKIE_HINT, Downloader

API = "https://www.googleapis.com/youtube/v3"
WATCH = "https://www.youtube.com/watch?v={}"
PLAYLIST = "https://www.youtube.com/playlist?list={}"
BROWSE = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"
# Filled with the channel's id or name, then the tab.
CHANNEL = {"channel": "https://www.youtube.com/channel/{}/{}",
           "handle": "https://www.youtube.com/{}/{}",
           "username": "https://www.youtube.com/user/{}/{}",
           "custom": "https://www.youtube.com/c/{}/{}"}
TABS = {"videos", "streams", "releases"}
LIST_CAP = 5000  # videos read from one playlist or channel tab
RELEASE_CAP = 100  # albums read from one channel, each of them a page of its own
GIVE_UP = 3  # albums in a row that fail to load before the rest are left alone
# What reading a page raises when the page came back in a new shape.
SHAPE = (AttributeError, KeyError, TypeError)
KEY_HINT = "Create one in Google Cloud Console and set MIXCRATE_YOUTUBE_API_KEY."


def parse_duration(iso: str) -> float | None:
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", iso or "")
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return float(d * 86400 + h * 3600 + mi * 60 + s) or None


class YouTubeProvider(Extractor):
    name: ClassVar[str] = "youtube"
    _VALID_URL = r"https?://(?:(?:www|m|music)\.)?(?:youtube\.com|youtube-nocookie\.com|youtu\.be)/(?P<id>.+)"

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
        if parts and parts[0] == "c" and len(parts) > 1:  # the older custom channel address
            return "custom", parts[1]
        raise UnsupportedURL(f"Unrecognized YouTube link: {url}", "Use a video, playlist, channel or @handle link.")

    @staticmethod
    def tab(url: str) -> str:
        """The tab a channel link names: videos, streams or releases. Any other channel link means videos."""
        parts = [p for p in urlsplit(url).path.split("/") if p]
        at = 1 if parts and parts[0].startswith("@") else 2
        named = "".join(parts[at:at + 1]).lower()
        if named == "playlists":
            raise UnsupportedURL(f"That link opens a channel's Playlists tab, which holds many lists: {url}",
                                 "Open the playlist you want there and paste its link.")
        return named if named in TABS else "videos"

    @staticmethod
    def _keyed(kind: str, tab: str) -> bool:
        """Whether the Data API answers for a link. It lists a channel's uploads as one list, and finds a
        channel by id, handle or user name."""
        return tab == "videos" and kind != "custom"

    def search(self, query: str, limit: int = 10) -> list[TrackIntent]:
        """Search the same public results page a logged-out visitor sees."""
        html = self.http.get("https://www.youtube.com/results", params={"search_query": query}).text
        entries = public.youtube_entries(public.youtube_initial_data(html))
        return [self._intent(entry, n) for n, entry in enumerate(entries[:limit], 1)]

    def native_download(self, url: str, dest: Path, quality: str = "best", progress=None) -> Path:
        """Download only audio URLs YouTube supplies directly; never decipher a protected signature."""
        if quality == "lossless":
            raise AcquisitionUnavailable("YouTube streams are lossy, so there is no lossless copy to fetch.",
                                         "Set quality: best to accept the lossy stream.")
        kind, vid = self.classify(url)
        if kind != "video":
            raise ProviderError("The native YouTube downloader accepts one video at a time.")
        watch = WATCH.format(vid)
        player = public.youtube_player(self.http.get(watch).text)
        play = player.get("playabilityStatus") or {}
        if play.get("status") not in (None, "OK"):
            reason = play.get("reason") or play.get("status") or "This video is not playable."
            hint = COOKIE_HINT if play.get("status") == "LOGIN_REQUIRED" else None
            raise ProviderError(f"YouTube would not serve this video: {reason}", hint)
        streaming = player.get("streamingData") or {}
        formats = (streaming.get("formats") or []) + (streaming.get("adaptiveFormats") or [])
        direct = [f for f in formats if isinstance(f, dict) and f.get("url")
                  and str(f.get("mimeType") or "").lower().startswith("audio/")]
        if not direct:
            raise ProviderError(
                "YouTube supplied no directly downloadable audio URL for this video.",
                'The optional yt-dlp fallback handles more stream forms: pip install "mixcrate[download]"')

        def rank(fmt: dict) -> tuple[int, int]:
            bitrate = int(fmt.get("averageBitrate") or fmt.get("bitrate") or 0)
            return (bitrate, int(fmt.get("contentLength") or 0))

        chosen = max(direct, key=rank)
        ext = audio_extension(chosen.get("mimeType") or "", chosen["url"])
        return self.http.download(chosen["url"], dest.with_name(f"{dest.name}.{ext}"),
                                  headers={"Referer": watch}, progress=progress)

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
        tab = self.tab(url) if kind in CHANNEL else "videos"
        if not self.creds.api_key or not self._keyed(kind, tab):
            return self._public(kind, vid, tab)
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

    def _public(self, kind: str, vid: str, tab: str = "videos") -> Resolved:
        """Read the page YouTube renders for logged-out visitors. This is the source when no key is
        configured, and for the links the Data API has no list for."""
        if kind == "video":
            return self._public_video(vid)
        page = PLAYLIST.format(vid) if kind == "playlist" else CHANNEL[kind].format(vid, tab)
        html = self.http.get(page).text
        try:
            tree = public.youtube_initial_data(html)
        except ProviderError:
            tree = {}
        named = self._page_title(tree)
        title = named or ("YouTube playlist" if kind == "playlist" else "YouTube channel")
        shown = public.youtube_tab(tree) if kind != "playlist" else None
        if tab == "streams" and shown not in (None, tab):  # YouTube showed another tab in its place
            raise ProviderError(f"{title} has no Live tab on YouTube.",
                                "Use the channel link itself for its videos.")
        # A channel with no Videos tab answers with Home: a few videos, and shelves of albums if it has any.
        home = kind != "playlist" and tab == "videos" and shown not in (None, tab)
        if kind != "playlist" and (tab == "releases" or home or not public.youtube_entries(tree)):
            albums, why = self._albums(html, tree)
            if albums or tab == "releases":
                return self._releases(vid, tab, page, title, albums, why)
        entries, why = self._rows(html, tree, public.youtube_entries, LIST_CAP)
        if kind != "playlist" and named and shown in (None, tab):
            # On its own tab every video is the channel's. Rows past the first page carry a view count
            # where the name would be, so the channel is credited whatever the row says.
            entries = [e | {"author": named} for e in entries]
        if not entries:
            entries = self._flat_entries(page)
        if kind != "playlist":  # a channel's videos all belong to the channel it sits on
            entries = [e | {"author": e.get("author") or title} for e in entries]
        warnings = []
        if not entries:
            raise ProviderError(f"YouTube served no videos for {page}.",
                                "The page may be private, region-locked or behind a consent wall.")
        total = public.youtube_total(tree)  # only a playlist page states one
        # Either warning this list can get says it was read in part, and the result is marked the same way.
        if why and not (total and len(entries) >= total):
            hint = " A Data API key reads the whole list." if self._keyed(kind, tab) else ""
            warnings.append(self._short(title, len(entries), total, "videos", why) + hint)
        elif home:
            warnings.append(f"{title} has no Videos tab on YouTube, so only what its Home page shows is listed.")
        album = re.sub(r"^Album - ", "", title) if kind == "playlist" and vid.startswith("OLAK5uy_") else None
        intents = [self._intent(e, n, album=album) for n, e in enumerate(entries, 1)]
        if kind == "playlist":
            return Resolved(kind="album" if album else "playlist", key=f"youtube:playlist:{vid}", title=title,
                            url=PLAYLIST.format(vid), intents=intents, warnings=warnings,
                            partial=bool(warnings))
        key, name = self._named(vid, title, tab)
        return Resolved(kind="user", key=key, title=name, url=page, intents=intents, warnings=warnings,
                        partial=bool(warnings))

    def _albums(self, html: str, tree: dict) -> tuple[list[dict], str | None]:
        """The albums a channel page lists: a Releases grid read to its end, or an album shelf together
        with the whole list that sits behind the shelf's title."""
        albums, why = self._rows(html, tree, public.youtube_albums, RELEASE_CAP)
        for token in public.youtube_shelves(tree):
            more, lost = self._rows(html, {}, public.youtube_albums, RELEASE_CAP, token)
            have = {a["id"] for a in albums}
            albums, why = albums + [a for a in more if a["id"] not in have], why or lost
        if len(albums) > RELEASE_CAP:
            return albums[:RELEASE_CAP], f"stopped at the limit of {RELEASE_CAP} for one link"
        return albums, why

    def _rows(self, html: str, tree: dict, read: Callable[[dict], list[dict]], cap: int,
              token: str | None = None) -> tuple[list[dict], str | None]:
        """The rows of a list: those on the page, then each further page its continuation leads to.
        A `token` given by the caller is asked first, in place of the page's own.

        The second value is None when the list was read to its end. Otherwise it says what stopped the
        reading, and the rows read up to there are kept.
        """
        rows = {r["id"]: r for r in read(tree)}
        # A page whose own rows could not be read has further pages in the same markup, so none is asked for.
        token = token or (public.youtube_continuation(tree) if rows else None)
        client, asked = public.youtube_client(html), set()
        while token and len(rows) < cap:
            if token in asked:
                return list(rows.values()), "YouTube pointed back at a page already read"
            asked.add(token)
            try:
                more = self._browse(token, client)
                fresh = {r["id"]: r for r in read(more) if r["id"] not in rows}
                token = public.youtube_continuation(more)
            except ProviderError as e:
                return list(rows.values()), f"the next page did not load ({e.message.rstrip('.')})"
            except SHAPE:
                return list(rows.values()), "the next page came back in a shape that could not be read"
            if not fresh:
                return list(rows.values()), "the next page had nothing new"
            rows |= fresh
        if token or len(rows) > cap:
            return list(rows.values())[:cap], f"stopped at the limit of {cap} for one link"
        return list(rows.values()), None

    def _browse(self, token: str, client: dict | None) -> dict:
        """One more page of a list, asked for the way the page's own script asks."""
        if client is None:
            raise ProviderError("the page carried no client version to ask with")
        r = self.http.request("POST", BROWSE, json={"context": {"client": client}, "continuation": token})
        if r.is_error:
            raise ProviderError(f"YouTube answered HTTP {r.status_code}")
        try:
            more = r.json()
        except ValueError:
            more = None
        if not isinstance(more, dict):
            raise ProviderError("YouTube answered with something other than a page of the list")
        return more

    def _releases(self, vid: str, tab: str, page: str, title: str, albums: list[dict],
                  why: str | None) -> Resolved:
        """A channel's albums in the order the channel lists them, each read the way its own link is."""
        if not albums:
            raise ProviderError(f"YouTube served no releases for {page}.",
                                "The channel may have no Releases tab, or the page is behind a consent wall.")
        warnings = [self._short(title, len(albums), None, "releases", why)] if why else []
        intents: list[TrackIntent] = []
        seen: set[str] = set()
        failed: list[str] = []
        streak = left = 0
        part = bool(why)  # albums left unlisted, unread or cut short all leave tracks of the channel out
        for tried, album in enumerate(albums, 1):
            try:
                one = self._real_extract(PLAYLIST.format(album["id"]))
            except (ProviderError, *SHAPE):
                failed.append(album["title"] or album["id"])
                streak += 1
                if streak == GIVE_UP:  # YouTube has most likely stopped answering, so the rest would fail too
                    left = len(albums) - tried
                    break
                continue
            streak = 0
            warnings += one.warnings
            part = part or one.partial
            for i in one.intents:
                if i.platform_id not in seen:  # a video on two releases is filed under the first
                    seen.add(i.platform_id)
                    intents.append(i.model_copy(update={"order": len(intents) + 1}))
        if not intents:
            listed = "1 release" if len(albums) == 1 else f"{len(albums)} releases"
            raise ProviderError(f"YouTube lists {listed} for {title}, and none could be read.",
                                "The albums may be private or region-locked. Try one album link on its own.")
        if failed:
            names = ", ".join(failed[:5]) + (f" and {len(failed) - 5} more" if len(failed) > 5 else "")
            after = "the one that follows was" if left == 1 else f"the {left} that follow were"
            rest = f" After {GIVE_UP} in a row, {after} not tried." if left else ""
            warnings.append(f"{title}: {len(failed)} of {len(albums)} releases did not load ({names}).{rest}")
        key, name = self._named(vid, title, tab)
        return Resolved(kind="user", key=key, title=name, url=page, intents=intents, warnings=warnings,
                        partial=part or bool(failed))

    @staticmethod
    def _short(title: str, read: int, total: int | None, what: str, why: str) -> str:
        """The warning for a list read in part: how many rows, out of how many when the page says."""
        count = f"{read} of {total}" if total and total > read else str(read)
        what = what[:-1] if count == "1" else what  # one video, one release
        return f"{title}: read {count} {what}, then {why}."

    @staticmethod
    def _named(vid: str, title: str, tab: str) -> tuple[str, str]:
        """Collection key and title of a channel tab. Videos keep the channel's own key and name, and
        each other tab is a collection of its own."""
        if tab == "videos":
            return f"youtube:channel:{vid}", title
        return f"youtube:channel:{vid}/{tab}", f"{title} {tab}"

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
