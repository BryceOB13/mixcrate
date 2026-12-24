"""Where pasted text goes: a link with or without https://, a setlist file, or a search. The providers
are stand-ins or run on mocked HTTP, and every name is made up."""
from __future__ import annotations

import re

import httpx
import pytest

from mixcrate.config import Network, OAuthCredentials
from mixcrate.errors import ProviderError, UnsupportedURL
from mixcrate.http import Http
from mixcrate.models import Resolved, TrackIntent
from mixcrate.providers import (DirectProvider, InternetArchiveProvider, SoundCloudProvider, SpotifyProvider,
                                YouTubeProvider)
from mixcrate.providers.base import Provider
from mixcrate.providers.registry import Registry

READERS = (SpotifyProvider, SoundCloudProvider, YouTubeProvider, InternetArchiveProvider, DirectProvider)
ITEM = "A" * 22
VIDEO = "v" * 11
SONG = "https://soundcloud.com/artist-one/song-one"
SET = "soundcloud.com/artist-one/sets/set-one"
FEED = "radio.example.com:8000/shows/feed.xml?page=2"


class StandIn(Provider):
    """Says yes to the links it is told to take and keeps a note of each link and search it is handed."""

    def __init__(self, name: str, takes=lambda url: False):
        self.name, self.takes = name, takes
        self.links: list[str] = []
        self.queries: list[str] = []

    def can_handle(self, url: str) -> bool:
        return self.takes(url)

    def resolve(self, url: str) -> Resolved:
        self.links.append(url)
        return Resolved(kind="track", key=f"{self.name}:{url}", title=url, url=url)

    def extract_info(self, intent: TrackIntent) -> dict:
        return {}

    def search(self, query: str, limit: int = 10) -> list[TrackIntent]:
        self.queries.append(query)
        return [TrackIntent(source_platform=self.name, title="Song One", primary_artist="Artist One")]


def stand_ins() -> tuple[Registry, dict[str, StandIn]]:
    """The app's providers in the app's order, each a stand-in that takes the links the real one takes."""
    made = {cls.name: StandIn(cls.name, cls.suitable) for cls in READERS}
    return Registry(list(made.values())), made


def handed(made: dict[str, StandIn]) -> dict[str, list[str]]:
    """The links each stand-in was asked to read, leaving out the ones that got none."""
    return {name: p.links for name, p in made.items() if p.links}


def searched(made: dict[str, StandIn]) -> list[str]:
    return [q for p in made.values() for q in p.queries]


@pytest.mark.parametrize("text,reader,link", [
    ("open.spotify.com/album/" + ITEM, "spotify", "https://open.spotify.com/album/" + ITEM),
    ("spotify.link/AbCdEf", "spotify", "https://spotify.link/AbCdEf"),
    (SET, "soundcloud", "https://" + SET),
    ("m.soundcloud.com/artist-one", "soundcloud", "https://m.soundcloud.com/artist-one"),
    ("on.soundcloud.com/AbCdEf", "soundcloud", "https://on.soundcloud.com/AbCdEf"),
    ("youtu.be/" + VIDEO, "youtube", "https://youtu.be/" + VIDEO),
    (f"www.youtube.com/watch?v={VIDEO}&t=30", "youtube", f"https://www.youtube.com/watch?v={VIDEO}&t=30"),
    ("archive.org/details/some-item", "internet_archive", "https://archive.org/details/some-item"),
    ("www.example.com/mixes", "direct", "https://www.example.com/mixes"),
    ("example.co.uk/sets/night_one.mp3", "direct", "https://example.co.uk/sets/night_one.mp3"),
    (FEED, "direct", "https://" + FEED),
])
def test_text_that_reads_as_host_and_path_is_opened_as_an_https_link(text, reader, link):
    registry, made = stand_ins()
    registry.resolve(text)
    assert handed(made) == {reader: [link]}
    assert searched(made) == []


def test_the_host_of_a_pasted_link_is_read_in_lower_case_and_its_path_is_left_alone():
    registry, made = stand_ins()
    registry.resolve(f"  Open.Spotify.com/track/{ITEM}\n")  # a phone capitalises the first letter
    assert handed(made) == {"spotify": [f"https://open.spotify.com/track/{ITEM}"]}


@pytest.mark.parametrize("link,reader", [(SONG, "soundcloud"), ("http://www.example.com/mixes", "direct"),
                                         (f"spotify:track:{ITEM}", "spotify")])
def test_a_link_that_has_its_scheme_is_handed_on_as_it_is(link, reader):
    registry, made = stand_ins()
    registry.resolve(link)
    assert handed(made) == {reader: [link]}


@pytest.mark.parametrize("text", [
    "dr. nobody", "vol.2", "st. elsewhere - song vol.3", "song.name (demo)", "artist.one/song one",
    "example.com", "ab/cd", "24/7", "r.s.t./x", "side.b/x", "no.5/7", "v1.2/x", "music/my.mixes/set.mp3",
    "/music/my.mixes/set.mp3", "~/music/my.mixes/set.mp3", "./my.mixes/set.mp3",
])
def test_a_search_phrase_or_a_file_path_is_still_searched_for(text):
    registry, made = stand_ins()
    r = registry.resolve(text)
    assert (r.kind, r.title, searched(made)) == ("search", text, [text])
    assert handed(made) == {}


def test_a_name_that_is_a_file_on_this_computer_is_not_opened_as_a_link(tmp_path, monkeypatch):
    (tmp_path / "my.mixes").mkdir()
    (tmp_path / "my.mixes" / "set.mp3").write_bytes(b"")
    monkeypatch.chdir(tmp_path)
    registry, made = stand_ins()
    registry.resolve("my.mixes/set.mp3")
    assert (handed(made), searched(made)) == ({}, ["my.mixes/set.mp3"])
    registry.resolve("my.mixes/other.mp3")  # no file of that name, so it reads as host and path
    assert handed(made) == {"direct": ["https://my.mixes/other.mp3"]}


@pytest.mark.parametrize("name", ["night.csv", "night.m3u", "NIGHT.M3U8", "night.pls", "night.txt"])
def test_a_setlist_file_is_still_read_as_a_setlist(name, tmp_path, monkeypatch):
    folder = tmp_path / "sets.live"  # a folder whose name reads like a host
    folder.mkdir()
    m3u = "#EXTINF:60,Artist One - Song One\na.mp3\n"
    text = {"csv": "artist,title\nArtist One,Song One\n", "txt": "Artist One - Song One\n",
            "pls": "[playlist]\nFile1=a.mp3\nTitle1=Artist One - Song One\nNumberOfEntries=1\n"}
    (folder / name).write_text(text.get(name.rsplit(".", 1)[1], m3u))
    monkeypatch.chdir(tmp_path)
    registry, made = stand_ins()
    r = registry.resolve(f"sets.live/{name}")
    assert r.kind == "setlist"
    assert [(i.primary_artist, i.title) for i in r.intents] == [("Artist One", "Song One")]
    assert (handed(made), searched(made)) == ({}, [])


def test_typed_words_that_end_in_txt_are_searched_for_when_there_is_no_such_file():
    registry, made = stand_ins()
    assert registry.resolve("readme.txt").kind == "search"


def test_a_dead_link_in_a_setlist_costs_one_row(tmp_path):
    f = tmp_path / "night.csv"
    f.write_text(f"artist,title,url\nArtist One,Song One,https://open.spotify.com/track/{ITEM}\n"
                 f"Artist Two,Song Two,\n,,https://open.spotify.com/track/{ITEM}\n")
    registry, made = stand_ins()

    def gone(url):
        raise ProviderError("Nothing there.")

    made["spotify"].resolve = gone
    r = registry.resolve(str(f))
    assert [i.title for i in r.intents] == ["Song One", "Song Two"], "a row with a name is kept as written"
    assert r.warnings == ["night.csv: 2 links could not be read. The first: Nothing there."] and r.partial


def test_a_setlist_whose_every_link_is_dead_is_an_error(tmp_path):
    f = tmp_path / "night.csv"
    f.write_text(f"url\nhttps://open.spotify.com/track/{ITEM}\n")
    registry, made = stand_ins()

    def gone(url):
        raise ProviderError("Nothing there.")

    made["spotify"].resolve = gone
    with pytest.raises(ProviderError, match="Nothing there"):
        registry.resolve(str(f))


def test_a_link_no_provider_takes_is_answered_with_the_kinds_of_link_that_work():
    registry = Registry([StandIn(cls.name) for cls in READERS])
    with pytest.raises(UnsupportedURL) as e:
        registry.resolve("example.test/mixes")
    assert e.value.message == "No provider can handle https://example.test/mixes"
    assert e.value.hint == ("Links that work: Spotify tracks, albums, playlists and artists; "
                            "SoundCloud tracks, sets and profiles; YouTube videos, playlists and channels; "
                            "Internet Archive items and collections; "
                            "audio files, podcast feeds, playlist files and pages that list audio.")


def test_the_hint_lists_the_providers_in_use_and_falls_back_to_a_name_it_has_no_words_for():
    registry = Registry([StandIn("deezer"), StandIn("somewhere")])
    with pytest.raises(UnsupportedURL) as e:
        registry.for_url("https://example.test/mixes")
    assert e.value.hint == "Links that work: Deezer tracks, albums, playlists and artists; somewhere."


def test_a_soundcloud_link_pasted_without_https_is_read_and_not_searched_for():
    asked: list[str] = []
    client = b'{"hydratable": "apiClient", "data": {"id": "%s"}}' % (b"C" * 32)
    home = b"<script>window.__sc_hydration = [%s];</script>" % client
    song = {"kind": "track", "id": 1, "title": "Song One", "duration": 61000, "permalink_url": SONG,
            "user": {"username": "Artist One"}}

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if re.fullmatch(r"https://soundcloud\.com/", asked[-1]):
            return httpx.Response(200, content=home)
        if re.match(r"https://api-v2\.soundcloud\.com/resolve\?", asked[-1]):
            return httpx.Response(200, json=song)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")  # a search lands here

    http = Http(Network(requests_per_second=10000, retries=0), httpx.MockTransport(handler))
    http.sleep = lambda s: None
    r = Registry([SoundCloudProvider(http, OAuthCredentials())]).resolve(SONG.removeprefix("https://"))
    assert (r.kind, r.url) == ("track", SONG)
    [i] = r.intents
    assert (i.primary_artist, i.title, i.source_url) == ("Artist One", "Song One", SONG)
    assert len(asked) == 2 and "url=https%3A%2F%2Fsoundcloud.com%2Fartist-one%2Fsong-one" in asked[1]
