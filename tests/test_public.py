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

FIXTURES = Path(__file__).parent / "fixtures" / "public"
TRACK = "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
ALBUM = "https://open.spotify.com/album/6eUW0wxWtzkFdaEFsTJto6"
PLAYLIST = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
ARTIST = "https://open.spotify.com/artist/0gxyHStUsqpMadRV0Di1Qt"
SET = "https://soundcloud.com/forss/sets/soulhack"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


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
    r = spotify([(r"open\.spotify\.com/embed/track/4cOdK2wGLETKBW3PvgPWqT", fixture("sp_track.html"))]).resolve(TRACK)
    assert (r.kind, r.title, r.warnings) == ("track", "Never Gonna Give You Up", [])
    i = r.intents[0]
    assert (i.title, i.primary_artist, i.duration, i.release_date) == (
        "Never Gonna Give You Up", "Rick Astley", 213.56, "1987-11-12")
    assert i.artwork_url.startswith("https://") and i.isrc is None


def test_a_spotify_album_lists_its_tracks_in_order():
    r = spotify([(r"embed/album/", fixture("sp_album.html"))]).resolve(ALBUM)
    assert (r.kind, r.title) == ("album", "Whenever You Need Somebody")
    assert [i.title for i in r.intents] == ["Never Gonna Give You Up", "Whenever You Need Somebody",
                                            "Together Forever"]
    assert [i.track_number for i in r.intents] == [1, 2, 3]
    assert r.intents[0].album == "Whenever You Need Somebody"
    assert r.intents[0].album_artist == "Rick Astley"


def test_a_spotify_playlist_says_that_the_public_page_is_capped_at_fifty():
    tracks = [{"uri": f"spotify:track:{n:022d}", "title": f"Song {n}", "subtitle": "One Artist",
               "duration": 200000} for n in range(1, 51)]
    body = embed({"id": "37i9dQZF1DXcBWIGoYBM5M", "type": "playlist", "name": "Big List", "trackList": tracks})
    r = spotify([(r"embed/playlist/", body)]).resolve(PLAYLIST)
    assert len(r.intents) == 50
    assert "50 tracks" in r.warnings[0] and "registered app" in r.warnings[0]


def test_a_spotify_artist_says_that_only_the_top_ten_are_listed():
    r = spotify([(r"embed/artist/", fixture("sp_artist.html"))]).resolve(ARTIST)
    assert (r.kind, r.title) == ("artist", "Rick Astley")
    assert len(r.intents) == 3
    assert "top 10" in r.warnings[0]


def test_search_falls_through_to_soundcloud_when_spotify_refuses():
    routes = [(r"open\.spotify\.com/embed/track/", fixture("sp_track.html")),
              (r"api\.spotify\.com/v1/search", httpx.Response(429, json={"error": {"status": 429}})),
              (r"^https://soundcloud\.com/$", fixture("sc_home.html")),
              (r"api-v2\.soundcloud\.com/search/tracks", fixture("sc_search.json"))]
    http = http_for(routes)
    reg = Registry([SpotifyProvider(http, OAuthCredentials()), SoundCloudProvider(http, OAuthCredentials())])
    hits = reg.search("caribou odessa")
    assert [h.source_platform for h in hits] == ["soundcloud"] * 3
    assert hits[0].title == "Odessa"


def test_a_soundcloud_track_is_read_with_the_client_id_its_own_pages_publish():
    http = http_for([(r"^https://soundcloud\.com/$", fixture("sc_home.html")),
                     (r"api-v2\.soundcloud\.com/resolve", fixture("sc_track.json"))])
    r = SoundCloudProvider(http, OAuthCredentials()).resolve("https://soundcloud.com/forss/flickermood")
    assert (r.kind, r.title) == ("track", "Flickermood")
    i = r.intents[0]
    assert (i.platform_id, i.primary_artist, i.duration) == ("soundcloud:tracks:293", "Forss", 213.886)
    assert (i.isrc, i.release_date, i.genre) == ("DEP960300042", "2003-06-02", "Electronic")
    assert i.download_url is None, "the original file needs an OAuth token, so it must not be promised"


def test_a_soundcloud_set_lists_the_tracks_the_api_inlines():
    http = http_for([(r"^https://soundcloud\.com/$", fixture("sc_home.html")),
                     (r"api-v2\.soundcloud\.com/resolve", fixture("sc_set.json"))])
    r = SoundCloudProvider(http, OAuthCredentials()).resolve(SET)
    assert (r.kind, r.title) == ("playlist", "Soulhack")
    assert [i.title for i in r.intents] == ["City Ports", "Soulhack", "Funk for Nerds"]
    assert r.intents[0].album == "Soulhack" and r.intents[0].release_type == "album"
    assert [i.track_number for i in r.intents] == [1, 2, 3]


def test_soundcloud_follows_the_next_href_its_api_hands_back():
    """Likes arrive paginated, and the href is just as often relative as absolute."""
    user = {"id": 7, "urn": "soundcloud:users:7", "username": "Forss"}
    first = {"collection": [{"id": 1, "kind": "track", "title": "One"}],
             "next_href": "users/7/likes?limit=1&offset=1"}
    second = {"collection": [{"id": 2, "kind": "track", "title": "Two"}],
              "next_href": "http://api-v2.soundcloud.com/users/7/likes?limit=1&offset=2"}
    third = {"collection": [{"id": 3, "kind": "track", "title": "Three"}]}
    http = http_for([(r"^https://soundcloud\.com/$", fixture("sc_home.html")),
                     (r"api-v2\.soundcloud\.com/resolve", user),
                     (r"offset=2", third), (r"offset=1", second), (r"users/7/likes", first)])
    r = SoundCloudProvider(http, OAuthCredentials()).resolve("https://soundcloud.com/forss/likes")
    assert (r.kind, r.title) == ("likes", "Forss likes")
    assert [i.title for i in r.intents] == ["One", "Two", "Three"]


def test_a_repeated_soundcloud_page_link_fails_instead_of_looping():
    provider = soundcloud([])
    provider._api = lambda path, **params: {"collection": [], "next_href": "/users/7/likes"}
    with pytest.raises(ProviderError, match="repeated a page link"):
        list(provider._pages("/users/7/likes"))


def test_a_soundcloud_link_still_resolves_when_the_api_refuses_the_client_id():
    http = http_for([(r"^https://soundcloud\.com/$", fixture("sc_home.html")),
                     (r"api-v2\.soundcloud\.com/resolve", httpx.Response(401, json={"error": "unauthorized"})),
                     (rf"^{re.escape(SET)}$", fixture("sc_set.html"))])
    r = SoundCloudProvider(http, OAuthCredentials()).resolve(SET)
    assert [i.title for i in r.intents] == ["City Ports", "Soulhack", "Funk for Nerds"]


def test_a_youtube_video_is_read_from_the_watch_page():
    r = youtube([(r"youtube\.com/watch", fixture("yt_watch.html"))]).resolve(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert (r.kind, r.title) == ("track", "Rick Astley - Never Gonna Give You Up")
    i = r.intents[0]
    assert (i.title, i.primary_artist, i.duration, i.release_date) == (
        "Never Gonna Give You Up", "Rick Astley", 213.0, "2009-10-24")
    assert i.artwork_url.endswith("maxresdefault.jpg")


def test_a_youtube_playlist_is_read_from_its_lockups():
    r = youtube([(r"youtube\.com/playlist", fixture("yt_playlist.html"))]).resolve(
        "https://www.youtube.com/playlist?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI")
    assert r.kind == "playlist" and len(r.intents) == 3
    assert [i.platform_id for i in r.intents] == ["fOT0BUpITw8", "NFvDHYMzj9U", "8c7KOGxeY3w"]
    assert [i.duration for i in r.intents] == [235.0, 650.0, 235.0]
    assert r.intents[2].primary_artist == "Becky G", "the uploader is the channel the lockup names"


def test_a_youtube_channel_credits_its_own_name_not_the_view_count():
    r = youtube([(r"youtube\.com/@RickAstleyYT/videos", fixture("yt_channel.html"))]).resolve(
        "https://www.youtube.com/@RickAstleyYT")
    assert (r.kind, r.title) == ("user", "Rick Astley")
    assert len(r.intents) == 3
    assert {i.primary_artist for i in r.intents} == {"Rick Astley"}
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
