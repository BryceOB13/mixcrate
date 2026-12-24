"""YouTube pages: lists read past their first page, channel tabs, a channel's albums and older link
shapes, all on mocked HTTP."""
from __future__ import annotations

import json
import re

import httpx
import pytest

from mixcrate.config import Network, YouTubeCredentials
from mixcrate.errors import ProviderError, UnsupportedURL
from mixcrate.http import Http
from mixcrate.providers import YouTubeProvider, public, youtube

HANDLE = "https://www.youtube.com/@artistone"
LIST = "https://www.youtube.com/playlist?list=PL" + "A" * 32
ARTIST_CHANNEL = "UC" + "c" * 22
VIDEOS = r"youtube\.com/@artistone/videos$"
RELEASES = r"youtube\.com/@artistone/releases$"
LIST_PAGE = r"youtube\.com/playlist\?list=PL"
BROWSE = r"youtubei/v1/browse"
VERSION = "2.20250101.00.00"
NEXT = "CONTINUATION_REQUEST_TYPE_BROWSE"


def vid(n: int) -> str:
    return f"v{n:010d}"


def album_id(letter: str) -> str:
    return "OLAK5uy_" + letter * 33


def lockup(n: int, uploader: str = "Uploader One") -> dict:
    """A video row the way lists carry it now. Rows past a channel's first page name a view count
    where the uploader would be, so a test passes that count as `uploader`."""
    image = {"sources": [{"url": f"https://i.example/{vid(n)}/small.jpg", "width": 168, "height": 94},
                         {"url": f"https://i.example/{vid(n)}/large.jpg", "width": 336, "height": 188}]}
    length = {"thumbnailBottomOverlayViewModel": {"badges": [{"thumbnailBadgeViewModel": {"text": "3:05"}}]}}
    rows = [{"metadataParts": [{"text": {"content": uploader}}]}]
    return {"lockupViewModel": {
        "contentId": vid(n), "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
        "contentImage": {"thumbnailViewModel": {"image": image, "overlays": [length]}},
        "metadata": {"lockupMetadataViewModel": {
            "title": {"content": f"Song {n}"},
            "metadata": {"contentMetadataViewModel": {"metadataRows": rows}}}}}}


def shelved(letter: str, name: str, kind: str = "ALBUM") -> dict:
    """An album, or with another `kind` an ordinary playlist, the way a channel's shelves carry it."""
    held = album_id(letter) if kind == "ALBUM" else "PL" + letter * 32
    return {"lockupViewModel": {"contentId": held, "contentType": f"LOCKUP_CONTENT_TYPE_{kind}",
                                "metadata": {"lockupMetadataViewModel": {"title": {"content": name}}}}}


def older(n: int, uploader: str = "Uploader One") -> dict:
    """A video row in the markup playlists used before lockups."""
    thumbnails = [{"url": f"https://i.example/{vid(n)}/small.jpg", "width": 120, "height": 90},
                  {"url": f"https://i.example/{vid(n)}/large.jpg", "width": 336, "height": 188}]
    return {"playlistVideoRenderer": {"videoId": vid(n), "title": {"runs": [{"text": f"Song {n}"}]},
                                      "shortBylineText": {"runs": [{"text": uploader}]},
                                      "lengthText": {"simpleText": "3:05"},
                                      "thumbnail": {"thumbnails": thumbnails}}}


def more(token: str, newer: bool = False) -> dict:
    """The item that ends a list page when the list goes on."""
    command = {"continuationCommand": {"token": token, "request": NEXT}}
    if newer:
        return {"continuationItemViewModel": {"continuationCommand": {"innertubeCommand": command}}}
    return {"continuationItemRenderer": {"continuationEndpoint": command}}


def panel(token: str) -> dict:
    """A side panel. It holds nothing but a token, and what the token asks for is not the list."""
    held = {"sectionListRenderer": {"contents": [{"itemSectionRenderer": {"contents": [more(token)]}}]}}
    return {"engagementPanelSectionListRenderer": {"content": held}}


def linked(path: str) -> dict:
    return {"commandMetadata": {"webCommandMetadata": {"url": path}}}


def page(data: dict, version: str | None = VERSION) -> bytes:
    """A YouTube page: the client version its own requests carry, then its data in a script."""
    config = f'ytcfg.set({{"INNERTUBE_CLIENT_VERSION":"{version}","HL":"en"}});' if version else ""
    return f"<script>{config}</script><script>var ytInitialData = {json.dumps(data)};</script>".encode()


def playlist(rows: list[dict], title: str = "Mix One", total: int | None = None) -> dict:
    """Playlist page data. A side panel carries a token too, and one more token sits beside the list
    and leads to another section."""
    sections = [{"itemSectionRenderer": {"contents": rows}}, more("another-section", newer=True)]
    data = {"engagementPanels": [panel("side-panel")],
            "metadata": {"playlistMetadataRenderer": {"title": title}},
            "contents": {"sectionListRenderer": {"contents": sections}}}
    if total:
        info = {"stats": [{"runs": [{"text": f"{total:,}"}, {"text": " videos"}]}]}
        items = [{"playlistSidebarPrimaryInfoRenderer": info}]
        data["sidebar"] = {"playlistSidebarRenderer": {"items": items}}
    return data


def channel(rows: list[dict], shown: str = "videos", title: str = "Artist One", query: str = "") -> dict:
    """Channel page data with `shown` as the open tab. Sort chips, a shelf placed among the rows and a
    side panel carry tokens too. `query` is what each tab's own link carries after the tab's name."""
    sort = {"innertubeCommand": {"continuationCommand": {"token": "sorted", "request": NEXT}}}
    chips = {"chipBarViewModel": {"chips": [{"chipViewModel": {"tapCommand": sort}}]}}
    shelf = {"richSectionRenderer": {"content": {"richShelfRenderer": {"endpoint": {
        "continuationCommand": {"token": "a-shelf", "request": NEXT}}}}}}
    grid = {"richGridRenderer": {"header": chips, "contents": [shelf, *rows]}}
    tabs = [{"tabRenderer": {"selected": name == shown, "endpoint": linked(f"/@artistone/{name}{query}"),
                             **({"content": grid} if name == shown else {})}}
            for name in ("featured", "videos", "streams", "releases")]
    return {"engagementPanels": [panel("side-panel")],
            "metadata": {"channelMetadataRenderer": {"title": title}},
            "contents": {"twoColumnBrowseResultsRenderer": {"tabs": tabs}}}


def grid(rows: list[dict]) -> list[dict]:
    """Rows wrapped the way a channel grid wraps them."""
    return [r if "continuationItemRenderer" in r else {"richItemRenderer": {"content": r}} for r in rows]


def release(letter: str, name: str) -> dict:
    return {"playlistRenderer": {"playlistId": album_id(letter), "title": {"simpleText": name}}}


def answer(rows: list[dict]) -> dict:
    """What YouTube sends back for a next-page request."""
    return {"onResponseReceivedActions": [{"appendContinuationItemsAction": {"continuationItems": rows}}]}


def album(letter: str, name: str, first: int, count: int) -> tuple[str, bytes]:
    """The address and page of an album whose tracks are videos first .. first + count - 1."""
    rows = [lockup(n, "Artist One") for n in range(first, first + count)]
    return f"list={album_id(letter)}$", page(playlist(rows, name, count))


def web(routes: list[tuple[str, object]]) -> tuple[Http, list[str]]:
    """Serve the addresses a test names and note each one asked for; any other request fails the test."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.method} {request.url}")
        for pattern, reply in routes:
            if re.search(pattern, str(request.url)):
                reply = reply(request) if callable(reply) else reply
                if isinstance(reply, httpx.Response):
                    return reply
                body = {"content": reply} if isinstance(reply, bytes) else {"json": reply}
                return httpx.Response(200, **body)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    h = Http(Network(requests_per_second=10000, retries=0), httpx.MockTransport(handler))
    h.sleep = lambda s: None
    return h, asked


def reader(routes: list[tuple[str, object]], key: str | None = None) -> tuple[YouTubeProvider, list[str]]:
    http, asked = web(routes)
    return YouTubeProvider(http, YouTubeCredentials(api_key=key)), asked


def read(link: str, routes: list[tuple[str, object]], key: str | None = None):
    return reader(routes, key)[0].resolve(link)


def browse(answers: dict[str, object]) -> tuple[str, object]:
    """Answer each next-page request by the token it carries. A token no test expects fails the test,
    and so does a request that is not shaped like the page's own."""

    def reply(request: httpx.Request):
        body = json.loads(request.content)
        assert request.method == "POST" and set(body) == {"context", "continuation"}
        assert body["context"] == {"client": {"clientName": "WEB", "clientVersion": VERSION, "hl": "en"}}
        assert body["continuation"] in answers, f"a token that leads elsewhere: {body['continuation']}"
        return answers[body["continuation"]]

    return BROWSE, reply


def refused(status: int) -> tuple[str, object]:
    return BROWSE, lambda request: httpx.Response(status)


def posts(asked: list[str]) -> int:
    return sum(1 for a in asked if a.startswith("POST"))


# Page data is one JSON value, wherever it ends.

def test_page_data_survives_script_like_text_inside_a_title():
    title = "function(){}; var x = 1;</script> }; var y"
    data = {"contents": [{"videoRenderer": {"videoId": vid(1), "title": {"simpleText": title}}}]}
    html = f"<script>var ytInitialData = {json.dumps(data)};</script><script>var other = {{}};</script>"
    assert public.youtube_entries(public.youtube_initial_data(html))[0]["title"] == title
    player = {"videoDetails": {"videoId": vid(1), "title": title}}
    html = f"<script>var ytInitialPlayerResponse = {json.dumps(player)};var meta = 1;</script>"
    assert public.youtube_player(html)["videoDetails"]["title"] == title


@pytest.mark.parametrize(("html", "said"), [
    ("<html><body>nothing here</body></html>", "no longer carries"),
    ('<script>var ytInitialData = {"contents": [{"videoRenderer": ', "not valid JSON"),
])
def test_missing_or_cut_off_page_data_is_reported(html, said):
    with pytest.raises(ProviderError, match=said):
        public.youtube_initial_data(html)


# Thumbnails: the largest one a row offers.

def test_a_list_row_gets_its_largest_thumbnail():
    small, large = ({"url": f"https://i.example/{name}.jpg", "width": w, "height": h}
                    for name, w, h in (("small", 168, 94), ("large", 336, 188)))
    older_row = {"videoRenderer": {"videoId": vid(2), "title": {"simpleText": "Song 2"},
                                   "thumbnail": {"thumbnails": [small, large]}}}
    entries = public.youtube_entries({"contents": [lockup(1), older_row]})
    assert {e["id"]: e["thumbnail"] for e in entries} == {vid(1): f"https://i.example/{vid(1)}/large.jpg",
                                                          vid(2): "https://i.example/large.jpg"}


def test_image_sizes_are_read_under_either_pair_of_names():
    assert public._size({"maxWidth": 640, "maxHeight": 640}) == 640 * 640
    assert public._size({"width": 336, "height": 188}) == 336 * 188
    assert public._size({"url": "https://i.example/unsized.jpg"}) == 0
    sources = [{"url": "https://i.example/64.jpg", "maxWidth": 64, "maxHeight": 64},
               {"url": "https://i.example/640.jpg", "maxWidth": 640, "maxHeight": 640}]
    assert public._widest(sources) == "https://i.example/640.jpg"


# Lists are read to their end.

def test_a_long_playlist_is_read_to_its_end():
    first = [lockup(n) for n in range(1, 101)] + [more("page-2", newer=True)]
    rest = answer([lockup(n) for n in range(101, 183)])
    r, asked = reader([(LIST_PAGE, page(playlist(first, total=182))), browse({"page-2": rest})])
    got = r.resolve(LIST)
    assert (got.kind, got.title, len(got.intents), got.warnings) == ("playlist", "Mix One", 182, [])
    assert [i.platform_id for i in got.intents] == [vid(n) for n in range(1, 183)]
    assert [i.order for i in got.intents] == list(range(1, 183))
    assert got.intents[181].duration == 185.0 and got.intents[181].artwork_url.endswith("large.jpg")
    assert posts(asked) == 1


def test_a_playlist_in_the_older_markup_is_read_to_its_end_too():
    first = [older(n) for n in range(1, 101)] + [more("page-2")]
    second = answer([older(n) for n in range(101, 201)] + [more("page-3")])
    third = answer([older(n) for n in range(201, 206)])
    got = read(LIST, [(LIST_PAGE, page(playlist(first))), browse({"page-2": second, "page-3": third})])
    assert (len(got.intents), got.warnings) == (205, [])
    last = got.intents[204]
    assert (last.primary_artist, last.duration) == ("Uploader One", 185.0)
    assert last.artwork_url == f"https://i.example/{vid(205)}/large.jpg"


@pytest.mark.parametrize("count", [29, 30, 60, 90, 100])
def test_a_list_that_ends_on_a_full_page_is_not_called_partial(count):
    whole = page(playlist([lockup(n) for n in range(count)], total=count))
    assert read(LIST, [(LIST_PAGE, whole)]).warnings == []
    whole = page(channel(grid([lockup(n) for n in range(count)])))
    assert read(HANDLE, [(VIDEOS, whole)]).warnings == []


def test_a_next_page_that_fails_keeps_the_first_and_says_how_many():
    first = [lockup(n) for n in range(100)] + [more("page-2", newer=True)]
    got = read(LIST, [(LIST_PAGE, page(playlist(first, total=1182))), refused(403)])
    assert len(got.intents) == 100
    assert got.warnings == ["Mix One: read 100 of 1182 videos, then the next page did not load "
                            "(YouTube answered HTTP 403). A Data API key reads the whole list."]


def test_videos_youtube_hides_from_a_playlist_are_not_counted_as_unread():
    # The page counts 5 videos and lists the 3 that can be watched, with nothing more to ask for.
    short = page(playlist([lockup(n) for n in range(3)], total=5))
    assert read(LIST, [(LIST_PAGE, short)]).warnings == []
    # Every video the page counts was read, so a last request that fails left nothing behind.
    full = page(playlist([lockup(n) for n in range(100)] + [more("page-2")], total=100))
    got = read(LIST, [(LIST_PAGE, full), refused(500)])
    assert (len(got.intents), got.warnings) == (100, [])


def test_a_channel_is_read_past_its_first_thirty_videos():
    first = grid([lockup(n, "") for n in range(30)] + [more("page-2")])
    second = answer(grid([lockup(n, "12K views") for n in range(30, 60)] + [more("page-3")]))
    third = answer(grid([lockup(n, "3.4M views") for n in range(60, 65)]))
    r, asked = reader([(VIDEOS, page(channel(first))), browse({"page-2": second, "page-3": third})])
    got = r.resolve(HANDLE)
    assert (got.kind, got.key, got.title) == ("user", "youtube:channel:@artistone", "Artist One")
    assert (len(got.intents), got.warnings, posts(asked)) == (65, [], 2)
    assert {i.primary_artist for i in got.intents} == {"Artist One"}, "a view count is not an artist"


def test_a_next_page_token_that_comes_round_again_stops_the_reading():
    first = grid([lockup(n) for n in range(30)] + [more("page-2")])
    again = answer(grid([lockup(n) for n in range(30, 60)] + [more("page-2")]))
    r, asked = reader([(VIDEOS, page(channel(first))), browse({"page-2": again})])
    got = r.resolve(HANDLE)
    assert (len(got.intents), posts(asked)) == (60, 1)
    assert got.warnings == ["Artist One: read 60 videos, then YouTube pointed back at a page already read. "
                            "A Data API key reads the whole list."]


def test_a_next_page_with_nothing_new_stops_the_reading():
    first = grid([lockup(n) for n in range(30)] + [more("page-2")])
    same = answer(grid([lockup(n) for n in range(30)] + [more("page-3")]))
    r, asked = reader([(VIDEOS, page(channel(first))), browse({"page-2": same})])
    got = r.resolve(HANDLE)
    assert (len(got.intents), posts(asked)) == (30, 1)
    assert "read 30 videos, then the next page had nothing new" in got.warnings[0]


def test_reading_stops_at_the_limit_for_one_link(monkeypatch):
    monkeypatch.setattr(youtube, "LIST_CAP", 50)
    first = grid([lockup(n) for n in range(30)] + [more("page-2")])
    second = answer(grid([lockup(n) for n in range(30, 60)] + [more("page-3")]))
    r, asked = reader([(VIDEOS, page(channel(first))), browse({"page-2": second})])
    got = r.resolve(HANDLE)
    assert [i.platform_id for i in got.intents] == [vid(n) for n in range(50)]
    assert "read 50 videos, then stopped at the limit of 50 for one link" in got.warnings[0]
    assert posts(asked) == 1, "the page after the limit is not asked for"


@pytest.mark.parametrize(("reply", "said"), [
    (b"<html>not a list page</html>", "something other than a page of the list"),
    (["a", "list"], "something other than a page of the list"),
    ({"onResponseReceivedActions": [{"videoRenderer": ["a", "list"]}]}, "a shape that could not be read"),
    ({"onResponseReceivedActions": []}, "the next page had nothing new"),
    (httpx.Response(429), "YouTube answered HTTP 429"),
])
def test_a_next_page_in_another_shape_keeps_what_was_read(reply, said):
    first = grid([lockup(n) for n in range(30)] + [more("page-2")])
    got = read(HANDLE, [(VIDEOS, page(channel(first))), (BROWSE, reply)])
    assert len(got.intents) == 30
    assert len(got.warnings) == 1 and "read 30 videos" in got.warnings[0] and said in got.warnings[0]


def test_a_next_page_request_names_the_client_and_language_the_page_names():
    german = '<script>ytcfg.set({"INNERTUBE_CLIENT_VERSION":"2.20250101.00.00","HL":"de"});</script>'
    assert public.youtube_client(german) == {"clientName": "WEB", "clientVersion": VERSION, "hl": "de"}
    unnamed = '<script>ytcfg.set({"INNERTUBE_CLIENT_VERSION": "2.20250101.00.00"});</script>'
    assert public.youtube_client(unnamed) == {"clientName": "WEB", "clientVersion": VERSION, "hl": "en"}
    assert public.youtube_client("<html></html>") is None


@pytest.mark.parametrize(("where", "stats", "total"), [
    ("playlistSidebarPrimaryInfoRenderer", [{"runs": [{"text": "182"}, {"text": " videos"}]}], 182),
    ("playlistHeaderRenderer", [{"runs": [{"text": "12"}, {"text": " videos"}]}, {"simpleText": "9 views"}],
     12),
    ("playlistHeaderRenderer", [{"simpleText": "1,234 videos"}], 1234),
    ("playlistSidebarPrimaryInfoRenderer", [{"simpleText": "No videos"}], None),
    ("playlistSidebarPrimaryInfoRenderer", [], None),
    ("playlistSidebarPrimaryInfoRenderer", None, None),
])
def test_the_size_a_playlist_page_states_is_read_from_either_place(where, stats, total):
    assert public.youtube_total({"sidebar": [{where: {"stats": stats}}]}) == total


def test_a_page_without_a_client_version_says_why_it_stopped():
    first = page(playlist([lockup(n) for n in range(100)] + [more("page-2")], total=150), version=None)
    r, asked = reader([(LIST_PAGE, first)])
    got = r.resolve(LIST)
    assert (len(got.intents), posts(asked)) == (100, 0)
    assert "read 100 of 150 videos" in got.warnings[0] and "no client version" in got.warnings[0]


# Channel tabs.

@pytest.mark.parametrize(("link", "opened", "key", "title"), [
    (HANDLE, "/@artistone/videos", "youtube:channel:@artistone", "Artist One"),
    (HANDLE + "/featured", "/@artistone/videos", "youtube:channel:@artistone", "Artist One"),
    (HANDLE + "/videos", "/@artistone/videos", "youtube:channel:@artistone", "Artist One"),
    (HANDLE + "/streams", "/@artistone/streams", "youtube:channel:@artistone/streams", "Artist One streams"),
    (f"https://www.youtube.com/channel/{ARTIST_CHANNEL}/streams", f"/channel/{ARTIST_CHANNEL}/streams",
     f"youtube:channel:{ARTIST_CHANNEL}/streams", "Artist One streams"),
    ("https://www.youtube.com/user/artistone/streams?view=0", "/user/artistone/streams",
     "youtube:channel:artistone/streams", "Artist One streams"),
    (HANDLE + "/Streams/", "/@artistone/streams", "youtube:channel:@artistone/streams", "Artist One streams"),
])
def test_the_tab_named_in_a_channel_link_is_the_tab_that_is_read(link, opened, key, title):
    shown = opened.rsplit("/", 1)[-1]
    r, asked = reader([(re.escape(opened) + "$", page(channel(grid([lockup(1), lockup(2)]), shown)))])
    got = r.resolve(link)
    assert asked == [f"GET https://www.youtube.com{opened}"]
    assert (got.kind, got.key, got.title, got.url) == ("user", key, title, f"https://www.youtube.com{opened}")
    assert [i.platform_id for i in got.intents] == [vid(1), vid(2)] and got.warnings == []


def test_a_home_tab_shown_in_place_of_videos_keeps_the_uploader_each_row_names():
    # A channel with no Videos tab answers with Home, where a row can be another channel's video.
    home = page(channel(grid([lockup(1, "Uploader One"), lockup(2, "")]), shown="featured"))
    got = read(HANDLE, [(VIDEOS, home)])
    assert [i.primary_artist for i in got.intents] == ["Uploader One", "Artist One"]
    assert (got.key, got.title, got.partial) == ("youtube:channel:@artistone", "Artist One", True)
    assert got.warnings == [
        "Artist One has no Videos tab on YouTube, so only what its Home page shows is listed."]


def test_an_album_playlist_gives_its_tracks_the_bare_album_name():
    link = "https://www.youtube.com/playlist?list=" + album_id("Z")
    got = read(link, [album("Z", "Album - First Album", 1, 2)])
    assert (got.kind, {i.album for i in got.intents}) == ("album", {"First Album"})


def test_a_channel_without_a_live_tab_says_so():
    # Asked for a tab the channel lacks, YouTube answers with the channel's Home tab.
    home = page(channel(grid([lockup(1)]), shown="featured"))
    with pytest.raises(ProviderError, match="Artist One has no Live tab"):
        read(HANDLE + "/streams", [(r"youtube\.com/@artistone/streams$", home)])


@pytest.mark.parametrize(("link", "tab"), [(HANDLE, "videos"), (HANDLE + "/streams", "streams")])
def test_a_tab_whose_own_link_ends_in_a_query_is_read_as_that_tab(link, tab):
    # A tab's link can carry a view or a sort after the tab's name, as in /@artistone/streams/?view=2.
    shown = page(channel(grid([lockup(1, ""), lockup(2, "12K views")]), tab, query="/?view=2&sort=dd"))
    assert public.youtube_tab(public.youtube_initial_data(shown.decode())) == tab
    got = read(link, [(rf"youtube\.com/@artistone/{tab}$", shown)])
    assert [i.primary_artist for i in got.intents] == ["Artist One", "Artist One"] and got.warnings == []


@pytest.mark.parametrize("link", [
    HANDLE + "/playlists", f"https://www.youtube.com/channel/{ARTIST_CHANNEL}/playlists",
    "https://www.youtube.com/user/artistone/playlists",
    "https://www.youtube.com/c/ArtistOne/playlists?view=1",
])
@pytest.mark.parametrize("key", [None, "k"])
def test_a_playlists_tab_link_asks_for_one_playlist(link, key):
    r, asked = reader([], key)
    with pytest.raises(UnsupportedURL, match="Playlists tab") as e:
        r.resolve(link)
    assert "paste its link" in e.value.hint and asked == []


# Albums of a channel.

def test_album_rows_are_not_returned_as_tracks():
    tree = {"contents": [shelved("a", "First Album"), lockup(1), release("b", "Second Album")]}
    assert [e["id"] for e in public.youtube_entries(tree)] == [vid(1)]
    assert public.youtube_albums(tree) == [{"id": album_id("b"), "title": "Second Album"},
                                           {"id": album_id("a"), "title": "First Album"}]


def test_ordinary_playlists_on_a_channel_page_are_not_taken_for_albums():
    mix = shelved("m", "Mix Two", kind="PLAYLIST")
    listed = {"playlistRenderer": {"playlistId": "PL" + "n" * 32, "title": {"simpleText": "Mix Three"}}}
    assert public.youtube_albums({"contents": [mix, listed, lockup(1)]}) == []
    assert public.youtube_entries({"contents": [mix, listed]}) == []


@pytest.mark.parametrize(("row", "video"), [
    ({"contentId": vid(1), "contentType": "LOCKUP_CONTENT_TYPE_VIDEO"}, True),
    ({"contentId": "v1", "contentType": "LOCKUP_CONTENT_TYPE_VIDEO"}, True),
    ({"contentId": vid(1)}, True),
    ({"contentId": vid(1), "contentType": "LOCKUP_CONTENT_TYPE_EPISODE"}, True),
    ({"contentId": album_id("a"), "contentType": "LOCKUP_CONTENT_TYPE_ALBUM"}, False),
    ({"contentId": "PL" + "m" * 32}, False),
    ({}, False),
])
def test_a_row_is_a_video_when_it_says_so_or_its_id_is_as_long_as_a_video_id(row, video):
    assert public._is_video(row) is video


def test_a_channel_page_with_videos_gives_the_videos_and_opens_no_album():
    rows = grid([lockup(1), shelved("a", "First Album"), lockup(2)])
    r, asked = reader([(VIDEOS, page(channel(rows)))])
    got = r.resolve(HANDLE)
    assert [i.platform_id for i in got.intents] == [vid(1), vid(2)] and len(asked) == 1


def test_a_releases_tab_reads_each_album_with_its_track_numbers():
    tab = page(channel(grid([release("a", "First Album"), release("b", "Second Album")]), "releases"))
    r, asked = reader([(RELEASES, tab), album("a", "First Album", 1, 2), album("b", "Second Album", 3, 3)])
    got = r.resolve(HANDLE + "/releases")
    assert (got.kind, got.key) == ("user", "youtube:channel:@artistone/releases")
    assert (got.title, got.url, got.warnings) == ("Artist One releases", HANDLE + "/releases", [])
    assert [i.album for i in got.intents] == ["First Album"] * 2 + ["Second Album"] * 3
    assert [i.track_number for i in got.intents] == [1, 2, 1, 2, 3]
    assert [i.order for i in got.intents] == [1, 2, 3, 4, 5]
    assert [i.platform_id for i in got.intents] == [vid(n) for n in range(1, 6)]
    assert {(i.primary_artist, i.release_type) for i in got.intents} == {("Artist One", "album")}
    assert len(asked) == 3


def test_a_releases_tab_is_read_past_its_first_page():
    first = grid([release("a", "First Album"), more("page-2")])
    second = answer(grid([release("b", "Second Album")]))
    routes = [(RELEASES, page(channel(first, "releases"))), browse({"page-2": second}),
              album("a", "First Album", 1, 2), album("b", "Second Album", 3, 1)]
    got = read(HANDLE + "/releases", routes)
    assert [i.album for i in got.intents] == ["First Album"] * 2 + ["Second Album"] and got.warnings == []


def test_a_video_on_two_releases_is_filed_under_the_first():
    tab = page(channel(grid([release("a", "First Album"), release("b", "The Single")]), "releases"))
    got = read(HANDLE + "/releases", [(RELEASES, tab), album("a", "First Album", 1, 3),
                                      album("b", "The Single", 2, 1)])
    assert [(i.platform_id, i.album, i.order) for i in got.intents] == [
        (vid(1), "First Album", 1), (vid(2), "First Album", 2), (vid(3), "First Album", 3)]


def test_albums_that_do_not_load_are_named_and_the_others_are_kept():
    names = ["First", "Second", "Third", "Fourth", "Fifth", "Sixth"]
    rows = grid([release(letter, name) for letter, name in zip("abcdef", names)])
    missing = "|".join(f"list={album_id(letter)}" for letter in "bce")
    routes = [(RELEASES, page(channel(rows, "releases"))), (missing, lambda request: httpx.Response(404)),
              album("a", "First", 1, 2), album("d", "Fourth", 3, 1), album("f", "Sixth", 4, 2)]
    got = read(HANDLE + "/releases", routes)
    # Three albums failed, though never three in a row, so every album was tried.
    assert [i.album for i in got.intents] == ["First"] * 2 + ["Fourth"] + ["Sixth"] * 2
    assert got.warnings == ["Artist One: 3 of 6 releases did not load (Second, Third, Fifth)."]


def test_an_album_read_in_part_passes_its_warning_up():
    tab = page(channel(grid([release("a", "First Album")]), "releases"))
    rows = [lockup(n, "Artist One") for n in range(1, 4)] + [more("page-2")]
    part = (f"list={album_id('a')}$", page(playlist(rows, "First Album", total=5)))
    got = read(HANDLE + "/releases", [(RELEASES, tab), part, refused(403)])
    assert [i.track_number for i in got.intents] == [1, 2, 3]
    assert got.warnings == ["First Album: read 3 of 5 videos, then the next page did not load "
                            "(YouTube answered HTTP 403). A Data API key reads the whole list."]


def test_reading_releases_stops_after_three_albums_in_a_row_fail():
    names = ["First", "Second", "Third", "Fourth", "Fifth", "Sixth"]
    rows = grid([release(letter, name) for letter, name in zip("abcdef", names)])
    # No address is served for the last two albums, so asking for either fails the test.
    failing = "|".join(f"list={album_id(letter)}" for letter in "bcd")
    r, asked = reader([(RELEASES, page(channel(rows, "releases"))), album("a", "First", 1, 2),
                       (failing, lambda request: httpx.Response(429))])
    got = r.resolve(HANDLE + "/releases")
    assert [i.album for i in got.intents] == ["First", "First"] and len(asked) == 5
    assert got.warnings == ["Artist One: 3 of 6 releases did not load (Second, Third, Fourth). "
                            "After 3 in a row, the 2 that follow were not tried."]


def test_releases_that_all_fail_end_in_an_error_that_counts_them():
    rows = grid([release("a", "First"), release("b", "Second")])
    routes = [(RELEASES, page(channel(rows, "releases"))),
              (r"list=OLAK5uy_", lambda request: httpx.Response(404))]
    with pytest.raises(ProviderError, match="lists 2 releases for Artist One, and none could be read"):
        read(HANDLE + "/releases", routes)


def test_releases_stop_at_the_limit_for_one_channel(monkeypatch):
    monkeypatch.setattr(youtube, "RELEASE_CAP", 2)
    rows = grid([release("a", "First"), release("b", "Second"), release("c", "Third"), more("page-2")])
    r, asked = reader([(RELEASES, page(channel(rows, "releases"))), album("a", "First", 1, 1),
                       album("b", "Second", 2, 1)])
    got = r.resolve(HANDLE + "/releases")
    assert [i.album for i in got.intents] == ["First", "Second"] and len(asked) == 3
    assert got.warnings == ["Artist One: read 2 releases, then stopped at the limit of 2 for one link."]


def test_a_channel_with_no_releases_says_so():
    # The Home tab comes back in place of the missing one. Its rows are videos, so no more of it is read.
    home = page(channel(grid([lockup(1), more("page-2")]), "featured"))
    r, asked = reader([(RELEASES, home)])
    with pytest.raises(ProviderError, match="served no releases") as e:
        r.resolve(HANDLE + "/releases")
    assert "Releases tab" in e.value.hint and len(asked) == 1


def opens(token: str) -> dict:
    """What a shelf's title does when its whole list sits in a panel."""
    return {"showEngagementPanelEndpoint": {"engagementPanel": panel(token)}}


def artist_page(albums: list[tuple[str, str]], token: str | None = "whole-shelf") -> bytes:
    """The page of an auto-generated artist channel: one tab, and on it a shelf with the first albums.
    The shelf's title opens a panel that asks for the whole list. A shelf of ordinary playlists has a
    panel of its own, which is no list of albums."""
    shelf = {"content": {"horizontalListRenderer": {"items": [shelved(*a) for a in albums]}}}
    if token:
        shelf["endpoint"] = opens(token)
    mixes = {"content": {"horizontalListRenderer": {"items": [shelved("m", "Mix Two", kind="PLAYLIST")]}},
             "endpoint": opens("other-shelf")}
    sections = [{"itemSectionRenderer": {"contents": [{"shelfRenderer": s}]}} for s in (mixes, shelf)]
    home = {"tabRenderer": {"selected": True, "endpoint": linked(f"/channel/{ARTIST_CHANNEL}/featured"),
                            "content": {"sectionListRenderer": {"contents": sections}}}}
    return page({"metadata": {"channelMetadataRenderer": {"title": "Artist One - Topic"}},
                 "contents": {"twoColumnBrowseResultsRenderer": {"tabs": [home]}}})


def whole_shelf(albums: list[tuple[str, str]]) -> dict:
    """What the shelf's panel sends back: every album, the ones on the page included."""
    rows = [{"gridPlaylistRenderer": {"playlistId": album_id(letter), "title": {"runs": [{"text": name}]}}}
            for letter, name in albums]
    return {"onResponseReceivedEndpoints": [{"appendContinuationItemsAction": {
        "continuationItems": [{"gridRenderer": {"items": rows}}]}}]}


ARTIST_LINK = f"https://music.youtube.com/channel/{ARTIST_CHANNEL}"
ARTIST_PAGE = rf"www\.youtube\.com/channel/{ARTIST_CHANNEL}/videos$"
ON_SHELF = [("a", "First Album"), ("b", "Second Album")]
ALBUM_PAGES = [album("a", "First Album", 1, 2), album("b", "Second Album", 3, 1),
               album("c", "Third Album", 4, 2)]


def test_an_auto_generated_artist_channel_gives_every_album_not_only_the_shelf():
    listed = whole_shelf([*ON_SHELF, ("c", "Third Album")])
    r, asked = reader([(ARTIST_PAGE, artist_page(ON_SHELF)), browse({"whole-shelf": listed}), *ALBUM_PAGES])
    got = r.resolve(ARTIST_LINK)
    assert (got.kind, got.key) == ("user", f"youtube:channel:{ARTIST_CHANNEL}")
    assert [(i.album, i.track_number) for i in got.intents] == [
        ("First Album", 1), ("First Album", 2), ("Second Album", 1), ("Third Album", 1), ("Third Album", 2)]
    assert all(i.source_url == f"https://www.youtube.com/watch?v={i.platform_id}" for i in got.intents)
    assert (got.title, got.warnings, posts(asked), len(asked)) == ("Artist One - Topic", [], 1, 5)


def test_a_shelf_that_already_shows_every_album_carries_no_warning():
    same = browse({"whole-shelf": whole_shelf(ON_SHELF)})
    got = read(ARTIST_LINK, [(ARTIST_PAGE, artist_page(ON_SHELF)), same, *ALBUM_PAGES])
    assert [i.album for i in got.intents] == ["First Album"] * 2 + ["Second Album"] and got.warnings == []
    got = read(ARTIST_LINK, [(ARTIST_PAGE, artist_page(ON_SHELF, token=None)), *ALBUM_PAGES])
    assert [i.album for i in got.intents] == ["First Album"] * 2 + ["Second Album"] and got.warnings == []


def test_a_shelf_whose_whole_list_fails_keeps_the_albums_on_the_page():
    got = read(ARTIST_LINK, [(ARTIST_PAGE, artist_page(ON_SHELF)), refused(403), *ALBUM_PAGES])
    assert [i.album for i in got.intents] == ["First Album"] * 2 + ["Second Album"]
    assert got.warnings == ["Artist One - Topic: read 2 releases, then the next page did not load "
                            "(YouTube answered HTTP 403)."]


def test_albums_from_a_shelf_and_from_its_whole_list_stay_within_the_limit(monkeypatch):
    monkeypatch.setattr(youtube, "RELEASE_CAP", 3)
    others = browse({"whole-shelf": whole_shelf([("c", "Third Album"), ("d", "Fourth Album")])})
    got = read(ARTIST_LINK, [(ARTIST_PAGE, artist_page(ON_SHELF)), others, *ALBUM_PAGES])
    assert [i.album for i in got.intents] == ["First Album"] * 2 + ["Second Album"] + ["Third Album"] * 2
    assert got.warnings == ["Artist One - Topic: read 3 releases, then stopped at the limit of 3 "
                            "for one link."]


# A count of one is worded as one.

def test_one_video_or_one_release_read_is_worded_as_one():
    first = [lockup(1), more("page-2")]
    got = read(LIST, [(LIST_PAGE, page(playlist(first))), refused(403)])
    assert got.warnings == ["Mix One: read 1 video, then the next page did not load "
                            "(YouTube answered HTTP 403). A Data API key reads the whole list."]
    got = read(LIST, [(LIST_PAGE, page(playlist(first, total=5))), refused(403)])
    assert got.warnings[0].startswith("Mix One: read 1 of 5 videos, then the next page did not load")
    got = read(ARTIST_LINK, [(ARTIST_PAGE, artist_page(ON_SHELF[:1])), refused(403), *ALBUM_PAGES])
    assert got.warnings == ["Artist One - Topic: read 1 release, then the next page did not load "
                            "(YouTube answered HTTP 403)."]


def test_a_single_release_that_fails_is_counted_as_one():
    tab = page(channel(grid([release("a", "First Album")]), "releases"))
    gone = (r"list=OLAK5uy_", lambda request: httpx.Response(404))
    with pytest.raises(ProviderError, match="lists 1 release for Artist One, and none could be read"):
        read(HANDLE + "/releases", [(RELEASES, tab), gone])


def test_one_release_left_untried_is_worded_as_one():
    names = ["First", "Second", "Third", "Fourth", "Fifth"]
    rows = grid([release(letter, name) for letter, name in zip("abcde", names)])
    failing = "|".join(f"list={album_id(letter)}" for letter in "bcd")
    routes = [(RELEASES, page(channel(rows, "releases"))), album("a", "First", 1, 2),
              (failing, lambda request: httpx.Response(429))]
    assert read(HANDLE + "/releases", routes).warnings == [
        "Artist One: 3 of 5 releases did not load (Second, Third, Fourth). "
        "After 3 in a row, the one that follows was not tried."]


# A list read in part is marked, so a track missing from it is not taken for one that left the list.

def test_a_list_read_in_part_is_marked_and_one_read_to_its_end_is_not():
    first = [lockup(n) for n in range(100)] + [more("page-2")]
    rest = browse({"page-2": answer([lockup(n) for n in range(100, 150)])})
    assert not read(LIST, [(LIST_PAGE, page(playlist(first, total=150))), rest]).partial
    cut = read(LIST, [(LIST_PAGE, page(playlist(first, total=150))), refused(403)])
    assert cut.partial and len(cut.intents) == 100 and len(cut.warnings) == 1
    # Every video the page counts was read, so the request that failed left nothing unread.
    assert not read(LIST, [(LIST_PAGE, page(playlist(first, total=100))), refused(403)]).partial
    assert read(HANDLE, [(VIDEOS, page(channel(grid(first)))), refused(403)]).partial
    assert not read(HANDLE, [(VIDEOS, page(channel(grid(first[:100]))))]).partial


def test_releases_read_in_part_are_marked_and_releases_read_in_full_are_not(monkeypatch):
    link = HANDLE + "/releases"
    listed = grid([release("a", "First Album"), release("b", "Second Album")])
    tab = (RELEASES, page(channel(listed, "releases")))
    first, second = album("a", "First Album", 1, 2), album("b", "Second Album", 3, 1)
    assert not read(link, [tab, first, second]).partial
    # One album did not load.
    gone = (second[0], lambda request: httpx.Response(404))
    assert read(link, [tab, first, gone]).partial
    # One album was read in part.
    rows = [lockup(n, "Artist One") for n in range(3, 6)] + [more("page-2")]
    cut = (second[0], page(playlist(rows, "Second Album", total=9)))
    assert read(link, [tab, first, cut, refused(403)]).partial
    # The list of albums was cut short.
    monkeypatch.setattr(youtube, "RELEASE_CAP", 1)
    assert read(link, [tab, first]).partial


# Older link shapes, and the links a Data API key has no list for.

def test_older_channel_links_and_the_nocookie_host_are_recognised():
    assert YouTubeProvider.classify("https://www.youtube.com/c/ArtistOne") == ("custom", "ArtistOne")
    assert YouTubeProvider.classify("https://www.youtube.com/c/ArtistOne/videos") == ("custom", "ArtistOne")
    nocookie = f"https://www.youtube-nocookie.com/embed/{vid(7)}?rel=0"
    assert YouTubeProvider.suitable(nocookie) and YouTubeProvider.classify(nocookie) == ("video", vid(7))
    assert not YouTubeProvider.suitable(f"https://www.notyoutube-nocookie.com.example/embed/{vid(7)}")


def test_a_c_link_is_read_as_a_channel():
    r, asked = reader([(r"youtube\.com/c/ArtistOne/videos$", page(channel(grid([lockup(1), lockup(2)]))))])
    got = r.resolve("https://www.youtube.com/c/ArtistOne")
    assert (got.kind, got.key, got.title) == ("user", "youtube:channel:ArtistOne", "Artist One")
    assert len(got.intents) == 2 and asked == ["GET https://www.youtube.com/c/ArtistOne/videos"]


def test_a_nocookie_embed_link_is_read_as_its_video():
    details = {"videoId": vid(7), "title": "Song 7", "author": "Artist One", "lengthSeconds": "185"}
    player = json.dumps({"videoDetails": details})
    watch = f"<script>var ytInitialPlayerResponse = {player};</script>".encode()
    r, asked = reader([(rf"www\.youtube\.com/watch\?v={vid(7)}$", watch)])
    got = r.resolve(f"https://www.youtube-nocookie.com/embed/{vid(7)}")
    assert (got.kind, got.key, got.intents[0].title, got.intents[0].duration) == (
        "track", f"youtube:video:{vid(7)}", "Song 7", 185.0)
    assert len(asked) == 1


@pytest.mark.parametrize(("link", "opened"), [
    ("https://www.youtube.com/c/ArtistOne", "/c/ArtistOne/videos"),
    (HANDLE + "/streams", "/@artistone/streams"),
])
def test_links_the_data_api_has_no_list_for_are_read_from_the_page_even_with_a_key(link, opened):
    shown = opened.rsplit("/", 1)[-1]
    first = page(channel(grid([lockup(n) for n in range(30)] + [more("page-2")]), shown))
    r, asked = reader([(re.escape(opened) + "$", first), refused(403)], key="k")
    got = r.resolve(link)
    assert len(got.intents) == 30 and asked[0] == f"GET https://www.youtube.com{opened}"
    assert got.warnings[0].endswith("(YouTube answered HTTP 403)."), "a key would not read this list either"


API = r"googleapis\.com/youtube/v3/"


def api_album(name: str, first: int, count: int) -> list[tuple[str, object]]:
    """What the Data API answers for an album made of videos first .. first + count - 1."""
    videos = [{"id": vid(n), "contentDetails": {"duration": "PT3M5S"},
               "snippet": {"title": f"Song {n}", "channelTitle": "Artist One",
                           "publishedAt": "2020-01-02T00:00:00Z"}} for n in range(first, first + count)]
    listed = [{"contentDetails": {"videoId": v["id"]}} for v in videos]
    return [(API + r"playlists\?", {"items": [{"snippet": {"title": f"Album - {name}"}}]}),
            (API + r"playlistItems\?", {"items": listed}), (API + r"videos\?", {"items": videos})]


def test_with_a_key_the_albums_of_a_releases_tab_come_from_the_data_api():
    tab = page(channel(grid([release("a", "First Album")]), "releases"))
    r, asked = reader([(RELEASES, tab), *api_album("First Album", 1, 2)], key="k")
    got = r.resolve(HANDLE + "/releases")
    assert [(i.album, i.track_number, i.release_date) for i in got.intents] == [
        ("First Album", 1, "2020-01-02"), ("First Album", 2, "2020-01-02")]
    assert got.key == "youtube:channel:@artistone/releases" and got.warnings == []
    assert sum("googleapis.com" in a for a in asked) == 3


def test_an_album_the_data_api_answers_for_in_another_shape_is_named_and_the_other_is_kept():
    tab = page(channel(grid([release("a", "First Album"), release("b", "Second Album")]), "releases"))
    odd = (API + r"playlists\?.*" + album_id("b"), {"items": [{"snippet": {}}]})
    got = read(HANDLE + "/releases", [(RELEASES, tab), odd, *api_album("First Album", 1, 2)], key="k")
    assert [i.album for i in got.intents] == ["First Album"] * 2
    assert got.warnings == ["Artist One: 1 of 2 releases did not load (Second Album)."]
