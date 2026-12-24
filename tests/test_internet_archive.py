"""Internet Archive links: items, single files, collections and searches, read from mocked answers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from mixcrate.errors import AcquisitionUnavailable, ProviderError
from mixcrate.models import Format
from mixcrate.providers import InternetArchiveProvider, internet_archive
from mixcrate.providers.base import select_format

from .conftest import encode, synth

ITEM = "https://archive.org/details/demo"
LABEL = "https://archive.org/details/lbl"
THUMBNAIL = "https://archive.org/services/img/demo"


def upload(name: str, **fields) -> dict:
    """A file the uploader added."""
    return {"name": name, "source": "original"} | fields


def made(name: str, of: str, **fields) -> dict:
    """A file the Archive made from an upload."""
    return {"name": name, "source": "derivative", "original": of} | fields


def item(web, files: list, name: str = "demo", **metadata) -> None:
    web.add(rf"archive\.org/metadata/{name}$", {"metadata": metadata, "files": files})


def listing(web, pages: dict) -> None:
    """Serve the Archive's list of items. `pages` maps a cursor, '' for the first page, to its answer."""
    def reply(request: httpx.Request) -> httpx.Response:
        answer = pages[request.url.params.get("cursor", "")]
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)
    web.add(r"archive\.org/services/search/v1/scrape", reply)


def asked(web) -> list[str]:
    """The searches sent to the Archive's list of items."""
    return [c.url.params["q"] for c in web.calls if "/scrape" in c.url.path]


def reader(app) -> InternetArchiveProvider:
    return app.registry.for_url(ITEM)


def read(app, url: str = ITEM):
    return app.registry.resolve(url)


def best(app, intent) -> Format:
    formats = reader(app).extract_info(intent)["formats"]
    return select_format([Format.model_validate(f) for f in formats], "best")


def test_item_link_keeps_its_kind_key_title_and_ids(app, web):
    item(web, [upload("a.flac", title="Tune", track="1", length="0:52", size="900"),
               made("a.mp3", "a.flac", length="52", size="100")],
         title="Net Release", creator="Net Artist", date="2009", mediatype="audio")
    r = read(app)
    assert (r.kind, r.key, r.title, r.url) == ("album", "internet_archive:item:demo", "Net Release", ITEM)
    only, = r.intents
    assert (only.key, only.source_platform) == ("internet_archive:demo/a.flac", "internet_archive")
    assert (only.title, only.primary_artist, only.album) == ("Tune", "Net Artist", "Net Release")
    assert (only.album_artist, only.release_type, only.release_date) == ("Net Artist", "single", "2009")
    assert (only.disc_number, only.track_number) == (1, 1)
    assert only.guessed == [] and only.artwork_url == THUMBNAIL


@pytest.mark.parametrize("url", [
    ITEM, "https://archive.org/download/demo", "https://www.archive.org/embed/demo",
    "https://archive.org/download/demo/a.flac", "https://archive.org/details/@someone",
    "https://archive.org/search?query=dub", "https://archive.org/search.php?query=dub"])
def test_archive_links_reach_the_archive_reader(app, url):
    assert app.registry.for_url(url).name == "internet_archive"


def test_fields_that_repeat_arrive_as_lists(app, web):
    item(web, [{"name": "a.flac", "source": "original", "title": ["Tune", "Tune (alt)"],
                "track": ["2", "2/9"], "artist": ["Lumen Row", "Odra Vance"], "length": ["52.0", "0:52"],
                "genre": ["Dub", "Ambient"], "album": ["Side Album"], "size": 900},
               {"name": "a.mp3", "source": ["derivative"], "original": ["a.flac", "a.flac"], "size": ["100"],
                "length": 52},
               {"name": ["b.flac"], "source": "original", "title": 1999, "track": 3, "artist": []},
               "not a file entry", {"source": "original"}],
         title=["Net Release", "Second Title"], creator=["Net Artist", "Guest"], date=["2009-03-01", "2010"],
         mediatype=["audio"])
    r = read(app)
    a, b = r.intents
    assert (a.title, a.primary_artist, a.all_artists) == ("Tune", "Lumen Row", ["Lumen Row", "Odra Vance"])
    assert (a.track_number, a.duration, a.genre) == (2, 52.0, "Dub")
    assert (a.album, a.album_artist, a.release_date, r.title) == ("Net Release", "Net Artist", "2009-03-01",
                                                                 "Net Release")
    assert (b.title, b.primary_artist, b.track_number) == ("1999", "Net Artist", 3)
    assert [f["ext"] for f in reader(app).extract_info(a)["formats"]] == ["flac", "mp3"]


def test_field_in_a_shape_no_item_has_shown_is_a_plain_error(app, web, monkeypatch):
    monkeypatch.setattr(internet_archive, "_date", lambda *values: {"year": 2009})
    item(web, [upload("a.flac")], title="Net Release", creator="Net Artist")
    with pytest.raises(ProviderError, match="could not be read"):
        read(app)


def test_one_recording_in_several_formats_is_one_track(app, web, tmp_path):
    item(web, [upload("01 Tune_64kb.mp3", length="0:52", size="50"),
               upload("01 Tune.mp3", length="52.03", size="100"),
               upload("01 Tune.flac", title="Tune", track="1", length="52.01", size="900")],
         title="Net Release", creator="Net Artist")
    web.add(r"download/demo/01%20Tune\.flac", encode(synth(110), tmp_path / "a.flac").read_bytes())
    web.add(r"services/img", lambda r: httpx.Response(404))
    r = read(app)
    assert [i.platform_id for i in r.intents] == ["demo/01 Tune.flac"]
    assert [f["ext"] for f in reader(app).extract_info(r.intents[0])["formats"]] == ["flac", "mp3", "mp3"]
    assert app.pipeline.pull(r).counts == {"downloaded": 1}
    assert web.count("/download/") == 1


def test_different_recordings_stay_apart(app, web):
    item(web, [upload("a.flac", length="52"), upload("b.mp3", length="52"),
               upload("long.flac", length="300.0"), upload("long.mp3", length="322.5"),
               upload("one/same.flac", length="40"), upload("two/same.mp3", length="40")],
         title="Net Release", creator="Net Artist")
    assert sorted(i.platform_id for i in read(app).intents) == [
        "demo/a.flac", "demo/b.mp3", "demo/long.flac", "demo/long.mp3", "demo/one/same.flac",
        "demo/two/same.mp3"]


def test_track_saved_under_another_file_of_the_recording_still_finds_its_formats(app, web):
    item(web, [upload("01 Tune.flac", length="52"), upload("01 Tune.mp3", length="52")], creator="Net Artist")
    old = read(app).intents[0].model_copy(update={"platform_id": "demo/01 Tune.mp3"})
    assert [f["ext"] for f in reader(app).extract_info(old)["formats"]] == ["flac", "mp3"]


def test_lossy_copy_of_a_lossy_upload_is_left_out(app, web):
    # 52 seconds at about 96 kbps, with a 128 kbps Ogg the Archive made from it.
    item(web, [upload("a.mp3", length="52", size="624000"),
               made("a.ogg", "a.mp3", length="52", size="832000")], creator="Net Artist")
    only, = read(app).intents
    assert [(f["ext"], f["bitrate"]) for f in reader(app).extract_info(only)["formats"]] == [("mp3", 96)]
    assert best(app, only).ext == "mp3"


def test_flac_made_from_a_wav_upload_is_still_preferred(app, web):
    item(web, [upload("a.wav", length="52", size="9000000"),
               made("a.flac", "a.wav", length="52", size="5000000"),
               made("a.mp3", "a.wav", length="52", size="800000")], creator="Net Artist")
    only, = read(app).intents
    assert sorted(f["ext"] for f in reader(app).extract_info(only)["formats"]) == ["flac", "mp3", "wav"]
    assert best(app, only).ext == "flac"


def test_bitrate_comes_from_the_file_entry_when_it_has_one(app, web):
    item(web, [upload("a.flac", length="52", size="5000000"),
               upload("a.mp3", length="52", size="100", bitrate="192"),
               made("a.ogg", "a.mp3", length="52", size="900000"), made("a_vbr.mp3", "a.flac", length="52")],
         creator="Net Artist")
    only, = read(app).intents
    formats = {f["url"].rsplit("/", 1)[-1]: f["bitrate"] for f in reader(app).extract_info(only)["formats"]}
    assert formats == {"a.flac": 769, "a.mp3": 192, "a_vbr.mp3": None}


def test_item_without_a_creator_reads_artist_and_album_from_its_title(app, web):
    item(web, [upload("nb017-Vantrella-01-Slow-tide-at-dusk.mp3")], name="nb017",
         title="Vantrella - Paper Lanterns EP (nb17)", date="2006-09-23 14:05:00")
    only, = read(app, "https://archive.org/details/nb017").intents
    assert (only.primary_artist, only.title, only.track_number) == ("Vantrella", "Slow tide at dusk", 1)
    assert (only.album, only.album_artist, only.release_date) == ("Paper Lanterns EP (nb17)", "Vantrella",
                                                                  "2006-09-23")
    assert only.guessed == ["album", "album_artist", "primary_artist", "title"]
    path = app.pipeline.organizer.path_for(only, "mp3").relative_to(app.cfg.library).as_posix()
    assert path.startswith("Vantrella/single/2006 - Paper Lanterns EP (nb17)/"
                           "01-01 - Vantrella - Slow tide at dusk")


@pytest.mark.parametrize(("title", "artist", "album"), [
    ("[NB207] Corvin Hale - Glass Orchard", "Corvin Hale", "Glass Orchard"),
    ("[NB207] - Corvin Hale - Glass Orchard", "Corvin Hale", "Glass Orchard"),
    ("nb207 - Corvin Hale - Glass Orchard", "Corvin Hale", "Glass Orchard"),
    ("NB207 - Glass Orchard", "Unknown Artist", "NB207 - Glass Orchard"),
    ("Glass Orchard", "Unknown Artist", "Glass Orchard")])
def test_catalogue_tag_in_front_of_an_item_title(app, web, title, artist, album):
    item(web, [upload("Glass_Orchard.flac")], title=title)
    only, = read(app).intents
    assert (only.primary_artist, only.album_artist, only.album, only.title) == (artist, artist, album,
                                                                               "Glass Orchard")
    assert only.guessed == (["album"] if album != title else []) + ["album_artist", "primary_artist", "title"]


@pytest.mark.parametrize(("name", "title", "number"), [
    ("Corvin Hale \u2014 Glass Orchard.flac", "Glass Orchard", 1),
    ("demo_corvin_hale_-_03_-_glass_orchard_vbr.mp3", "glass orchard", 3),
    ("02GlassOrchard.wav", "GlassOrchard", 2),
    ("7 Bridges.flac", "7 Bridges", 1),
    ("demo.flac", "demo", 1)])
def test_title_and_track_number_from_a_file_name(app, web, name, title, number):
    item(web, [upload(name)], title="Corvin Hale - Net Release")
    only, = read(app).intents
    assert (only.title, only.track_number, only.primary_artist) == (title, number, "Corvin Hale")


def test_names_read_from_fields_are_not_marked_as_guesses(app, web):
    item(web, [upload("x1.flac", title="Tune", track="1", artist="Lumen Row", album="Side Album"),
               upload("02_second-tune.flac", artist="Lumen Row", album="Side Album")],
         title="Lumen Row - Net Release")
    first, second = read(app).intents
    # Every file names the same artist and album, so neither comes from the item title.
    assert (first.album, first.album_artist, first.guessed) == ("Side Album", "Lumen Row", [])
    assert (second.title, second.track_number, second.guessed) == ("second tune", 2, ["title"])


def test_file_title_loses_the_number_of_its_own_track(app, web):
    item(web, [upload("a.flac", title="01 Tune", track="1"),
               upload("b.flac", title="2. Second Tune", track="2/4"),
               upload("c.flac", title="03 - Third Tune", track="03"),
               upload("d.flac", title="7 Bridges", track="4")], title="Net Release", creator="Net Artist")
    assert [i.title for i in read(app).intents] == ["Tune", "Second Tune", "Third Tune", "7 Bridges"]


def test_album_is_the_item_title_when_the_files_name_different_albums(app, web):
    item(web, [upload("a.flac", album="Side Album"), upload("b.flac", album="Other Album")],
         title="Net Release", creator="Net Artist")
    assert {i.album for i in read(app).intents} == {"Net Release"}


@pytest.mark.parametrize(("date", "year", "want"), [
    ("2006-09-23 14:05:00", None, "2006-09-23"), ("0000-00-00 00:00:00", None, None), ("1931", None, "1931"),
    ("2018-06", None, "2018-06"), ("1921?", None, "1921"), ("2018-00-00", None, "2018"),
    ("0000-00-00 00:00:00", "2007", "2007"), (None, "0000", None), ("3021-01-01", "1999", "1999"),
    (None, None, None)])
def test_dates_are_a_year_a_month_or_a_day(app, web, date, year, want):
    given = {k: v for k, v in (("date", date), ("year", year)) if v}
    item(web, [upload("a.flac")], title="Net Release", creator="Net Artist", **given)
    assert read(app).intents[0].release_date == want


def placed(app) -> list[tuple[int, int, str]]:
    return [(i.disc_number, i.track_number, i.platform_id.split("/", 1)[1]) for i in read(app).intents]


def test_disc_named_by_a_folder(app, web):
    item(web, [upload("cd2/01.flac", track="1"), upload("cd1/02.flac", track="2"),
               upload("cd1/01.flac", track="1")], title="Net Release", creator="Net Artist")
    assert placed(app) == [(1, 1, "cd1/01.flac"), (1, 2, "cd1/02.flac"), (2, 1, "cd2/01.flac")]
    assert [i.order for i in read(app).intents] == [1, 2, 3]


def test_disc_and_track_named_by_a_concert_file_name(app, web):
    # The track field runs on across both discs; the name says where each disc starts.
    item(web, [upload("nr2008-06-14d2t01.flac", track="3"), upload("nr2008-06-14d1t02.flac", track="2"),
               upload("nr2008-06-14d1t01.flac", track="1"), upload("Disc 3 - 01 encore.flac")],
         title="Net Release", creator="Net Artist")
    assert placed(app) == [(1, 1, "nr2008-06-14d1t01.flac"), (1, 2, "nr2008-06-14d1t02.flac"),
                           (2, 1, "nr2008-06-14d2t01.flac"), (3, 1, "Disc 3 - 01 encore.flac")]


def test_folders_are_discs_when_the_track_numbers_start_again(app, web):
    item(web, [upload("late/01-one.mp3", track="1"), upload("early/02-two.mp3", track="2"),
               upload("early/01-one.mp3", track="1")], title="Net Release", creator="Net Artist")
    assert placed(app) == [(1, 1, "early/01-one.mp3"), (1, 2, "early/02-two.mp3"), (2, 1, "late/01-one.mp3")]


def test_folders_are_one_disc_when_the_track_numbers_run_on(app, web):
    item(web, [upload("late/03-three.mp3", track="3"), upload("early/02-two.mp3", track="2"),
               upload("early/01-one.mp3", track="1")], title="Net Release", creator="Net Artist")
    assert placed(app) == [(1, 1, "early/01-one.mp3"), (1, 2, "early/02-two.mp3"),
                           (1, 3, "late/03-three.mp3")]


def test_cover_is_the_largest_picture_the_uploader_added(app, web):
    item(web, [upload("a.flac"), made("a.png", "a.flac", format="PNG", size="900000"),
               made("a_spectrogram.png", "a.flac", format="Spectrogram", size="950000"),
               upload("__ia_thumb.jpg", format="Item Tile", size="800000"),
               upload("demo_thumb.jpg", format="JPEG Thumb", size="700000"),
               upload("scan.png", format="PNG", size=str(30 * 1024 * 1024)),
               upload("small.jpg", format="JPEG", size="1000"),
               upload("art/big one.jpg", format="JPEG", size="200000")],
         title="Net Release", creator="Net Artist")
    assert read(app).intents[0].artwork_url == "https://archive.org/download/demo/art/big%20one.jpg"


def test_cover_named_as_the_front_comes_before_a_larger_back(app, web):
    item(web, [upload("a.flac"), upload("Net Release-BackCover.jpg", size="500000"),
               upload("Net Release-Disc.jpg", size="400000"), upload("Net Release-Cover.jpg", size="300000")],
         title="Net Release", creator="Net Artist")
    assert read(app).intents[0].artwork_url == "https://archive.org/download/demo/Net%20Release-Cover.jpg"


def test_cover_is_the_thumbnail_when_the_item_has_no_picture(app, web):
    item(web, [upload("a.flac"), made("a.png", "a.flac", format="PNG", size="900"),
               upload("__ia_thumb.jpg", format="Item Tile", size="800")],
         title="Net Release", creator="Net Artist")
    assert read(app).intents[0].artwork_url == THUMBNAIL


def test_item_metadata_is_asked_for_once_per_pull(app, web, tmp_path, monkeypatch):
    item(web, [upload("a.flac", title="Tune", track="1"), upload("b.flac", title="Second Tune", track="2")],
         title="Net Release", creator="Net Artist")
    web.add(r"download/demo/a\.flac", encode(synth(110), tmp_path / "a.flac").read_bytes())
    web.add(r"download/demo/b\.flac", encode(synth(126, 5, seed=3), tmp_path / "b.flac").read_bytes())
    web.add(r"services/img", lambda r: httpx.Response(404))
    read(app)  # a link is shown first and pulled next, and both share one answer
    assert app.pipeline.pull(read(app)).counts == {"downloaded": 2}
    assert web.count("archive.org/metadata/demo") == 1
    monkeypatch.setattr(internet_archive, "JUST_READ", -1)  # as if the minutes had passed
    read(app)  # a later pull asks again, so it sees what the uploader has added since
    assert web.count("archive.org/metadata/demo") == 2


def test_tracks_that_start_together_wait_for_one_answer(app, web):
    item(web, [upload(f"{n:02d}.flac", track=str(n)) for n in range(1, 9)], creator="Net Artist")
    intents = read(app).intents
    restarted = InternetArchiveProvider(app.http)  # nothing kept yet
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(restarted.extract_info, intents))
    assert [len(f["formats"]) for f in found] == [1] * 8
    assert web.count("archive.org/metadata/demo") == 2  # one for the link, one for all eight tracks


def kinds(app) -> set[tuple[str, str]]:
    return {(i.release_type, i.album_artist) for i in read(app).intents}


def test_various_artists_creator_is_a_compilation(app, web):
    item(web, [upload("a.mp3", artist="Lumen Row", track="1"),
               upload("b.mp3", artist="Odra Vance", track="2"),
               upload("c.mp3", artist="Tessel Park", track="3")], title="Net Release", creator="Various")
    assert kinds(app) == {("compilation", "Various Artists")}
    first = read(app).intents[0]
    path = app.pipeline.organizer.path_for(first, "mp3").relative_to(app.cfg.library).as_posix()
    assert path.startswith("Various Artists/compilation/Net Release/01-01 - Lumen Row - ")


@pytest.mark.parametrize("creator", ["Various Artists", "various artist", "VA", "V.A.", "v/a"])
def test_other_ways_to_write_various_artists(app, web, creator):
    item(web, [upload("a.mp3"), upload("b.mp3")], title="Net Release", creator=creator)
    assert kinds(app) == {("compilation", "Various Artists")}


def test_label_as_creator_with_many_track_artists_is_a_compilation(app, web):
    item(web, [upload("a.mp3", artist="Lumen Row"), upload("b.mp3", artist="Odra Vance"), upload("c.mp3")],
         title="Net Release", creator="Small Label")
    assert kinds(app) == {("compilation", "Various Artists")}


def test_album_with_guests_stays_an_album(app, web):
    item(web, [upload("a.mp3", artist="Net Artist feat. Odra Vance"),
               upload("b.mp3", artist="Net Artist & Lumen Row"), upload("c.mp3")],
         title="Net Release", creator="Net Artist")
    assert kinds(app) == {("album", "Net Artist")}


def test_one_artist_on_every_track_under_a_label_stays_an_album(app, web):
    item(web, [upload("a.mp3", artist="Lumen Row"), upload("b.mp3", artist="Lumen Row")],
         title="Net Release", creator="Small Label")
    assert kinds(app) == {("album", "Small Label")}


def label(web, **pages) -> None:
    item(web, [upload("lbl_itemimage.jpg", format="Item Image")], name="lbl", title="Small Label",
         mediatype="collection")
    listing(web, pages or {"": {"items": [{"identifier": "a1"}, {"identifier": "a2"}], "total": 2}})
    item(web, [upload("x.flac", title="Tune", track="1")], name="a1", title="First Release",
         creator="Lumen Row")
    item(web, [upload("x.flac", title="Other Tune"), upload("y.flac", title="Last Tune")], name="a2",
         title="Second Release", creator="Odra Vance", mediatype="etree")


def test_collection_is_a_playlist_of_its_items(app, web):
    label(web)
    r = read(app, LABEL)
    assert (r.kind, r.key, r.title, r.url, r.warnings) == ("playlist", "internet_archive:collection:lbl",
                                                           "Small Label", LABEL, [])
    assert [(i.key, i.album, i.album_artist, i.order) for i in r.intents] == [
        ("internet_archive:a1/x.flac", "First Release", "Lumen Row", 1),
        ("internet_archive:a2/x.flac", "Second Release", "Odra Vance", 2),
        ("internet_archive:a2/y.flac", "Second Release", "Odra Vance", 3)]
    assert asked(web) == ["collection:lbl AND mediatype:(audio OR etree)"]
    assert not r.partial, "every item of the collection was read"


def test_collection_list_is_read_a_page_at_a_time(app, web):
    label(web, **{"": {"items": [{"identifier": "a1"}], "cursor": "next page", "total": 2},
                  "next page": {"items": [{"identifier": "a2"}], "total": 2}})
    r = read(app, LABEL)
    assert [i.platform_id for i in r.intents] == ["a1/x.flac", "a2/x.flac", "a2/y.flac"] and r.warnings == []
    assert web.count("/scrape") == 2


def test_collection_larger_than_the_cap_says_how_much_was_read(app, web, monkeypatch):
    monkeypatch.setattr(internet_archive, "ITEM_CAP", 2)
    # a3 has no answer registered: asking for it would fail the test.
    names = [{"identifier": n} for n in ("a1", "a2", "a3")]
    label(web, **{"": {"items": names, "cursor": "more", "total": 312}})
    r = read(app, LABEL)
    assert len(r.intents) == 3 and web.count("/scrape") == 1
    assert r.warnings == ["Small Label: read 2 of 312 items. One link reads 2 at most, and an item's own "
                          "link reads any of the others."]
    assert r.partial, "tracks of the items left unread may still be in the collection"


def test_numbers_stay_true_when_a_capped_list_has_an_item_that_fails(app, web, monkeypatch):
    monkeypatch.setattr(internet_archive, "ITEM_CAP", 2)
    label(web, **{"": {"items": [{"identifier": n} for n in ("gone", "a1", "a2")], "total": 9}})
    web.add(r"archive\.org/metadata/gone$", lambda r: httpx.Response(404))
    r = read(app, LABEL)
    assert [i.platform_id for i in r.intents] == ["a1/x.flac"]
    assert r.warnings == ["Small Label: read 1 of 9 items. One link reads 2 at most, and an item's own "
                          "link reads any of the others.",
                          "Small Label: 1 of 2 items could not be read (gone)."]


def test_item_that_fails_is_skipped_with_a_warning(app, web):
    label(web, **{"": {"items": [{"identifier": n} for n in ("gone", "a1", "packed", "a2")], "total": 4}})
    web.add(r"archive\.org/metadata/gone$", lambda r: httpx.Response(404))
    item(web, [upload("all.zip")], name="packed", title="Packed Release")
    r = read(app, LABEL)
    assert [i.platform_id for i in r.intents] == ["a1/x.flac", "a2/x.flac", "a2/y.flac"]
    assert r.warnings == ["Small Label: 1 of 4 items could not be read (gone).",
                          "Small Label: 1 of 4 items held no public audio files (packed)."]
    assert r.partial, "tracks of the item that did not load may still be in the collection"


def test_three_failures_in_a_row_end_the_reading(app, web):
    # 'later' has no answer registered: asking for it would fail the test.
    label(web, **{"": {"items": [{"identifier": n} for n in ("a1", "g1", "g2", "g3", "later")], "total": 5}})
    web.add(r"archive\.org/metadata/g\d$", lambda r: httpx.Response(404))
    r = read(app, LABEL)
    assert [i.platform_id for i in r.intents] == ["a1/x.flac"]
    assert r.warnings == ["Small Label: 3 of 4 items could not be read (g1, g2, g3). "
                          "After 3 in a row the reading stopped, with 1 more to go."]
    assert r.partial


def test_items_without_audio_do_not_end_the_reading(app, web):
    names = ("p1", "p2", "p3", "a1")
    label(web, **{"": {"items": [{"identifier": n} for n in names], "total": 4}})
    for n in names[:3]:
        item(web, [upload("all.zip")], name=n, title="Packed Release")
    r = read(app, LABEL)
    assert [i.platform_id for i in r.intents] == ["a1/x.flac"]
    assert r.warnings == ["Small Label: 3 of 4 items held no public audio files (p1, p2, p3)."]
    assert not r.partial, "every item was read, and three of them have no tracks"


def test_list_that_ends_before_its_count_says_so(app, web):
    label(web, **{"": {"items": [{"identifier": "a1"}], "total": 40}})
    r = read(app, LABEL)
    assert r.warnings == ["Small Label: read 1 of 40 items, then the Archive's list ended."] and r.partial


def test_list_page_with_nothing_new_ends_the_reading(app, web):
    same = {"items": [{"identifier": "a1"}], "cursor": "again", "total": 2}
    label(web, **{"": same, "again": same})
    r = read(app, LABEL)
    assert web.count("/scrape") == 2 and [i.platform_id for i in r.intents] == ["a1/x.flac"]
    assert r.warnings == ["Small Label: read 1 of 2 items, then the Archive's list ended."]


def test_list_that_stops_loading_keeps_what_was_read(app, web):
    label(web, **{"": {"items": [{"identifier": "a1"}], "cursor": "next page", "total": 40},
                  "next page": httpx.Response(400, json={"error": "invalid value for cursor."})})
    r = read(app, LABEL)
    assert [i.platform_id for i in r.intents] == ["a1/x.flac"]
    assert r.warnings == ["Small Label: read 1 of 40 items, then the list stopped loading "
                          "(archive.org returned HTTP 400 for /services/search/v1/scrape)."]
    assert r.partial


@pytest.mark.parametrize(("answer", "said"), [
    (httpx.Response(400, json={"error": "bad"}), "the list of items did not load"),
    ({"error": "bad"}, "the list of items did not load (the answer came in a new shape)"),
    ({"items": [], "total": 0}, "lists no audio items"),
    ({"items": [{"identifier": "gone"}], "total": 1}, "none of the 1 items tried held audio")])
def test_collection_with_nothing_to_read_says_why(app, web, answer, said):
    label(web, **{"": answer})
    web.add(r"archive\.org/metadata/gone$", lambda r: httpx.Response(404))
    with pytest.raises(ProviderError, match="Small Label: ") as e:
        read(app, LABEL)
    assert said in e.value.message and "the link of one item" in e.value.hint


def test_search_link_is_a_playlist_of_what_it_finds(app, web):
    label(web)
    url = "https://archive.org/search?query=dub+techno&sort=-date"
    r = read(app, url)
    assert (r.kind, r.key, r.title, r.url) == ("playlist", "internet_archive:search:dub techno",
                                               "Internet Archive search: dub techno", url)
    assert len(r.intents) == 3 and asked(web) == ["(dub techno) AND mediatype:(audio OR etree)"]
    with pytest.raises(ProviderError, match="no search words"):
        read(app, "https://archive.org/search?query=")


def test_embed_link_is_read_as_the_item(app, web):
    item(web, [upload("a.flac", title="Tune")], title="Net Release", creator="Net Artist")
    r = read(app, "https://archive.org/embed/demo")
    assert (r.kind, r.key, r.title, r.url) == ("album", "internet_archive:item:demo", "Net Release", ITEM)


@pytest.mark.parametrize("link", ["https://archive.org/download/demo/set/b%20side.mp3",
                                  "https://archive.org/details/demo/set/b%20side.flac?start=10",
                                  "https://archive.org/embed/demo/set/B%20SIDE.FLAC"])
def test_link_to_one_file_is_that_one_track(app, web, link):
    item(web, [upload("a.flac", title="Tune", track="1"),
               upload("set/b side.flac", title="Second Tune", track="2"),
               made("set/b side.mp3", "set/b side.flac")], title="Net Release", creator="Net Artist")
    r = read(app, link)
    assert (r.kind, r.key) == ("track", "internet_archive:demo/set/b side.flac")
    assert r.title == "Net Artist - Second Tune"
    only, = r.intents
    assert (only.platform_id, only.album, only.track_number, only.release_type) == ("demo/set/b side.flac",
                                                                                   "Net Release", 2, "album")


def test_link_to_a_file_the_item_has_not_got_names_the_file(app, web):
    item(web, [upload("a.flac", title="Tune")], title="Net Release", creator="Net Artist")
    with pytest.raises(ProviderError, match="no audio file called missing.mp3") as e:
        read(app, "https://archive.org/download/demo/missing.mp3")
    assert ITEM in e.value.hint


def test_link_to_a_picture_or_a_folder_reads_the_whole_item(app, web):
    item(web, [upload("a.flac", title="Tune"), upload("b.flac", title="Second Tune"), upload("cover.jpg")],
         title="Net Release", creator="Net Artist")
    for link in ("https://archive.org/download/demo/cover.jpg", "https://archive.org/details/demo/",
                 "https://archive.org/details/demo?tab=about"):
        r = read(app, link)
        assert (r.kind, len(r.intents)) == ("album", 2)


def test_item_with_only_packed_files_says_so(app, web):
    item(web, [upload("net-release.zip", format="ZIP"), upload("demo_meta.xml", format="Metadata")],
         title="Net Release", creator="Net Artist", mediatype="audio")
    with pytest.raises(ProviderError) as e:
        read(app)
    assert e.value.message == ("That Internet Archive item holds 1 packed file (net-release.zip) "
                               "and no audio files beside it.")


def test_item_with_no_audio_says_what_it_is(app, web):
    item(web, [upload("book.pdf", format="Text PDF")], title="Net Book", mediatype="texts")
    with pytest.raises(ProviderError) as e:
        read(app)
    assert e.value.message == "That Internet Archive item has no public audio files. Its media type is texts."


def test_item_without_public_files_keeps_its_message_and_is_skipped_in_a_collection(app, web):
    item(web, [upload("a.flac", title="Tune")], title="Net Release", **{"access-restricted-item": "true"})
    with pytest.raises(AcquisitionUnavailable, match="has no public files"):
        read(app)
    label(web, **{"": {"items": [{"identifier": "demo"}, {"identifier": "a1"}], "total": 2}})
    r = read(app, LABEL)
    assert [i.platform_id for i in r.intents] == ["a1/x.flac"] and not r.partial
    assert r.warnings == ["Small Label: 1 of 2 items held no public audio files (demo)."]


def test_member_page_says_what_to_paste_instead(app, web):
    for link in ("https://archive.org/details/@someone", "https://archive.org/details/@someone?tab=uploads"):
        with pytest.raises(ProviderError, match="member page") as e:
            read(app, link)
        assert "archive.org/details/<name>" in e.value.hint and "archive.org/search?query=" in e.value.hint
    assert web.calls == []
    item(web, [], title="Someone", mediatype="account")
    with pytest.raises(ProviderError, match="member page"):
        read(app)
