"""Deezer links, read from a mock of its public API. Every name, id and address here is made up."""
from __future__ import annotations

import re
from collections import Counter

import httpx
import pytest

from mixcrate.config import Network
from mixcrate.errors import ProviderError, UnsupportedURL
from mixcrate.http import Http
from mixcrate.providers import deezer
from mixcrate.providers.deezer import DeezerProvider
from mixcrate.tagging import read_art, read_tags

API = "https://api.deezer.com"
PEOPLE = {"Mara Quill": 4101, "Tobin Vale": 4102, "The Lantern Rooms": 4103, "Artist One": 4104,
          "Various Artists": 4199}
NO_DATA = {"error": {"type": "DataException", "message": "no data", "code": 800}}
QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}
BUSY = {"error": {"type": "Exception", "message": "Service busy", "code": 700}}
SHARE_HOSTS = ("link.deezer.com", "deezer.page.link")
SHARED = "https://link.deezer.com/s/30AbCdEf"
HINT = "Open it in a browser and paste the deezer.com address it lands on."
LOOKUPS = "Those fields take one more request for each album or track, and"


def person(name: str, **more) -> dict:
    pid = PEOPLE[name]
    return {"id": pid, "name": name, "tracklist": f"{API}/artist/{pid}/top?limit=50", "type": "artist"} | more


def covers(aid: int) -> dict:
    base = f"https://img.test/cover/{aid}"
    return {"cover": f"{API}/album/{aid}/image", "cover_small": f"{base}/56.jpg",
            "cover_medium": f"{base}/250.jpg", "cover_big": f"{base}/500.jpg", "cover_xl": f"{base}/1000.jpg",
            "md5_image": f"{aid:032x}"}


def song(tid: int, title: str, by: str, version: str = "", feat: tuple[str, ...] = (),
         isrc: str | None = None, disc: int = 1, seconds: int = 200, explicit: bool = False) -> dict:
    """One track of a release, before it is turned into the rows Deezer's endpoints give."""
    return {"id": tid, "title": title, "by": by, "version": version, "feat": feat,
            "isrc": isrc or f"ZZTST26{tid:05d}", "disc": disc, "seconds": seconds, "explicit": explicit}


class FakeDeezer:
    """Deezer's API as a table of answers built by hand. A path it does not hold gets the 'no data' error.

    Each endpoint gives the fields the real one gives: an album's track list has ISRC and track numbers but
    no album, a playlist's rows have ISRC and a short album entry but no numbers or dates, and so on.
    """

    def __init__(self):
        self.answers: dict[str, dict] = {}  # 'album/7001' -> the object Deezer gives
        self.lists: dict[str, list[dict]] = {}  # 'album/7001/tracks' -> every row; pages are cut from it
        self.instead: list[tuple[str, object]] = []  # pattern -> what answers in place of the table
        self.rows: dict[int, dict] = {}  # track id -> its row as each kind of list gives it
        self.releases: dict[int, dict] = {}  # album id -> its row in an artist's release list
        self.share: object = None  # what a share link answers with
        self.calls: list[str] = []
        self.opened: list[str] = []
        self.sleeps: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host in SHARE_HOSTS and self.share is not None:
            self.opened.append(str(url))
            if isinstance(self.share, Exception):
                raise self.share
            return self.share
        if url.host != "api.deezer.com":
            raise AssertionError(f"unexpected request: {request.method} {url}")
        path = url.path.strip("/")
        self.calls.append(path + (f"?{url.query.decode()}" if url.query else ""))
        for pattern, reply in self.instead:
            if re.search(pattern, self.calls[-1]):
                reply = reply(request) if callable(reply) else reply
                return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)
        if path in self.lists:
            return httpx.Response(200, json=self.page(path, url.params))
        return httpx.Response(200, json=self.answers.get(path, NO_DATA))

    def page(self, path: str, params) -> dict:
        rows, limit, index = self.lists[path], int(params.get("limit", 25)), int(params.get("index", 0))
        out = {"data": rows[index:index + limit], "total": len(rows)}
        if index:
            out["prev"] = f"{API}/{path}?limit={limit}&index={max(0, index - limit)}"
        if index + limit < len(rows):
            out["next"] = f"{API}/{path}?limit={limit}&index={index + limit}"
        return out

    def album(self, aid: int, title: str, by: str, songs: list[dict], kind: str = "album",
              date: str = "2021-03-05") -> None:
        """One release with every answer Deezer has for it: its summary, its track list and each track."""
        link = f"https://www.deezer.com/album/{aid}"
        stub = {"id": aid, "title": title, **covers(aid), "tracklist": f"{API}/album/{aid}/tracks",
                "type": "album"}
        position: Counter = Counter()
        for s in songs:
            position[s["disc"]] += 1
            credits = [person(s["by"], role="Main"), *(person(n, role="Featured") for n in s["feat"])]
            row = {"id": s["id"], "readable": True, "title": f"{s['title']} {s['version']}".strip(),
                   "title_short": s["title"], "title_version": s["version"],
                   "link": f"https://www.deezer.com/track/{s['id']}", "duration": s["seconds"], "rank": 1000,
                   "explicit_lyrics": s["explicit"], "explicit_content_lyrics": 0,
                   "explicit_content_cover": 0, "preview": f"https://media.test/preview/{s['id']}.mp3",
                   "md5_image": stub["md5_image"], "artist": person(s["by"]), "type": "track"}
            numbered = row | {"isrc": s["isrc"], "track_position": position[s["disc"]],
                              "disk_number": s["disc"]}
            self.rows[s["id"]] = {
                "album": numbered, "summary": row | {"album": stub},
                "playlist": row | {"isrc": s["isrc"], "time_add": 1700000000, "album": stub | {"upc": "0"}},
                "top": row | {"contributors": credits, "album": stub}}
            self.answers[f"track/{s['id']}"] = numbered | {
                "share": f"https://www.deezer.com/track/{s['id']}?utm_source=deezer", "release_date": date,
                "bpm": 0, "gain": -9.5, "available_countries": ["AA", "BB"], "contributors": credits,
                "track_token": "t", "album": stub | {"link": link, "release_date": date}}
        self.releases[aid] = {"id": aid, "title": title, "link": link, **covers(aid), "genre_id": 7,
                              "fans": 12, "release_date": date, "record_type": kind, "explicit_lyrics": False,
                              "tracklist": f"{API}/album/{aid}/tracks", "type": "album"}
        self.answers[f"album/{aid}"] = self.releases[aid] | {
            "upc": "0", "genres": {"data": [{"id": 7, "name": "Tide Pop", "type": "genre"}]},
            "label": "Harbour Wall Recordings", "nb_tracks": len(songs), "available": True,
            "duration": sum(s["seconds"] for s in songs), "contributors": [person(by, role="Main")],
            "artist": person(by), "tracks": {"data": [self.rows[s["id"]]["summary"] for s in songs]}}
        self.lists[f"album/{aid}/tracks"] = [self.rows[s["id"]]["album"] for s in songs]

    def playlist(self, pid: int, title: str, tracks: list[int]) -> None:
        rows = [self.rows[t]["playlist"] for t in tracks]
        self.answers[f"playlist/{pid}"] = {
            "id": pid, "title": title, "description": "", "duration": 600, "public": True,
            "nb_tracks": len(rows), "link": f"https://www.deezer.com/playlist/{pid}",
            "picture_xl": f"https://img.test/playlist/{pid}.jpg", "checksum": "c",
            "tracklist": f"{API}/playlist/{pid}/tracks", "creation_date": "2024-01-02 03:04:05",
            "creator": {"id": 31, "name": "harbourlistener", "type": "user"}, "type": "playlist",
            "tracks": {"data": list(rows), "checksum": "c"}}
        self.lists[f"playlist/{pid}/tracks"] = rows

    def artist(self, name: str, albums: list[int], top: tuple[int, ...] = ()) -> None:
        pid = PEOPLE[name]
        self.answers[f"artist/{pid}"] = person(name, link=f"https://www.deezer.com/artist/{pid}",
                                               nb_album=len(albums), nb_fan=40, radio=True)
        self.lists[f"artist/{pid}/albums"] = [self.releases[a] for a in albums]
        self.lists[f"artist/{pid}/top"] = [self.rows[t]["top"] for t in top]


def reader(fake: FakeDeezer) -> DeezerProvider:
    http = Http(Network(requests_per_second=10000, retries=0), httpx.MockTransport(fake))
    http.sleep = fake.sleeps.append
    return DeezerProvider(http)


def fields(intent) -> dict:
    return intent.model_dump(exclude_defaults=True)


@pytest.fixture
def dz() -> FakeDeezer:
    """An album on two discs, a single, an EP, and a playlist with one track from each."""
    f = FakeDeezer()
    f.album(7001, "Glass Harbour", "Mara Quill", [
        song(9001, "Night Ferry", "Mara Quill"),
        song(9002, "Salt Lines", "Mara Quill", version="(Radio Edit)", feat=("Tobin Vale",), explicit=True),
        song(9003, "Low Tide", "Mara Quill", disc=2, seconds=312)])
    f.album(7002, "Paper Kites at Noon", "Tobin Vale", [song(9010, "Paper Kites at Noon", "Tobin Vale")],
            kind="single", date="2023-07-21")
    f.album(7003, "Lamplight", "The Lantern Rooms", [
        song(9020, "Lamplight", "The Lantern Rooms"), song(9021, "Stairwell Choir", "The Lantern Rooms")],
        kind="ep", date="2019-11-01")
    f.playlist(8001, "Night Drives", [9010, 9002, 9020])
    return f


@pytest.fixture
def mara(dz) -> FakeDeezer:
    """An artist with four releases, listed in no order: an album, an EP, a single that repeats an album
    track, and a compilation."""
    dz.album(7004, "Tidewater", "Mara Quill", [
        song(9040, "Tidewater", "Mara Quill"), song(9041, "Breakwater", "Mara Quill")],
        kind="ep", date="2023-02-10")
    dz.album(7005, "Night Ferry", "Mara Quill", [
        song(9050, "Night Ferry", "Mara Quill", isrc="ZZTST2609001")], kind="single", date="2020-09-18")
    dz.album(7006, "Harbour Years", "Various Artists", [
        song(9060, "Night Ferry", "Mara Quill", isrc="ZZTST2609001"),
        song(9061, "Lamplight", "The Lantern Rooms")], kind="compile", date="2024-01-12")
    dz.artist("Mara Quill", [7001, 7006, 7005, 7004], top=(9002, 9040))
    return dz


# Links

@pytest.mark.parametrize("url, key", [
    ("https://www.deezer.com/track/9001", "deezer:track:9001"),
    ("https://deezer.com/album/7001", "deezer:album:7001"),
    ("http://www.deezer.com/en/playlist/8001", "deezer:playlist:8001"),
    ("https://www.deezer.com/us/artist/4101/", "deezer:artist:4101"),
    ("https://www.deezer.com/pt-br/album/7001?utm_source=deezer&utm_campaign=clipboard-generic",
     "deezer:album:7001"),
    ("HTTPS://WWW.DEEZER.COM/FR/TRACK/9001#player", "deezer:track:9001"),
])
def test_item_links_are_read_in_every_form(mara, url, key):
    p = reader(mara)
    assert p.can_handle(url)
    r = p.resolve(url)
    kind, did = key.split(":")[1:]
    assert (r.key, r.kind, r.url) == (key, kind, f"https://www.deezer.com/{kind}/{did}")


@pytest.mark.parametrize("url", [
    "https://www.deezer.com/us/", "https://www.deezer.com/show/12", "https://www.deezer.com/en/profile/5",
    "https://www.deezer.com/album/", "https://example.test/deezer.com/track/9001",
    "https://notdeezer.test/track/9001", "https://www.deezer.com.example.test/track/9001",
    "https://example.test/s/abc",
])
def test_other_links_are_left_to_other_readers(url):
    assert not DeezerProvider.suitable(url)


def test_share_hosts_are_taken():
    assert DeezerProvider.suitable(SHARED)
    assert DeezerProvider.suitable("https://deezer.page.link/AbCdEf")


# One track

def test_track_link_gives_every_field(dz):
    r = reader(dz).resolve("https://www.deezer.com/us/track/9002?utm_source=deezer")
    assert (r.kind, r.key, r.url) == ("track", "deezer:track:9002", "https://www.deezer.com/track/9002")
    assert r.title == "Mara Quill - Salt Lines (Radio Edit)" and not r.warnings
    assert fields(r.intents[0]) == {
        "source_platform": "deezer", "source_url": "https://www.deezer.com/track/9002", "platform_id": "9002",
        "title": "Salt Lines (Radio Edit)", "primary_artist": "Mara Quill",
        "all_artists": ["Mara Quill", "Tobin Vale"], "album": "Glass Harbour", "album_artist": "Mara Quill",
        "release_type": "album", "release_date": "2021-03-05", "disc_number": 1, "track_number": 2,
        "duration": 200.0, "isrc": "ZZTST2609002", "artwork_url": "https://img.test/cover/7001/1000.jpg",
        "explicit": True, "order": 1}
    assert dz.calls == ["track/9002", "album/7001"]


def test_track_keeps_the_default_answer_for_a_file_that_is_not_in_the_crate(dz):
    p = reader(dz)
    intent = p.resolve("https://www.deezer.com/track/9001").intents[0]
    assert not p.can_download(intent) and p.no_audio(intent) == "Not found in your crate folders."
    assert p.extract_info(intent)["formats"] == []


@pytest.mark.parametrize("title, version, expected", [
    ("Night Ferry (Radio Edit)", "(Radio Edit)", "Night Ferry (Radio Edit)"),  # how Deezer answers today
    ("Night Ferry", "(Radio Edit)", "Night Ferry (Radio Edit)"),
    ("Night Ferry", "Radio Edit", "Night Ferry (Radio Edit)"),
    ("Night Ferry", "[Demo]", "Night Ferry [Demo]"),
    ("Night Ferry - Live", "Live", "Night Ferry - Live"),
    ("Alive Again", "(Live)", "Alive Again (Live)"),  # 'live' inside another word is no version
    ("Night Ferry", "", "Night Ferry"),
    ("Night Ferry", None, "Night Ferry"),
])
def test_version_joins_the_title_once_and_in_brackets(dz, title, version, expected):
    dz.answers["track/9001"] |= {"title": title, "title_version": version}
    assert reader(dz).resolve("https://www.deezer.com/track/9001").intents[0].title == expected


def test_track_without_its_album_summary_keeps_what_the_track_gave(dz):
    dz.instead.append((r"^album/7001$", httpx.Response(503)))
    r = reader(dz).resolve("https://www.deezer.com/track/9001")
    i = r.intents[0]
    assert (i.album, i.album_artist, i.release_type, i.release_date) == (
        "Glass Harbour", None, "single", "2021-03-05")
    assert (i.track_number, i.isrc, i.artwork_url) == (
        1, "ZZTST2609001", "https://img.test/cover/7001/1000.jpg")
    assert r.warnings == [
        "Mara Quill - Night Ferry: 1 track read, 1 without an album artist or release type. "
        f"{LOOKUPS} 1 lookup failed."]


def test_track_that_deezer_gives_no_isrc_is_asked_for_once(dz):
    dz.answers["track/9001"] |= {"isrc": ""}
    r = reader(dz).resolve("https://www.deezer.com/track/9001")
    assert dz.calls == ["track/9001", "album/7001"]
    assert (r.intents[0].isrc, r.intents[0].track_number) == (None, 1)
    assert r.warnings == [
        "Mara Quill - Night Ferry: 1 track read, 1 without an ISRC. "
        "Deezer's answers left those fields empty."]


def test_track_answer_that_names_no_track_is_an_error(dz):
    dz.instead.append((r"^track/9001$", {"data": []}))
    with pytest.raises(ProviderError, match="^Deezer answered in a shape that could not be read"):
        reader(dz).resolve("https://www.deezer.com/track/9001")


# Albums

def test_album_is_read_page_by_page_from_its_own_track_list(dz, monkeypatch):
    monkeypatch.setattr(deezer, "PAGE", 2)
    r = reader(dz).resolve("https://www.deezer.com/en/album/7001")
    assert (r.kind, r.key, r.title, r.url) == (
        "album", "deezer:album:7001", "Glass Harbour", "https://www.deezer.com/album/7001")
    # The list has the ISRC and the numbers, so no track is asked for one by one.
    assert dz.calls == ["album/7001", "album/7001/tracks?limit=2", "album/7001/tracks?limit=2&index=2"]
    assert [(i.order, i.disc_number, i.track_number, i.title, i.isrc) for i in r.intents] == [
        (1, 1, 1, "Night Ferry", "ZZTST2609001"), (2, 1, 2, "Salt Lines (Radio Edit)", "ZZTST2609002"),
        (3, 2, 1, "Low Tide", "ZZTST2609003")]
    assert {(i.album, i.album_artist, i.release_type, i.release_date, i.artwork_url) for i in r.intents} == {
        ("Glass Harbour", "Mara Quill", "album", "2021-03-05", "https://img.test/cover/7001/1000.jpg")}
    assert [i.duration for i in r.intents] == [200.0, 200.0, 312.0]
    assert [i.explicit for i in r.intents] == [False, True, False]
    assert [i.source_url for i in r.intents] == [
        f"https://www.deezer.com/track/{n}" for n in (9001, 9002, 9003)]
    assert not r.warnings and not r.partial


@pytest.mark.parametrize("record_type, tracks, release_type", [
    ("album", 3, "album"), ("ep", 3, "ep"), ("single", 3, "single"), ("compile", 3, "compilation"),
    ("bundle", 3, "album"), ("bundle", 1, "single"), (None, 3, "album"),
])
def test_record_type_becomes_the_release_type(dz, record_type, tracks, release_type):
    dz.answers["album/7001"] |= {"record_type": record_type, "nb_tracks": tracks}
    dz.lists["album/7001/tracks"] = dz.lists["album/7001/tracks"][:tracks]
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    assert {i.release_type for i in r.intents} == {release_type} and len(r.intents) == tracks


def test_fields_deezer_leaves_empty_stay_empty_and_are_counted(dz):
    dz.answers["album/7001"] |= {
        "release_date": "0000-00-00", "artist": None, "cover_xl": None, "cover_big": None,
        "cover_medium": "https://img.test/images/cover//250x250-000000-80-0-0.jpg"}  # the stock picture
    dz.lists["album/7001/tracks"][0] |= {"duration": 0, "explicit_lyrics": None, "artist": {}}
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    i = r.intents[0]
    assert (i.release_date, i.album_artist, i.artwork_url, i.duration, i.explicit) == (None,) * 5
    assert (i.primary_artist, i.all_artists) == ("Unknown Artist", ["Unknown Artist"])
    assert dz.calls == ["album/7001", "album/7001/tracks?limit=100"]
    assert r.warnings == [
        "Glass Harbour: 3 tracks read, 3 without a release date, 3 without an album artist. "
        "Deezer's answers left those fields empty."]


def test_album_row_without_an_isrc_is_completed_from_the_track(dz):
    dz.lists["album/7001/tracks"][1] |= {"isrc": ""}
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    assert [i.isrc for i in r.intents] == ["ZZTST2609001", "ZZTST2609002", "ZZTST2609003"]
    assert r.intents[1].all_artists == ["Mara Quill", "Tobin Vale"]  # the track also names who else is on it
    assert dz.calls == ["album/7001", "album/7001/tracks?limit=100", "track/9002"] and not r.warnings


def test_isrc_that_no_answer_has_is_counted_in_a_warning(dz):
    dz.lists["album/7001/tracks"][1] |= {"isrc": ""}
    dz.answers["track/9002"] |= {"isrc": None}
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    assert [i.isrc for i in r.intents] == ["ZZTST2609001", None, "ZZTST2609003"]
    assert r.warnings == [
        "Glass Harbour: 3 tracks read, 1 without an ISRC. Deezer's answers left those fields empty."]


def test_paging_stops_when_the_next_link_repeats(dz, monkeypatch):
    monkeypatch.setattr(deezer, "PAGE", 2)
    page = {"data": dz.lists["album/7001/tracks"][:2], "total": 3, "next": f"{API}/album/7001/tracks?limit=2"}
    dz.instead.append((r"^album/7001/tracks", page))
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    assert dz.calls == ["album/7001", "album/7001/tracks?limit=2"] and len(r.intents) == 2
    assert r.warnings == [
        "Glass Harbour: read 2 of 3 tracks, then Deezer pointed back at a page already read."]


def test_paging_stops_at_the_page_cap(dz, monkeypatch):
    monkeypatch.setattr(deezer, "PAGE", 1)
    monkeypatch.setattr(deezer, "MAX_PAGES", 2)
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    assert len(dz.calls) == 3 and [i.title for i in r.intents] == ["Night Ferry", "Salt Lines (Radio Edit)"]
    assert r.warnings == [
        "Glass Harbour: read 2 of 3 tracks, then stopped at 2 pages, the most read from one list."]


def test_paging_stops_at_a_next_link_on_another_host(dz, monkeypatch):
    monkeypatch.setattr(deezer, "PAGE", 2)
    page = {"data": dz.lists["album/7001/tracks"][:2], "total": 3,
            "next": "https://example.test/album/7001/tracks?limit=2&index=2"}
    dz.instead.append((r"^album/7001/tracks", page))
    r = reader(dz).resolve("https://www.deezer.com/album/7001")  # the mock fails on a request to another host
    assert len(r.intents) == 2
    assert r.warnings == [
        "Glass Harbour: read 2 of 3 tracks, then the next page did not load (Deezer returned an unexpected "
        "paging link)."]


def test_later_page_that_fails_keeps_the_rows_already_read(dz, monkeypatch):
    monkeypatch.setattr(deezer, "PAGE", 2)
    dz.instead.append((r"index=2", httpx.Response(500)))
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    assert [i.track_number for i in r.intents] == [1, 2]
    assert r.warnings == [
        "Glass Harbour: read 2 of 3 tracks, then the next page did not load (api.deezer.com returned HTTP "
        "500 for /album/7001/tracks)."]
    assert r.partial, "a list cut short says it is not the whole album"


@pytest.mark.parametrize("answer, why", [
    (BUSY, "did not load (Deezer is busy)"),
    (httpx.Response(504), "did not load (api.deezer.com returned HTTP 504 for /album/7001/tracks)"),
    ({"data": [], "total": 0}, "held no tracks"),
    ({"data": "something else"}, "held no tracks"),
])
def test_track_list_that_fails_falls_back_to_the_list_in_the_summary(dz, answer, why):
    dz.instead.append((r"^album/7001/tracks", answer))
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    # The summary's rows have no ISRC or track number, so each track is asked for: three is under the cap.
    assert dz.calls == ["album/7001", "album/7001/tracks?limit=100", "track/9001", "track/9002", "track/9003"]
    assert [(i.disc_number, i.track_number, i.isrc) for i in r.intents] == [
        (1, 1, "ZZTST2609001"), (1, 2, "ZZTST2609002"), (2, 1, "ZZTST2609003")]
    assert r.warnings == [
        f"Glass Harbour: the full track list {why}, so the list inside the album summary is used, which "
        "holds 3 tracks."]
    assert not r.partial, "every track the album counts was read, by the other route"


def test_track_list_and_summary_list_both_failing_is_an_error(dz):
    dz.instead.append((r"^album/7001/tracks", BUSY))
    dz.answers["album/7001"].pop("tracks")
    with pytest.raises(ProviderError) as e:
        reader(dz).resolve("https://www.deezer.com/album/7001")
    assert (e.value.message, e.value.hint) == ("Deezer is busy.", "Try again in a minute.")


def test_count_that_differs_from_the_list_is_reported(dz):
    dz.answers["playlist/8001"]["nb_tracks"] = 5
    dz.lists["playlist/8001/tracks"][1] = {"title": "A row that names no track", "type": "track"}
    r = reader(dz).resolve("https://www.deezer.com/playlist/8001")
    assert [i.platform_id for i in r.intents] == ["9010", "9020"] and [i.order for i in r.intents] == [1, 2]
    assert r.warnings == ["Night Drives: Deezer counts 5 tracks, and 2 of them could be read."]
    assert r.partial


# Errors inside an HTTP 200 answer

@pytest.mark.parametrize("url, message, hint", [
    ("https://www.deezer.com/track/1", "Deezer has no track 1.", "Check the link."),
    ("https://www.deezer.com/album/2", "Deezer has no album 2.", "Check the link."),
    ("https://www.deezer.com/artist/3", "Deezer has no artist 3.", "Check the link."),
    ("https://www.deezer.com/playlist/4", "Deezer has no playlist 4, or it is private.",
     "Check the link, or set the playlist to public in Deezer."),
])
def test_missing_item_says_so(dz, url, message, hint):
    with pytest.raises(ProviderError) as e:
        reader(dz).resolve(url)
    assert (e.value.message, e.value.hint) == (message, hint)
    assert len(dz.calls) == 1


def test_private_playlist_says_so(dz):
    error = {"type": "OAuthException", "message": "An active access token must be used", "code": 200}
    dz.instead.append((r"^playlist/8001$", {"error": error}))
    with pytest.raises(ProviderError) as e:
        reader(dz).resolve("https://www.deezer.com/playlist/8001")
    assert e.value.message == "Deezer says playlist 8001 is private."
    assert e.value.hint == "Set it to public in Deezer, then paste the link again."


def test_quota_error_is_tried_once_more_after_a_wait(dz):
    answers = iter([QUOTA])
    dz.instead.append((r"^album/7001$", lambda request: next(answers, dz.answers["album/7001"])))
    r = reader(dz).resolve("https://www.deezer.com/album/7001")
    assert len(r.intents) == 3 and not r.warnings
    assert dz.calls[:2] == ["album/7001", "album/7001"] and dz.sleeps == [5.0]


def test_quota_error_twice_is_reported(dz):
    dz.instead.append((r"^album/7001$", QUOTA))
    with pytest.raises(ProviderError) as e:
        reader(dz).resolve("https://www.deezer.com/album/7001")
    assert e.value.message == "Deezer is limiting requests from this address."
    assert e.value.hint == "Wait a minute, then try again."
    assert dz.calls == ["album/7001", "album/7001"] and dz.sleeps == [5.0]


@pytest.mark.parametrize("answer, message", [
    ({"error": {"type": "ParameterException", "message": "Wrong parameter", "code": 500}},
     "Deezer could not answer for album 7001: Wrong parameter (code 500)."),
    ({"error": {"type": "Exception"}}, "Deezer could not answer for album 7001: no reason given."),
    ({"error": "closed for the night"}, "Deezer could not answer for album 7001: closed for the night."),
    (["not", "an", "object"], "Deezer answered in a shape that could not be read."),
    (httpx.Response(503), "api.deezer.com returned HTTP 503 for /album/7001"),
    (httpx.Response(200, content=b"<html>come back later</html>"),
     "api.deezer.com returned something other than JSON"),
])
def test_other_failures_are_reported_in_plain_words(dz, answer, message):
    dz.instead.append((r"^album/7001$", answer))
    with pytest.raises(ProviderError) as e:
        reader(dz).resolve("https://www.deezer.com/album/7001")
    assert e.value.message == message


# Playlists

def test_playlist_tracks_get_album_details_and_each_its_own_cover(dz):
    r = reader(dz).resolve("https://www.deezer.com/us/playlist/8001?utm_campaign=clipboard-generic")
    assert (r.kind, r.key, r.title, r.url) == (
        "playlist", "deezer:playlist:8001", "Night Drives", "https://www.deezer.com/playlist/8001")
    # Two requests for the playlist, one for each album, then one for each track whose release has others.
    assert dz.calls == ["playlist/8001", "playlist/8001/tracks?limit=100", "album/7002", "album/7001",
                        "album/7003", "track/9002", "track/9020"]
    assert [(i.order, i.primary_artist, i.title, i.album, i.album_artist) for i in r.intents] == [
        (1, "Tobin Vale", "Paper Kites at Noon", "Paper Kites at Noon", "Tobin Vale"),
        (2, "Mara Quill", "Salt Lines (Radio Edit)", "Glass Harbour", "Mara Quill"),
        (3, "The Lantern Rooms", "Lamplight", "Lamplight", "The Lantern Rooms")]
    assert [(i.release_type, i.release_date, i.disc_number, i.track_number) for i in r.intents] == [
        ("single", "2023-07-21", 1, 1), ("album", "2021-03-05", 1, 2), ("ep", "2019-11-01", 1, 1)]
    assert [i.artwork_url for i in r.intents] == [
        f"https://img.test/cover/{album}/1000.jpg" for album in (7002, 7001, 7003)]
    assert [i.isrc for i in r.intents] == ["ZZTST2609010", "ZZTST2609002", "ZZTST2609020"]
    assert r.intents[1].all_artists == ["Mara Quill", "Tobin Vale"] and not r.warnings


def test_playlist_rows_marked_unreadable_are_still_listed(dz):
    dz.lists["playlist/8001/tracks"][1] |= {"readable": False}
    r = reader(dz).resolve("https://www.deezer.com/playlist/8001")
    assert [i.platform_id for i in r.intents] == ["9010", "9002", "9020"] and not r.warnings


def test_lookups_stop_at_the_cap_and_the_warning_counts_what_is_empty(dz, monkeypatch):
    monkeypatch.setattr(deezer, "DETAIL_CAP", 2)
    r = reader(dz).resolve("https://www.deezer.com/playlist/8001")
    assert dz.calls == ["playlist/8001", "playlist/8001/tracks?limit=100", "album/7002", "album/7001"]
    assert [(i.title, i.release_type, i.release_date, i.album_artist, i.track_number) for i in r.intents] == [
        ("Paper Kites at Noon", "single", "2023-07-21", "Tobin Vale", 1),
        ("Salt Lines (Radio Edit)", "album", "2021-03-05", "Mara Quill", None),
        ("Lamplight", "single", None, None, None)]
    assert [i.isrc for i in r.intents] == ["ZZTST2609010", "ZZTST2609002", "ZZTST2609020"]
    assert r.warnings == [
        "Night Drives: 3 tracks read, 2 without a track number, 1 without a release date, 1 without an album "
        f"artist or release type. {LOOKUPS} the lookups stop at 2 for one link."]


def test_lookup_that_fails_is_counted_and_the_rest_is_kept(dz):
    dz.instead.append((r"^album/7001$", httpx.Response(500)))
    dz.instead.append((r"^track/9020$", {"data": "something else"}))  # an answer that names no track
    r = reader(dz).resolve("https://www.deezer.com/playlist/8001")
    assert [(i.title, i.album_artist, i.release_date, i.track_number) for i in r.intents] == [
        ("Paper Kites at Noon", "Tobin Vale", "2023-07-21", 1),
        ("Salt Lines (Radio Edit)", None, "2021-03-05", 2),  # the track gave its date and number
        ("Lamplight", "The Lantern Rooms", "2019-11-01", None)]
    assert r.warnings == [
        "Night Drives: 3 tracks read, 1 without a track number, 1 without an album artist or release type. "
        f"{LOOKUPS} 2 lookups failed."]


def test_lookups_end_after_three_in_a_row_fail(dz):
    dz.album(7004, "Tidewater", "Mara Quill", [
        song(9040, "Tidewater", "Mara Quill"), song(9041, "Breakwater", "Mara Quill")], kind="ep")
    dz.playlist(8002, "Slow Mornings", [9010, 9002, 9020, 9040])
    dz.instead.append((r"^album/", QUOTA))
    r = reader(dz).resolve("https://www.deezer.com/playlist/8002")
    # Each of the three is tried twice with a wait in between. The fourth album and the tracks are left.
    assert dz.calls == ["playlist/8002", "playlist/8002/tracks?limit=100", *["album/7002"] * 2,
                        *["album/7001"] * 2, *["album/7003"] * 2]
    assert dz.sleeps == [5.0, 5.0, 5.0] and len(r.intents) == 4
    assert r.warnings == [
        "Slow Mornings: 4 tracks read, 4 without a track number, 4 without a release date, 4 without an "
        f"album artist or release type. {LOOKUPS} the lookups ended after 3 in a row failed."]


def test_lookups_carry_on_past_albums_deezer_no_longer_has(dz):
    dz.album(7004, "Tidewater", "Mara Quill", [
        song(9040, "Tidewater", "Mara Quill"), song(9041, "Breakwater", "Mara Quill")], kind="ep")
    dz.playlist(8002, "Slow Mornings", [9010, 9002, 9020, 9040])
    for gone in (7002, 7001, 7003):
        del dz.answers[f"album/{gone}"]  # the mock now answers 'no data' for it, as Deezer does
    r = reader(dz).resolve("https://www.deezer.com/playlist/8002")
    assert dz.calls == ["playlist/8002", "playlist/8002/tracks?limit=100", "album/7002", "album/7001",
                        "album/7003", "album/7004", "track/9010", "track/9002", "track/9020", "track/9040"]
    assert [(i.album_artist, i.release_date, i.track_number) for i in r.intents] == [
        (None, "2023-07-21", 1), (None, "2021-03-05", 2), (None, "2019-11-01", 1),
        ("Mara Quill", "2021-03-05", 1)]
    assert r.warnings == [
        "Slow Mornings: 4 tracks read, 3 without an album artist or release type. "
        f"{LOOKUPS} 3 lookups failed."]


def test_second_read_of_a_link_asks_for_each_summary_once(dz):
    p = reader(dz)
    first = p.resolve("https://www.deezer.com/playlist/8001")
    again = p.resolve("https://www.deezer.com/playlist/8001")
    assert again == first
    assert Counter(dz.calls) == Counter({
        "playlist/8001": 2, "playlist/8001/tracks?limit=100": 2, "album/7002": 1, "album/7001": 1,
        "album/7003": 1, "track/9002": 1, "track/9020": 1})


def test_long_playlist_is_read_page_by_page_in_order(dz, monkeypatch):
    monkeypatch.setattr(deezer, "PAGE", 2)
    monkeypatch.setattr(deezer, "DETAIL_CAP", 0)
    r = reader(dz).resolve("https://www.deezer.com/playlist/8001")
    assert dz.calls == [
        "playlist/8001", "playlist/8001/tracks?limit=2", "playlist/8001/tracks?limit=2&index=2"]
    assert [(i.order, i.platform_id) for i in r.intents] == [(1, "9010"), (2, "9002"), (3, "9020")]


# Artists

def test_artist_reads_releases_newest_first_and_each_recording_once(mara):
    r = reader(mara).resolve("https://www.deezer.com/en/artist/4101")
    assert (r.kind, r.key, r.title, r.url) == (
        "artist", "deezer:artist:4101", "Mara Quill", "https://www.deezer.com/artist/4101")
    assert mara.calls == [
        "artist/4101", "artist/4101/albums?limit=100", "album/7004", "album/7004/tracks?limit=100",
        "album/7001", "album/7001/tracks?limit=100", "album/7005", "album/7005/tracks?limit=100"]
    # The single's copy of Night Ferry has the ISRC of the album track, which was read first.
    assert [(i.order, i.platform_id, i.album, i.release_type, i.track_number) for i in r.intents] == [
        (1, "9040", "Tidewater", "ep", 1), (2, "9041", "Tidewater", "ep", 2),
        (3, "9001", "Glass Harbour", "album", 1), (4, "9002", "Glass Harbour", "album", 2),
        (5, "9003", "Glass Harbour", "album", 1)]
    assert {i.album_artist for i in r.intents} == {"Mara Quill"}
    assert r.warnings == ["Mara Quill: read 3 of 3 releases, newest first; 1 compilation left out."]
    assert not r.partial, "every album, EP and single was read; compilations are never part of the list"


def test_artist_release_list_is_read_to_its_last_page(mara, monkeypatch):
    monkeypatch.setattr(deezer, "PAGE", 3)
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert mara.calls[:3] == [
        "artist/4101", "artist/4101/albums?limit=3", "artist/4101/albums?limit=3&index=3"]
    assert [i.platform_id for i in r.intents] == ["9040", "9041", "9001", "9002", "9003"]


def test_artist_release_list_cut_short_is_reported_with_numbers(mara, monkeypatch):
    monkeypatch.setattr(deezer, "PAGE", 2)
    mara.instead.append((r"^artist/4101/albums.*index=2", httpx.Response(500)))
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert [i.platform_id for i in r.intents] == ["9001", "9002", "9003"]
    assert r.warnings == [
        "Mara Quill: read 1 of 1 release, newest first; 1 compilation left out; the release list was read up "
        "to 2 of 4 entries, then the next page did not load (api.deezer.com returned HTTP 500 for "
        "/artist/4101/albums)."]


def test_artist_release_cap_is_reported_with_numbers(mara, monkeypatch):
    monkeypatch.setattr(deezer, "RELEASE_CAP", 2)
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert [i.platform_id for i in r.intents] == ["9040", "9041", "9001", "9002", "9003"]
    assert "album/7005" not in mara.calls
    assert r.warnings == [
        "Mara Quill: read 2 of 3 releases, newest first; 1 older release left unread because the read stops "
        "at 2 releases for one link; 1 compilation left out."]
    assert r.partial


def test_artist_release_that_fails_is_named_and_the_others_are_read(mara):
    mara.instead.append((r"^album/7001$", httpx.Response(502)))
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert [i.platform_id for i in r.intents] == ["9040", "9041", "9050"]
    assert r.warnings == ["Mara Quill: read 2 of 3 releases, newest first; 1 did not load (Glass Harbour); "
                          "1 compilation left out."]


def test_artist_read_ends_after_three_releases_in_a_row_fail(mara):
    for aid, year in ((7011, 2019), (7012, 2018), (7013, 2017), (7014, 2016)):
        mara.album(aid, f"Tape {year}", "Mara Quill", [song(aid + 2000, f"Side {year}", "Mara Quill")],
                   kind="single", date=f"{year}-05-01")
    mara.artist("Mara Quill", [7001, 7004, 7011, 7012, 7013, 7014])
    mara.instead.append((r"^album/70(01|11|12)$", httpx.Response(502)))
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert [i.platform_id for i in r.intents] == ["9040", "9041"]
    assert not any(c.startswith(("album/7013", "album/7014")) for c in mara.calls)
    assert r.warnings == [
        "Mara Quill: read 1 of 6 releases, newest first; 3 did not load (Glass Harbour, Tape 2019, Tape "
        "2018); 2 older releases left unread because 3 in a row did not load."]


def test_artist_read_carries_on_past_releases_deezer_no_longer_has(mara):
    for aid, year in ((7011, 2019), (7012, 2018)):
        mara.album(aid, f"Tape {year}", "Mara Quill", [song(aid + 2000, f"Side {year}", "Mara Quill")],
                   kind="single", date=f"{year}-05-01")
    mara.artist("Mara Quill", [7001, 7006, 7005, 7004, 7011, 7012])
    for gone in (7004, 7001, 7005):
        del mara.answers[f"album/{gone}"]
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert [i.platform_id for i in r.intents] == ["9011", "9012"]
    assert r.warnings == [
        "Mara Quill: read 2 of 5 releases, newest first; 3 did not load (Tidewater, Glass Harbour, Night "
        "Ferry); 1 compilation left out."]


def test_artist_whose_release_list_fails_gets_the_top_tracks(mara):
    mara.instead.append((r"^artist/4101/albums", httpx.Response(500)))
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert mara.calls == ["artist/4101", "artist/4101/albums?limit=100", "artist/4101/top?limit=25",
                          "album/7001", "album/7004", "track/9002", "track/9040"]
    # A top-track row has no ISRC, number or date. The album and the track fill them in.
    assert [fields(i) for i in r.intents] == [
        {"source_platform": "deezer", "source_url": "https://www.deezer.com/track/9002",
         "platform_id": "9002", "title": "Salt Lines (Radio Edit)", "primary_artist": "Mara Quill",
         "all_artists": ["Mara Quill", "Tobin Vale"], "album": "Glass Harbour", "album_artist": "Mara Quill",
         "release_type": "album", "release_date": "2021-03-05", "disc_number": 1, "track_number": 2,
         "duration": 200.0, "isrc": "ZZTST2609002", "artwork_url": "https://img.test/cover/7001/1000.jpg",
         "explicit": True, "order": 1},
        {"source_platform": "deezer", "source_url": "https://www.deezer.com/track/9040",
         "platform_id": "9040", "title": "Tidewater", "primary_artist": "Mara Quill",
         "all_artists": ["Mara Quill"], "album": "Tidewater", "album_artist": "Mara Quill",
         "release_type": "ep", "release_date": "2023-02-10",
         "disc_number": 1, "track_number": 1, "duration": 200.0, "isrc": "ZZTST2609040",
         "artwork_url": "https://img.test/cover/7004/1000.jpg", "explicit": False, "order": 2}]
    assert r.warnings == ["Mara Quill: the release list did not load (api.deezer.com returned HTTP 500 for "
                          "/artist/4101/albums). Listed instead: the top 2 tracks."]
    assert r.partial, "top tracks stand in for the releases, so they are not the artist's whole list"


@pytest.mark.parametrize("albums", [[], [7006]])
def test_artist_with_no_album_ep_or_single_gets_the_top_tracks(mara, albums):
    mara.artist("Mara Quill", albums, top=(9002, 9040))
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert [(i.platform_id, i.isrc, i.track_number) for i in r.intents] == [
        ("9002", "ZZTST2609002", 2), ("9040", "ZZTST2609040", 1)]
    assert r.warnings == [
        "Mara Quill: Deezer lists no albums, EPs or singles. Listed instead: the top 2 tracks."]


def test_artist_whose_releases_all_fail_gets_the_top_tracks(mara):
    mara.artist("Mara Quill", [7001, 7004], top=(9002, 9040))
    mara.instead.append((r"^album/700[14]$", BUSY))
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert mara.calls == ["artist/4101", "artist/4101/albums?limit=100", "album/7004", "album/7001",
                          "artist/4101/top?limit=25", "album/7001", "album/7004", "track/9002", "track/9040"]
    assert [(i.platform_id, i.isrc, i.track_number, i.album_artist) for i in r.intents] == [
        ("9002", "ZZTST2609002", 2, None), ("9040", "ZZTST2609040", 1, None)]
    assert r.warnings == [
        "Mara Quill: no track could be read from the 2 releases tried. Listed instead: the top 2 tracks.",
        f"Mara Quill: 2 tracks read, 2 without an album artist or release type. {LOOKUPS} 2 lookups failed."]


def test_artist_with_no_releases_and_no_top_tracks_gives_an_empty_list(mara):
    mara.artist("Mara Quill", [])
    r = reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert not r.intents
    assert r.warnings == ["Mara Quill: Deezer lists no albums, EPs or singles, and the list of top tracks is "
                          "empty."]


def test_artist_with_nothing_that_loads_is_one_error(mara):
    mara.instead.append((r"^artist/4101/", BUSY))
    with pytest.raises(ProviderError) as e:
        reader(mara).resolve("https://www.deezer.com/artist/4101")
    assert e.value.message == (
        "Nothing could be read for Mara Quill on Deezer: the release list did not load (Deezer is busy), and "
        "the top tracks did not load (Deezer is busy).")
    assert e.value.hint == "Try again in a minute."


# Share links

@pytest.mark.parametrize("link, location, key", [
    (SHARED, "https://www.deezer.com/us/album/7001?host=0&utm_campaign=clipboard-generic&utm_source=sharing",
     "deezer:album:7001"),
    ("https://deezer.page.link/AbCdEf", "https://www.deezer.com/track/9001", "deezer:track:9001"),
    (SHARED, "https://example.test/open?link=https%3A%2F%2Fwww.deezer.com%2Fplaylist%2F8001%3Futm_source%3Dx",
     "deezer:playlist:8001"),
])
def test_share_link_is_followed_with_one_request(dz, link, location, key):
    dz.share = httpx.Response(302, headers={"location": location})
    r = reader(dz).resolve(link)
    kind, did = key.split(":")[1:]
    assert (r.key, r.url) == (key, f"https://www.deezer.com/{kind}/{did}")
    assert dz.opened == [link]  # and the mock fails on a request for the page the link points at


def test_share_link_that_answers_with_a_page_is_read_for_its_item_link(dz):
    page = '<html><meta property="og:url" content="https:\\/\\/www.deezer.com\\/en\\/track\\/9001"></html>'
    dz.share = httpx.Response(200, content=page.encode())
    r = reader(dz).resolve(SHARED)
    assert r.key == "deezer:track:9001" and dz.opened == [SHARED]


@pytest.mark.parametrize("answer, error, message", [
    (httpx.Response(404), ProviderError,
     "That Deezer share link could not be opened (link.deezer.com returned HTTP 404)."),
    (httpx.ConnectError("no route"), ProviderError,
     "That Deezer share link could not be opened (Network error contacting link.deezer.com: ConnectError)."),
    (httpx.Response(302, headers={"location": "https://example.test/somewhere"}), UnsupportedURL,
     "That Deezer share link did not lead to a track, album, playlist or artist (HTTP 302)."),
    (httpx.Response(301, headers={"location": "https://www.deezer.com/en/show/12"}), UnsupportedURL,
     "That Deezer share link did not lead to a track, album, playlist or artist (HTTP 301)."),
    (httpx.Response(200, content=b"<html>Get the app</html>"), UnsupportedURL,
     "That Deezer share link did not lead to a track, album, playlist or artist (HTTP 200)."),
])
def test_share_link_that_fails_says_so(dz, answer, error, message):
    dz.share = answer
    with pytest.raises(error) as e:
        reader(dz).resolve(SHARED)
    assert (e.value.message, e.value.hint) == (message, HINT)
    assert dz.opened == [SHARED] and not dz.calls


# In the app

def deezer_in(app) -> DeezerProvider:
    """The app's Deezer reader. Until the app lists one itself, one is put ahead of the other readers here."""
    for p in app.registry.providers:
        if isinstance(p, DeezerProvider):
            return p
    app.registry.providers.insert(0, DeezerProvider(app.http))
    return app.registry.providers[0]


def test_deezer_hosts_stay_out_of_the_generic_page_reader(app):
    page_reader = next(p for p in app.registry.providers if p.name == "direct")
    for url in ("https://www.deezer.com/us/album/7001", SHARED, "https://api.deezer.com/album/7001",
                "https://img.dzcdn.net/images/cover/a/1000.jpg", "https://audio.dzcdn.net/a/b.mp3"):
        assert not page_reader.can_handle(url), url
    mine = deezer_in(app)
    for url in ("https://www.deezer.com/us/album/7001", SHARED, "https://deezer.page.link/AbCdEf"):
        assert app.registry.for_url(url) is mine, url


def test_playlist_pull_files_the_crate_match_and_marks_the_rest_missing(app, web, dz):
    dz.album(7100, "Crate Days", "Artist One", [
        song(9101, "Song Number 1", "Artist One", isrc="USTST2600001"),
        song(9102, "Song Number 77", "Artist One")], date="2022-04-08")
    dz.playlist(8100, "Sunday Stack", [9101, 9010])
    web.add(r"api\.deezer\.com", dz)
    deezer_in(app)
    r = app.pipeline.pull(app.registry.resolve("https://www.deezer.com/en/playlist/8100"))
    assert r.counts == {"imported": 1, "missing": 1}, [x.detail for x in r.results]
    assert not r.warnings and r.title == "Sunday Stack"
    folder = app.cfg.library / "Artist One/album/2022 - Crate Days"
    filed = folder / "01-01 - Artist One - Song Number 1 [FLAC].flac"
    assert filed.is_file() and r.results[0].label == "Artist One - Song Number 1"
    tags = read_tags(filed)
    assert (tags["title"], tags["album"], tags["track"], tags["isrc"]) == (
        "Song Number 1", "Crate Days", 1, "USTST2600001")
    assert read_art(filed)[:2] == b"\xff\xd8"  # the album's cover, not the playlist's picture
    missing = r.results[1]
    assert (missing.label, missing.status, missing.detail) == (
        "Tobin Vale - Paper Kites at Noon", "missing", "Not found in your crate folders.")
    # Only the track lists and one cover were asked for.
    assert {c.url.host for c in web.calls} == {"api.deezer.com", "img.test"}
    assert web.count("img.test/cover/7100/1000.jpg") == 1 and not web.count("img.test/playlist")
