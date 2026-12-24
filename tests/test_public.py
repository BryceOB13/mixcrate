"""What each service gives a logged-out visitor, and what still needs an account."""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from mixcrate.config import Download, Network, OAuthCredentials, YouTubeCredentials
from mixcrate.errors import AcquisitionUnavailable, ProviderError
from mixcrate.http import Http
from mixcrate.models import Resolved, TrackIntent
from mixcrate.providers import SoundCloudProvider, SpotifyProvider, YouTubeProvider
from mixcrate.providers.registry import Registry
from mixcrate.providers.ytdlp import Downloader

TRACK_ID, ALBUM_ID, PLAYLIST_ID, ARTIST_ID = "t" * 22, "a" * 22, "p" * 22, "r" * 22
TRACK = f"https://open.spotify.com/track/{TRACK_ID}"
ALBUM = f"https://open.spotify.com/album/{ALBUM_ID}"
PLAYLIST = f"https://open.spotify.com/playlist/{PLAYLIST_ID}"
ARTIST = f"https://open.spotify.com/artist/{ARTIST_ID}"
SET = "https://soundcloud.com/ada-finch/sets/pier-tapes"


# Small copies of what each service puts in its public pages, with made-up artists and tracks.

def spotify_page(kind: str, name: str, subtitle: str, **fields) -> bytes:
    cover = {"image": [{"url": f"https://img.example.test/{side}.jpg", "maxHeight": side, "maxWidth": side}
                       for side in (300, 64, 640)]}
    return embed({"type": kind, "name": name, "title": name, "subtitle": subtitle, "duration": 0,
                  "releaseDate": None, "isExplicit": False, "visualIdentity": cover} | fields)


def spotify_rows(*titles: str) -> list[dict]:
    return [{"uri": f"spotify:track:{n:022d}", "title": t, "subtitle": "Ada Finch", "duration": 200000 + n,
             "isExplicit": False} for n, t in enumerate(titles, 1)]


def hydration(*entries: tuple[str, dict]) -> bytes:
    data = [{"hydratable": "apiClient", "data": {"id": "public-client", "isExpiring": True}}]
    data += [{"hydratable": name, "data": payload} for name, payload in entries]
    return f"<html><script>window.__sc_hydration = {json.dumps(data)};</script></html>".encode()


def cloud(n: int, title: str) -> dict:
    slug = title.lower().replace(" ", "-")
    return {"id": n, "kind": "track", "urn": f"soundcloud:tracks:{n}", "title": title, "duration": 213886,
            "permalink_url": f"https://soundcloud.com/ada-finch/{slug}", "genre": "Electronic",
            "artwork_url": "https://img.example.test/cloud-large.jpg", "created_at": "2024-03-01T10:00:00Z",
            "release_date": "2024-02-02T00:00:00Z", "downloadable": True,
            "publisher_metadata": {"artist": "Ada Finch", "isrc": f"USTST24000{n:02d}"},
            "user": {"id": 7, "urn": "soundcloud:users:7", "username": "Ada Finch"}}


def lockup(vid: str, title: str, length: str, line: str) -> dict:
    """One video of a list page. `line` is the row under the title: a channel name, or a view count."""
    badge = {"thumbnailBottomOverlayViewModel": {"badges": [{"thumbnailBadgeViewModel": {"text": length}}]}}
    image = {"sources": [{"url": f"https://img.example.test/{vid}.jpg", "width": 360, "height": 202}]}
    part = {"text": {"content": line}}
    if line.endswith("views"):
        part = {"text": {"content": line.split()[0]}, "accessibilityLabel": line}
    rows = {"contentMetadataViewModel": {"metadataRows": [{"metadataParts": [part]}]}}
    return {"lockupViewModel": {
        "contentId": vid, "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
        "contentImage": {"thumbnailViewModel": {"image": image, "overlays": [badge]}},
        "metadata": {"lockupMetadataViewModel": {"title": {"content": title}, "metadata": rows}}}}


def youtube_page(renderer: str, title: str, *items: dict) -> bytes:
    tree = {"metadata": {renderer: {"title": title}}, "contents": {"items": list(items)}}
    return f"<html><script>var ytInitialData = {json.dumps(tree)};</script></html>".encode()


def watch_page(title: str, author: str, seconds: int, published: str) -> bytes:
    thumbs = [{"url": f"https://img.example.test/{name}.jpg", "width": w, "height": h}
              for name, w, h in (("hqdefault", 168, 94), ("maxresdefault", 1280, 720))]
    player = {"videoDetails": {"videoId": VIDEO, "title": title, "lengthSeconds": str(seconds), "author": author,
                               "thumbnail": {"thumbnails": thumbs}},
              "microformat": {"playerMicroformatRenderer": {"publishDate": published}}}
    return f"<html><script>var ytInitialPlayerResponse = {json.dumps(player)};</script></html>".encode()


VIDEO = "video000001"
SC_HOME = hydration()
SONGS = [cloud(1, "Low Water"), cloud(2, "Pier Tapes"), cloud(3, "Slack Tide")]
SC_SET = {"id": 18, "kind": "playlist", "title": "Pier Tapes", "permalink_url": SET, "set_type": "album",
          "is_album": True, "track_count": 3, "release_date": "2024-02-02T00:00:00Z",
          "user": SONGS[0]["user"], "tracks": SONGS}


def http_for(routes: list[tuple[str, object]]) -> Http:
    """Serve the handful of URLs a provider is allowed to open; anything else fails the test."""

    def handler(request: httpx.Request) -> httpx.Response:
        for pattern, reply in routes:
            if re.search(pattern, str(request.url)):
                if isinstance(reply, httpx.Response):
                    return reply
                return httpx.Response(200, content=reply) if isinstance(reply, bytes) else httpx.Response(200, json=reply)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    h = Http(Network(requests_per_second=10000, retries=0), httpx.MockTransport(handler))
    h.sleep = lambda s: None
    return h


def embed(entity: dict) -> bytes:
    """The shape Spotify's embed page renders for any item."""
    state = {"data": {"entity": entity}, "settings": {"session": {"accessToken": "t"}}}
    body = json.dumps({"props": {"pageProps": {"state": state}}})
    return f'<script id="__NEXT_DATA__" type="application/json">{body}</script>'.encode()


def spotify(routes) -> SpotifyProvider:
    return SpotifyProvider(http_for(routes), OAuthCredentials())


def soundcloud(routes) -> SoundCloudProvider:
    return SoundCloudProvider(http_for(routes), OAuthCredentials())


def youtube(routes, downloader=None) -> YouTubeProvider:
    return YouTubeProvider(http_for(routes), YouTubeCredentials(), downloader)


def test_a_spotify_track_is_read_from_its_embed_page():
    page = spotify_page("track", "Low Water", "", id=TRACK_ID, uri=f"spotify:track:{TRACK_ID}", duration=213560,
                        artists=[{"name": "Ada Finch"}], releaseDate={"isoString": "2024-02-02T00:00:00Z"})
    r = spotify([(rf"open\.spotify\.com/embed/track/{TRACK_ID}", page)]).resolve(TRACK)
    assert (r.kind, r.title, r.warnings) == ("track", "Low Water", [])
    i = r.intents[0]
    assert (i.title, i.primary_artist, i.duration, i.release_date) == (
        "Low Water", "Ada Finch", 213.56, "2024-02-02")
    assert i.artwork_url.startswith("https://") and i.isrc is None


def test_a_spotify_album_lists_its_tracks_in_order():
    page = spotify_page("album", "Pier Tapes", "Ada Finch", id=ALBUM_ID,
                        trackList=spotify_rows("Low Water", "Pier Tapes", "Slack Tide"))
    routes = [(r"embed/album/", page), (r"open\.spotify\.com/album/", b"")]
    r = spotify(routes).resolve(ALBUM)
    assert (r.kind, r.title) == ("album", "Pier Tapes")
    assert [i.title for i in r.intents] == ["Low Water", "Pier Tapes", "Slack Tide"]
    assert [i.track_number for i in r.intents] == [1, 2, 3]
    assert r.intents[0].album == "Pier Tapes"
    assert r.intents[0].album_artist == "Ada Finch"


def test_a_spotify_playlist_says_how_many_tracks_the_public_page_left_out():
    tracks = [{"uri": f"spotify:track:{n:022d}", "title": f"Song {n}", "subtitle": "One Artist",
               "duration": 200000} for n in range(1, 101)]
    body = embed({"id": PLAYLIST_ID, "type": "playlist", "name": "Big List", "trackList": tracks})
    size = b'<meta name="music:song_count" content="150"/>'
    r = spotify([(r"embed/playlist/", body), (r"open\.spotify\.com/playlist/", size)]).resolve(PLAYLIST)
    assert len(r.intents) == 100
    assert "100 of 150 tracks" in r.warnings[0] and "registered app" in r.warnings[0]


def test_a_spotify_artist_says_that_only_the_top_ten_are_listed():
    page = spotify_page("artist", "Ada Finch", "Top tracks", id=ARTIST_ID,
                        trackList=spotify_rows("Low Water", "Pier Tapes", "Slack Tide"))
    routes = [(r"embed/artist/", page), (r"open\.spotify\.com/artist/", b"")]
    r = spotify(routes).resolve(ARTIST)
    assert (r.kind, r.title) == ("artist", "Ada Finch")
    assert len(r.intents) == 3
    assert "top 10" in r.warnings[0]


def test_search_falls_through_to_soundcloud_when_spotify_refuses():
    routes = [(r"open\.spotify\.com/embed/track/", spotify_page("track", "Low Water", "")),
              (r"api\.spotify\.com/v1/search", httpx.Response(429, json={"error": {"status": 429}})),
              (r"^https://soundcloud\.com/$", SC_HOME),
              (r"api-v2\.soundcloud\.com/search/tracks", {"collection": SONGS})]
    http = http_for(routes)
    reg = Registry([SpotifyProvider(http, OAuthCredentials()), SoundCloudProvider(http, OAuthCredentials())])
    hits = reg.search("ada finch low water")
    assert [h.source_platform for h in hits] == ["soundcloud"] * 3
    assert hits[0].title == "Low Water"


def test_a_soundcloud_track_is_read_with_the_client_id_its_own_pages_publish():
    http = http_for([(r"^https://soundcloud\.com/$", SC_HOME),
                     (r"api-v2\.soundcloud\.com/resolve", cloud(1, "Low Water"))])
    r = SoundCloudProvider(http, OAuthCredentials()).resolve("https://soundcloud.com/ada-finch/low-water")
    assert (r.kind, r.title) == ("track", "Low Water")
    i = r.intents[0]
    assert (i.platform_id, i.primary_artist, i.duration) == ("soundcloud:tracks:1", "Ada Finch", 213.886)
    assert (i.isrc, i.release_date, i.genre) == ("USTST2400001", "2024-02-02", "Electronic")
    assert i.download_url is None, "the original file needs an OAuth token, so it must not be promised"


def test_a_soundcloud_set_lists_the_tracks_the_api_inlines():
    http = http_for([(r"^https://soundcloud\.com/$", SC_HOME),
                     (r"api-v2\.soundcloud\.com/resolve", SC_SET)])
    r = SoundCloudProvider(http, OAuthCredentials()).resolve(SET)
    assert (r.kind, r.title) == ("playlist", "Pier Tapes")
    assert [i.title for i in r.intents] == ["Low Water", "Pier Tapes", "Slack Tide"]
    assert r.intents[0].album == "Pier Tapes" and r.intents[0].release_type == "album"
    assert [i.track_number for i in r.intents] == [1, 2, 3]


def test_soundcloud_follows_the_next_href_its_api_hands_back():
    """Likes arrive paginated, and the href is just as often relative as absolute."""
    user = {"id": 7, "urn": "soundcloud:users:7", "username": "Ada Finch"}
    first = {"collection": [{"id": 1, "kind": "track", "title": "One"}],
             "next_href": "users/7/likes?limit=1&offset=1"}
    second = {"collection": [{"id": 2, "kind": "track", "title": "Two"}],
              "next_href": "http://api-v2.soundcloud.com/users/7/likes?limit=1&offset=2"}
    third = {"collection": [{"id": 3, "kind": "track", "title": "Three"}]}
    http = http_for([(r"^https://soundcloud\.com/$", SC_HOME),
                     (r"api-v2\.soundcloud\.com/resolve", user),
                     (r"offset=2", third), (r"offset=1", second), (r"users/7/likes", first)])
    r = SoundCloudProvider(http, OAuthCredentials()).resolve("https://soundcloud.com/ada-finch/likes")
    assert (r.kind, r.title) == ("likes", "Ada Finch likes")
    assert [i.title for i in r.intents] == ["One", "Two", "Three"]


def test_a_repeated_soundcloud_page_link_fails_instead_of_looping():
    provider = soundcloud([])
    provider._api = lambda path, **params: {"collection": [], "next_href": "/users/7/likes"}
    with pytest.raises(ProviderError, match="repeated a page link"):
        list(provider._pages("/users/7/likes"))


def test_a_soundcloud_link_still_resolves_when_the_api_refuses_the_client_id():
    http = http_for([(r"^https://soundcloud\.com/$", SC_HOME),
                     (r"api-v2\.soundcloud\.com/resolve", httpx.Response(401, json={"error": "unauthorized"})),
                     (rf"^{re.escape(SET)}$", hydration(("playlist", SC_SET)))])
    r = SoundCloudProvider(http, OAuthCredentials()).resolve(SET)
    assert [i.title for i in r.intents] == ["Low Water", "Pier Tapes", "Slack Tide"]


def test_a_youtube_video_is_read_from_the_watch_page():
    page = watch_page("Ada Finch - Low Water (Official Video)", "Ada Finch", 213, "2024-02-02T00:00:00-07:00")
    r = youtube([(r"youtube\.com/watch", page)]).resolve(f"https://www.youtube.com/watch?v={VIDEO}")
    assert (r.kind, r.title) == ("track", "Ada Finch - Low Water")
    i = r.intents[0]
    assert (i.title, i.primary_artist, i.duration, i.release_date) == (
        "Low Water", "Ada Finch", 213.0, "2024-02-02")
    assert i.artwork_url.endswith("maxresdefault.jpg")


def test_a_youtube_playlist_is_read_from_its_lockups():
    page = youtube_page("playlistMetadataRenderer", "Late Trams",
                        lockup("video000001", "Ada Finch - Low Water", "3:55", "Ada Finch"),
                        lockup("video000002", "Dex Ferro - Night Bus", "10:50", "Dex Ferro"),
                        lockup("video000003", "Slack Tide", "3:55", "Nadia Quill"))
    r = youtube([(r"youtube\.com/playlist", page)]).resolve("https://www.youtube.com/playlist?list=PLlatetrams")
    assert r.kind == "playlist" and len(r.intents) == 3
    assert [i.platform_id for i in r.intents] == ["video000001", "video000002", "video000003"]
    assert [i.duration for i in r.intents] == [235.0, 650.0, 235.0]
    assert r.intents[2].primary_artist == "Nadia Quill", "the uploader is the channel the lockup names"


def test_a_youtube_channel_credits_its_own_name_not_the_view_count():
    page = youtube_page("channelMetadataRenderer", "Ada Finch",
                        lockup("video000001", "Low Water", "4:37", "29 thousand views"),
                        lockup("video000002", "Pier Tapes", "3:10", "8 thousand views"),
                        lockup("video000003", "Slack Tide", "5:02", "900 views"))
    r = youtube([(r"youtube\.com/@adafinch/videos", page)]).resolve("https://www.youtube.com/@adafinch")
    assert (r.kind, r.title) == ("user", "Ada Finch")
    assert len(r.intents) == 3
    assert {i.primary_artist for i in r.intents} == {"Ada Finch"}
    assert r.intents[0].duration == 277.0


def test_youtube_falls_back_to_ytdlp_when_the_markup_moves_on():
    class Flat:
        def extract(self, url, flat=False):
            assert flat
            return {"entries": [{"id": "abc", "title": "Artist One - Night Drive", "uploader": "Artist One",
                                 "duration": 241}]}

    r = youtube([(r"youtube\.com/playlist", b"<html><body>consent</body></html>")], Flat()).resolve(
        "https://www.youtube.com/playlist?list=PL123")
    assert [i.title for i in r.intents] == ["Night Drive"]
    assert r.intents[0].source_url == "https://www.youtube.com/watch?v=abc"


def test_a_blocked_upload_does_not_stop_the_next_candidate_from_being_tried(tmp_path):
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    blocked = TrackIntent(source_platform="youtube", platform_id="a", source_url="https://youtu.be/a",
                          title="Night Drive", primary_artist="Artist One", all_artists=["Artist One"],
                          duration=240)
    spare = TrackIntent(source_platform="youtube", platform_id="b", source_url="https://youtu.be/b",
                        title="Night Drive", primary_artist="Artist One", all_artists=["Artist One"],
                        duration=241)

    class BotCheck(Downloader):
        """YouTube answers, SoundCloud search is down, and the best upload is refused."""

        def __init__(self):
            super().__init__(Download(enabled=True))
            self.tried: list[str] = []

        def search(self, query, limit=None, source="youtube"):
            if source == "youtube":
                return [blocked, spare]
            raise ProviderError("SoundCloud search is down.")

        def download(self, url, dest, quality="best", progress=None):
            self.tried.append(url)
            if url == blocked.source_url:
                raise ProviderError("yt-dlp was blocked while fetching that upload.")
            dest.parent.mkdir(parents=True, exist_ok=True)
            out = dest.with_name(f"{dest.name}.mp3")
            out.write_bytes(b"ID3")
            return out

    d = BotCheck()
    got = d.fetch(want, tmp_path / "track")
    assert got.name == "track.mp3"
    assert d.tried == [blocked.source_url, spare.source_url]


def test_one_refusing_source_does_not_hide_the_other_ones_hits():
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    hit = TrackIntent(source_platform="soundcloud", platform_id="9", source_url="https://soundcloud.com/x/y",
                      title="Night Drive", primary_artist="Artist One", all_artists=["Artist One"], duration=241)

    class Refusing(Downloader):
        def __init__(self):
            super().__init__(Download(enabled=True))

        def search(self, query, limit=None, source="youtube"):
            if source == "youtube":
                raise ProviderError("YouTube search refused this IP.")
            return [hit]

    assert [h.source_url for h in Refusing().alternatives(want)] == [hit.source_url]


def test_a_source_list_that_names_nothing_real_is_refused():
    with pytest.raises(ValidationError):
        Download(sources=["deezer"])
    assert Download(sources=[]).sources == ["youtube", "soundcloud"]


def test_partial_public_listings_reach_the_report(cfg, web):
    from mixcrate.app import App

    a = App(cfg, transport=httpx.MockTransport(web))
    try:
        r = Resolved(kind="playlist", key="spotify:playlist:x", title="Big List",
                     warnings=["Big List lists 50 tracks, which is all Spotify's public page shows."])
        assert a.pipeline.pull(r, dry_run=True).warnings == r.warnings
    finally:
        a.close()


def test_a_spotify_intent_with_no_candidate_at_all_says_how_to_search():
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)

    class Empty(Downloader):
        def __init__(self):
            super().__init__(Download(enabled=True))

        def search(self, query, limit=None, source="youtube"):
            return []

    with pytest.raises(AcquisitionUnavailable, match="mixcrate search"):
        Empty().fetch(want, Path("/tmp/mixcrate-test/track"))
