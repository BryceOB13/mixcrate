import json

import httpx
import pytest

from mixcrate import audio
from mixcrate.analysis import Analyzer, camelot_distance
from mixcrate.analysis.keys import notation
from mixcrate.config import AnalysisOptions, Config, Network, load_config
from mixcrate.errors import ConfigError, MissingDependency, MixCrateError, ProviderError
from mixcrate.http import Http
from mixcrate.matching import best, score
from mixcrate.models import Format, TrackIntent
from mixcrate.organizer import LibraryOrganizer
from mixcrate.providers import DirectProvider, SoundCloudProvider, SpotifyProvider, YouTubeProvider, select_format
from mixcrate.providers.base import split_title
from mixcrate.setlists import load_profiles, parse_profiles, read_setlist
from mixcrate.template import render, sanitize

from .conftest import synth


def T(title="Song", artist="Artist", **kw):
    return TrackIntent(source_platform="x", title=title, primary_artist=artist, all_artists=[artist], **kw)


# --- templates and layout
@pytest.mark.parametrize("raw,want", [("AC/DC: Live?", "AC-DC Live"), ("CON", "_CON"), ("dots...", "dots"), ("..", "_"),
                                      ("a\x00b", "ab"), ("", "_")])
def test_sanitize(raw, want):
    assert sanitize(raw) == want


def test_sanitize_caps_bytes_without_splitting_characters():
    assert len(sanitize("é" * 200).encode()) <= 120


def test_template_styles():
    assert render("%(artist)s - %(track_number)02d", {"artist": "A/B", "track_number": 3}) == "A-B - 03"
    assert render("<{year} - >{album}", {"year": None, "album": "X"}) == "X"


def test_bad_template_is_a_config_error(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("naming: {file: '{nope}.{ext}'}")
    with pytest.raises(ConfigError, match="nope"):
        load_config(p)


def test_paths(tmp_path):
    org = LibraryOrganizer(Config(library_path=tmp_path, layout="artist"))
    rel = lambda i: org.path_for(i, "flac", "FLAC").relative_to(tmp_path.resolve()).as_posix()
    assert rel(T(album="LP", release_type="album", release_date="2020-01-01", disc_number=2, track_number=3)) == \
        "Artist/album/2020 - LP/02-03 - Artist - Song [FLAC].flac"
    assert rel(T(album="LP (Deluxe)", release_type="album")) == "Artist/album/LP (Deluxe)/Artist - Song [FLAC].flac"
    assert rel(T(album="Hits", release_type="compilation", track_number=1)).startswith("Various Artists/compilation/Hits/01-01")
    assert rel(T()) == "Artist/single/Song/Artist - Song [FLAC].flac"
    assert rel(T(artist="..", title="../../x")).startswith("_/single/")


def test_config_error_never_echoes_secrets(monkeypatch, tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("spotify: {client_id: {a: hunter2}}")
    with pytest.raises(ConfigError) as e:
        load_config(p)
    assert "hunter2" not in str(e.value)


# --- URLs
@pytest.mark.parametrize("url,kind", [("https://open.spotify.com/intl-de/album/4aawyAB9vmqN3uQ7FjRGTy?si=x", "album"),
                                      ("spotify:track:4aawyAB9vmqN3uQ7FjRGTy", "track")])
def test_spotify_urls(url, kind):
    import re
    assert re.match(SpotifyProvider._VALID_URL, url)["kind"] == kind


@pytest.mark.parametrize("path,kind", [("dj", "user"), ("dj/likes", "likes"), ("dj/reposts", "reposts"),
                                       ("dj/sets/mix?x=1", "playlist"), ("dj/song", "track")])
def test_soundcloud_urls(path, kind):
    url = "https://soundcloud.com/" + path
    assert SoundCloudProvider.suitable(url) and SoundCloudProvider.classify(url)[0] == kind


@pytest.mark.parametrize("url,want", [("https://youtu.be/abc?t=3", ("video", "abc")),
                                      ("https://www.youtube.com/watch?v=abc&list=PL1", ("video", "abc")),
                                      ("https://music.youtube.com/playlist?list=PL1", ("playlist", "PL1")),
                                      ("https://www.youtube.com/@dj/videos", ("handle", "@dj"))])
def test_youtube_urls(url, want):
    assert YouTubeProvider.classify(url) == want


def test_direct_leaves_other_providers_hosts_alone():
    assert DirectProvider.suitable("https://label.test/a.mp3")
    assert not DirectProvider.suitable("https://rr1.googlevideo.com/videoplayback")


def test_split_title():
    assert split_title("A - B (Official Video)", "X") == ("A", "B")
    assert split_title("A - B (C Remix)", "X") == ("A", "B (C Remix)")
    assert split_title("B", "X - Topic") == ("X", "B")
    assert split_title("A | B (Official Video)", "X") == ("X", "A | B")


# --- matching and formats
def test_matching():
    want = T("Glow (feat. Zed)", duration=200, isrc="US-AAA-26-00001")
    assert score(want, T("Other", "Nobody", isrc="usaaa2600001")).total == 100
    assert score(want, T("Glow", duration=201)).total > 90
    assert score(want, T("Glow (Night Remix)", duration=201)).total < 80
    assert score(want, T("Glow", duration=300)).total < 80
    assert score(want, T("Glow", "Someone Else", duration=200)).total < 80


def test_a_clean_label_after_the_featured_artists_is_not_lost():
    want = T("Gotta Blast (feat. Diego Money & Bandman Fari)", "Tay-K", duration=131)
    got = T("Gotta Blast ft. Diego Money, BandMan Fari (Clean Version)", "Tay-K", duration=132)
    result = score(want, got)
    assert result.total < 80
    assert "clean" in result.reason


@pytest.mark.parametrize("title", ["Glow (Clean Version)", "Glow (Fast)", "Glow (Bass Boosted)",
                                   "Glow (Chopped Not Slopped)", "Glow (Gay Parody)", "Glow (432Hz)"])
def test_unrequested_recording_versions_are_rejected(title):
    assert score(T("Glow", duration=200), T(title, duration=200)).total < 80


def test_the_gotta_blast_duration_mismatch_is_rejected():
    want = T("Gotta Blast (feat. Diego Money & Bandman Fari)", "Tay-K", duration=131)
    got = T("Gotta Blast", "Tay-K", duration=138.612)
    assert score(want, got).total == 60


def test_upload_marketing_is_not_part_of_the_title():
    want = T("Night Drive", duration=200)
    assert score(want, T("Night Drive (Official Video)", duration=200)).total > 90
    assert score(want, T("Night Drive [4K] (Lyrics Video)", duration=201)).total > 90
    assert score(want, T("Night Drive (Live at Glastonbury)", duration=200)).total < 80


def test_numbered_parts_are_different_tracks():
    assert score(T("Journey Part 1", duration=200), T("Journey Part 2", duration=200)).total < 80


def test_quality_breaks_near_ties():
    class C:
        def __init__(self, q, d):
            self.q, self.intent = q, T(duration=d)
    lo, hi = C(1, 200), C(2, 201)
    assert best(T(duration=200), [lo, hi], 80, lambda c: c.q)[0] is hi


def test_format_selection():
    f = [Format(url="a", ext="mp3", bitrate=320), Format(url="b", ext="flac", lossless=True, bitrate=900),
         Format(url="c", ext="wav", lossless=True, bitrate=1411)]
    assert select_format(f, "best").url == "b"
    with pytest.raises(MixCrateError):
        select_format(f[:1], "lossless")


# --- HTTP
def client(handler, **kw):
    return Http(Network(requests_per_second=1e6, retries=2, **kw), httpx.MockTransport(handler), sleep=lambda s: None)


def test_retry_then_success():
    replies = iter([httpx.Response(503), httpx.Response(429, headers={"retry-after": "1"}), httpx.Response(200, json={"ok": 1})])
    assert client(lambda r: next(replies)).json("https://a.test/") == {"ok": 1}


def test_long_retry_after_fails_fast():
    with pytest.raises(ProviderError, match="wait 9999s"):
        client(lambda r: httpx.Response(429, headers={"retry-after": "9999"})).get("https://a.test/")


def test_download_resumes(tmp_path):
    seen = []

    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield b"hello"
            raise httpx.ReadError("cut")

    def handler(r):
        seen.append(r.headers.get("range"))
        if len(seen) == 1:
            return httpx.Response(200, stream=Broken(), headers={"etag": '"v1"', "content-length": "10"})
        assert r.headers["if-range"] == '"v1"'
        return httpx.Response(206, content=b"world")

    p = client(handler).download("https://a.test/x", tmp_path / "x.bin")
    assert p.read_bytes() == b"helloworld" and seen == [None, "bytes=5-"]
    assert [x.name for x in tmp_path.iterdir()] == ["x.bin"]


def test_download_restarts_if_the_file_changed(tmp_path):
    (tmp_path / "x.part").write_bytes(b"old")
    (tmp_path / "x.etag").write_text('"v1"')
    p = client(lambda r: httpx.Response(200, content=b"brand new")).download("https://a.test/x", tmp_path / "x")
    assert p.read_bytes() == b"brand new"


# --- manifests
def test_profiles(tmp_path):
    csv = "artist_name,tags,priority\nA,house;disco,1\nB,,9\n"
    assert [(p.artist_name, p.tags) for p in parse_profiles(csv, ".csv")] == [("B", []), ("A", ["house", "disco"])]
    with pytest.raises(MixCrateError, match="Artist #1: artist_name"):
        parse_profiles('[{"tags": []}]', ".json")


def test_examples_load():
    from pathlib import Path
    ex = Path(__file__).parents[1] / "examples"
    assert len(load_profiles(ex / "profiles.yaml")) == 3
    assert len(read_setlist(ex / "setlist.csv")) == 3
    assert load_config(ex / "config.yaml").quality == "best"


def test_m3u(tmp_path):
    p = tmp_path / "s.m3u8"
    p.write_text("#EXTM3U\n#EXTINF:200,A - B\nmusic/ab.mp3\n")
    [i] = read_setlist(p)
    assert (i.primary_artist, i.title, i.duration) == ("A", "B", 200) and i.source_url.endswith("music/ab.mp3")


# --- analysis
@pytest.mark.parametrize("tonic,minor,want", [(9, True, ("Am", "8A", "1m")), (0, False, ("C", "8B", "1d")),
                                              (8, True, ("Abm", "1A", "6m")), (6, False, ("F#", "2B", "7d")),
                                              (5, True, ("Fm", "4A", "9m"))])
def test_notation(tonic, minor, want):
    assert notation(tonic, minor) == want


def test_camelot_distance():
    assert [camelot_distance("8A", k) for k in ("8A", "9A", "8B", "2A", "1A")] == [0, 1, 1, 6, 5]
    assert camelot_distance("12A", "1A") == 1


@pytest.mark.parametrize("bpm,tonic,minor,key", [(90, 0, True, "Am"), (122, 3, False, "C"), (128, 5, True, "Dm"),
                                                 (140, 7, True, "Em"), (174, 2, True, "Bm")])
def test_analysis_on_known_audio(bpm, tonic, minor, key):
    y = synth(bpm, tonic, minor)[::2]
    a = Analyzer(AnalysisOptions(backend="builtin")).analyze_samples(y, 22050)
    assert a.bpm == pytest.approx(bpm, abs=0.1) and a.key == key
    beat = 60 / bpm
    assert max(abs(b / beat - round(b / beat)) * beat for b in a.beats) < 0.05
    bars = [d / (4 * beat) for d in a.downbeats]
    assert max(abs(b - round(b)) for b in bars) < 0.1
    assert a.segments[0].label == "intro" and a.segments[-1].label == "outro"
    assert a.intro_end == pytest.approx(32 * beat, abs=0.1) and a.outro_start == pytest.approx(64 * beat, abs=0.1)
    assert {"first_beat", "first_downbeat", "mix_in", "mix_out", "phrase", "drop"} <= {c.type for c in a.cues}


def test_missing_ffmpeg_is_actionable(monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(MissingDependency, match="brew install ffmpeg"):
        audio.tool("ffmpeg")


def test_missing_librosa_is_actionable(monkeypatch):
    monkeypatch.setattr("mixcrate.analysis.analyzer._librosa", lambda: None)
    with pytest.raises(MissingDependency, match=r"\[analysis\]"):
        Analyzer(AnalysisOptions(backend="librosa"))._backend()


def test_analysis_json_round_trip():
    a = Analyzer(AnalysisOptions(backend="builtin")).analyze_samples(synth(120)[::2], 22050)
    json.dumps(a.model_dump())


@pytest.mark.parametrize("error", [httpx.TooManyRedirects("loop"), httpx.DecodingError("bad gzip"),
                                   httpx.InvalidURL("bad location")])
def test_an_answer_that_cannot_be_followed_is_a_provider_error_and_is_not_retried(tmp_path, error):
    calls = []

    def handler(request):
        calls.append(request)
        raise error

    http = Http(Network(requests_per_second=1000, retries=3), httpx.MockTransport(handler))
    with pytest.raises(ProviderError, match="could not be followed"):
        http.get("https://files.example.test/a")
    with pytest.raises(ProviderError, match="could not be followed"):
        http.download("https://files.example.test/a", tmp_path / "a.mp3")
    assert len(calls) == 2
