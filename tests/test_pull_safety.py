"""The pull step: one incoming file per track, one bad track costs one track, names from a file's own tags,
one download per shared cover, and setlist rows that point at a file on this computer."""
from __future__ import annotations

import logging
import re
import shutil
import threading
import time
from pathlib import Path

import httpx
import pytest

from mixcrate import audio
from mixcrate.errors import MissingDependency
from mixcrate.models import Resolved, TrackIntent
from mixcrate.pipeline import COVERS, own_names, real_name, temp_name, unexpected
from mixcrate.tagging import read_art, read_tags, write_tags

from .conftest import encode, synth

FILES = "https://files.example.test"
COVER = "https://covers.example.test/shared.jpg"
TAGGED = ("-metadata", "title=Tagged Title", "-metadata", "artist=Tagged Artist",
          "-metadata", "album=Tagged Album", "-metadata", "album_artist=Tagged Band", "-metadata", "track=3")
EVERY_NAME = ["title", "primary_artist", "album_artist", "album"]
NOT_WRITTEN = "; tags not written: the file was kept as it is"


class Shelf:
    """A stand-in reader. It hands each track's link to the app's Http, the call the built-in readers make."""

    name = "shelf"

    def __init__(self, http):
        self.http = http
        self.broken: dict[str, Exception] = {}  # track id -> what its download raises

    def can_handle(self, url: str) -> bool:
        return False

    def can_download(self, intent: TrackIntent) -> bool:
        return True

    def download(self, intent: TrackIntent, dest: Path, quality: str = "best", progress=None) -> Path:
        if intent.platform_id in self.broken:
            raise self.broken[intent.platform_id]
        ext = intent.download_url.rsplit(".", 1)[-1]
        return self.http.download(intent.download_url, dest.with_name(f"{dest.name}.{ext}"), None, progress)


@pytest.fixture
def mix(app):
    """The app with analysis off: these checks are about how tracks are filed, not about BPM."""
    app.cfg.analysis.enabled = False
    return app


@pytest.fixture
def shelf(mix) -> Shelf:
    reader = Shelf(mix.http)
    mix.registry.providers.append(reader)
    return reader


def tone(folder: Path, name: str, n: int, *args: str) -> Path:
    """A few seconds of audio that is different for each n."""
    return encode(synth(100 + n, tonic=n, bars=2, seed=n), folder / name, *args)


def track(name: str, **fields) -> TrackIntent:
    """One track of the stand-in reader, downloaded from FILES/<name>."""
    base = dict(source_platform="shelf", platform_id=name, source_url=f"{FILES}/page",
                download_url=f"{FILES}/{name}", title=Path(name).stem.title(),
                primary_artist="Shelf Artist", all_artists=["Shelf Artist"])
    return TrackIntent(**(base | fields))


def listing(*intents: TrackIntent, kind: str = "playlist") -> Resolved:
    return Resolved(kind=kind, key="shelf:listing", title="Shelf Listing", url=f"{FILES}/page",
                    intents=list(intents))


def serve(web, folder: Path, *names: str, args: tuple[str, ...] = ()) -> list[Path]:
    """Make one file per name, each with its own audio, and put it at FILES/<name>. Returns the files."""
    made = [tone(folder / "served", name, n, *args) for n, name in enumerate(names, 1)]
    for name, path in zip(names, made):
        web.add(re.escape(f"files.example.test/{name}"), path.read_bytes())
    return made


def rows(*files: Path, **fields) -> Resolved:
    """A setlist whose rows point at these files, the way a playlist file read from disk does."""
    intents = []
    for n, f in enumerate(files, 1):
        row = dict(source_platform="setlist", source_url=str(f), title=f"Listed Song {n}",
                   primary_artist="Listed Artist", all_artists=["Listed Artist"], order=n)
        intents.append(TrackIntent(**(row | fields)))
    return Resolved(kind="setlist", key="setlist:night", title="Night", intents=intents)


def same_audio(a: str | Path, b: Path) -> bool:
    return audio.packet_hash(Path(a)) == audio.packet_hash(b)


def filed(app) -> list[Path]:
    return sorted(p for p in app.cfg.library.rglob("*")
                  if p.suffix in {".mp3", ".flac", ".aac"} and ".mixcrate" not in p.parts)


def incoming(app) -> list[str]:
    return sorted(p.name for p in (app.cfg.library / ".mixcrate" / "incoming").iterdir())


def placed(app, path: str | Path) -> tuple[str, ...]:
    """The folders a filed track sits in, below the library."""
    return Path(path).relative_to(app.cfg.library).parts[:-1]


# --- one incoming file per track
def test_two_tracks_whose_long_names_start_alike_each_keep_their_own_audio(mix, shelf, web, tmp_path):
    mix.cfg.network.concurrency = 4
    start = "a-long-release-name-" * 6
    names = [start + "one.mp3", start + "two.mp3"]
    sources = [tone(tmp_path / "served", f"{n}.mp3", n) for n in (1, 2)]
    together = threading.Barrier(2)

    def body(source: Path):
        def reply(request):
            try:
                together.wait(timeout=5)  # both downloads are under way before either gets a byte
            except threading.BrokenBarrierError:
                pass
            return httpx.Response(200, content=source.read_bytes())
        return reply

    for name, source in zip(names, sources):
        web.add(re.escape(name), body(source))
    wanted = [track(name, title=f"Part {n}") for n, name in enumerate(names, 1)]
    assert wanted[0].key[:120] == wanted[1].key[:120]
    r = mix.pipeline.pull(listing(*wanted))
    assert r.counts == {"downloaded": 2}, [x.detail for x in r.results]
    assert [same_audio(x.path, source) for x, source in zip(r.results, sources)] == [True, True]
    assert incoming(mix) == []


def test_the_incoming_name_is_one_per_key_and_the_same_on_every_run():
    start = "shelf:" + "a-long-release-name-" * 6
    one, two = temp_name(start + "one.mp3"), temp_name(start + "two.mp3")
    assert one != two and one[:60] == two[:60]
    assert len(one.encode()) <= 80  # room for an extension and .part
    # Spelled out: a name that changed between versions would strand half-finished downloads.
    assert temp_name("shelf:demo/one.mp3") == "shelfdemo_one.mp3-ddd142016bc8"


def test_an_interrupted_download_resumes_on_the_next_pull(mix, shelf, web, tmp_path):
    source = tone(tmp_path / "served", "cut.mp3", 1)
    data, starts, line = source.read_bytes(), [], {"drops": True}

    class Cut(httpx.SyncByteStream):
        """A body that stops part of the way through, as a dropped connection does."""

        def __init__(self, sent: bytes):
            self.sent = sent

        def __iter__(self):
            yield self.sent
            raise httpx.ReadError("connection lost")

    def reply(request):
        start = int((request.headers.get("range") or "bytes=0-")[6:-1])
        starts.append(start)
        rest, headers = data[start:], {"etag": '"v1"', "content-length": str(len(data) - start)}
        body = {"stream": Cut(rest[:1000])} if line["drops"] else {"content": rest}
        return httpx.Response(206 if start else 200, headers=headers, **body)

    web.add(r"files\.example\.test/cut\.mp3", reply)
    wanted = track("cut.mp3")
    part = mix.cfg.library / ".mixcrate" / "incoming" / f"{temp_name(wanted.key)}.mp3.part"
    assert mix.pipeline.pull(listing(wanted)).counts == {"failed": 1}
    kept = part.stat().st_size
    assert kept >= 1000
    line["drops"] = False
    r = mix.pipeline.pull(listing(wanted))
    assert r.counts == {"downloaded": 1} and starts[-1] == kept  # the second pull asks only for the rest
    assert same_audio(r.results[0].path, source) and incoming(mix) == []


# --- one bad track costs one track
def test_one_track_that_raises_something_unplanned_costs_only_that_track(mix, shelf, web, tmp_path, caplog):
    serve(web, tmp_path, "one.mp3", "two.mp3", "three.mp3")
    shelf.broken["two.mp3"] = KeyError("formats")
    wanted = [track(name) for name in ("one.mp3", "two.mp3", "three.mp3")]
    seen = []
    with caplog.at_level(logging.ERROR, logger="mixcrate.pipeline"):
        r = mix.pipeline.pull(listing(*wanted), on_event=seen.append)
    assert [x.status for x in r.results] == ["downloaded", "failed", "downloaded"]
    assert r.results[1].detail == "Unexpected error: KeyError: 'formats'"
    assert [e.status for e in seen if e.kind == "done" and e.key == wanted[1].key] == ["failed"]
    assert [rec.exc_info[0] for rec in caplog.records if rec.exc_info] == [KeyError]
    # The report, the collection record and the playlist are all written.
    assert r.added == [i.label for i in wanted]
    assert len(mix.store.collection_tracks("shelf:listing")) == 2
    refs = [line for line in Path(r.playlist).read_text().splitlines() if not line.startswith("#")]
    assert len(refs) == 2


def test_an_unplanned_error_is_told_in_one_short_line():
    assert unexpected(ValueError()) == "Unexpected error: ValueError"
    said = unexpected(RuntimeError("first line\n   second line " * 40))
    assert said.startswith("Unexpected error: RuntimeError: first line second line first line")
    assert "\n" not in said and len(said) < 240


def test_a_missing_tool_still_stops_the_whole_pull(mix, shelf):
    shelf.broken["one.mp3"] = MissingDependency("ffmpeg is not installed.")
    with pytest.raises(MissingDependency):
        mix.pipeline.pull(listing(track("one.mp3")))


def test_a_listener_that_stops_the_pull_before_a_track_still_stops_it(mix, shelf, web, tmp_path):
    serve(web, tmp_path, "one.mp3", "two.mp3")
    mix.cfg.network.concurrency = 1

    class Stop(Exception):
        pass

    def listener(event):
        if event.kind == "start" and event.label.endswith("Two"):
            raise Stop

    with pytest.raises(Stop):
        mix.pipeline.pull(listing(track("one.mp3"), track("two.mp3")), on_event=listener)
    assert len(filed(mix)) == 1  # the track already under way was finished


def test_files_that_cannot_be_tagged_are_filed_as_they_are(mix, shelf, web, tmp_path):
    served = tmp_path / "served"
    show = tone(served, "show.aac", 1, "-c:a", "aac", "-f", "adts")  # a kind that cannot take tags
    odd = served / "odd.flac"  # audio that plays, behind bytes that stop it being opened for tagging
    odd.write_bytes(b"\x00" * 64 + tone(served, "whole.flac", 2).read_bytes())
    song = tone(served, "song.mp3", 3)
    for source in (show, odd, song):
        web.add(re.escape(f"files.example.test/{source.name}"), source.read_bytes())
    r = mix.pipeline.pull(listing(track("show.aac"), track("odd.flac"), track("song.mp3")))
    assert r.counts == {"downloaded": 3}, [x.detail for x in r.results]
    *untagged, tagged = r.results
    for x, source in zip(untagged, (show, odd)):
        assert x.detail.endswith(NOT_WRITTEN)
        assert Path(x.path).suffix == source.suffix and Path(x.path).read_bytes() == source.read_bytes()
    assert "tags not written" not in tagged.detail and read_tags(Path(tagged.path))["title"] == "Song"
    assert len(mix.store.collection_tracks("shelf:listing")) == 3 and Path(r.playlist).is_file()


def test_write_tags_reports_whether_tags_were_written(tmp_path):
    want = TrackIntent(source_platform="x", title="Written Title", primary_artist="Written Artist")
    flac = tone(tmp_path, "plain.flac", 1)
    assert write_tags(flac, want) is True and read_tags(flac)["title"] == "Written Title"
    aac = tone(tmp_path, "plain.aac", 2, "-c:a", "aac", "-f", "adts")
    before = aac.read_bytes()
    assert write_tags(aac, want) is False and aac.read_bytes() == before
    # Bytes in front of the FLAC header: the audio is all there, but it cannot be opened for tagging.
    odd = tmp_path / "odd.flac"
    odd.write_bytes(b"\x00" * 64 + tone(tmp_path, "whole.flac", 3).read_bytes())
    before = odd.read_bytes()
    assert write_tags(odd, want) is False and odd.read_bytes() == before
    assert "title" not in read_tags(odd) and read_art(odd) is None


def test_a_stray_error_from_the_tag_library_counts_as_no_tags(tmp_path, monkeypatch):
    flac = tone(tmp_path, "plain.flac", 1)

    def stray(path):
        raise IndexError("list index out of range")

    monkeypatch.setattr("mixcrate.tagging.mutagen.File", stray)
    assert "title" not in read_tags(flac) and read_art(flac) is None
    assert write_tags(flac, TrackIntent(source_platform="x", title="T", primary_artist="A")) is False


def test_analyze_carries_on_past_a_file_that_raises_something_unplanned(app, tmp_path, monkeypatch, caplog):
    folder = tmp_path / "set"
    folder.mkdir()
    for n in (1, 2, 3):
        shutil.copy(app.cfg.crate_folders[0] / f"{n:02d}.flac", folder)
    real = app.analyzer.analyze

    def flaky(path, digest):
        if path.name == "02.flac":
            raise ZeroDivisionError("division by zero")
        return real(path, digest)

    monkeypatch.setattr(app.analyzer, "analyze", flaky)
    with caplog.at_level(logging.ERROR, logger="mixcrate.pipeline"):
        r = app.pipeline.analyze_folder(folder)
    assert [x.status for x in r.results] == ["analyzed", "failed", "analyzed"]
    assert r.results[1].detail == "Unexpected error: ZeroDivisionError: division by zero"
    assert [rec.exc_info[0] for rec in caplog.records if rec.exc_info] == [ZeroDivisionError]


# --- names from the file's own tags
def test_guessed_names_give_way_to_the_files_own_tags(mix, shelf, web, tmp_path, monkeypatch):
    serve(web, tmp_path, "8823.mp3", args=TAGGED)
    guess = track("8823.mp3", title="8823", primary_artist="Unknown Artist", all_artists=["Unknown Artist"],
                  album_artist="Unknown Artist", album="Guessed Folder", guessed=EVERY_NAME)
    handed_on, write_metadata = [], mix.organizer.write_metadata

    def spy(path, intent, analysis):
        handed_on.append(intent)
        return write_metadata(path, intent, analysis)

    monkeypatch.setattr(mix.organizer, "write_metadata", spy)
    [x] = mix.pipeline.pull(listing(guess, kind="track")).results
    path = Path(x.path)
    assert placed(mix, path) == ("Tagged Band", "single", "Tagged Album")
    assert path.name.startswith("01-03 - Tagged Artist - Tagged Title")
    tags = read_tags(path)
    assert [tags[k] for k in ("title", "artist", "albumartist", "album")] == [
        "Tagged Title", "Tagged Artist", "Tagged Band", "Tagged Album"]
    kept = mix.store.tracks()[0].intent
    assert (kept.title, kept.primary_artist) == ("Tagged Title", "Tagged Artist")
    assert kept.all_artists == ["Tagged Artist"]
    assert (kept.album_artist, kept.album, kept.track_number) == ("Tagged Band", "Tagged Album", 3)
    assert handed_on[0].guessed == []
    # The row keeps the key and label its source gave it, and says what the file was filed as.
    assert (x.status, x.key, x.label) == ("downloaded", guess.key, "Unknown Artist - 8823")
    assert x.detail.endswith("; filed as Tagged Artist - Tagged Title")


def test_names_the_reader_was_sure_of_stay_as_given(mix, shelf, web, tmp_path):
    serve(web, tmp_path, "half.mp3", "sure.mp3", args=TAGGED)
    sure = dict(primary_artist="Row Artist", all_artists=["Row Artist"], album="Row Album")
    half, whole = mix.pipeline.pull(listing(track("half.mp3", title="half", guessed=["title"], **sure),
                                            track("sure.mp3", title="Row Title", **sure))).results
    for x, title in ((half, "Tagged Title"), (whole, "Row Title")):
        assert placed(mix, x.path) == ("Row Artist", "single", "Row Album")
        assert Path(x.path).name.startswith(f"Row Artist - {title}")
        tags = read_tags(Path(x.path))
        assert (tags["title"], tags["artist"], tags["album"]) == (title, "Row Artist", "Row Album")
    assert "filed as" not in whole.detail


def test_placeholder_tags_do_not_replace_a_guess(mix, shelf, web, tmp_path):
    serve(web, tmp_path, "late.mp3", args=(
        "-metadata", "title=Track 01", "-metadata", "artist=Unknown Artist", "-metadata", "album=07",
        "-metadata", "album_artist= "))
    guess = track("late.mp3", title="late set", primary_artist="Guess Artist", all_artists=["Guess Artist"],
                  album="Guess Album", guessed=EVERY_NAME)
    [x] = mix.pipeline.pull(listing(guess)).results
    assert placed(mix, x.path) == ("Guess Artist", "single", "Guess Album")
    assert Path(x.path).name.startswith("Guess Artist - late set") and "filed as" not in x.detail


@pytest.mark.parametrize("value", [
    "", "  ", None, "Track 01", "track_7", "Audio Track 05", "Unknown Artist", "<unknown>", "Unknown Album",
    "Unknown Track 3", "Untitled", "untitled track 2", "07", "#3", "...", "n/a", "None", "www.example.test",
    "https://example.test/free"])
def test_tag_values_that_name_nothing(value):
    assert real_name(value) is None


@pytest.mark.parametrize("value", [
    "Tagged Title", "Track 1 - Opening", "Unknown Lantern Road", "Untitled Paper Boats", "Part 2",
    "Various Artists", "Tracksuit Weather", "Na", "A"])
def test_tag_values_that_name_something(value):
    assert real_name(value) == value


def test_only_guessed_fields_are_read_from_the_tags():
    tags = {"title": " Tagged  Title ", "artist": "Tagged Artist", "album": "Tagged Album",
            "albumartist": "Tagged Band"}
    guess = track("a.mp3", guessed=["title", "primary_artist", "something else"])
    assert own_names(guess, tags) == {"title": "Tagged Title", "primary_artist": "Tagged Artist",
                                      "all_artists": ["Tagged Artist"]}
    assert own_names(track("a.mp3"), tags) == {}
    assert own_names(track("a.mp3", guessed=EVERY_NAME), {"title": "Track 01", "duration": 5.0}) == {}


def test_a_track_keyed_by_its_guessed_name_is_recognised_on_the_next_pull(mix, shelf, web, tmp_path):
    serve(web, tmp_path, "mix.mp3", args=TAGGED)
    guess = track("mix.mp3", platform_id="", source_url="", title="mix", primary_artist="Unknown Artist",
                  all_artists=["Unknown Artist"], guessed=["title", "primary_artist"])
    assert guess.key == "shelf:unknown artist - mix"
    assert mix.pipeline.pull(listing(guess)).counts == {"downloaded": 1}
    assert mix.pipeline.pull(listing(guess)).counts == {"skipped": 1}


# --- one download per shared cover
def test_a_cover_shared_by_the_tracks_of_one_pull_is_downloaded_once(mix, shelf, web, tmp_path, jpeg):
    def cover(request):
        time.sleep(0.1)  # long enough for the other tracks to come asking
        return httpx.Response(200, content=jpeg)

    web.add(r"covers\.example\.test/shared\.jpg", cover)
    serve(web, tmp_path, "one.mp3", "two.mp3", "three.mp3", "four.mp3")
    album = dict(artwork_url=COVER, album="Shared Album", release_type="album")
    r = mix.pipeline.pull(listing(*(track(f"{name}.mp3", track_number=n, **album)
                                    for n, name in enumerate(("one", "two", "three"), 1))))
    assert r.counts == {"downloaded": 3} and web.count("covers.example.test") == 1
    assert [read_art(Path(x.path)) for x in r.results] == [jpeg] * 3
    assert (Path(r.results[0].path).parent / "cover.jpg").read_bytes() == jpeg
    # Covers are kept for one pull: the next pull asks again.
    assert mix.pipeline.pull(listing(track("four.mp3", track_number=4, **album))).counts == {"downloaded": 1}
    assert web.count("covers.example.test") == 2


def test_a_cover_that_cannot_be_fetched_is_asked_for_once(mix, shelf, web, tmp_path):
    web.add(r"covers\.example\.test/shared\.jpg", lambda request: httpx.Response(404))
    serve(web, tmp_path, "one.mp3", "two.mp3", "three.mp3")
    wanted = [track(f"{name}.mp3", artwork_url=COVER) for name in ("one", "two", "three")]
    r = mix.pipeline.pull(listing(*wanted))
    assert r.counts == {"downloaded": 3} and web.count("covers.example.test") == 1
    assert [read_art(Path(x.path)) for x in r.results] == [None] * 3


def test_only_a_few_covers_are_remembered_at_a_time(mix, web, jpeg):
    web.add(r"covers\.example\.test", jpeg)
    for n in range(COVERS + 3):
        wanted = track("any.mp3", artwork_url=f"https://covers.example.test/{n}.jpg")
        assert mix.pipeline._artwork(wanted) == jpeg
    assert len(mix.pipeline._covers) == COVERS


# --- setlist rows that point at a file on this computer
def test_a_setlist_row_that_points_at_a_file_imports_a_copy(mix, tmp_path):
    song = tone(tmp_path / "elsewhere", "listed.mp3", 1)
    before = song.read_bytes(), song.stat().st_mtime_ns
    setlist = tmp_path / "night.m3u8"
    setlist.write_text("#EXTM3U\n#EXTINF:5,Listed Artist - Listed Song\nelsewhere/listed.mp3\n")
    r = mix.pipeline.pull(mix.registry.resolve(str(setlist)))
    [x] = r.results
    assert (x.status, x.detail) == ("imported", "listed.mp3"), x.detail
    assert Path(x.path).is_relative_to(mix.cfg.library) and same_audio(x.path, song)
    tags = read_tags(Path(x.path))
    assert (tags["artist"], tags["title"]) == ("Listed Artist", "Listed Song")
    assert (song.read_bytes(), song.stat().st_mtime_ns) == before  # the original is only read
    assert mix.pipeline.pull(mix.registry.resolve(str(setlist))).counts == {"skipped": 1}


def test_a_listed_file_named_only_by_its_file_name_is_filed_under_its_own_tags(mix, tmp_path):
    song = tone(tmp_path / "elsewhere", "listed.mp3", 1, *TAGGED)
    before = song.read_bytes()
    row = rows(song, title="listed", primary_artist="Unknown Artist", all_artists=["Unknown Artist"],
               guessed=["title", "primary_artist"])
    [x] = mix.pipeline.pull(row).results
    assert (x.status, x.label) == ("imported", "Unknown Artist - listed")
    assert x.detail == "listed.mp3; filed as Tagged Artist - Tagged Title"
    assert placed(mix, x.path)[0] == "Tagged Artist"
    assert Path(x.path).name.startswith("01-03 - Tagged Artist - Tagged Title")
    assert read_tags(Path(x.path))["artist"] == "Tagged Artist" and song.read_bytes() == before
    assert mix.pipeline.pull(row).counts == {"skipped": 1}


def test_a_listed_file_stays_where_it_is_when_the_pull_leaves_files_in_place(mix, tmp_path):
    song = tone(tmp_path / "elsewhere", "listed.mp3", 1)
    mix.pipeline.skip_owned = True
    for dry in (True, False):
        [x] = mix.pipeline.pull(rows(song), dry_run=dry).results
        assert (x.status, x.detail, x.path) == ("owned", str(song.resolve()), None)
    assert filed(mix) == [] and song.is_file()


def test_a_row_may_spell_its_path_from_the_home_folder(mix, tmp_path, monkeypatch):
    song = tone(tmp_path / "elsewhere", "listed.mp3", 1)
    monkeypatch.setenv("HOME", str(tmp_path))
    mix.pipeline.skip_owned = True
    [x] = mix.pipeline.pull(rows(Path("~/elsewhere/listed.mp3"))).results
    assert (x.status, x.detail) == ("owned", str(song.resolve()))


def test_the_listed_file_is_used_before_any_match_by_name(mix, tmp_path):
    song = tone(tmp_path / "elsewhere", "listed.mp3", 1)
    # The row is named like a song in the crate folder, but it points at another file.
    like_the_crate = dict(title="Song Number 1", primary_artist="Artist One", all_artists=["Artist One"])
    assert mix.pipeline.pull(rows(song, **like_the_crate), dry_run=True).counts == {"would_import": 1}
    assert filed(mix) == []
    [x] = mix.pipeline.pull(rows(song, **like_the_crate)).results
    assert (x.status, x.detail) == ("imported", "listed.mp3") and same_audio(x.path, song)


def test_rows_that_do_not_point_at_an_audio_file_are_matched_by_name_as_before(mix, tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text("not audio")
    r = mix.pipeline.pull(Resolved(kind="setlist", key="setlist:night", title="Night", intents=[
        *rows(notes).intents, *rows(tmp_path / "gone.mp3", title="Listed Song 2").intents,
        *rows(tmp_path / "gone.flac", title="Song Number 1", primary_artist="Artist One").intents]))
    assert [x.status for x in r.results] == ["missing", "missing", "imported"]
    assert r.results[2].detail.startswith("01.flac")


def test_a_listed_file_follows_the_lossless_setting(mix, tmp_path):
    lossy = tone(tmp_path / "elsewhere", "listed.mp3", 1)
    lossless = tone(tmp_path / "elsewhere", "listed.flac", 2)
    mix.cfg.quality = "lossless"
    r = mix.pipeline.pull(rows(lossy, lossless))
    assert [x.status for x in r.results] == ["missing", "imported"]
    assert [p.suffix for p in filed(mix)] == [".flac"]


def test_a_listed_file_inside_the_library_is_not_copied_a_second_time(mix, tmp_path):
    loose = tone(mix.cfg.library / "loose", "loose.mp3", 1)
    assert mix.pipeline.pull(rows(loose)).counts == {"missing": 1}
    assert filed(mix) == [loose]
