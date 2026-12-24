"""SoundCloud lists: full pages, sets filled in batches, profile tabs and short links, all on mocked HTTP."""
from __future__ import annotations

import json
import re

import httpx
import pytest

from mixcrate.config import Network, OAuthCredentials
from mixcrate.errors import ProviderError, UnsupportedURL
from mixcrate.http import Http
from mixcrate.providers import SoundCloudProvider

SITE = "https://soundcloud.com/"
PROFILE = SITE + "artist-one"
SET = PROFILE + "/sets/set-one"
SHORT = "https://on.soundcloud.com/AbCdEf"
# The page every other request needs first: it carries the web player's client id.
HOME = (r"^https://soundcloud\.com/$",
        b'<script>window.__sc_hydration = [{"hydratable": "apiClient", "data": {"id": "'
        + b"C" * 32 + b'"}}];</script>')
USER = {"id": 7, "urn": "soundcloud:users:7", "username": "Artist One", "kind": "user"}
RESOLVE = r"api-v2\.soundcloud\.com/resolve"
BY_IDS = r"api-v2\.soundcloud\.com/tracks\?ids="
FULL_PAGE = r"\?(?=.*limit=200)(?=.*linked_partitioning=true)"
SET_PAGE = (rf"^{re.escape(SET)}$", b"<html></html>")
TOKEN = (r"secure\.soundcloud\.com/oauth/token", {"access_token": "t", "expires_in": 3600})


def served(routes: list[tuple[str, object]]) -> tuple[Http, list[str]]:
    """Serve the addresses a test names and note each one asked for; any other request fails the test."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        for pattern, reply in routes:
            if re.search(pattern, str(request.url)):
                if callable(reply):
                    return reply(request)
                if isinstance(reply, bytes):
                    return httpx.Response(200, content=reply)
                return httpx.Response(200, json=reply)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    h = Http(Network(requests_per_second=10000, retries=0), httpx.MockTransport(handler))
    h.sleep = lambda s: None
    return h, asked


def reader(routes: list[tuple[str, object]]) -> tuple[SoundCloudProvider, list[str]]:
    """A provider with no app registered, which reads what the web player reads."""
    http, asked = served(routes)
    return SoundCloudProvider(http, OAuthCredentials()), asked


def with_app(routes: list[tuple[str, object]]) -> tuple[SoundCloudProvider, list[str]]:
    """A provider with an app registered, which reads the app API."""
    http, asked = served([TOKEN, *routes])
    return SoundCloudProvider(http, OAuthCredentials(client_id="i", client_secret="s")), asked


def track(n: int, **extra) -> dict:
    return {"id": n, "kind": "track", "title": f"Song {n}", "duration": 1000 * n,
            "user": {"username": "Artist One"}, "permalink_url": f"{PROFILE}/song-{n}", **extra}


def a_set(title: str, full: range, shells: range = range(0), **extra) -> dict:
    """A set as a logged-out visitor gets it: the first tracks in full, then rows that hold only an id."""
    return {"kind": "playlist", "title": title, "user": {"username": "Artist One"},
            "track_count": len(full) + len(shells),
            "tracks": [track(n) for n in full] + [{"id": n, "kind": "track"} for n in shells], **extra}


def album(title: str, full: range, shells: range = range(0)) -> dict:
    return a_set(title, full, shells, set_type="album", is_album=True)


def ids_of(request: httpx.Request) -> list[int]:
    return [int(i) for i in request.url.params["ids"].split(",")]


def batch(request: httpx.Request) -> httpx.Response:
    """Many tracks in one answer, last first: the web API does not keep the order it was asked in."""
    return httpx.Response(200, json=[track(n) for n in reversed(ids_of(request))])


def one_track(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=track(int(request.url.path.rsplit("/", 1)[1])))


def status(code: int):
    return lambda request: httpx.Response(code, json={})


def redirect(location: str):
    return lambda request: httpx.Response(302, headers={"location": location})


def liked(title: str, tracks: int) -> dict:
    return {"kind": "like", "playlist": {"kind": "playlist", "title": title, "track_count": tracks}}


def page_of(item: dict) -> bytes:
    """A set's own web page, which carries the set in the shape the API answers with."""
    payload = json.dumps([{"hydratable": "playlist", "data": item}])
    return f"<script>window.__sc_hydration = {payload};</script>".encode()


# --- page size
@pytest.mark.parametrize("link,path,kind,key", [
    ("", "users/7/tracks", "user", "soundcloud:user:artist-one"),
    ("/tracks", "users/7/tracks", "tracks", "soundcloud:tracks:artist-one/tracks"),
    ("/likes", "users/7/likes", "likes", "soundcloud:likes:artist-one/likes"),
    ("/reposts", "stream/users/7/reposts", "reposts", "soundcloud:reposts:artist-one/reposts")])
def test_a_profile_list_read_without_an_app_asks_for_full_pages(link, path, kind, key):
    page = {"collection": [track(1), track(2)], "next_href": None}
    provider, asked = reader([HOME, (RESOLVE, USER), (path + FULL_PAGE, page)])
    r = provider.resolve(PROFILE + link)
    assert (r.kind, r.key, r.warnings) == (kind, key, [])
    assert [(i.title, i.order) for i in r.intents] == [("Song 1", 1), ("Song 2", 2)]
    assert len(asked) == 3, "the home page, the profile and one full page"


def test_the_link_to_the_next_page_is_followed_as_the_api_wrote_it():
    more = "https://api-v2.soundcloud.com/users/7/tracks?offset=1&limit=10"
    provider, asked = reader([HOME, (RESOLVE, USER),
                              (r"users/7/tracks\?offset=1&limit=10&client_id=", {"collection": [track(2)]}),
                              (r"users/7/tracks" + FULL_PAGE, {"collection": [track(1)], "next_href": more})])
    assert [i.title for i in provider.resolve(PROFILE).intents] == ["Song 1", "Song 2"]
    assert len(asked) == 4


def test_a_list_that_turns_the_page_size_down_is_read_at_its_own_size():
    def reposts(request: httpx.Request) -> httpx.Response:
        if "limit" in request.url.params:
            return httpx.Response(400, json={})
        return httpx.Response(200, json={"collection": [{"type": "track-repost", "track": track(1)}]})

    provider, asked = reader([HOME, (RESOLVE, USER), (r"stream/users/7/reposts", reposts)])
    r = provider.resolve(PROFILE + "/reposts")
    assert ([i.title for i in r.intents], r.warnings) == (["Song 1"], [])
    assert sum("stream/users/7/reposts" in a for a in asked) == 2


# --- sets
def test_a_long_set_fills_its_missing_tracks_fifty_to_a_request_and_keeps_its_own_order():
    provider, asked = reader([HOME, (RESOLVE, album("Set One", range(1, 6), range(6, 100))), (BY_IDS, batch)])
    r = provider.resolve(SET)
    assert (r.kind, r.title, r.warnings) == ("playlist", "Set One", [])
    assert [i.title for i in r.intents] == [f"Song {n}" for n in range(1, 100)]
    assert [i.track_number for i in r.intents] == list(range(1, 100))
    assert [len(ids_of(httpx.Request("GET", a))) for a in asked if "/tracks?ids=" in a] == [50, 44]
    assert len(asked) == 4, "the home page, the set and two batches"


@pytest.mark.parametrize("answer", [status(500), {"collection": []}], ids=["an error", "another shape"])
def test_a_batch_that_fails_or_changes_shape_is_read_one_track_at_a_time(answer):
    provider, asked = reader([HOME, (RESOLVE, a_set("Set One", range(1, 3), range(3, 6))), (BY_IDS, answer),
                              (r"api-v2\.soundcloud\.com/tracks/\d+\?", one_track), SET_PAGE])
    r = provider.resolve(SET)
    assert ([i.title for i in r.intents], r.warnings) == ([f"Song {n}" for n in range(1, 6)], [])
    assert sum("/tracks?ids=" in a for a in asked) == 1, "the batch is asked for first"
    assert sum("/tracks/" in a for a in asked) == 3


def test_when_a_batch_fails_the_tracks_on_the_sets_own_page_are_not_asked_for_one_by_one():
    on_page = (rf"^{re.escape(SET)}$", page_of(a_set("Set One", range(1, 5))))
    provider, asked = reader([HOME, (RESOLVE, a_set("Set One", range(1, 3), range(3, 6))),
                              (BY_IDS, status(500)), (r"api-v2\.soundcloud\.com/tracks/\d+\?", one_track),
                              on_page])
    r = provider.resolve(SET)
    assert ([i.title for i in r.intents], r.warnings) == ([f"Song {n}" for n in range(1, 6)], [])
    assert [a.split("/tracks/")[1].split("?")[0] for a in asked if "/tracks/" in a] == ["5"]


def test_tracks_a_set_lists_but_does_not_hand_over_are_counted_in_a_warning():
    def even(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[track(n) for n in ids_of(request) if n % 2 == 0])

    provider, asked = reader([HOME, (RESOLVE, album("Set One", range(1, 3), range(3, 8))), (BY_IDS, even),
                              (r"api-v2\.soundcloud\.com/tracks/\d+\?", status(404)), SET_PAGE])
    r = provider.resolve(SET)
    assert [i.title for i in r.intents] == ["Song 1", "Song 2", "Song 4", "Song 6"]
    assert [i.track_number for i in r.intents] == [1, 2, 4, 6], "numbers stay the set's own positions"
    assert r.warnings == ["Tracks that could not be read were left out: 3 of 7 in Set One."]
    assert r.partial, "a listing with tracks left out says it is not the whole set"
    assert sum("/tracks/" in a for a in asked) == 3, "each track the batch passed over is asked for once"


def test_a_few_tracks_a_batch_passes_over_are_asked_for_one_by_one():
    def all_but_two(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[track(n) for n in ids_of(request) if n not in (4, 9)])

    provider, asked = reader([HOME, (RESOLVE, album("Set One", range(1, 3), range(3, 12))), (BY_IDS, all_but_two),
                              (r"api-v2\.soundcloud\.com/tracks/\d+\?", one_track), SET_PAGE])
    r = provider.resolve(SET)
    assert ([i.title for i in r.intents], r.warnings) == ([f"Song {n}" for n in range(1, 12)], [])
    assert [a.split("/tracks/")[1].split("?")[0] for a in asked if "/tracks/" in a] == ["4", "9"]


def test_many_tracks_a_batch_passes_over_are_not_asked_for_one_by_one():
    def first_five(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[track(n) for n in ids_of(request) if n < 8])

    provider, asked = reader([HOME, (RESOLVE, album("Set One", range(1, 3), range(3, 40))), (BY_IDS, first_five)])
    r = provider.resolve(SET)
    assert len(r.intents) == 7 and not any("/tracks/" in a for a in asked)
    assert r.warnings == ["Tracks that could not be read were left out: 32 of 39 in Set One."]


def test_rows_that_are_not_tracks_or_playlists_are_counted():
    likes = {"collection": [{"kind": "like", "track": track(1)}, {"kind": "like", "track": {"id": 2, "kind": "track"}},
                            {"kind": "like", "system_playlist": {"kind": "system-playlist"}}]}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/likes", likes)])
    r = provider.resolve(PROFILE + "/likes")
    assert [i.title for i in r.intents] == ["Song 1"]
    assert r.warnings == ["2 rows that are not a track or a playlist, or no longer on SoundCloud, were left out."]


def test_a_later_page_that_fails_keeps_the_rows_already_read_and_says_the_list_is_cut_short():
    first = {"collection": [track(1), track(2)], "next_href": "https://api-v2.soundcloud.com/users/7/tracks?offset=2"}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/tracks\?offset=2", status(500)),
                          (r"users/7/tracks", first)])
    r = provider.resolve(PROFILE)
    assert [i.title for i in r.intents] == ["Song 1", "Song 2"] and r.partial
    assert r.warnings == ["Read the first 2 rows of this list, then the next page did not load "
                          "(SoundCloud returned HTTP 500 for /users/7/tracks)."]


def test_a_list_read_to_its_end_is_not_marked_as_cut_short():
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/tracks", {"collection": [track(1)]})])
    r = provider.resolve(PROFILE)
    assert (len(r.intents), r.warnings, r.partial) == (1, [], False)


def test_a_list_answered_in_an_unknown_form_says_so():
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/tracks", [track(1)])])
    with pytest.raises(ProviderError, match="could not be read"):
        provider.resolve(PROFILE)


def test_a_set_that_counts_more_tracks_than_it_lists_says_how_many_are_missing():
    item = a_set("Set One", range(1, 4)) | {"track_count": 11}
    provider, _ = reader([HOME, (RESOLVE, item)])
    r = provider.resolve(SET)
    assert len(r.intents) == 3
    assert r.warnings == ["Tracks that could not be read were left out: 8 of 11 in Set One."]


def test_a_set_read_with_an_app_asks_for_its_missing_tracks_one_at_a_time():
    provider, asked = with_app([(r"api\.soundcloud\.com/resolve", a_set("Set One", range(1, 3), range(3, 5))),
                                (r"api\.soundcloud\.com/tracks/\d+$", one_track), SET_PAGE])
    r = provider.resolve(SET)
    assert [i.title for i in r.intents] == ["Song 1", "Song 2", "Song 3", "Song 4"]
    assert not any("ids=" in a for a in asked)


# --- durations
@pytest.mark.parametrize("lengths,seconds", [({"duration": 30000, "full_duration": 245500}, 245.5),
                                             ({"duration": 200250}, 200.25),
                                             ({"duration": 200250, "full_duration": None}, 200.25),
                                             ({"duration": 200250, "full_duration": 199000}, 200.25),
                                             ({"duration": 630600, "full_duration": 2780800}, 630.6),
                                             ({"duration": 61000, "full_duration": 245500, "policy": "SNIP"}, 245.5),
                                             ({"duration": None}, None)],
                         ids=["a preview", "one length only", "an empty full length", "a longer stream",
                              "a full stream shorter than the stated length", "a longer preview",
                              "no length at all"])
def test_a_preview_only_track_reports_the_length_of_the_whole_recording(lengths, seconds):
    provider, _ = reader([HOME, (RESOLVE, track(1, **lengths))])
    assert provider.resolve(PROFILE + "/song-1").intents[0].duration == seconds


def test_a_preview_only_track_is_marked_so_full_uploads_can_go_first():
    provider, _ = reader([HOME, (RESOLVE, track(1, duration=30000, full_duration=245500))])
    intent = provider.resolve(PROFILE + "/song-1").intents[0]
    assert intent.preview_only and intent.duration == 245.5


# --- profile tabs
@pytest.mark.parametrize("path,kind,canonical", [
    ("artist-one/albums", "albums", "artist-one/albums"),
    ("artist-one/sets", "sets", "artist-one/sets"),
    ("artist-one/Albums", "albums", "artist-one/albums"),
    ("artist-one/popular-tracks?si=x#top", "popular-tracks", "artist-one/popular-tracks"),
    ("artist-one/playlists", "track", "artist-one/playlists"),
    ("artist-one/toptracks", "track", "artist-one/toptracks"),
    ("artist-one/sets/set-one", "playlist", "artist-one/sets/set-one")])
def test_profile_tab_links_are_told_apart_from_sets_and_tracks(path, kind, canonical):
    assert SoundCloudProvider.suitable(SITE + path)
    assert SoundCloudProvider.classify(SITE + path) == (kind, SITE + canonical)


def test_an_albums_tab_lists_every_album_with_its_own_track_numbers():
    albums = {"collection": [album("Album One", range(1, 3), range(3, 5)),
                             album("Album Two", range(5, 7), range(7, 8))], "next_href": None}
    provider, asked = reader([HOME, (RESOLVE, USER), (r"users/7/albums" + FULL_PAGE, albums),
                              (BY_IDS, batch)])
    r = provider.resolve(PROFILE + "/albums")
    assert (r.kind, r.title, r.url) == ("user", "Artist One albums", PROFILE + "/albums")
    assert r.key == "soundcloud:user:artist-one/albums"
    assert [(i.album, i.track_number, i.title) for i in r.intents] == [
        ("Album One", 1, "Song 1"), ("Album One", 2, "Song 2"), ("Album One", 3, "Song 3"),
        ("Album One", 4, "Song 4"), ("Album Two", 1, "Song 5"), ("Album Two", 2, "Song 6"),
        ("Album Two", 3, "Song 7")]
    assert [i.order for i in r.intents] == [1, 2, 3, 4, 5, 6, 7]
    assert {(i.release_type, i.album_artist) for i in r.intents} == {("album", "Artist One")}
    assert sum("/tracks?ids=" in a for a in asked) == 1, "the missing tracks of both albums in one request"
    assert r.warnings == []


def test_a_track_that_two_albums_share_is_asked_for_once_and_listed_on_both():
    albums = {"collection": [album("Album One", range(1, 2), range(5, 6)),
                             album("Album Two", range(2, 3), range(5, 6))]}
    provider, asked = reader([HOME, (RESOLVE, USER), (r"users/7/albums", albums), (BY_IDS, batch)])
    r = provider.resolve(PROFILE + "/albums")
    assert [(i.album, i.track_number, i.title) for i in r.intents] == [
        ("Album One", 1, "Song 1"), ("Album One", 2, "Song 5"), ("Album Two", 1, "Song 2"),
        ("Album Two", 2, "Song 5")]
    assert [ids_of(httpx.Request("GET", a)) for a in asked if "/tracks?ids=" in a] == [[5]]


def test_an_albums_tab_counts_album_by_album_the_tracks_it_could_not_read():
    albums = {"collection": [album("Album One", range(1, 3)), album("Album Two", range(3, 5), range(5, 6))]}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/albums", albums), (BY_IDS, []),
                          (r"api-v2\.soundcloud\.com/tracks/\d+\?", status(404))])
    r = provider.resolve(PROFILE + "/albums")
    assert [i.title for i in r.intents] == ["Song 1", "Song 2", "Song 3", "Song 4"]
    assert r.warnings == ["Tracks that could not be read were left out: 1 of 3 in Album Two."]


def test_a_long_run_of_albums_with_unread_tracks_names_ten_and_counts_the_rest():
    albums = {"collection": [album(f"Album {n}", range(n, n + 1), range(n + 100, n + 101))
                             for n in range(1, 13)]}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/albums", albums), (BY_IDS, [])])
    r = provider.resolve(PROFILE + "/albums")
    assert [i.title for i in r.intents] == [f"Song {n}" for n in range(1, 13)]
    assert len(r.warnings) == 1 and r.warnings[0].startswith(
        "Tracks that could not be read were left out: 1 of 2 in Album 1, 1 of 2 in Album 2, ")
    assert r.warnings[0].endswith("1 of 2 in Album 10, and some in 2 more sets.")


def test_a_playlists_tab_lists_the_tracks_of_every_playlist(tab="sets"):
    sets = {"collection": [a_set("Playlist One", range(1, 3)), a_set("Playlist Two", range(3, 4))]}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/playlists_without_albums" + FULL_PAGE, sets)])
    r = provider.resolve(f"{PROFILE}/{tab}")
    assert (r.kind, r.title, r.key) == ("user", "Artist One playlists", "soundcloud:user:artist-one/sets")
    assert [(i.title, i.album, i.track_number, i.order) for i in r.intents] == [
        ("Song 1", None, None, 1), ("Song 2", None, None, 2), ("Song 3", None, None, 3)]


def test_a_popular_tracks_tab_keeps_the_order_the_tab_shows(tab="popular-tracks"):
    top = {"collection": [track(3), track(1), track(2)]}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/toptracks" + FULL_PAGE, top)])
    r = provider.resolve(f"{PROFILE}/{tab}")
    assert (r.kind, r.title) == ("user", "Artist One popular tracks")
    assert r.key == "soundcloud:user:artist-one/popular-tracks"
    assert [i.title for i in r.intents] == ["Song 3", "Song 1", "Song 2"]


@pytest.mark.parametrize("tab", ["following", "followers", "comments"])
def test_a_tab_with_no_tracks_names_the_links_that_have_them(tab):
    provider, asked = reader([])
    with pytest.raises(UnsupportedURL, match=f"{tab} tab holds no tracks") as e:
        provider.resolve(f"{PROFILE}/{tab}")
    assert "albums" in e.value.hint and "profile link" in e.value.hint
    assert asked == [], "nothing is requested for a tab that cannot hold tracks"


# --- playlists among likes and reposts
def test_liked_playlists_that_are_left_out_are_counted_and_named():
    likes = {"collection": [{"kind": "like", "track": track(1)}, liked("Playlist One", 50),
                            liked("Album One", 1), {"kind": "like", "track": track(2)}]}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/likes", likes)])
    r = provider.resolve(PROFILE + "/likes")
    assert (r.kind, [i.title for i in r.intents]) == ("likes", ["Song 1", "Song 2"])
    assert r.warnings == ["2 liked playlists were left out: Playlist One (50 tracks), Album One (1 track). "
                          "Paste a playlist's own link to read its tracks."]


def test_a_reposted_playlist_that_is_left_out_is_named():
    playlist = {"kind": "playlist", "title": "Playlist One", "track_count": 4}
    reposts = {"collection": [{"type": "track-repost", "track": track(1)},
                              {"type": "playlist-repost", "playlist": playlist}]}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"stream/users/7/reposts", reposts)])
    r = provider.resolve(PROFILE + "/reposts")
    assert [i.title for i in r.intents] == ["Song 1"]
    assert r.warnings == ["1 reposted playlist was left out: Playlist One (4 tracks). "
                          "Paste a playlist's own link to read its tracks."]


def test_a_long_run_of_left_out_playlists_names_ten_and_counts_the_rest():
    likes = {"collection": [liked(f"Playlist {n}", n) for n in range(2, 14)]}
    provider, _ = reader([HOME, (RESOLVE, USER), (r"users/7/likes", likes)])
    warning = provider.resolve(PROFILE + "/likes").warnings[0]
    assert warning.startswith("12 liked playlists were left out: Playlist 2 (2 tracks), ")
    assert "Playlist 11 (11 tracks) and 2 more. " in warning and "Playlist 12" not in warning


# --- with an app registered
def test_with_an_app_a_profile_link_lists_its_uploads_from_full_pages():
    page = {"collection": [track(1), track(2)], "next_href": None}
    provider, asked = with_app([(r"api\.soundcloud\.com/resolve", USER),
                                (r"api\.soundcloud\.com/users/.+/tracks" + FULL_PAGE, page)])
    r = provider.resolve(PROFILE)
    assert (r.kind, r.key, r.title) == ("user", "soundcloud:user:artist-one", "Artist One")
    assert [i.title for i in r.intents] == ["Song 1", "Song 2"]
    assert len(asked) == 3, "the token, the profile and one full page"


def test_with_an_app_a_list_that_turns_the_page_size_down_is_still_read_in_pages():
    more = "https://api.soundcloud.com/users/soundcloud:users:7/tracks?cursor=2&linked_partitioning=true"

    def uploads(request: httpx.Request) -> httpx.Response:
        asked_for = request.url.params
        if "limit" in asked_for:
            return httpx.Response(400, json={})
        if "linked_partitioning" not in asked_for:
            return httpx.Response(200, json=[track(1)])  # asked without pages, the list comes back bare
        if "cursor" in asked_for:
            return httpx.Response(200, json={"collection": [track(2)], "next_href": None})
        return httpx.Response(200, json={"collection": [track(1)], "next_href": more})

    provider, asked = with_app([(r"api\.soundcloud\.com/resolve", USER),
                                (r"api\.soundcloud\.com/users/.+/tracks", uploads)])
    assert [i.title for i in provider.resolve(PROFILE).intents] == ["Song 1", "Song 2"]
    assert sum("/tracks" in a for a in asked) == 3, "the full page that was turned down, then two pages"


@pytest.mark.parametrize("tab,titles", [("albums", ["Song 1", "Song 2"]), ("sets", ["Song 3"])])
def test_with_an_app_the_albums_and_playlists_tabs_are_two_halves_of_one_list(tab, titles):
    rows = {"collection": [a_set("Album One", range(1, 3), playlist_type="album"),
                           a_set("Playlist One", range(3, 4), playlist_type="")]}
    provider, _ = with_app([(r"api\.soundcloud\.com/resolve", USER),
                            (r"api\.soundcloud\.com/users/.+/playlists\?", rows)])
    r = provider.resolve(f"{PROFILE}/{tab}")
    assert (r.kind, [i.title for i in r.intents]) == ("user", titles)
    assert {i.album for i in r.intents} == ({"Album One"} if tab == "albums" else {None})


def test_with_an_app_the_popular_tracks_tab_points_at_the_profile_link():
    provider, _ = with_app([(r"api\.soundcloud\.com/resolve", USER)])
    with pytest.raises(UnsupportedURL, match="no popular tracks list") as e:
        provider.resolve(PROFILE + "/popular-tracks")
    assert "profile link" in e.value.hint


# --- short links
def test_a_short_link_is_followed_with_one_request_and_loses_its_tracking_parameters():
    resolved: list[str] = []

    def resolve(request: httpx.Request) -> httpx.Response:
        resolved.append(request.url.params["url"])
        return httpx.Response(200, json=track(1))

    landing = PROFILE + "/song-1?si=abc123&utm_source=clipboard&utm_medium=text#t=5"
    provider, asked = reader([(r"^https://on\.soundcloud\.com/AbCdEf$", redirect(landing)), HOME,
                              (RESOLVE, resolve)])
    assert SoundCloudProvider.suitable(SHORT)
    r = provider.resolve(SHORT)
    assert (r.kind, r.key, r.url) == ("track", "soundcloud:track:artist-one/song-1", PROFILE + "/song-1")
    assert resolved == [PROFILE + "/song-1"]
    assert asked[0] == SHORT and len(asked) == 3, "the short link once, the home page, then the track"


def test_a_short_link_can_stand_for_a_set():
    landing = "https://m.soundcloud.com/artist-one/sets/set-one?si=abc123"
    provider, _ = reader([(r"on\.soundcloud\.com/AbCdEf", redirect(landing)), HOME,
                          (RESOLVE, a_set("Set One", range(1, 3)))])
    r = provider.resolve(SHORT)
    assert (r.kind, r.key, len(r.intents)) == ("playlist", "soundcloud:playlist:artist-one/sets/set-one", 2)


def test_a_short_link_typed_with_http_is_asked_for_over_https():
    provider, asked = reader([(r"^https://on\.soundcloud\.com/AbCdEf$", redirect(PROFILE + "/song-1")), HOME,
                              (RESOLVE, track(1))])
    assert provider.resolve("http://on.soundcloud.com/AbCdEf").key == "soundcloud:track:artist-one/song-1"
    assert asked[0] == SHORT, "over http the link would only point at its own https address"


@pytest.mark.parametrize("answer", [status(404), redirect("https://music.example.test/artist-one/song-1"),
                                    redirect("https://on.soundcloud.com/GhIjKl"), redirect("/GhIjKl"),
                                    redirect(SITE), redirect("http://[broken")],
                         ids=["no such link", "another site", "another short link", "a relative link",
                              "the home page", "a broken link"])
def test_a_short_link_that_leads_to_no_track_playlist_or_profile_says_so(answer):
    provider, asked = reader([(r"on\.soundcloud\.com/AbCdEf", answer)])
    with pytest.raises(ProviderError, match="short link did not lead to a track, playlist or profile") as e:
        provider.resolve(SHORT)
    assert "paste the soundcloud.com link" in e.value.hint
    assert asked == [SHORT], "one request, and nothing after it"


def test_a_short_link_that_cannot_be_opened_says_so():
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    provider, _ = reader([(r"on\.soundcloud\.com/AbCdEf", down)])
    with pytest.raises(ProviderError, match="short link could not be opened") as e:
        provider.resolve(SHORT)
    assert "paste the soundcloud.com link" in e.value.hint


@pytest.mark.parametrize("url", ["https://on.soundcloud.com.example.test/AbCdEf",
                                 "https://api.soundcloud.com/tracks/1", "https://on.soundcloud.com/"])
def test_links_that_only_look_like_soundcloud_links_are_left_to_others(url):
    assert not SoundCloudProvider.suitable(url)
