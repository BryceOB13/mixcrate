"""Feeds, playlist files, the page crawler and direct audio links: what is read, what is left out and said
so, and what a pull files. Every site, artist and track here is made up, and nothing touches the network."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import pytest

from mixcrate.config import Crawl, Network
from mixcrate.errors import ProviderError, UnsupportedURL
from mixcrate.http import Http
from mixcrate.models import TrackIntent
from mixcrate.providers import DirectProvider, direct
from mixcrate.tagging import read_tags


HTML, RSS = "text/html", "application/rss+xml"
FILES = "https://files.example.test"
SET = f"{FILES}/set"
SHOW = "https://radio.example.test/feed.xml"
ALBUM = f"{FILES}/music/pier-tapes/"
PAGE_GUESS = ["primary_artist", "album_artist"]
NAME_GUESS = ["title", "primary_artist", "album_artist"]


class Site:
    """A made-up web. Keys are addresses without the scheme, with or without the query. A value is a type
    and a body, with extra headers if wanted, or a function that answers the request itself. Every request
    is recorded. Like a file server it sends only the bytes a Range header asks for, unless `ranges` is off.
    An address in `start_only` answers with an error when all of it is asked for."""

    def __init__(self, pages: dict, ranges: bool = True, start_only: tuple[str, ...] = ()):
        self.pages, self.ranges, self.start_only = pages, ranges, start_only
        self.calls: list[httpx.Request] = []
        self.sent = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        address = f"{request.url.host}{request.url.raw_path.decode()}"
        hit = self.pages.get(address, self.pages.get(address.split("?")[0]))
        if hit is None:
            return httpx.Response(404)
        if callable(hit):
            return hit(request)
        ctype, body, *extra = hit
        body = body.encode() if isinstance(body, str) else body
        headers = ({"content-type": ctype} if ctype else {}) | (extra[0] if extra else {})
        asked = re.fullmatch(r"bytes=0-(\d+)", request.headers.get("range", ""))
        if not (asked and self.ranges):
            if address in self.start_only:
                return httpx.Response(503)
            self.sent += len(body)
            return httpx.Response(200, content=body, headers=headers)
        if not body:
            return httpx.Response(416)
        part = body[: int(asked[1]) + 1]
        self.sent += len(part)
        return httpx.Response(206, content=part,
                              headers=headers | {"content-range": f"bytes 0-{len(part) - 1}/{len(body)}"})

    @property
    def asked(self) -> list[str]:
        """Every address asked for, in order, without the scheme."""
        return [f"{c.url.host}{c.url.raw_path.decode()}" for c in self.calls]

    def count(self, text: str) -> int:
        return sum(text in address for address in self.asked)


def reader(site: Site, **crawl) -> DirectProvider:
    http = Http(Network(requests_per_second=1e6, retries=0), httpx.MockTransport(site), sleep=lambda s: None)
    return DirectProvider(http, Crawl(**crawl))


def page(body: str, title: str = "") -> tuple[str, str]:
    return HTML, f"<html><head><title>{title}</title></head><body>{body}</body></html>"


def rss(items: str, head: str = "<title>Night Radio</title>") -> tuple[str, str]:
    return RSS, ('<?xml version="1.0" encoding="utf-8"?>'
                 '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
                 f"<channel>{head}{items}</channel></rss>")


def episode(n: int, address: str, guid: str = "") -> str:
    return (f"<item><title>Episode {n}</title>" + (f"<guid>{guid}</guid>" if guid else "")
            + f'<enclosure url="{address}" type="audio/mpeg"/></item>')


def listing(folder: str, *names: str) -> tuple[str, str]:
    """A directory listing the way a file server writes one: sort links, a link up, then the entries."""
    sort = "".join(f'<a href="?C={c};O={o}">{c}</a>' for c, o in (("N", "D"), ("M", "A"), ("S", "A"), ("D", "A")))
    up = folder.rstrip("/").rsplit("/", 1)[0] + "/"
    rows = "".join(f'<a href="{quote(n)}">{n}</a>' for n in names)
    return page(f'<h1>Index of {folder}</h1>{sort}<a href="{up}">Parent Directory</a>{rows}', f"Index of {folder}")


def links(*names: str) -> str:
    """One plain link per file, each with a link text that is no name."""
    return "".join(f'<a href="/dl/{quote(n)}">mp3</a>' for n in names)


def paths(resolved) -> list[str]:
    return [urlsplit(i.source_url).path for i in resolved.intents]


def formats(intent: TrackIntent) -> list[tuple[str, str]]:
    """The address and extension a download would use. Naming them takes no request."""
    site = Site({})
    found = [(f["url"], f["ext"]) for f in reader(site).extract_info(intent)["formats"]]
    assert site.calls == []
    return found


# Feeds

def test_a_feed_episode_keeps_its_whole_title_and_takes_its_fields_from_the_feed():
    site = Site({"radio.example.test/feed.xml": rss(
        '<item><title>#12 - Harbour Lights</title><guid isPermaLink="false">ep-12</guid>'
        "<pubDate>Fri, 04 Dec 2026 10:00:00 GMT</pubDate><itunes:episode>12</itunes:episode>"
        "<itunes:season>2</itunes:season><itunes:duration>01:02:03</itunes:duration>"
        '<itunes:image href="/art/12.jpg"/>'
        '<enclosure url="https://media.example.test/ep12.mp3?token=one" type="audio/mpeg"/></item>'
        "<item><title>Episode 11: Guest Mix | Odd Lantern</title><guid>ep-11</guid>"
        "<itunes:author>Odd Lantern</itunes:author><itunes:duration>3723</itunes:duration>"
        '<enclosure url="https://media.example.test/ep11.mp3" type="audio/mpeg"/></item>'
        "<item><title>Mara Vale \u2013 Live at the Pier</title><itunes:duration>62:03</itunes:duration>"
        '<enclosure url="https://media.example.test/ep10.mp3" type="audio/mpeg"/></item>',
        "<title>Night Radio</title><itunes:author>Mara Vale</itunes:author>"
        '<itunes:image href="https://radio.example.test/art/show.jpg"/>')})
    r = reader(site).resolve(SHOW)
    assert (r.kind, r.title, r.key, r.warnings) == ("playlist", "Night Radio", f"direct:{SHOW}", [])
    first, second, third = r.intents
    assert (first.primary_artist, first.title) == ("Mara Vale", "#12 - Harbour Lights")
    assert (first.album, first.album_artist, first.release_type) == ("Night Radio", "Mara Vale", "album")
    assert (first.track_number, first.disc_number, first.duration) == (12, 2, 3723.0)
    assert (first.release_date, first.artwork_url) == ("2026-12-04", "https://radio.example.test/art/12.jpg")
    assert (second.primary_artist, second.album_artist) == ("Odd Lantern", "Mara Vale")
    assert (second.title, second.track_number) == ("Episode 11: Guest Mix | Odd Lantern", None)
    assert (second.duration, second.artwork_url) == (3723.0, "https://radio.example.test/art/show.jpg")
    assert (third.primary_artist, third.title) == ("Mara Vale", "Mara Vale \u2013 Live at the Pier")
    assert third.duration == 3723.0
    assert all(i.guessed == [] for i in r.intents)


def test_a_feed_without_an_author_files_its_episodes_under_the_show():
    site = Site({"radio.example.test/feed.xml": rss(
        "<item><title>Odd Lantern - Slow Tide</title>"
        '<enclosure url="https://media.example.test/slow.mp3" type="audio/mpeg"/></item>',
        "<title>  Night\n Radio </title><image><url>https://radio.example.test/art/show.png</url></image>")})
    [i] = reader(site).resolve(SHOW).intents
    assert (i.primary_artist, i.album_artist, i.album) == ("Night Radio", "Night Radio", "Night Radio")
    assert (i.title, i.artwork_url) == ("Odd Lantern - Slow Tide", "https://radio.example.test/art/show.png")


def test_an_episode_id_comes_from_its_guid_so_a_new_file_address_changes_nothing():
    def keys(token: str, feed: str = SHOW) -> list[str]:
        site = Site({feed.split("//")[1]: rss(
            episode(2, f"https://media.example.test/ep2.mp3?token={token}", "ep-2")
            + episode(1, f"https://media.example.test/ep1.mp3?token={token}", "ep-1"))})
        return [i.key for i in reader(site).resolve(feed).intents]

    assert keys("one") == keys("two") and len(set(keys("one"))) == 2
    # The same guid in another feed is another episode.
    assert not set(keys("one")) & set(keys("one", "https://other.example.test/feed.xml"))


def test_without_a_guid_of_its_own_an_episode_id_comes_from_its_file_address():
    site = Site({"radio.example.test/feed.xml": rss(
        episode(3, "https://media.example.test/ep3.mp3") + episode(2, "https://media.example.test/ep2.mp3", "same")
        + episode(1, "https://media.example.test/ep1.mp3", "same"))})
    intents = reader(site).resolve(SHOW).intents
    assert [i.platform_id for i in intents] == [hashlib.sha256(i.source_url.encode()).hexdigest()[:20]
                                                for i in intents]


def test_an_atom_feed_is_read_the_same_way():
    def entry(href: str) -> tuple[str, str]:
        return "application/atom+xml", (
            '<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
            "<title>Pier Tapes</title><entry><title>Tape One - Side A</title>"
            "<id>tag:tapes.example.test,2026:1</id><updated>2026-03-01T09:00:00Z</updated>"
            f'<link rel="enclosure" type="audio/ogg" href="{href}"/></entry></feed>')

    feed = "https://tapes.example.test/atom.xml"
    r = reader(Site({"tapes.example.test/atom.xml": entry("/audio/one")})).resolve(feed)
    [i] = r.intents
    assert (r.title, i.primary_artist, i.album, i.title) == ("Pier Tapes", "Pier Tapes", "Pier Tapes",
                                                              "Tape One - Side A")
    assert (i.source_url, i.release_date) == ("https://tapes.example.test/audio/one", "2026-03-01")
    assert formats(i) == [("https://tapes.example.test/audio/one", "ogg")]
    [moved] = reader(Site({"tapes.example.test/atom.xml": entry("/audio/one-new")})).resolve(feed).intents
    assert moved.key == i.key and moved.source_url != i.source_url


def test_feed_entries_that_are_not_audio_or_sit_with_another_reader_are_left_out_and_counted():
    site = Site({"radio.example.test/feed.xml": rss(
        episode(4, "https://media.example.test/ep4.mp3")
        + '<item><title>Film</title><enclosure url="https://media.example.test/ep3.mp4" type="video/mp4"/></item>'
        + '<item><title>Notes</title><enclosure url="https://media.example.test/notes.pdf"/></item>'
        + episode(2, "https://feeds.soundcloud.com/stream/ep2.mp3"))})
    r = reader(site).resolve(SHOW)
    assert [i.title for i in r.intents] == ["Episode 4"]
    assert r.warnings == ["Night Radio: 2 links to video or other files that are not audio were left out.",
                          "Night Radio: 1 audio link on soundcloud.com was left out."]


def test_an_episode_without_a_title_takes_its_file_name_as_a_guess():
    site = Site({"radio.example.test/feed.xml": rss(
        '<item><enclosure url="media/slow_tide.mp3" type="audio/mpeg"/></item>')})
    [i] = reader(site).resolve(SHOW).intents
    assert (i.title, i.guessed) == ("slow tide", ["title"])
    assert i.source_url == "https://radio.example.test/media/slow_tide.mp3"  # read against the feed's address


def big_feed(size: int) -> tuple[str, str]:
    """A feed of one episode whose notes pad it to a little over `size` bytes."""
    return rss(f"<item><title>Long Notes</title><description>{'n' * size}</description>"
               '<enclosure url="https://media.example.test/long.mp3" type="audio/mpeg"/></item>')


@pytest.mark.parametrize("ranges", [True, False])
def test_a_feed_larger_than_a_page_may_be_is_read_whole(ranges):
    assert direct.MAX_FEED >= 8 * direct.MAX_PAGE
    site = Site({"radio.example.test/feed.xml": big_feed(direct.MAX_PAGE + 1)}, ranges=ranges)
    assert [i.title for i in reader(site).resolve(SHOW).intents] == ["Long Notes"]
    # Its start first and then all of it, or all of it at once from a server that sends no parts.
    assert site.asked == ["radio.example.test/feed.xml"] * (2 if ranges else 1)


def test_a_feed_over_the_limit_gets_a_message_that_says_how_large_it_is(monkeypatch):
    monkeypatch.setattr(direct, "MAX_FEED", 3_000_000)
    site = Site({"radio.example.test/feed.xml": big_feed(3_400_000)})
    with pytest.raises(UnsupportedURL) as e:
        reader(site).resolve(SHOW)
    assert (e.value.message, e.value.hint) == ("That feed is too large to read: 4 MB.",
                                               "The largest feed that is read is 3 MB.")
    assert site.asked == ["radio.example.test/feed.xml"] and site.sent == direct.PEEK  # only its start was sent


def test_a_feed_with_more_than_two_hundred_episodes_says_how_many():
    def warnings(n: int) -> list[str]:
        items = "".join(episode(k, f"https://media.example.test/ep{k}.mp3", f"ep-{k}") for k in range(n, 0, -1))
        return reader(Site({"radio.example.test/feed.xml": rss(items)})).resolve(SHOW).warnings

    assert warnings(200) == []
    assert warnings(201) == ["Night Radio: this feed has 201 episodes, and all of them are listed."]


# Playlist files on the web

def test_a_playlist_file_is_read_against_its_own_address():
    m3u = ("#EXTM3U\n#PLAYLIST:Pier Tapes\n#EXTINF:61,Ada Finch - Low Water\na/one.mp3\n"
           "#EXTINF:-1,Harbour FM\nhttps://live.example.test/stream\n")
    r = reader(Site({"files.example.test/set.m3u": ("audio/x-mpegurl", m3u)})).resolve(f"{SET}.m3u")
    assert (r.kind, r.title) == ("playlist", "Pier Tapes")
    assert [(i.primary_artist, i.title, i.duration, i.source_url) for i in r.intents] == [
        ("Ada Finch", "Low Water", 61.0, f"{FILES}/a/one.mp3")]
    assert r.warnings == ["1 live stream was left out."]


def test_a_pls_file_is_read_in_the_order_of_its_numbers():
    pls = "[playlist]\nFile2=two.mp3\nTitle2=B - Two\nFile1=one.mp3\nTitle1=A - One\nLength1=30\n"
    r = reader(Site({"files.example.test/set.pls": ("audio/x-scpls", pls)})).resolve(f"{SET}.pls")
    assert [(i.label, i.duration) for i in r.intents] == [("A - One", 30.0), ("B - Two", None)]


def test_a_live_stream_says_it_is_one():
    hls = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nseg1.aac\n"
    with pytest.raises(UnsupportedURL, match="live stream, not a file"):
        reader(Site({"files.example.test/set.m3u8": ("application/x-mpegurl", hls)})).resolve(f"{SET}.m3u8")


# Pages

def test_an_album_page_gives_its_files_their_names_numbers_album_and_cover():
    html = page('<img src="logo.png"><img src="art/cover.jpg">'
                '<a href="01-low-water.mp3">Ada Finch - Low Water</a> <a href="02-slack.mp3">Download</a>', "Pier Tapes")
    r = reader(Site({"files.example.test/music/pier-tapes/": html})).resolve(ALBUM)
    assert (r.title, r.partial) == ("Pier Tapes", False)
    assert [(i.primary_artist, i.title, i.track_number, i.album, i.release_type) for i in r.intents] == [
        ("Ada Finch", "Low Water", 1, "Pier Tapes", "album"), ("Unknown Artist", "slack", 2, "Pier Tapes", "album")]
    assert {i.artwork_url for i in r.intents} == {f"{ALBUM}art/cover.jpg"}
    assert r.intents[0].guessed == ["album"]
    assert r.intents[1].guessed == [*NAME_GUESS, "album"]


@pytest.mark.parametrize("head, body, cover", [
    ('<meta property="og:image" content="/share.jpg">', "", f"{FILES}/share.jpg"),
    ('<meta property="og:image" content="/share.jpg">', '<img src="folder.png">', f"{ALBUM}folder.png"),
    ("", '<a href="Front.JPG">Front.JPG</a>', f"{ALBUM}Front.JPG"),
    ("", '<img src="discovery.jpg"><img src="banner.png">', None),
    ('<meta property="og:image" content="https://i.ytimg.youtube.com/a.jpg">', "", None)])
def test_a_page_cover_is_the_picture_named_as_one_or_the_page_image(head, body, cover):
    html = page(f'{head}{body}<a href="one.mp3">A - One</a>', "Pier Tapes")
    r = reader(Site({"files.example.test/music/pier-tapes/": html})).resolve(ALBUM)
    assert [i.artwork_url for i in r.intents] == [cover]


def test_files_that_differ_only_by_extension_are_one_track_in_the_best_format():
    html = page(links("one.mp3", "one.flac", "two.mp3"))
    r = reader(Site({"files.example.test/music/pier-tapes/": html})).resolve(ALBUM)
    assert [i.source_url for i in r.intents] == [f"{FILES}/dl/one.flac", f"{FILES}/dl/two.mp3"]


def test_links_that_cannot_be_pages_are_never_opened():
    names = ["a.jpg", "b.zip", "c.pdf", "d.exe", "?C=M;O=A"]
    html = page("".join(f'<a href="{n}">{n}</a>' for n in names) + links("one.mp3"))
    site = Site({"files.example.test/music/pier-tapes/": html})
    reader(site).resolve(ALBUM)
    assert site.asked == ["files.example.test/music/pier-tapes/"]


def test_a_directory_listing_is_only_followed_downwards():
    site = Site({"files.example.test/music/pier-tapes/": listing("/music/pier-tapes/", "../", "disc2/", "one.mp3"),
                 "files.example.test/music/pier-tapes/disc2/": listing("/music/pier-tapes/disc2/", "../", "two.mp3")})
    r = reader(site).resolve(ALBUM)
    assert [Path(p).name for p in paths(r)] == ["one.mp3", "two.mp3"]
    assert site.count("files.example.test/music/") == 2


def test_a_crawl_that_stops_early_says_so_and_is_marked_as_partial():
    site = Site({"files.example.test/music/pier-tapes/": page(links("one.mp3") + '<a href="p2">next</a>')})
    r = reader(site, max_pages=1).resolve(ALBUM)
    assert r.partial and r.warnings == ["The crawl stopped after 1 pages, with 1 more link not opened."]


def test_audio_on_hosts_with_their_own_reader_is_left_out_and_counted():
    html = page(links("one.mp3") + '<a href="https://www.youtube-nocookie.com/x.mp3">x</a>')
    r = reader(Site({"files.example.test/music/pier-tapes/": html})).resolve(ALBUM)
    assert len(r.intents) == 1 and r.warnings == ["1 audio link on youtube-nocookie.com was left out."]


# Downloads

def fetched(tmp_path, body: bytes, url: str, ctype: str = "application/octet-stream", quality: str = "best") -> Path:
    site = Site({urlsplit(url).netloc + urlsplit(url).path: (ctype, body)})
    i = TrackIntent(source_platform="direct", source_url=url, download_url=url, title="x", primary_artist="y")
    return reader(site).download(i, tmp_path / "in", quality)


@pytest.mark.parametrize("head, ext", [(b"ID3\x04", "mp3"), (b"\xff\xfb\x90\x00", "mp3"), (b"fLaC", "flac"),
                                       (b"RIFF\x00\x00\x00\x00WAVE", "wav"), (b"OggS", "ogg"),
                                       (b"\x00\x00\x00\x20ftypM4A ", "m4a")])
def test_a_file_with_no_extension_gets_the_one_its_first_bytes_call_for(tmp_path, head, ext):
    got = fetched(tmp_path, head + b"\x01" * 64, f"{FILES}/get")
    assert got.name == f"in.{ext}" and got.read_bytes().startswith(head)


def test_a_web_page_behind_an_audio_address_is_turned_away(tmp_path):
    with pytest.raises(ProviderError, match="opens a web page, not an audio file"):
        fetched(tmp_path, b"<!doctype html><html></html>", f"{FILES}/one.mp3", HTML)
    assert list(tmp_path.iterdir()) == []


def test_a_pulled_page_is_filed_under_the_files_own_tags(app, web, songs):
    web.add(r"^https://files\.example\.test/music/pier-tapes/$", lambda r: httpx.Response(
        200, text=page(links("one.mp3"))[1], headers={"content-type": HTML}))
    web.add(r"/dl/one\.mp3", (songs / "06.mp3").read_bytes())
    app.pipeline.crate.folders = []
    report = app.pipeline.pull(app.registry.resolve(ALBUM))
    assert [r.status for r in report.results] == ["downloaded"], report.results
    assert read_tags(Path(report.results[0].path))["title"] == "Song Number 6"


# What a careful second reading of the reader turned up.

@pytest.mark.parametrize("broken", [(RSS, "<rss><channel><title>Night"), ("application/json", '{"error": 1}')])
def test_a_linked_feed_that_cannot_be_read_marks_the_page_as_read_in_part(broken):
    head = f'<link rel="alternate" type="{RSS}" href="/feed.xml"><a href="/a/one.mp3">Night Bus</a>'
    got = reader(Site({"files.example.test/set": page(head), "files.example.test/feed.xml": broken})).resolve(SET)
    assert len(got.intents) == 1 and got.partial
    assert got.warnings == ["1 linked page or feed that could not be read was left out."]


@pytest.mark.parametrize(("body", "want"), [
    ('<a href="/disc1/01.mp3">Night Bus</a><a href="/disc2/01.mp3">Ferry</a><audio src="/disc2/01.mp3"></audio>',
     ["/disc1/01.mp3", "/disc2/01.mp3"]),
    ('<audio src="/preview/bus.mp3"></audio><a href="/full/bus.mp3">Night Bus</a>',
     ["/preview/bus.mp3", "/full/bus.mp3"]),
    ('<a href="/get.mp3?id=1">Night Bus</a><a href="/get.mp3?id=2">Ferry</a><audio src="/get.mp3?id=2"></audio>',
     ["/get.mp3?id=1", "/get.mp3?id=2"]),
    ('<a href="/wiki/File:Bus.ogg">Night Bus</a><audio src="/media/bus.ogg"></audio>', ["/media/bus.ogg"]),
])
def test_a_player_stands_in_for_a_link_only_when_both_are_one_file(body, want):
    got = reader(Site({"files.example.test/set": page(body)})).resolve(SET)
    assert [i.source_url for i in got.intents] == [FILES + p for p in want]


class Endless(httpx.SyncByteStream):
    """A broadcast. Reading far into it fails the test."""

    def __iter__(self):
        for _ in range(100):
            yield b"\xff\xfb\x90\x00" * 1024
        raise AssertionError("the whole of a live stream was read")


@pytest.mark.parametrize("headers", [{}, {"icy-name": "Night Radio", "accept-ranges": "none"}])
def test_a_live_stream_is_told_from_its_first_bytes(headers):
    def live(request):
        return httpx.Response(200, stream=Endless(), headers={"content-type": "audio/mpeg"} | headers)

    with pytest.raises(UnsupportedURL, match="live stream"):
        reader(Site({"files.example.test/live": live})).resolve(f"{FILES}/live")
    site = Site({"files.example.test/set": page('<a href="/a/one.mp3">Night Bus</a><a href="/live">Listen</a>'),
                 "files.example.test/live": live})
    got = reader(site).resolve(SET)
    assert len(got.intents) == 1 and got.warnings == ["1 live stream was left out."]


def test_a_large_file_sent_without_a_length_is_not_taken_for_a_live_stream():
    def sent(request):
        return httpx.Response(200, stream=Endless(), headers={
            "content-type": "audio/mpeg", "content-disposition": 'attachment; filename="Night Bus.mp3"'})

    got = reader(Site({"files.example.test/get": sent})).resolve(f"{FILES}/get")
    assert got.intents[0].title == "Night Bus"


def test_malformed_addresses_cost_only_themselves():
    body = '<a href="http://[site_url]/about">About</a><img src="http://[x/cover.jpg"><a href="/a/one.mp3">Bus</a>'
    assert len(reader(Site({"files.example.test/set": page(body)})).resolve(SET).intents) == 1
    items = "".join(f'<item><title>{n}</title><enclosure url="{u}" type="audio/mpeg"/></item>'
                    for n, u in (("Bad", "http://[x/1.mp3"), ("Good", f"{FILES}/1.mp3")))
    got = reader(Site({"radio.example.test/feed.xml": rss(items)})).resolve(SHOW)
    assert [i.title for i in got.intents] == ["Good"] and len(got.warnings) == 1


def test_links_are_read_against_the_address_that_answered():
    moved = lambda to: lambda request: httpx.Response(302, headers={"location": to})  # noqa: E731
    site = Site({"files.example.test/set": page('<base href="/files/"><a href="one.mp3">Night Bus</a>'),
                 "files.example.test/pl": moved("https://lists.example.test/a/x.m3u"),
                 "lists.example.test/a/x.m3u": ("audio/x-mpegurl", "#EXTM3U\n#EXTINF:60,Bus\nbus.mp3\n"),
                 "files.example.test/rss": moved("https://lists.example.test/show/feed"),
                 "lists.example.test/show/feed": rss(episode(1, "ep1.mp3"))})
    assert [reader(site).resolve(u).intents[0].source_url for u in (SET, f"{FILES}/pl", f"{FILES}/rss")] == [
        f"{FILES}/files/one.mp3", "https://lists.example.test/a/bus.mp3", "https://lists.example.test/show/ep1.mp3"]


@pytest.mark.parametrize("ctype", [HTML, "application/xhtml+xml", "text/xml"])
def test_an_xhtml_page_is_a_page(ctype):
    body = ('<?xml version="1.0"?>\n<!-- made by hand -->\n<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0//EN" "x">'
            '<html><body><a href="one.mp3">Night Bus</a></body></html>')
    assert len(reader(Site({"files.example.test/set": (ctype, body)})).resolve(SET).intents) == 1


def test_older_encodings_are_read_as_written():
    name = "Caf\u00e9 Noir"
    old = f'<html><head><meta charset="windows-1252"></head><a href="/a/one.mp3">{name}</a></html>'.encode("cp1252")
    bare = f'<html><a href="/a/one.mp3">{name}</a></html>'.encode("cp1252")
    feed = ('<?xml version="1.0" encoding="{}"?>' 
            + rss(episode(1, f"{FILES}/1.mp3"), f"<title>{name}</title>")[1].split("?>", 1)[1])
    site = Site({"files.example.test/old": (HTML, old), "files.example.test/bare": (HTML, bare),
                 "files.example.test/latin": ("application/xml", feed.format("ISO-8859-1").encode("latin-1")),
                 "files.example.test/wide": ("application/xml", feed.format("UTF-16").encode("utf-16")),
                 "files.example.test/x.m3u": ("audio/x-mpegurl", f"#EXTINF:60,{name}\n{name}.mp3\n".encode("latin-1"))})
    read = reader(site).resolve
    assert read(f"{FILES}/old").intents[0].title == read(f"{FILES}/bare").intents[0].title == name
    assert read(f"{FILES}/latin").title == read(f"{FILES}/wide").title == name
    assert read(f"{FILES}/x.m3u").intents[0].source_url == f"{FILES}/{name}.mp3"


def test_a_caddy_listing_is_only_followed_downwards():
    body = '<a href="..">Up</a><a href="./?sort=name&amp;order=desc">Name</a><a href="./one.mp3">one.mp3</a>'
    site = Site({"files.example.test/music/b/": page(body, "b")})
    assert len(reader(site).resolve(f"{FILES}/music/b/").intents) == 1 and len(site.calls) == 1
