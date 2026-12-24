"""What a pull keeps, names and removes when a setlist, an upload or a second list is involved."""
from __future__ import annotations

import shutil
import threading
from pathlib import Path

import httpx
import pytest

from mixcrate.matching import norm_isrc, score
from mixcrate.models import Resolved, TrackIntent
from mixcrate.organizer import write_atomic
from mixcrate.providers.base import split_title
from mixcrate.setlists import read_setlist
from mixcrate.tagging import read_tags, write_tags


def wanted(n: int, title: str, artist: str = "Shelf Artist", **kw) -> TrackIntent:
    return TrackIntent(source_platform="x", platform_id=str(n), title=title, primary_artist=artist,
                       all_artists=[artist], **kw)


def listed(key: str, title: str, *tracks: TrackIntent) -> Resolved:
    return Resolved(kind="playlist", key=key, title=title, intents=list(tracks))


def song(songs: Path, to: Path, title: str, artist: str, source: str = "06.mp3") -> Path:
    to.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(songs / source, to)
    write_tags(to, wanted(0, title, artist))
    return to


@pytest.fixture
def pipe(app):
    app.cfg.analysis.enabled = False
    return app.pipeline


def test_a_file_the_user_uploaded_is_never_pruned(pipe, songs, tmp_path):
    kept = pipe.add_file(song(songs, tmp_path / "up/Mine.mp3", "Mine", "Shelf Artist"))
    pull = pipe.pull(listed("x:1", "Mix", wanted(1, "Mine"), wanted(2, "Song Number 1", "Artist One")))
    assert [r.status for r in pull.results] == ["duplicate", "imported"]
    pull = pipe.pull(listed("x:1", "Mix", wanted(2, "Song Number 1", "Artist One")), prune=True)
    assert pull.pruned == [] and pull.warnings == ["Kept Shelf Artist - Mine: you added this file yourself."]
    assert Path(kept.path).is_file()


def test_two_lists_with_one_title_keep_a_playlist_file_each(pipe):
    one = listed("x:1", "Favorites", wanted(1, "Song Number 1", "Artist One"))
    two = listed("x:2", "favorites", wanted(2, "Song Number 2", "Artist Two"))
    files = [pipe.pull(r).playlist for r in (one, two, one, two)]
    assert files[0] == files[2] != files[1] == files[3] and Path(files[0]).name == "Favorites.m3u8"
    assert "Song Number 1" in Path(files[0]).read_text() and "Song Number 2" in Path(files[1]).read_text()


def test_a_listed_file_is_known_by_its_own_tags(app, pipe, songs, tmp_path):
    pipe.add_file(song(songs, tmp_path / "up/Intro.mp3", "Intro", "Shelf Artist"))
    song(songs, tmp_path / "else/Intro.mp3", "Intro", "Other Band", "07.mp3")
    (tmp_path / "night.m3u").write_text("else/Intro.mp3\n")
    got = pipe.pull(app.registry.resolve(str(tmp_path / "night.m3u"))).results[0]
    assert got.status == "imported" and read_tags(Path(got.path))["artist"] == "Other Band"


def test_the_same_audio_under_two_names_is_filed_once(pipe, songs, tmp_path):
    pipe.crate.folders = []
    files = [song(songs, tmp_path / f"{n}.mp3", f"Name {n}", "Shelf Artist") for n in range(6)]
    gate = threading.Barrier(len(files))
    probe, results = pipe.organizer.path_for, []
    threads = [threading.Thread(target=lambda f=f: (gate.wait(), results.append(pipe.add_file(f)))) for f in files]
    [t.start() for t in threads], [t.join() for t in threads]
    assert probe and sorted(r.status for r in results) == ["duplicate"] * 5 + ["imported"]


def test_writing_one_file_from_many_threads_never_fails(tmp_path):
    errors, gate = [], threading.Barrier(8)

    def write():
        gate.wait()
        try:
            for _ in range(20):
                write_atomic(tmp_path / "cover.jpg", b"x" * 200_000)
        except OSError as e:
            errors.append(e)

    threads = [threading.Thread(target=write) for _ in range(8)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert errors == [] and [p.name for p in tmp_path.iterdir()] == ["cover.jpg"]


def test_a_setlist_passes_on_what_its_links_could_not_read(app, web, tmp_path):
    web.add(r"files\.example\.test/set$", lambda r: httpx.Response(
        200, text='<a href="/a/one.mp3">Night Bus</a><a href="/gone">More</a>', headers={"content-type": "text/html"}))
    web.add(r"files\.example\.test/gone", lambda r: httpx.Response(404))
    (tmp_path / "night.m3u").write_text("https://files.example.test/set\n")
    got = app.registry.resolve(str(tmp_path / "night.m3u"))
    assert got.partial and got.warnings == ["1 linked page or feed that could not be read was left out."]


def test_a_setlist_row_names_the_file_it_links_to(app, tmp_path):
    (tmp_path / "night.m3u").write_text(
        "#EXTINF:5,Known Artist - Known Song\nhttps://host.test/8823.mp3\nhttps://host.test/8824.mp3\n")
    named, bare = app.registry.resolve(str(tmp_path / "night.m3u")).intents
    assert (named.label, "title" in named.guessed) == ("Known Artist - Known Song", False)
    assert (bare.title, "title" in bare.guessed) == ("8824", True)


def test_a_text_setlist_reads_links_and_numbers_with_times(tmp_path):
    p = tmp_path / "night.txt"
    p.write_text("1. [00:00] Artist One - Aaa\n2. https://host.test/song\n3. [03:30] Artist Two - Bbb\n")
    got = read_setlist(p)
    assert [i.label for i in got if not i.source_url] == ["Artist One - Aaa", "Artist Two - Bbb"]
    assert got[1].source_url == "https://host.test/song"


def test_a_placeholder_is_not_an_isrc():
    assert [norm_isrc(c) for c in ("-", "N/A", "", "us-tst-26-00001")] == ["", "", "", "USTST2600001"]
    assert score(wanted(1, "Song Number 77", isrc="-"), wanted(2, "Other Tune", "Someone Else", isrc="")).total < 80


@pytest.mark.parametrize(("raw", "title"), [
    ("Song (Official Club Mix)", "Song (Official Club Mix)"), ("Song (Official Video)", "Song"),
    ("Song (Official Club Version)", "Song (Official Club Version)"), ("Song (Official Audio Version)", "Song")])
def test_a_bracket_that_names_a_mix_stays_in_the_title(raw, title):
    assert split_title(f"Artist One - {raw}", "")[1] == title


def test_a_link_typed_with_a_capital_is_still_a_link(app):
    assert app.registry.resolve("Https://host.test/night-bus.mp3").intents[0].source_url.startswith("https://")
