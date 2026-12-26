import http.client
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from mixcrate import crate as crate_module
from mixcrate import desktop
from mixcrate.config import load_config, save_setting
from mixcrate.errors import ConfigError
from mixcrate.models import TrackIntent
from mixcrate.providers.base import AUDIO_EXTS
from mixcrate.tagging import write_tags
from mixcrate.web import create_app

PLAYLIST = "https://open.spotify.com/playlist/37i9dQZF1DXabcdefghij"


@pytest.fixture
def config_file(tmp_path):
    p = tmp_path / "mixcrate.yaml"
    p.write_text("# my settings\nlibrary_path: ./old   # here\nquality: best\n")
    return p


@pytest.fixture
def client(app, config_file):
    return TestClient(create_app(app, config_file))


def finish(client, job):
    for _ in range(300):
        s = client.get(f"/api/jobs/{job}").json()
        if s["state"] != "running":
            return s
        time.sleep(0.05)
    raise AssertionError("job never finished")


@pytest.fixture
def song(tmp_path):
    return sorted(p for p in (tmp_path / "crate").iterdir() if p.is_file())[0]


def test_the_page_and_its_files_are_served(client):
    page = client.get("/")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert 'href="/ui/app.css"' in page.text and 'src="/ui/app.js"' in page.text
    for name, kind in (("app.css", "text/css"), ("app.js", "javascript")):
        got = client.get(f"/ui/{name}")
        assert got.status_code == 200 and kind in got.headers["content-type"]
        assert got.headers["cache-control"] == "no-cache" and len(got.content) > 1000


def test_only_the_pages_own_files_are_served(client):
    assert client.get("/ui/index.html").status_code == 404
    assert client.get("/ui/..%2Fweb.py").status_code == 404
    assert client.get("/ui/app.js.map").status_code == 404


def test_songs_already_on_the_device_are_skipped(client, web, tmp_path):
    web.playlist = [1, 2]
    items = client.post("/api/preview", json={"url": PLAYLIST}).json()["items"]
    assert {i["status"] for i in items} == {"owned"} and items[0]["detail"].startswith(str(tmp_path / "crate"))
    done = finish(client, client.post("/api/jobs", json={"url": PLAYLIST}).json()["id"])
    assert done["report"]["counts"] == {"owned": 2} and client.get("/api/library").json() == []


def test_a_direct_link_is_not_downloaded_twice(client, app, web, song):
    owned = app.pipeline.crate.scan()[0].intent
    name = f"{owned.primary_artist} - {owned.title}.mp3".replace(" ", "%20")
    web.add(r"files\.test/", lambda r: httpx.Response(200, content=song.read_bytes(), headers={"content-type": "audio/mpeg"}))
    [item] = client.post("/api/preview", json={"url": f"https://files.test/{name}"}).json()["items"]
    assert item["status"] == "owned"


def test_checked_folders_can_be_changed(client, web, config_file, tmp_path):
    web.playlist = [1]
    def status():
        return client.post("/api/preview", json={"url": PLAYLIST}).json()["items"][0]["status"]
    [crate] = client.get("/api/setup").json()["checks"]
    assert client.post("/api/check-folders/remove", json={"path": crate}).json()["checks"] == []
    assert load_config(config_file).crate_folders == [] and status() == "missing"
    assert client.post("/api/check-folders", json={"path": str(tmp_path / "crate")}).json()["checks"] == [crate]
    assert client.post("/api/check-folders", json={"path": str(tmp_path / "crate")}).json()["checks"] == [crate]
    assert load_config(config_file).crate_folders == [tmp_path / "crate"] and status() == "owned"
    assert client.post("/api/check-folders", json={"path": str(tmp_path / "gone")}).status_code == 400


def test_saving_into_a_checked_folder_still_finds_its_songs(client, web, tmp_path):
    web.playlist = [1]
    assert client.post("/api/library-folder", json={"path": str(tmp_path / "crate")}).status_code == 200
    assert client.post("/api/preview", json={"url": PLAYLIST}).json()["items"][0]["status"] == "owned"


def test_code_folders_are_not_searched(tmp_path):
    for d in ("Songs", "app/node_modules/x"):
        (tmp_path / "d" / d).mkdir(parents=True)
        (tmp_path / "d" / d / "a.mp3").touch()
    assert [p.parent.name for p in crate_module.audio_files(tmp_path / "d")] == ["Songs"]


def test_files_kept_in_icloud_are_not_opened(app, monkeypatch):
    monkeypatch.setattr(crate_module, "IN_CLOUD", 1)
    monkeypatch.setattr(crate_module.Path, "stat", lambda p, **k: SimpleNamespace(st_flags=1, st_mtime_ns=1, st_size=1))
    monkeypatch.setattr(crate_module, "read_tags", lambda p: pytest.fail("opened a file kept in iCloud"))
    monkeypatch.setattr(crate_module.Path, "is_dir", lambda p: True)
    assert app.pipeline.crate.scan()


def test_library_files_can_be_downloaded(client, app, song, tmp_path):
    src = tmp_path / "added.mp3"
    src.write_bytes(song.read_bytes())
    r = app.pipeline.add_file(src)
    path = Path(r.path)
    assert r.status == "imported" and path.is_relative_to(app.cfg.library) and path.is_file()
    [track] = client.get("/api/library").json()
    assert track["bpm"]
    got = client.get(f"/api/tracks/{track['id']}/file")
    assert got.content == path.read_bytes() and "attachment" in got.headers["content-disposition"]
    assert client.get("/api/tracks/999/file").status_code == 404
    duplicate = tmp_path / "other name.mp3"
    duplicate.write_bytes(song.read_bytes())
    assert app.pipeline.add_file(duplicate).status == "duplicate"


def test_library_files_fill_in_a_playlist(client, app, web, tmp_path):
    web.playlist = [1, 2]
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    for p in (tmp_path / "crate").iterdir():
        if p.is_file():
            copy = incoming / p.name
            copy.write_bytes(p.read_bytes())
            app.pipeline.add_file(copy)
    items = client.post("/api/preview", json={"url": PLAYLIST}).json()["items"]
    assert {i["status"] for i in items} == {"duplicate"}


def test_add_file_name_fills_in_for_missing_tags(client, app, song, tmp_path):
    bare = tmp_path / "Some One - A Tune.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-i", song, "-map", "0:a", "-map_metadata", "-1", bare], check=True)
    app.pipeline.add_file(bare)
    [track] = client.get("/api/library").json()
    assert (track["artist"], track["title"]) == ("Some One", "A Tune")


def test_audio_uploading_is_not_part_of_the_web_ui(client):
    page = client.get("/").text
    script = client.get("/ui/app.js").text
    assert 'id="pick"' not in page and 'id="files"' not in page and 'id="sent"' not in page
    assert 'id="profiles"' in page and "/api/upload" not in script and "drawUps" not in script
    assert client.post("/api/upload", files={"file": ("x.mp3", b"ID3")}).status_code == 404


def test_preview_describes_each_track(client, web):
    web.playlist = [1, 2]
    p = client.post("/api/preview", json={"url": PLAYLIST}).json()
    assert (p["title"], p["kind"], p["key"]) == ("Friday / Warmup", "playlist", "spotify:playlist:37i9dQZF1DXabcdefghij")
    assert p["artwork"] == "https://img.test/c.jpg" and p["warnings"] == []
    first = p["items"][0]
    assert (first["title"], first["artist"], first["duration"]) == ("Song Number 1", "Artist One", 48)


def test_job_items_line_up_with_the_preview(client, web):
    web.playlist = [1]
    keys = [i["key"] for i in client.post("/api/preview", json={"url": PLAYLIST}).json()["items"]]
    done = finish(client, client.post("/api/jobs", json={"url": PLAYLIST}).json()["id"])
    assert [i["key"] for i in done["items"]] == keys and done["queued"] is False


def test_failed_job_keeps_the_hint_apart(client):
    done = finish(client, client.post("/api/jobs", json={"url": "https://www.youtube.com/nothing"}).json()["id"])
    assert done["state"] == "failed" and "->" not in done["error"] and done["hint"]


def test_library_folder_is_used_and_remembered(client, config_file, tmp_path):
    new = tmp_path / "My: Music"
    r = client.post("/api/library-folder", json={"path": str(new)}).json()
    assert r["library"].endswith("My: Music")
    text = config_file.read_text()
    assert text.startswith("# my settings\n") and "quality: best" in text
    assert load_config(config_file).library == new.resolve()


def test_folder_dialog(client, config_file, tmp_path, monkeypatch):
    before = config_file.read_text()
    monkeypatch.setattr(desktop, "pick_folder", lambda start, prompt: None)
    assert client.post("/api/library-folder", json={}).json()["cancelled"] and config_file.read_text() == before
    monkeypatch.setattr(desktop, "pick_folder", lambda start, prompt: tmp_path / "picked")
    assert client.post("/api/library-folder", json={}).json()["library"].endswith("picked")


def test_bad_folders_change_nothing(client, config_file, tmp_path):
    before = config_file.read_text()
    (tmp_path / "file").write_text("")
    for path in ("relative/folder", str(tmp_path / "file" / "sub")):
        assert client.post("/api/library-folder", json={"path": path}).status_code == 400
    assert config_file.read_text() == before


def test_reveal_stays_inside_the_library(client, app, monkeypatch, tmp_path):
    shown = []
    monkeypatch.setattr(desktop, "reveal", shown.append)
    assert client.post("/api/reveal", json={}).status_code == 200 and shown == [app.cfg.library]
    for path in (str(tmp_path / "mixcrate.yaml"), str(app.cfg.library / ".." / "mixcrate.yaml")):
        assert client.post("/api/reveal", json={"path": path}).status_code == 400
    assert len(shown) == 1


def test_save_setting_creates_the_file(tmp_path):
    p = tmp_path / "new" / "config.yaml"
    save_setting(p, "library_path", "/a b")
    assert load_config(p).library_path == Path("/a b")


@pytest.mark.parametrize("text", [
    "library_path:\n  ./old\nquality: best # keep\n", "library_path: >-\n  ./old\n\n# keep\nquality: best\n",
    "{library_path: ./old, quality: best} # keep", "---\nquality: best # keep\n", "\ufeffquality: best # keep",
    '"library_path" : ./old\nquality: best # keep\n'])
def test_save_setting_keeps_unusual_yaml_loadable(tmp_path, text):
    p = tmp_path / "c.yaml"
    p.write_text(text)
    save_setting(p, "library_path", "/new")
    cfg = load_config(p)
    assert cfg.library_path == Path("/new") and cfg.quality == "best" and "# keep" in p.read_text()


def test_save_setting_replaces_a_list(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("crate_folders:\n- ~/a\n- ~/b\n\n# keep\nquality: best\n")
    save_setting(p, "crate_folders", ["/x", "/y"])
    assert load_config(p).crate_folders == [Path("/x"), Path("/y")] and "\n\n# keep\nquality" in p.read_text()


def test_save_setting_refuses_what_would_not_read_back(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("quality: best\n")
    with pytest.raises(ConfigError):
        save_setting(p, "library_path", "/a/${NOPE}")
    assert p.read_text() == "quality: best\n"


def test_folder_still_changes_when_it_cannot_be_remembered(app, tmp_path):
    (tmp_path / "blocker").write_text("")
    c = TestClient(create_app(app, tmp_path / "blocker" / "config.yaml"))
    r = c.post("/api/library-folder", json={"path": str(tmp_path / "new")})
    assert r.status_code == 200 and "could not be remembered" in r.json()["note"]


def test_artists_follow_the_library(client, tmp_path):
    client.post("/api/profiles", files={"file": ("p.csv", b"artist_name,tags\nZed,house\n")})
    before = client.get("/api/artists").json()
    client.post("/api/library-folder", json={"path": str(tmp_path / "new")})
    assert before and client.get("/api/artists").json() == before


def test_odd_input_gets_a_message(client):
    for url, body in (("/api/preview", {"url": "https://[bad"}), ("/api/reveal", {"path": "a\0b"}),
                      ("/api/library-folder", {"path": "~nosuchuser/M"}), ("/api/library-folder", {"path": "/a\0b"})):
        r = client.post(url, json=body)
        assert r.status_code == 400 and r.json()["error"]


def test_stopping_a_job(client, app, web, monkeypatch):
    app.pipeline.skip_owned = False  # gives the job files to work with
    gate, real = threading.Event(), app.pipeline._one
    monkeypatch.setattr(app.pipeline, "_one", lambda *a: gate.wait(10) and real(*a))
    first = client.post("/api/jobs", json={"url": PLAYLIST}).json()["id"]
    while not client.get(f"/api/jobs/{first}").json()["items"]:
        time.sleep(0.01)
    second = client.post("/api/jobs", json={"url": PLAYLIST}).json()["id"]
    assert client.post(f"/api/jobs/{second}/stop").json()["state"] == "stopped"
    client.post(f"/api/jobs/{first}/stop")
    gate.set()
    done = finish(client, first)
    assert done["state"] == "stopped" and 0 < len(client.get("/api/library").json()) < 10
    assert all(i["status"] != "working" for i in done["items"])


def test_port_scan_survives_other_services(monkeypatch):
    def reply(*a, **k):
        raise http.client.BadStatusLine("SSH-2.0")
    monkeypatch.setattr("urllib.request.urlopen", reply)
    assert desktop._is_mixcrate(9000) is False


def test_find_port(monkeypatch):
    monkeypatch.setattr(desktop, "_free", lambda p: p > 9001)
    monkeypatch.setattr(desktop, "_is_mixcrate", lambda p: False)
    assert desktop.find_port(9000) == (9002, False)
    monkeypatch.setattr(desktop, "_is_mixcrate", lambda p: p == 9001)
    assert desktop.find_port(9000) == (9001, True)


def test_setup_names_the_home_folder_so_paths_can_be_shown_short(client):
    assert client.get("/api/setup").json()["home"] == str(Path.home())


# the library, the player and sets

@pytest.fixture
def crate(client, app):
    """A library of ten analyzed tracks."""
    # added one by one, the way downloads are
    for p in sorted(x for x in app.cfg.crate_folders[0].iterdir() if x.suffix.lstrip(".") in AUDIO_EXTS):
        app.pipeline.add_file(p)
    return client.get("/api/library").json()


def test_the_player_gets_audio_it_can_seek_in(client, crate):
    r = client.get(f"/api/tracks/{crate[0]['id']}/audio", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.content) == 100 and r.headers["content-type"].startswith("audio/")
    assert "attachment" not in r.headers.get("content-disposition", "")
    assert client.get("/api/tracks/999999/audio").status_code == 404


def test_covers(client, app, crate, jpeg):
    track = app.store.by_id(crate[0]["id"])
    write_tags(Path(track.path), track.intent, art=jpeg)
    r = client.get(f"/api/tracks/{track.id}/cover")
    assert r.content == jpeg and r.headers["content-type"] == "image/jpeg"
    write_tags(Path(track.path), track.intent, art=b"<svg onload=x>")
    assert client.get(f"/api/tracks/{track.id}/cover").status_code == 204
    Path(track.path).unlink()
    assert client.get(f"/api/tracks/{track.id}/cover").status_code == 204


def test_a_plan_can_be_rearranged_and_saved(client, app, crate):
    plan = client.post("/api/plan", json={"curve": "rising"}).json()
    order = [s["id"] for s in plan["steps"]]
    assert len(plan["grades"]) == len(order) and all(len(row) == len(order) for row in plan["grades"])
    back = client.post("/api/plan/check", json={"ids": [*order[::-1], 999999]}).json()
    assert [s["id"] for s in back["steps"]] == order[::-1] and "1 track is not in the library" in back["message"]
    first = client.post("/api/plan/save", json={"name": "../Friday: late", "ids": order}).json()["path"]
    assert Path(first).parent == app.cfg.library / "playlists" / "sets" and "Friday" in Path(first).name
    lines = [x for x in Path(first).read_text().splitlines() if not x.startswith("#")]
    assert [(Path(first).parent / x).resolve() for x in lines] == [Path(s["path"]).resolve() for s in plan["steps"]]
    second = client.post("/api/plan/save", json={"name": "../Friday: late", "ids": order}).json()["path"]
    assert second != first and Path(first).is_file()  # another set with the same name is kept
    again = client.post("/api/plan/save", json={"name": "../Friday: late", "ids": order[:2], "replace": first}).json()
    assert again["path"] == first and len(Path(first).read_text().splitlines()) < 10
    assert client.post("/api/plan/save", json={"name": "x", "ids": []}).status_code == 400


def test_planners(client, app, monkeypatch):
    monkeypatch.setattr(app.advisor, "choices", lambda: [{"id": "mixcrate", "name": "MixCrate", "where": "built in"}])
    assert client.get("/api/planners").json()[0]["id"] == "mixcrate"
    assert client.post("/api/plan", json={"planner": "nope"}).status_code == 400


def test_the_folder_layout_can_be_changed_and_applied(client, app, config_file, crate):
    before = client.get("/api/setup").json()
    assert before["layout"] == "artist" and [x["id"] for x in before["layouts"]] == [
        "playlist", "artist", "genre", "tempo", "key", "month", "flat", "custom"]
    r = client.post("/api/layout", json={"layout": "flat"}).json()
    assert r["layout"] == "flat" and r["tracks"] == len(crate)
    assert client.get("/api/library").json()[0]["path"] == crate[0]["path"]  # nothing moves until asked
    job = finish(client, client.post("/api/arrange").json()["id"])
    assert job["state"] == "done" and job["report"]["counts"] == {"moved": len(crate)}
    assert all(Path(t["path"]).parent == app.cfg.library for t in client.get("/api/library").json())
    assert client.post("/api/layout", json={"layout": "nope"}).status_code == 400


def test_a_folder_structure_of_your_own(client, app, config_file):
    ask = lambda **kw: client.post("/api/layout/preview", json=kw)
    shown = ask(folder="{playlist}/{camelot}", file="{bpm:03d} {title}").json()["example"]
    assert shown == ["Friday Warmup/8A/124 Night Bus.mp3", "Friday Warmup/9A/131 Glasshouse.mp3",
                     "Late Room/9A/126 Slow Orbit.mp3", "Late Room/4B/128 Tidewater.mp3"]
    assert ask(folder="", file="{title}").json()["example"][0] == "Night Bus.mp3"
    for bad in ({"folder": "{nope}"}, {"folder": "../out"}, {"folder": "{"}, {"file": "{title:02d}"}, {"file": "{title.x}"},
                {"file": "{0}"}, {"file": "{title!r:>9999999999}"}):
        r = ask(**bad)
        assert r.status_code == 400 and r.json()["error"], bad
    r = client.post("/api/layout", json={"layout": "custom", "folder": "", "file": "{title}", "extras": False}).json()
    assert r["layout"] == "custom" and r["note"] is None
    kept = load_config(config_file)
    assert kept.layout == "custom" and kept.naming.folder == "." and kept.naming.file == "{title}" and not kept.naming.extras
    assert client.post("/api/layout", json={"layout": "artist"}).json()["layouts"][-1]["file"] == "{title}"  # still there


def test_missing_songs_are_listed(client, app):
    app.store.update_collection("demo:list", "Friday Warmup", "", [intent := TrackIntent(
        source_platform="demo", platform_id="1", title="Song One", primary_artist="Artist One", all_artists=["Artist One"])])
    [only] = client.get("/api/missing").json()
    assert only["label"] == intent.label and only["status"] == "unknown" and only["lists"][0]["title"] == "Friday Warmup"
