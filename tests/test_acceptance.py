"""End-to-end checks against mocked services."""
import json
import re
from xml.etree import ElementTree as ET

import httpx
import pytest
from fastapi.testclient import TestClient

from mixcrate.app import App
from mixcrate.cli import cli
from mixcrate.setlists import parse_profiles
from mixcrate.tagging import read_art, read_tags
from mixcrate.web import create_app

from .conftest import SPECS, encode, synth

PLAYLIST = "https://open.spotify.com/playlist/37i9dQZF1DX0000000000x"


def pull(app, url=PLAYLIST, **kw):
    return app.pipeline.pull(app.registry.resolve(url), **kw)


def audio_in(app):
    return sorted(p for p in app.cfg.library.rglob("*") if p.suffix in {".flac", ".mp3", ".wav"} and ".mixcrate" not in p.parts)


def test_1_profiles_and_spotify_playlist(app):
    app.import_artists(parse_profiles("artists: [{artist_name: Artist One, tags: [warmup]}, {artist_name: Artist Two},"
                                      " {artist_name: Artist Three}]", ".yaml"))
    r = pull(app, tags=app.artist_tags())
    assert r.counts == {"imported": 10}, [x.detail for x in r.results]
    first = app.cfg.library / "Artist One/album/2024 - Artist One Album/01-01 - Artist One - Song Number 1 [FLAC].flac"
    assert first.is_file()
    tags = read_tags(first)
    assert (tags["title"], tags["album"], tags["track"], tags["isrc"]) == ("Song Number 1", "Artist One Album", 1, "USTST2600001")
    assert read_art(first)[:2] == b"\xff\xd8"
    names = {p.name for p in first.parent.iterdir()}
    assert {"cover.jpg", "metadata.json", "analysis.json", "playlist.m3u8"} <= names
    # 5. analysis contents
    data = json.loads((first.parent / "analysis.json").read_text())["tracks"]
    assert len(data) == 4
    a = data[first.name]
    assert a["bpm"] == pytest.approx(120, abs=0.1) and a["camelot"] == "8A" and a["lufs"] < 0 and a["cues"] and "energy" in a
    listing = (app.cfg.library / "playlists/Friday - Warmup.m3u8").read_text()
    refs = [x for x in listing.splitlines() if not x.startswith("#")]
    assert len(refs) == 10 and all((app.cfg.library / "playlists" / x).resolve().is_file() for x in refs)
    assert app.store.search("Song Number 1")[0].intent.tags == ["warmup"]
    for t in app.store.tracks():
        n = int(t.intent.title.split()[-1])
        assert t.analysis.bpm == pytest.approx(SPECS[n - 1][0], abs=0.1), n


def test_2_rerun_sync_and_prune(app, web):
    web.playlist = list(range(1, 9))
    pull(app)
    before = audio_in(app)
    assert pull(app).counts == {"skipped": 8} and audio_in(app) == before
    web.playlist = list(range(2, 11))
    r = pull(app)
    assert r.counts == {"skipped": 7, "imported": 2}
    assert r.added == ["Artist Three - Song Number 9", "Artist One - Song Number 10"]
    assert r.removed == ["Artist One - Song Number 1"] and not r.pruned and len(audio_in(app)) == 10
    r = pull(app, prune=True)
    assert r.pruned == ["Artist One - Song Number 1"] and len(audio_in(app)) == 9
    assert len(list(app.cfg.crate_folders[0].iterdir())) == 10
    assert pull(app).removed == []


def test_2a_a_source_read_in_part_removes_nothing(app, web):
    r = pull(app)
    whole = app.registry.resolve(PLAYLIST)
    part = whole.model_copy(update={"intents": whole.intents[:3], "partial": True})
    r = app.pipeline.pull(part, prune=True)
    assert (r.removed, r.pruned, r.added) == ([], [], []) and len(audio_in(app)) == 10
    assert r.warnings == ["Only part of the source could be read, so nothing was marked as removed."]
    assert len(app.store.collection_tracks(whole.key)) == 10


def test_2b_prune_guards(app, web):
    web.playlist = [1, 2]
    pull(app)
    pull(app, "https://open.spotify.com/playlist/other000000000000000")
    web.playlist = [2]
    r = pull(app, prune=True)
    assert not r.pruned and "another playlist" in r.warnings[0] and len(audio_in(app)) == 2
    web.playlist = []
    r = pull(app, prune=True)
    assert not r.pruned and r.warnings and len(audio_in(app)) == 2


def test_dry_run_changes_nothing(app):
    r = pull(app, dry_run=True)
    assert r.counts == {"would_import": 10} and not audio_in(app) and not app.store.tracks()


def test_deleted_file_is_added_again(app, web):
    web.playlist = [1]
    pull(app)
    audio_in(app)[0].unlink()
    assert pull(app).counts == {"imported": 1}


def test_mp3_320(app, web):
    web.playlist = [1, 6]
    app.cfg.quality = "mp3-320"
    pull(app)
    assert [re.search(r"\[(.*)\]", p.name)[1] for p in audio_in(app)] == ["MP3 320", "MP3 192"]


def sc_track(n, **kw):
    return {"kind": "track", "urn": f"soundcloud:tracks:{n}", "title": f"Cloud {n}", "duration": 48000,
            "permalink_url": f"https://soundcloud.com/dj/cloud-{n}", "user": {"username": "DJ Test"},
            "created_at": "2025/03/01 00:00:00 +0000", "downloadable": False, **kw}


def test_3_soundcloud_user(app, web, tmp_path):
    body = encode(synth(118), tmp_path / "c.wav").read_bytes()
    web.add(r"secure\.soundcloud\.com/oauth/token", {"access_token": "sc", "expires_in": 3600})
    web.add(r"/resolve", {"kind": "user", "urn": "soundcloud:users:1", "username": "DJ Test"})
    web.add(r"/users/.*/tracks", {"collection": [
        sc_track(1, downloadable=True, download_url="https://api.soundcloud.com/tracks/1/download"),
        sc_track(2)], "next_href": None})
    web.add(r"/tracks/1/download", lambda r: httpx.Response(302, headers={"location": "https://cdn.test/f?sig=1"}))
    web.add(r"cdn\.test", body)
    r = pull(app, "https://soundcloud.com/dj")
    assert [x.status for x in r.results] == ["downloaded", "missing"]
    assert audio_in(app)[0].name == "DJ Test - Cloud 1 [WAV].wav"
    assert "authorization" not in next(c for c in web.calls if c.url.host == "cdn.test").headers
    assert "download_url" not in (audio_in(app)[0].parent / "metadata.json").read_text()
    pull(app, "https://soundcloud.com/dj")
    assert web.count("cdn.test") == 1


def test_3b_youtube_playlist(app, web):
    web.add(r"youtube/v3/playlists", {"items": [{"snippet": {"title": "Mix"}}]})
    web.add(r"youtube/v3/playlistItems", {"items": [{"contentDetails": {"videoId": f"v{n}"}} for n in (1, 2)]})
    web.add(r"youtube/v3/videos", {"items": [
        {"id": f"v{n}", "snippet": {"title": f"{a} - Song Number {n} (Official Audio)", "channelTitle": "C",
                                    "publishedAt": "2024-01-01T00:00:00Z", "thumbnails": {}},
         "contentDetails": {"duration": "PT48S"}} for n, a in ((1, "Artist One"), (2, "Artist Two"))]})
    r = pull(app, "https://www.youtube.com/playlist?list=PLabc")
    assert r.counts == {"imported": 2}
    # The same recordings arriving from Spotify are recognised.
    web.playlist = [1, 2]
    assert pull(app).counts == {"duplicate": 2} and len(audio_in(app)) == 2


def test_3c_internet_archive(app, web, tmp_path):
    body = encode(synth(110), tmp_path / "a.flac").read_bytes()
    web.add(r"archive\.org/metadata/demo", {"metadata": {"title": "Net Release", "creator": "Net Artist", "date": "2009"},
            "files": [{"name": "a.flac", "source": "original", "title": "Tune", "track": "1", "length": "0:52", "size": "900"},
                      {"name": "a.mp3", "source": "derivative", "original": "a.flac", "length": "52", "size": "100"}]})
    web.add(r"archive\.org/download/demo/a\.flac", body)
    web.add(r"services/img", lambda r: httpx.Response(404))
    r = pull(app, "https://archive.org/details/demo")
    assert r.counts == {"downloaded": 1}
    assert audio_in(app)[0].relative_to(app.cfg.library).as_posix() == \
        "Net Artist/single/2009 - Net Release/01-01 - Net Artist - Tune [FLAC].flac"


def test_3d_page_and_feed(app, web):
    web.add(r"label\.test/free", lambda r: httpx.Response(200, headers={"content-type": "text/html"}, text=(
        "<title>Free</title><a href='/a/X%20-%20Y.mp3'>x</a><a href='/about'>n</a>")))
    # A page URL is crawled, so the link to /about is fetched too.
    web.add(r"label\.test/about", lambda r: httpx.Response(200, headers={"content-type": "text/html"},
                                                            text="<title>About</title>"))
    r = app.registry.resolve("https://label.test/free")
    assert [i.label for i in r.intents] == ["X - Y"]
    web.add(r"label\.test/rss", lambda r: httpx.Response(200, headers={"content-type": "application/rss+xml"}, text=(
        "<rss><channel><title>Show</title><item><title>Ep 1</title><pubDate>Tue, 03 Jun 2025 10:00:00 GMT</pubDate>"
        "<enclosure url='https://label.test/1.mp3'/></item></channel></rss>")))
    [i] = app.registry.resolve("https://label.test/rss").intents
    assert (i.primary_artist, i.title, i.release_date) == ("Show", "Ep 1", "2025-06-03")


def test_4_plan_and_exports(app, tmp_path):
    pull(app)
    p = app.plan(PLAYLIST, "rising")
    assert len(p.steps) == 10 and not p.skipped
    assert "BPM" in p.steps[1].rationale and "energy" in p.steps[1].rationale and " key" in p.steps[1].rationale
    e = [s.track.analysis.energy for s in p.steps]
    assert sum(e[5:]) > sum(e[:5])
    root = ET.parse(app.export(p, tmp_path / "set.xml")).getroot()
    assert root.find("COLLECTION").get("Entries") == "10"
    assert root.find("COLLECTION/TRACK").get("Location").startswith("file://localhost/")
    m3u = app.export(p, tmp_path / "set.m3u8")
    assert len(app.plan(str(m3u), "peak").steps) == 10


def test_4b_reference_mix(app, tmp_path):
    pull(app)
    mix = encode(synth(124, 0, True, bars=48), tmp_path / "mix.wav")
    p = app.plan(reference=mix)
    assert abs(p.steps[0].track.analysis.bpm - 124) < 3 and "Reference at 0:00" in p.steps[0].rationale


def test_analyze_uses_cache(app, web):
    folder = app.cfg.crate_folders[0]
    assert app.pipeline.analyze_folder(folder).counts == {"analyzed": 10}
    assert app.pipeline.analyze_folder(folder).counts == {"cached": 10}
    assert (folder / "analysis.json").is_file() and not (folder / "playlist.m3u8").exists()


def test_6_missing_ffmpeg_from_cli(tmp_path, monkeypatch, capsys):
    from mixcrate.cli import main
    (tmp_path / "c.yaml").write_text(f"library_path: {tmp_path}/lib\n")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("sys.argv", ["mixcrate", "-c", str(tmp_path / "c.yaml"), "analyze", str(tmp_path), "--json"])
    with pytest.raises(SystemExit) as e:
        main()
    assert e.value.code == 2 and "brew install ffmpeg" in json.loads(capsys.readouterr().out)["hint"]


def test_cli_json(app, monkeypatch, cfg, web):
    from typer.testing import CliRunner
    monkeypatch.setattr("mixcrate.cli.load_config", lambda p: cfg)
    monkeypatch.setattr("mixcrate.cli.App", lambda c: App(c, transport=httpx.MockTransport(web)))
    web.playlist = [1, 2, 3]
    run = lambda *a: CliRunner().invoke(cli, list(a), catch_exceptions=False)
    r = run("pull", "playlist", PLAYLIST, "--json")
    assert r.exit_code == 0 and json.loads(r.stdout)[0]["counts"] == {"imported": 3}
    r = run("library", "search", "--bpm-min", "121", "--json")
    assert len(json.loads(r.stdout)) == 2
    assert len(json.loads(run("plan", "--json").stdout)["steps"]) == 3


def test_web_ui(app, web, tmp_path):
    import time
    web.playlist = [1, 2]
    c = TestClient(create_app(app))
    assert "MixCrate" in c.get("/").text
    assert [i["status"] for i in c.post("/api/preview", json={"url": PLAYLIST}).json()["items"]] == ["owned"] * 2
    incoming = tmp_path / "web-import"
    incoming.mkdir()
    for f in (tmp_path / "crate").glob("*.*"):
        copy = incoming / f.name
        copy.write_bytes(f.read_bytes())
        app.pipeline.add_file(copy)
    job = c.post("/api/jobs", json={"url": PLAYLIST}).json()["id"]
    for _ in range(300):
        s = c.get(f"/api/jobs/{job}").json()
        if s["state"] != "running":
            break
        time.sleep(0.1)
    assert s["state"] == "done" and s["report"]["counts"] == {"duplicate": 2}
    assert len(c.get("/api/library", params={"q": "number", "bpm_min": 121}).json()) >= 1
    assert len(c.post("/api/plan", json={"curve": "wave", "playlist": PLAYLIST}).json()["steps"]) == 2
    up = c.post("/api/profiles", files={"file": ("p.csv", b"artist_name\nZed\n")})
    assert up.json()[0]["artist_name"] == "Zed"
    assert c.get("/api/library", headers={"origin": "https://evil.test"}).status_code == 403
    assert c.get("/api/library", headers={"host": "evil.test"}).status_code == 403
    assert c.post("/api/preview", json={"url": "https://youtu.be/"}).status_code == 400
