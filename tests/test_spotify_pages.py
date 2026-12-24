"""Spotify links read with no app registered: the embed, and what the item's own page adds to it."""
from __future__ import annotations

import base64
import json
import re

import httpx
import pytest

from mixcrate.config import Network, OAuthCredentials
from mixcrate.errors import ProviderError, UnsupportedURL
from mixcrate.http import Http
from mixcrate.models import Resolved
from mixcrate.providers import SpotifyProvider, public
from mixcrate.providers.registry import Registry

SITE = "https://open.spotify.com/"
ALBUM_ID, PLAYLIST_ID, ARTIST_ID, TRACK_ID = "A" * 22, "P" * 22, "R" * 22, "T" * 22
ALBUM, PLAYLIST = SITE + "album/" + ALBUM_ID, SITE + "playlist/" + PLAYLIST_ID
ARTIST, TRACK = SITE + "artist/" + ARTIST_ID, SITE + "track/" + TRACK_ID
FIRST, SECOND, THIRD = "B" * 22, "C" * 22, "D" * 22  # releases on the artist's page
SHARE = "https://spotify.link/AbCdEf"
SHARED = r"^https://spotify\.link/AbCdEf$"
Routes = list[tuple[str, object]]


def reader(routes: Routes) -> tuple[SpotifyProvider, list[str]]:
    """A provider with no app registered, and each address it asks for. One a test did not name fails it."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        for pattern, reply in routes:
            if re.search(pattern, str(request.url)):
                if callable(reply):
                    return reply(request)
                return httpx.Response(reply) if isinstance(reply, int) else httpx.Response(200, content=reply)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    http = Http(Network(requests_per_second=10000, retries=0), httpx.MockTransport(handler))
    http.sleep = lambda s: None
    return SpotifyProvider(http, OAuthCredentials()), asked


def at(path: str) -> str:
    """A pattern for exactly this address on open.spotify.com."""
    return "^" + re.escape(SITE + path) + "$"


def moved(to: str):
    """A reply that sends the reader on to another address."""
    return lambda request: httpx.Response(307, headers={"location": to})


def row(n: int, artists: str = "Act One") -> dict:
    """One row of an embed's track list."""
    return {"uri": f"spotify:track:{n:022d}", "title": f"Song {n}", "subtitle": artists, "duration": 200000}


def rows(count: int) -> list[dict]:
    return [row(n) for n in range(1, count + 1)]


def pictures(name: str) -> list[dict]:
    """One picture in two sizes, smallest first, the way both kinds of page list them."""
    return [{"url": f"https://img.test/{name}-small.jpg", "maxWidth": 64, "maxHeight": 64},
            {"url": f"https://img.test/{name}.jpg", "maxWidth": 640, "maxHeight": 640}]


def embed(kind: str, sid: str, name: str, listed: list[dict], **more) -> bytes:
    """The embed page of an item. Its picture is named after the item."""
    entity = {"id": sid, "type": kind, "name": name, "subtitle": "Act One", "trackList": listed,
              "visualIdentity": {"image": pictures(name.lower().replace(" ", "-"))}, **more}
    state = {"data": {"entity": entity}, "settings": {"session": {"accessToken": "t"}}}
    body = json.dumps({"props": {"pageProps": {"state": state}}})
    return f'<script id="__NEXT_DATA__" type="application/json">{body}</script>'.encode()


def page(kind: str, sid: str, item: dict | None = None, **meta: str) -> bytes:
    """The item's own page: music: meta tags in the head, and its data as base64 JSON in a script tag."""
    tags = "".join(f'<meta name="music:{name}" content="{value}"/>' for name, value in meta.items())
    state = {"entities": {"items": {f"spotify:{kind}:{sid}": item or {}}}}
    data = base64.b64encode(json.dumps(state).encode()).decode()
    script = f'<script id="initialState" type="text/plain">{data}</script>'
    return f"<html><head>{tags}</head>{script}</html>".encode()


def a_playlist(listed: list[dict], own_page: object) -> Routes:
    """The two addresses read for a playlist: its embed, then its own page."""
    return [(at(f"embed/playlist/{PLAYLIST_ID}"), embed("playlist", PLAYLIST_ID, "Night Mix", listed)),
            (at(f"playlist/{PLAYLIST_ID}"), own_page)]


def read_playlist(listed: list[dict], own_page: object) -> Resolved:
    return reader(a_playlist(listed, own_page))[0].resolve(PLAYLIST)


def read_album(listed: list[dict], own_page: object, **more) -> Resolved:
    p, _ = reader([(at(f"embed/album/{ALBUM_ID}"), embed("album", ALBUM_ID, "Long Player", listed, **more)),
                   (at(f"album/{ALBUM_ID}"), own_page)])
    return p.resolve(ALBUM)


def numbered(*places: tuple[int, int]) -> dict:
    """The track list of an album page: (disc, track) for the first rows of the album."""
    return {"items": [{"track": {"uri": f"spotify:track:{n:022d}", "discNumber": disc, "trackNumber": track}}
                      for n, (disc, track) in enumerate(places, 1)]}


def release(sid: str, name: str, kind: str, year: int) -> dict:
    """One release the way an artist page lists it."""
    return {"uri": f"spotify:album:{sid}", "name": name, "type": kind, "date": {"year": year}}


def editions(*releases: dict) -> dict:
    """One kind of release on an artist page. Each entry holds the editions of one release."""
    return {"items": [{"releases": {"items": [r]}} for r in releases]}


def artist_page(popular=(), albums=(), singles=(), compilations=(), appears_on=()) -> bytes:
    listed = {"popularReleasesAlbums": {"items": list(popular)}, "albums": editions(*albums),
              "singles": editions(*singles), "compilations": editions(*compilations)}
    return page("artist", ARTIST_ID, {"profile": {"name": "Act One"}, "discography": listed,
                                      "relatedContent": {"appearsOn": editions(*appears_on)}})


def three_albums() -> bytes:
    return artist_page(albums=[release(FIRST, "First Album", "ALBUM", 2001),
                               release(SECOND, "Second Album", "ALBUM", 2003),
                               release(THIRD, "Third Album", "ALBUM", 2005)])


def an_artist(own_page: object, *more: tuple[str, object]) -> Routes:
    """The artist's embed, which holds a photo and the top tracks, the artist's own page, and any releases."""
    top = embed("artist", ARTIST_ID, "Act One", rows(2), subtitle="Top tracks")
    return [(at(f"embed/artist/{ARTIST_ID}"), top), (at(f"artist/{ARTIST_ID}"), own_page), *more]


def album_embed(sid: str, name: str, *songs: int) -> tuple[str, bytes]:
    return at(f"embed/album/{sid}"), embed("album", sid, name, [row(n) for n in songs])


def track_embed() -> tuple[str, bytes]:
    return at(f"embed/track/{TRACK_ID}"), embed(
        "track", TRACK_ID, "Song 1", [], uri=f"spotify:track:{TRACK_ID}", artists=[{"name": "Act One"}],
        duration=200000, releaseDate={"isoString": "2001-02-03T00:00:00Z"})


def test_a_track_link_is_read_from_its_embed_alone():
    p, asked = reader([track_embed()])
    r = p.resolve(TRACK)
    i = r.intents[0]
    assert (i.title, i.primary_artist, i.release_date) == ("Song 1", "Act One", "2001-02-03")
    assert i.artwork_url == "https://img.test/song-1.jpg"
    assert asked == [SITE + "embed/track/" + TRACK_ID] and r.warnings == []


def test_an_embed_that_describes_another_item_is_refused():
    p, _ = reader([(at(f"embed/album/{ALBUM_ID}"), embed("album", FIRST, "First Album", rows(1)))])
    with pytest.raises(ProviderError, match="describes a different item"):
        p.resolve(ALBUM)


def test_a_comma_inside_an_artist_name_is_kept():
    listed = [row(1, "Comma, The Band"), row(2, "First Act,\u00a0Second Act")]
    one, two = read_playlist(listed, page("playlist", PLAYLIST_ID, song_count="2")).intents
    assert (one.primary_artist, one.all_artists) == ("Comma, The Band", ["Comma, The Band"])
    assert (two.primary_artist, two.all_artists) == ("First Act", ["First Act", "Second Act"])


@pytest.mark.parametrize("size", [3, 100])
def test_a_playlist_read_in_full_has_no_warning(size):
    r = read_playlist(rows(size), page("playlist", PLAYLIST_ID, song_count=str(size)))
    assert (len(r.intents), r.warnings) == (size, [])


@pytest.mark.parametrize("size", [101, 150])
def test_a_longer_playlist_says_how_many_of_its_tracks_were_read(size):
    r = read_playlist(rows(100), page("playlist", PLAYLIST_ID, song_count=str(size)))
    assert len(r.intents) == 100 and len(r.warnings) == 1
    assert r.warnings[0].startswith(f"Night Mix: read 100 of {size} tracks")


def test_the_playlist_size_is_also_read_from_the_page_data():
    r = read_playlist(rows(100), page("playlist", PLAYLIST_ID, {"content": {"totalCount": 150, "items": []}}))
    assert "read 100 of 150 tracks" in r.warnings[0]


@pytest.mark.parametrize("own_page,why", [
    (503, "HTTP 503"),
    (b"<html></html>", "no track count"),
    (b'<script id="initialState" type="text/plain">not the data</script>', "no track count")])
def test_a_playlist_keeps_its_tracks_when_its_size_cannot_be_checked(own_page, why):
    r = read_playlist(rows(3), own_page)
    assert [i.title for i in r.intents] == ["Song 1", "Song 2", "Song 3"]
    assert len(r.warnings) == 1 and "read 3 tracks" in r.warnings[0] and why in r.warnings[0]
    assert "at most" not in r.warnings[0]


def test_a_hundred_tracks_with_no_size_to_check_says_there_may_be_more():
    r = read_playlist(rows(100), 503)
    assert len(r.intents) == 100 and "read 100 tracks" in r.warnings[0] and "at most 100" in r.warnings[0]


def test_a_page_in_a_shape_not_seen_before_does_not_lose_the_tracks(monkeypatch):
    monkeypatch.setattr(public, "spotify_playlist", lambda html, uri: {}["content"])
    r = read_playlist(rows(2), b"<html></html>")
    assert len(r.intents) == 2 and "not in the expected form" in r.warnings[0]


def test_playlist_tracks_take_their_own_cover_and_never_the_playlist_cover():
    def listed(n: int) -> dict:
        cover = {"squareCoverImage": {"image": {"data": {"sources": pictures(f"song-{n}")}}}}
        return {"itemV3": {"data": {"uri": f"spotify:track:{n:022d}", "visualIdentityTrait": cover}}}

    own_page = page("playlist", PLAYLIST_ID, {"content": {"items": [listed(1), listed(2)]}}, song_count="3")
    r = read_playlist(rows(3), own_page)
    covers = [i.artwork_url for i in r.intents]
    assert covers == ["https://img.test/song-1.jpg", "https://img.test/song-2.jpg", None] and r.warnings == []


def test_an_album_takes_its_date_type_and_disc_numbers_from_its_page():
    item = {"type": "COMPILATION", "date": {"year": 1999, "month": 1, "day": 1},
            "tracksV2": numbered((1, 1), (1, 2), (2, 1), (2, 2))}
    r = read_album(rows(4), page("album", ALBUM_ID, item, release_date="2001-02-03"))
    assert [(i.disc_number, i.track_number) for i in r.intents] == [(1, 1), (1, 2), (2, 1), (2, 2)]
    assert {(i.release_type, i.release_date, i.album, i.album_artist) for i in r.intents} == {
        ("compilation", "2001-02-03", "Long Player", "Act One")}
    assert {i.artwork_url for i in r.intents} == {"https://img.test/long-player.jpg"}
    assert r.warnings == []


@pytest.mark.parametrize("date,expected", [({"year": 2001, "month": 2, "day": 3}, "2001-02-03"),
                                           ({"year": 2001, "month": 2}, "2001-02"), ({"year": 2001}, "2001"),
                                           ({"year": 2001, "month": 0, "day": 0}, "2001"), (None, None)])
def test_an_album_date_is_also_read_from_the_page_data(date, expected):
    r = read_album(rows(1), page("album", ALBUM_ID, {"date": date, "tracksV2": numbered((1, 1))}))
    assert r.intents[0].release_date == expected and r.warnings == []


@pytest.mark.parametrize("kind,expected", [("ALBUM", "album"), ("SINGLE", "single"), ("EP", "ep"),
                                           ("COMPILATION", "compilation"), ("SOMETHING_NEW", "album")])
def test_the_release_type_follows_the_album_page(kind, expected):
    r = read_album(rows(1), page("album", ALBUM_ID, {"type": kind, "tracksV2": numbered((1, 1))}))
    assert r.intents[0].release_type == expected


def test_an_album_keeps_the_date_its_embed_gives_when_its_page_has_none():
    own_page = page("album", ALBUM_ID, {"type": "ALBUM", "tracksV2": numbered((1, 1))})
    r = read_album(rows(1), own_page, releaseDate={"isoString": "2001-02-03T00:00:00Z"})
    assert r.intents[0].release_date == "2001-02-03"


def test_a_single_of_four_tracks_is_an_ep_as_it_is_with_an_app():
    r = read_album(rows(4), page("album", ALBUM_ID, {"type": "SINGLE"}, release_date="2001-02-03"))
    assert {i.release_type for i in r.intents} == {"ep"}


@pytest.mark.parametrize("own_page,why", [
    (503, "HTTP 503"),
    (b"", "no album details"),
    (page("album", FIRST, {"type": "SINGLE", "tracksV2": numbered((2, 1))}), "no album details")])
def test_an_album_is_still_read_when_its_page_cannot_be(own_page, why):
    r = read_album(rows(3), own_page)
    assert [(i.disc_number, i.track_number, i.release_date, i.release_type) for i in r.intents] == [
        (1, 1, None, "album"), (1, 2, None, "album"), (1, 3, None, "album")]
    assert len(r.warnings) == 1 and why in r.warnings[0]
    assert r.warnings[0].startswith("Long Player: Spotify's album page could not be read")


def test_album_rows_its_page_leaves_out_count_on_from_the_last_numbered_row():
    item = {"type": "ALBUM", "tracksV2": numbered((1, 1), (1, 2), (2, 1))}
    r = read_album(rows(5), page("album", ALBUM_ID, item, release_date="2001-02-03"))
    assert [(i.disc_number, i.track_number) for i in r.intents] == [(1, 1), (1, 2), (2, 1), (2, 2), (2, 3)]
    assert len(r.warnings) == 1
    assert "numbers for 3 of 5 tracks" in r.warnings[0] and "other 2" in r.warnings[0]


def test_an_artist_link_reads_the_releases_its_page_lists():
    single, collected, guest = "E" * 22, "F" * 22, "G" * 22
    own_page = artist_page(
        popular=[release(SECOND, "Second Album", "EP", 2003)],
        albums=[release(FIRST, "First Album", "ALBUM", 2001), release(SECOND, "Second Album", "EP", 2003)],
        singles=[release(single, "One Song", "SINGLE", 2002)],
        compilations=[release(collected, "Collected", "COMPILATION", 2010)],
        appears_on=[release(guest, "Someone Else", "ALBUM", 2005)])
    # One Song holds a track id that First Album already gave. Someone Else is another act's release.
    p, asked = reader(an_artist(
        own_page, album_embed(SECOND, "Second Album", 21, 22), album_embed(FIRST, "First Album", 11, 12),
        album_embed(single, "One Song", 12), album_embed(collected, "Collected", 31)))
    r = p.resolve(ARTIST)
    assert (r.kind, r.title, r.key) == ("artist", "Act One", f"spotify:artist:{ARTIST_ID}")
    assert [(i.title, i.album, i.release_type, i.release_date, i.track_number, i.order)
            for i in r.intents] == [
        ("Song 21", "Second Album", "ep", "2003", 1, 1), ("Song 22", "Second Album", "ep", "2003", 2, 2),
        ("Song 11", "First Album", "album", "2001", 1, 3), ("Song 12", "First Album", "album", "2001", 2, 4),
        ("Song 31", "Collected", "compilation", "2010", 1, 5)]
    assert [i.artwork_url for i in r.intents][::2] == [f"https://img.test/{name}.jpg" for name in (
        "second-album", "first-album", "collected")]
    assert len(r.warnings) == 1 and r.warnings[0].startswith(
        "Act One: read 4 of the 4 releases shown on Spotify's public artist page, 5 tracks.")
    assert len(asked) == 6  # the artist's embed and page, then one embed for each of the 4 releases


def test_a_song_on_a_single_and_on_its_album_is_listed_once():
    single = "E" * 22
    again = embed("album", single, "Song 11", [row(99) | {"title": "Song 11"}, row(98) | {"title": "Song 11 (Live)"}])
    p, _ = reader(an_artist(artist_page(albums=[release(FIRST, "First Album", "ALBUM", 2001)],
                                        singles=[release(single, "Song 11", "SINGLE", 2002)]),
                            album_embed(FIRST, "First Album", 11, 12), (at(f"embed/album/{single}"), again)))
    assert [i.title for i in p.resolve(ARTIST).intents] == ["Song 11", "Song 12", "Song 11 (Live)"]


def test_a_release_listed_in_two_editions_is_read_from_its_first():
    both = [release(FIRST, "First Album", "ALBUM", 2001), release(SECOND, "First Album Again", "ALBUM", 2011)]
    albums = {"items": [{"releases": {"items": both}}]}
    p, asked = reader(an_artist(page("artist", ARTIST_ID, {"discography": {"albums": albums}}),
                                album_embed(FIRST, "First Album", 11, 12)))
    r = p.resolve(ARTIST)
    assert [i.album for i in r.intents] == ["First Album", "First Album"]
    assert asked[2:] == [SITE + "embed/album/" + FIRST]  # the second edition is not asked for


def test_an_artist_link_stops_at_its_release_cap(monkeypatch):
    monkeypatch.setattr("mixcrate.providers.spotify.ARTIST_RELEASES", 2)
    p, _ = reader(an_artist(three_albums(), album_embed(FIRST, "First Album", 11),
                            album_embed(SECOND, "Second Album", 21)))
    r = p.resolve(ARTIST)
    assert [i.album for i in r.intents] == ["First Album", "Second Album"]
    assert "read 2 of the 3 releases" in r.warnings[0] and "stops at 2 releases" in r.warnings[0]


def test_an_artist_link_keeps_what_it_read_when_a_release_cannot_be_read():
    p, asked = reader(an_artist(three_albums(), album_embed(FIRST, "First Album", 11, 12),
                                (at(f"embed/album/{SECOND}"), 503)))
    r = p.resolve(ARTIST)
    assert [i.album for i in r.intents] == ["First Album", "First Album"]
    assert len(r.warnings) == 1 and "read 1 of the 3 releases" in r.warnings[0]
    assert "reading stopped at Second Album" in r.warnings[0] and "HTTP 503" in r.warnings[0]
    assert len(asked) == 4  # Third Album is not asked for once a read has failed


@pytest.mark.parametrize("second", [
    embed("album", SECOND, "Second Album", [None]),
    embed("album", SECOND, "Second Album", [row(21) | {"duration": "long"}]),
    b'<script id="__NEXT_DATA__" type="application/json">[]</script>'],
    ids=["an empty row", "a length that is no number", "a payload that is a list"])
def test_an_artist_link_keeps_what_it_read_when_a_release_is_in_a_shape_not_seen_before(second):
    p, asked = reader(an_artist(three_albums(), album_embed(FIRST, "First Album", 11, 12),
                                (at(f"embed/album/{SECOND}"), second)))
    r = p.resolve(ARTIST)
    assert [i.album for i in r.intents] == ["First Album", "First Album"]
    assert len(r.warnings) == 1 and "read 1 of the 3 releases" in r.warnings[0]
    assert "reading stopped at Second Album: its contents were not in the expected form" in r.warnings[0]
    assert len(asked) == 4


@pytest.mark.parametrize("own_page,why", [(503, "HTTP 503"), (b"<html></html>", "it listed none"),
                                          (artist_page(), "it listed none")])
def test_an_artist_link_falls_back_to_the_top_tracks(own_page, why):
    r = reader(an_artist(own_page))[0].resolve(ARTIST)
    # The artist's photo is not a cover, so the top tracks carry none.
    assert [(i.title, i.album, i.release_type, i.artwork_url) for i in r.intents] == [
        ("Song 1", None, "single", None), ("Song 2", None, "single", None)]
    assert len(r.warnings) == 1 and "top 10" in r.warnings[0] and why in r.warnings[0]


def test_an_artist_link_falls_back_when_its_first_release_cannot_be_read():
    r = reader(an_artist(three_albums(), (at(f"embed/album/{FIRST}"), 503)))[0].resolve(ARTIST)
    assert [i.title for i in r.intents] == ["Song 1", "Song 2"]
    assert "top 10" in r.warnings[0] and "reading stopped at First Album" in r.warnings[0]


def test_an_artist_link_falls_back_when_its_releases_list_no_tracks():
    empty = [album_embed(sid, "An Album") for sid in (FIRST, SECOND, THIRD)]
    r = reader(an_artist(three_albums(), *empty))[0].resolve(ARTIST)
    assert [i.title for i in r.intents] == ["Song 1", "Song 2"]
    assert "top 10" in r.warnings[0] and "its releases listed no tracks" in r.warnings[0]


@pytest.mark.parametrize("link", [SITE + f"user/some.listener/playlist/{PLAYLIST_ID}?si=abc",
                                  SITE + f"intl-de/user/some.listener/playlist/{PLAYLIST_ID}",
                                  f"spotify:user:some.listener:playlist:{PLAYLIST_ID}"])
def test_playlist_links_that_name_a_user_are_read(link):
    p, _ = reader(a_playlist(rows(1), page("playlist", PLAYLIST_ID, song_count="1")))
    r = Registry([p]).resolve(link)
    assert (r.kind, r.key, r.url) == ("playlist", f"spotify:playlist:{PLAYLIST_ID}", PLAYLIST)
    assert len(r.intents) == 1


@pytest.mark.parametrize("link,what", [(SITE + "episode/" + "E" * 22, "a podcast episode"),
                                       ("spotify:episode:" + "E" * 22, "a podcast episode"),
                                       (SITE + "show/" + "S" * 22 + "?si=abc", "a podcast"),
                                       (SITE + "intl-fr/show/" + "S" * 22, "a podcast")])
def test_podcast_links_say_what_they_are(link, what):
    p, asked = reader([])
    with pytest.raises(UnsupportedURL) as e:
        Registry([p]).resolve(link)
    assert f"That link is {what} on Spotify." in e.value.message and "feed" in e.value.hint
    assert asked == []


@pytest.mark.parametrize("link,taken", [(SHARE, True), ("https://spotify.app.link/AbCdEf?_p=xyz", True),
                                        ("https://spotify.link.elsewhere.test/AbCdEf", False),
                                        ("https://notspotify.link/AbCdEf", False)])
def test_share_links_are_taken_by_the_spotify_reader(link, taken):
    assert SpotifyProvider.suitable(link) is taken


def test_a_share_link_is_followed_to_the_item_it_points_at():
    full = TRACK + "?si=abc&utm_source=copy-link"
    p, asked = reader([(SHARED, moved(full)), (re.escape(full), b"<html></html>"), track_embed()])
    r = Registry([p]).resolve(SHARE)
    assert (r.kind, r.url, r.intents[0].source_url) == ("track", TRACK, TRACK)
    assert asked == [SHARE, full, SITE + "embed/track/" + TRACK_ID]


def test_a_share_link_is_read_from_its_landing_page():
    full, landed = PLAYLIST + "?si=abc&utm_source=copy-link", "https://spotify.app.link/AbCdEf?_p=xyz"
    landing = (f'<html><a href="{full}">Open in the browser</a>'
               f'<script>window.top.location = validate("{full}");</script></html>').encode()
    p, asked = reader([(SHARED, moved(landed)), (r"^https://spotify\.app\.link/AbCdEf", landing),
                       *a_playlist(rows(1), page("playlist", PLAYLIST_ID, song_count="1"))])
    r = Registry([p]).resolve(SHARE)
    assert (r.kind, r.key, r.url) == ("playlist", f"spotify:playlist:{PLAYLIST_ID}", PLAYLIST)
    assert asked == [SHARE, landed, SITE + "embed/playlist/" + PLAYLIST_ID, PLAYLIST]


def test_a_share_link_to_a_podcast_says_so():
    episode = SITE + "episode/" + "E" * 22
    p, _ = reader([(SHARED, moved(episode + "?si=abc")), (re.escape(episode), b"<html></html>")])
    with pytest.raises(UnsupportedURL, match="That link is a podcast episode on Spotify"):
        p.resolve(SHARE)


@pytest.mark.parametrize("path,what", [("episode/" + "E" * 22, "a podcast episode"),
                                       ("show/" + "S" * 22, "a podcast")])
def test_a_share_link_whose_landing_page_points_at_a_podcast_says_so(path, what):
    landed = "https://spotify.app.link/AbCdEf?_p=xyz"
    landing = f'<html><a href="{SITE}{path}?si=abc">Open in the browser</a></html>'.encode()
    p, asked = reader([(SHARED, moved(landed)), (r"^https://spotify\.app\.link/AbCdEf", landing)])
    with pytest.raises(UnsupportedURL, match=f"That link is {what} on Spotify"):
        p.resolve(SHARE)
    assert asked == [SHARE, landed]


@pytest.mark.parametrize("routes", [
    [(SHARED, b"<html>Open the app to listen.</html>")],
    [(SHARED, moved("https://elsewhere.test/app")), (r"^https://elsewhere\.test/app$", b"<html></html>")],
    # A Spotify page that is no item: the playlists it links to are not what was shared.
    [(SHARED, moved(SITE + "user/some.listener")),
     (at("user/some.listener"), f'<html><a href="{PLAYLIST}">Night Mix</a></html>'.encode())]])
def test_a_share_link_that_leads_to_no_item_says_so(routes):
    p, _ = reader(routes)
    with pytest.raises(UnsupportedURL) as e:
        p.resolve(SHARE)
    assert "did not lead to a track, album, playlist or artist" in e.value.message
    assert "open.spotify.com" in e.value.hint


def test_a_share_link_that_cannot_be_opened_says_so():
    p, _ = reader([(SHARED, 404)])
    with pytest.raises(ProviderError) as e:
        p.resolve(SHARE)
    assert "could not be opened" in e.value.message and "HTTP 404" in e.value.message
    assert "open.spotify.com" in e.value.hint
