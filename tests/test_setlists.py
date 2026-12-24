"""Setlist files (CSV, M3U, PLS, plain text), and the terminal command's messages and crawl options."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from typer.testing import CliRunner

from mixcrate.app import App
from mixcrate.cli import cli
from mixcrate.config import Config
from mixcrate.errors import MixCrateError
from mixcrate.models import Resolved
from mixcrate.setlists import load_profiles, read_setlist

WANT = [("Artist One", "First Song", "USTST2690001", 225.0),
        ("Artist Two", "Second Song", "USTST2690002", 180.0)]
# The column layout a streaming playlist export writes.
EXPORT = ('"Track URI","Track Name","Album Name","Artist Name(s)","Release Date","Duration (ms)","ISRC"\n'
          '"spotify:track:aaaaaaaaaaaaaaaaaaaaaa","First Song","First Album","Artist One;Guest Player",'
          '"2024-03-01","225000","USTST2690001"\n'
          '"spotify:track:bbbbbbbbbbbbbbbbbbbbbb","Second Song","Second Album","Artist Two","2023-11-10",'
          '"180000","USTST2690002"\n')
SEMICOLONS = ("Artist;Title;Album;ISRC;Duration\nArtist One;First Song;First Album;USTST2690001;3:45\n"
              "Artist Two;Second Song;;USTST2690002;3:00\n")
# The column layout DJ software writes: tab separated, numbered, saved as UTF-16.
TABS = ("#\tTrack Title\tArtist\tBPM\tTime\tISRC\n1\tFirst Song\tArtist One\t124.00\t03:45\tUSTST2690001\n"
        "2\tSecond Song\tArtist Two\t121.50\t03:00\tUSTST2690002\n")
SEED = "https://crate.example.test/"
LINK = "https://music.example.test/thing/1"


def save(folder: Path, name: str, content: str | bytes) -> Path:
    path = folder / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path


def rows(path: Path) -> list[tuple]:
    return [(i.primary_artist, i.title, i.isrc, i.duration) for i in read_setlist(path)]


# --- CSV
@pytest.mark.parametrize("content", [EXPORT, SEMICOLONS, TABS.encode("utf-16"), "\ufeff" + SEMICOLONS],
                         ids=["export", "semicolons", "utf16-tabs", "utf8-mark"])
def test_csv_layouts_give_the_same_rows(tmp_path, content):
    assert rows(save(tmp_path, "set.csv", content)) == WANT


@pytest.mark.parametrize("first_line,separator", [("sep=;", ";"), ("sep=,", ","), ("SEP=\t", "\t")])
def test_csv_first_line_that_names_the_separator_is_not_a_row(tmp_path, first_line, separator):
    table = ("Title;Artist;ISRC;Duration\nFirst Song;Artist One;USTST2690001;3:45\n"
             "Second Song;Artist Two;USTST2690002;3:00\n").replace(";", separator)
    assert rows(save(tmp_path, "set.csv", f"{first_line}\n{table}")) == WANT


def test_csv_streaming_id_is_kept_as_a_reference(tmp_path):
    one, two = read_setlist(save(tmp_path, "set.csv", EXPORT))
    assert (one.platform_id, one.source_url) == ("spotify:track:aaaaaaaaaaaaaaaaaaaaaa", "")
    assert one.key == "setlist:spotify:track:aaaaaaaaaaaaaaaaaaaaaa" and one.guessed == []
    assert (one.primary_artist, one.all_artists) == ("Artist One", ["Artist One", "Guest Player"])
    assert (one.album, two.album, [one.order, two.order]) == ("First Album", "Second Album", [1, 2])


def test_csv_row_with_only_a_streaming_id_is_looked_up_by_it(tmp_path):
    [i] = read_setlist(save(tmp_path, "set.csv", "Track URI\nspotify:track:cccccccccccccccccccccc\n"))
    assert i.source_url == i.title == "spotify:track:cccccccccccccccccccccc"


def test_csv_url_rows_stay_links(tmp_path):
    text = ("url,artist,title\nhttps://files.example.test/sets/one.mp3,Artist One,First Song\n"
            "https://files.example.test/sets/two.mp3,,\n")
    one, two = read_setlist(save(tmp_path, "set.csv", text))
    assert (one.source_url, one.label, one.guessed) == ("https://files.example.test/sets/one.mp3",
                                                        "Artist One - First Song", [])
    assert two.source_url == two.title == "https://files.example.test/sets/two.mp3"
    assert (two.primary_artist, two.guessed) == ("Unknown Artist", ["title", "primary_artist"])


@pytest.mark.parametrize("cell,want", [("Artist One;Guest Player", ["Artist One", "Guest Player"]),
                                       ("Artist One, Guest Player", ["Artist One", "Guest Player"]),
                                       ("One, Two; Artist Three", ["One, Two", "Artist Three"]),
                                       ("Example Players, The", ["Example Players, The"]),
                                       ("Artist One; Players, The", ["Artist One", "Players, The"])])
def test_csv_several_artists_in_one_cell(tmp_path, cell, want):
    [i] = read_setlist(save(tmp_path, "set.csv", f'Artists,Title\n"{cell}",First Song\n'))
    assert (i.primary_artist, i.all_artists) == (want[0], want)


@pytest.mark.parametrize("header,want", [("Artist", ["Example, Sample & Friend"]),
                                         ("Artist Name", ["Example, Sample & Friend"]),
                                         ("Artists", ["Example", "Sample & Friend"]),
                                         ("Artist Name(s)", ["Example", "Sample & Friend"])])
def test_csv_comma_splits_names_only_in_a_column_that_holds_a_list(tmp_path, header, want):
    text = f'{header},Title\n"Example, Sample & Friend",First Song\n'
    [i] = read_setlist(save(tmp_path, "set.csv", text))
    assert (i.primary_artist, i.all_artists) == (want[0], want)


def test_csv_list_column_that_uses_semicolons_keeps_a_name_with_a_comma_whole(tmp_path):
    text = ('Track Name,Artist Name(s)\nFirst Song,"Example, Sample & Friend"\n'
            "Second Song,Artist One;Guest Player\n")
    one, two = read_setlist(save(tmp_path, "set.csv", text))
    assert one.all_artists == ["Example, Sample & Friend"]
    assert two.all_artists == ["Artist One", "Guest Player"]


def test_csv_artist_with_a_comma_keeps_the_key_it_was_saved_under(tmp_path):
    text = 'artist,title\n"Example, Sample & Friend",First Song\n"Artist One; Guest Player",Second Song\n'
    one, two = read_setlist(save(tmp_path, "set.csv", text))
    assert (one.label, one.key) == ("Example, Sample & Friend - First Song",
                                    "setlist:example, sample & friend - first song")
    assert two.all_artists == ["Artist One", "Guest Player"]  # ';' parts names in any artist column


@pytest.mark.parametrize("header,cell,want", [("Duration (ms)", "225000", 225), ("Duration", "225", 225),
                                              ("Time", "3:45", 225), ("Length", "1:02:03", 3723),
                                              ("duration_ms", "225500", 225.5), ("Duration", "225000", 225),
                                              ("Duration", "", None), ("Time", "soon", None)])
def test_csv_durations_become_seconds(tmp_path, header, cell, want):
    [i] = read_setlist(save(tmp_path, "set.csv", f"Artist,Title,{header}\nArtist One,First Song,{cell}\n"))
    assert i.duration == want


def test_csv_time_column_that_counts_up_is_not_track_lengths(tmp_path):
    text = ("Time,Artist,Title\n00:00,Artist One,First Song\n03:45,Artist Two,Second Song\n"
            "07:30,Artist Three,Third Song\n11:02,Artist Four,Fourth Song\n")
    assert [i.duration for i in read_setlist(save(tmp_path, "mix.csv", text))] == [None] * 4
    shuffled = text.replace("07:30", "02:10")
    assert [i.duration for i in read_setlist(save(tmp_path, "set.csv", shuffled))] == [None, 225, 130, 662]


def test_csv_quoted_cell_with_a_line_break_is_one_title(tmp_path):
    text = 'artist,title\nArtist One,"First Song\n(Long Mix)"\nArtist Two,Second Song\n'
    got = read_setlist(save(tmp_path, "set.csv", text))
    assert [i.title for i in got] == ["First Song (Long Mix)", "Second Song"]


def test_csv_without_a_header_row_is_artist_then_title(tmp_path):
    # 'Time' is also a column name, which must not turn the first track into a header.
    got = read_setlist(save(tmp_path, "set.csv", "Artist One,Time\nArtist Two,Second Song\n"))
    assert [i.label for i in got] == ["Artist One - Time", "Artist Two - Second Song"]


def test_csv_two_column_header_is_not_a_track(tmp_path):
    got = read_setlist(save(tmp_path, "set.csv", "Track,Artist\nFirst Song,Artist One\n"))
    assert [i.label for i in got] == ["Artist One - First Song"]


@pytest.mark.parametrize("text,want", [
    ("Title,Notes\nFirst Song,warm up\n", ["Unknown Artist - First Song"]),
    ("Song,Key\nFirst Song,8A\n", ["Unknown Artist - First Song"]),
    ("No,Title\n1,First Song\n", ["Unknown Artist - First Song"]),
    ("title,\nFirst Song,\n", ["Unknown Artist - First Song"]),
    # A first track that is called 'Name' is still a track.
    ("Artist One,Name\nArtist Two,Second Song\n", ["Artist One - Name", "Artist Two - Second Song"]),
])
def test_csv_two_columns_with_one_column_name(tmp_path, text, want):
    assert [i.label for i in read_setlist(save(tmp_path, "set.csv", text))] == want


@pytest.mark.parametrize("layout", ["url,comment\n{link},opener\n", "Notes,URL\nopener,{link}\n"])
def test_csv_link_column_beside_another_column_is_still_a_link(tmp_path, layout):
    link = "https://files.example.test/sets/one.mp3"
    [i] = read_setlist(save(tmp_path, "set.csv", layout.format(link=link)))
    assert i.source_url == link


def test_csv_title_column_is_read_before_a_name_column(tmp_path):
    text = "Name,Time,Title,Artist,Length\nfile-014,22:31:05,First Song,Artist One,3:45\n"
    assert rows(save(tmp_path, "set.csv", text)) == [("Artist One", "First Song", None, 225)]


def test_csv_saved_as_windows_1252(tmp_path):
    text = "artist,title\nSeñor Ejemplo,Canción Número Uno\n"
    [i] = read_setlist(save(tmp_path, "set.csv", text.encode("cp1252")))
    assert i.label == "Señor Ejemplo - Canción Número Uno"


def test_csv_with_no_usable_columns_names_the_ones_it_saw(tmp_path):
    with pytest.raises(MixCrateError) as e:
        read_setlist(save(tmp_path, "set.csv", "Catalogue,Plays,Rating\nEX-014,12,5\n"))
    assert "contains no tracks" in e.value.message
    assert e.value.hint.startswith("Columns found: Catalogue, Plays, Rating. CSV needs 'artist' and 'title'")
    with pytest.raises(MixCrateError) as e:
        read_setlist(save(tmp_path, "set.csv", "Artist,Title\n"))
    assert e.value.hint == "Columns found: Artist, Title. No row under them has a title or a url."


def test_exported_playlist_is_matched_to_crate_files_without_a_request(app, web, tmp_path):
    text = ('"Track URI","Track Name","Artist Name(s)","Duration (ms)","ISRC"\n'
            '"spotify:track:aaaaaaaaaaaaaaaaaaaaaa","Spelled Another Way","Artist One","48000",'
            '"USTST2600001"\n'
            '"spotify:track:bbbbbbbbbbbbbbbbbbbbbb","Song Number 2","Artist Two;Guest Player","48000",""\n')
    resolved = app.registry.resolve(str(save(tmp_path, "export.csv", text)))
    report = app.pipeline.pull(resolved, dry_run=True)
    assert report.counts == {"would_import": 2}, [x.detail for x in report.results]
    assert web.calls == []


# --- M3U
def test_m3u_file_addresses_become_paths(tmp_path):
    song = tmp_path.resolve() / "music" / "Artist One - First Song.mp3"
    address = quote(str(song))
    text = f"#EXTM3U\nfile://{address}\n#EXTINF:180,Artist Two - Second Song\nfile://localhost{address}\n"
    one, two = read_setlist(save(tmp_path, "set.m3u", text))
    assert one.source_url == two.source_url == str(song)
    assert (one.label, one.guessed) == ("Artist One - First Song", ["title", "primary_artist"])
    assert (two.label, two.duration, two.guessed) == ("Artist Two - Second Song", 180, [])


def test_m3u_windows_paths_are_kept_as_written(tmp_path):
    lines = [r"C:\Music\Sets\Artist One - First Song.mp3", r"\\studio\sets\Artist Two - Second Song.flac",
             "D:/Sets/Artist_Three_-_Third_Song.wav", "file:///E:/Sets/Artist%20Four%20-%20Fourth%20Song.mp3"]
    got = read_setlist(save(tmp_path, "set.m3u", "\n".join(lines)))
    assert [i.source_url for i in got] == [*lines[:3], "E:/Sets/Artist Four - Fourth Song.mp3"]
    assert [i.label for i in got] == ["Artist One - First Song", "Artist Two - Second Song",
                                      "Artist Three - Third Song", "Artist Four - Fourth Song"]


def test_m3u_relative_paths_resolve_against_the_playlist_folder(tmp_path):
    text = "#EXTM3U\n#EXTINF:225,Artist One - First Song\nmusic/first.mp3\n../elsewhere/second.flac\n"
    one, two = read_setlist(save(tmp_path, "set.m3u8", text))
    assert Path(one.source_url) == (tmp_path / "music/first.mp3").resolve()
    assert Path(two.source_url) == (tmp_path.parent / "elsewhere/second.flac").resolve()


def test_m3u_that_describes_a_stream_is_refused(tmp_path):
    text = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-STREAM-INF:BANDWIDTH=128000\naudio/128k/index.m3u8\n"
    with pytest.raises(MixCrateError, match="a stream .*not a list of tracks"):
        read_setlist(save(tmp_path, "live.m3u8", text))


# --- PLS and plain text
def test_pls_entries_come_in_number_order(tmp_path):
    text = ("[playlist]\nFile2=https://files.example.test/sets/second_song.mp3\nLength2=-1\n"
            "File1=music/first.mp3\nTitle1=Artist One - First Song\nLength1=225\nNumberOfEntries=2\n"
            "Version=2\n")
    one, two = read_setlist(save(tmp_path, "set.pls", text))
    assert (one.label, one.duration, one.order, one.guessed) == ("Artist One - First Song", 225, 1, [])
    assert Path(one.source_url) == (tmp_path / "music/first.mp3").resolve()
    assert (two.source_url, two.title, two.duration, two.order) == (
        "https://files.example.test/sets/second_song.mp3", "second song", None, 2)
    assert two.guessed == ["title", "primary_artist"]


def test_text_list_has_one_track_per_line(tmp_path):
    text = ("# warm up\n\n1. Artist One - First Song\n2) Artist Two - Second Song\n"
            "03 Artist Three - Third Song\n3 Example Players - Fourth Song\n"
            "[12:30] Artist Four - Fifth Song\nSong With No Artist\n")
    got = read_setlist(save(tmp_path, "set.txt", text))
    assert [i.label for i in got] == ["Artist One - First Song", "Artist Two - Second Song",
                                      "Artist Three - Third Song", "3 Example Players - Fourth Song",
                                      "Artist Four - Fifth Song", "Unknown Artist - Song With No Artist"]
    assert [i.order for i in got] == [1, 2, 3, 4, 5, 6]
    assert (got[0].guessed, got[-1].guessed, got[0].source_platform) == ([], ["primary_artist"], "setlist")


def test_text_list_numbered_without_dots(tmp_path):
    text = "".join(f"{n} Player {n} - Tune {n}\n" for n in range(1, 13))
    got = read_setlist(save(tmp_path, "set.txt", text))
    assert [i.label for i in got] == [f"Player {n} - Tune {n}" for n in range(1, 13)]


def test_text_file_with_tab_separated_columns_is_read_as_a_table(tmp_path):
    assert rows(save(tmp_path, "export.txt", TABS.encode("utf-16"))) == WANT


def test_empty_list_says_what_the_file_should_hold(tmp_path):
    with pytest.raises(MixCrateError) as e:
        read_setlist(save(tmp_path, "set.txt", "# nothing yet\n"))
    assert "contains no tracks" in e.value.message and "one 'Artist - Title' per line" in e.value.hint


@pytest.mark.parametrize("name", ["set.m3u", "set.m3u8", "set.csv", "set.pls", "set.txt"])
@pytest.mark.parametrize("content", [b"\x00\x00\x00\x1cexample\xff\xfb\x90\x00 sound, not a list\n",
                                     "#EXTM3U\nmusic/first.mp3\n".encode("utf-16-le")],
                         ids=["sound", "utf16-without-a-mark"])
def test_file_that_is_not_text_is_named_as_such(tmp_path, name, content):
    with pytest.raises(MixCrateError) as e:
        read_setlist(save(tmp_path, name, content))
    assert "is not a text file" in e.value.message and e.value.hint == "Save it as UTF-8 text."


def test_profile_file_saved_as_windows_1252_or_utf16(tmp_path):
    text = "artists:\n  - artist_name: Señor Ejemplo\n"
    for name, encoding in (("old.yaml", "cp1252"), ("wide.yaml", "utf-16")):
        profiles = load_profiles(save(tmp_path, name, text.encode(encoding)))
        assert [p.artist_name for p in profiles] == ["Señor Ejemplo"]


def test_setlists_module_imports_before_the_rest_of_the_package():
    done = subprocess.run([sys.executable, "-c", "import mixcrate.setlists"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


# --- the terminal command
@pytest.fixture
def run(monkeypatch, tmp_path, web):
    """Runs the terminal command with a library under tmp_path and the mocked web in place of the network."""
    def run(*args: str, crawl: dict | None = None):
        cfg = Config.model_validate({"library_path": tmp_path / "library", "crawl": crawl or {},
                                     "network": {"requests_per_second": 10000}})
        monkeypatch.setattr("mixcrate.cli.load_config", lambda path: cfg)
        monkeypatch.setattr("mixcrate.cli.App", lambda c: App(c, transport=httpx.MockTransport(web)))
        return CliRunner().invoke(cli, list(args), catch_exceptions=False)

    return run


@pytest.mark.parametrize("command,kind,said,goes_with", [
    ("track", "album", "That link is an album, not a track.", "album"),
    ("track", "setlist", "That is a setlist, not a track.", "playlist"),
    ("album", "user", "That link is an artist, not an album or a playlist.", "artist"),
    ("album", "likes", "That link is a list of likes, not an album or a playlist.", "playlist"),
    ("artist", "reposts", "That link is a list of reposts, not an artist.", "playlist"),
    ("artist", "playlist", "That link is a playlist, not an artist.", "playlist"),
    ("playlist", "tracks", "That link is an artist, not a playlist or an album.", "artist"),
    ("playlist", "track", "That link is a track, not a playlist or an album.", "track"),
    ("playlist", "search", "That is a search for a track, not a playlist or an album.", "track"),
])
def test_wrong_kind_of_link_names_the_command_that_takes_it(monkeypatch, command, kind, said, goes_with):
    found = Resolved(kind=kind, key="example:1", title="Example")
    stub = SimpleNamespace(registry=SimpleNamespace(resolve=lambda ref: found), close=lambda: None)
    monkeypatch.setattr("mixcrate.cli.load_config", lambda path: None)
    monkeypatch.setattr("mixcrate.cli.App", lambda cfg: stub)
    with pytest.raises(MixCrateError) as e:
        CliRunner().invoke(cli, ["pull", command, LINK], catch_exceptions=False)
    assert (e.value.message, e.value.hint) == (said, f'Try: mixcrate pull {goes_with} "{LINK}"')


def test_setlist_passed_to_pull_track_points_to_pull_playlist(run, tmp_path):
    setlist = save(tmp_path, "set.m3u8", "#EXTM3U\n#EXTINF:225,Artist One - First Song\nmusic/first.mp3\n")
    with pytest.raises(MixCrateError) as e:
        run("pull", "track", str(setlist), "--dry-run")
    assert str(e.value) == f'That is a setlist, not a track.\n  -> Try: mixcrate pull playlist "{setlist}"'


def page(body: str):
    return lambda request: httpx.Response(200, text=f"<html><body>{body}</body></html>",
                                          headers={"content-type": "text/html"})


def test_crawl_reads_its_depth_from_the_config(run, web):
    web.add(r"crate\.example\.test/$", page('<a href="/one.mp3">one</a><a href="/more">more</a>'))
    web.add(r"crate\.example\.test/more$", page('<a href="/two.flac">two</a>'))

    def counts(*more: str) -> dict:
        done = run("crawl", SEED, "--dry-run", "--json", *more, crawl={"depth": 0})
        return json.loads(done.stdout)[0]["counts"]

    assert counts() == {"would_download": 1}
    assert {c.url.path for c in web.calls} == {"/"}  # only the first page was fetched
    assert counts("--depth", "1") == {"would_download": 2}


def test_crawl_options_left_out_come_from_the_config(run, monkeypatch):
    seen = []

    class Recorder:
        def __init__(self, http, settings):
            seen.append(settings.model_dump())

        def resolve(self, url):
            return Resolved(kind="playlist", key="direct:crawl:example", title="Example")

    monkeypatch.setattr("mixcrate.cli.DirectProvider", Recorder)
    block = {"depth": 4, "max_pages": 9, "same_host": False, "include": ["sets"], "exclude": ["live"]}
    given = ["--depth", "0", "--max-pages", "3", "--include", "mixes", "--exclude", "radio"]
    run("crawl", SEED, "--dry-run", crawl=block)
    run("crawl", SEED, "--dry-run", *given, crawl=block)
    run("crawl", SEED, "--dry-run")
    run("crawl", SEED, "--dry-run", "--any-host")
    assert seen == [
        block,
        {"depth": 0, "max_pages": 3, "same_host": False, "include": ["mixes"], "exclude": ["radio"]},
        {"depth": 2, "max_pages": 200, "same_host": True, "include": [], "exclude": []},
        {"depth": 2, "max_pages": 200, "same_host": False, "include": [], "exclude": []},
    ]
