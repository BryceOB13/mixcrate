"""Folder layouts: by playlist, by artist, by tempo, or one folder."""
import csv
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from mixcrate.app import App
from mixcrate.config import Config, load_config, save_setting
from mixcrate.layouts import READY, chosen
from mixcrate.models import Origin, Resolved, TrackIntent
from mixcrate.origins import CATALOG
from mixcrate.providers.base import AUDIO_EXTS


@pytest.fixture
def make(cfg, web):
    """Open the same library in a layout."""
    opened = []

    def build(layout=None, **settings):
        a = App(cfg.model_copy(update={"layout": layout, **settings}), transport=httpx.MockTransport(web), download=False)
        a.http.sleep = lambda s: None
        opened.append(a)
        return a
    yield build
    for a in opened:
        a.close()


def rows(cfg):
    """Ten songs from the crate folder, as a playlist names them."""
    from mixcrate.crate import intent_from_file
    from mixcrate.tagging import read_tags
    found = []
    for n, p in enumerate(sorted(x for x in cfg.crate_folders[0].iterdir() if x.suffix.lstrip(".") in AUDIO_EXTS)):
        i = intent_from_file(p, read_tags(p))
        found.append(TrackIntent(source_platform="test", platform_id=str(n), title=i.title, primary_artist=i.primary_artist,
                                 all_artists=[i.primary_artist], duration=i.duration, isrc=i.isrc))
    return found


def pull(app, title, intents, kind="playlist", **kw):
    return app.pipeline.pull(Resolved(kind=kind, key=f"test:{title}", title=title, intents=intents), **kw)


def tree(cfg):
    """Every visible file in the library, by its path."""
    return sorted(p.relative_to(cfg.library).as_posix() for p in cfg.library.rglob("*")
                  if p.is_file() and ".mixcrate" not in p.parts and p.name != CATALOG)


def songs_in(cfg, folder):
    return [p for p in (cfg.library / folder).iterdir() if p.is_file() and p.name != CATALOG]


def test_a_playlist_gets_a_folder_with_only_music_in_it(make, cfg):
    app, songs = make("playlist"), rows(cfg)
    report = pull(app, "Friday / Warmup", songs)
    folder = cfg.library / "Friday - Warmup"
    assert report.folder == str(folder) and len(songs_in(cfg, folder.name)) == len(songs)
    assert all(p.suffix.lstrip(".") in AUDIO_EXTS for p in folder.iterdir())
    assert (folder / f"{songs[0].primary_artist} - {songs[0].title}.mp3").is_file() or any(
        p.stem == f"{songs[0].primary_artist} - {songs[0].title}" for p in folder.iterdir())
    assert [x for x in tree(cfg) if not x.startswith("Friday - Warmup/")] == ["playlists/Friday - Warmup.m3u8"]


def test_a_song_in_two_playlists_is_in_both_folders_and_takes_its_space_once(make, cfg):
    app, songs = make("playlist"), rows(cfg)
    pull(app, "One", songs[:4])
    pull(app, "Two", songs[2:6])
    assert len(songs_in(cfg, "One")) == len(songs_in(cfg, "Two")) == 4
    assert len(app.store.tracks()) == 6
    one = {p.name: p for p in songs_in(cfg, "One")}
    shared = [p for p in songs_in(cfg, "Two") if p.name in one]
    assert len(shared) == 2 and all(p.samefile(one[p.name]) for p in shared)
    before = tree(cfg)
    pull(app, "Two", songs[2:6])  # again: nothing is added
    assert tree(cfg) == before
    assert app.pipeline.analyze_folder(cfg.library).counts == {"cached": 6}  # the repeats are not new tracks


def test_a_disk_without_links_gets_copies(make, cfg, monkeypatch):
    def no_links(*_):
        raise OSError("not supported")
    monkeypatch.setattr("mixcrate.pipeline.os.link", no_links)
    app, songs = make("playlist"), rows(cfg)
    pull(app, "One", songs[:3])
    pull(app, "Two", songs[:3])
    pull(app, "Two", songs[:3])
    assert len(songs_in(cfg, "Two")) == 3


def test_deleting_one_folder_leaves_the_song_in_the_other(make, cfg):
    app, songs = make("playlist"), rows(cfg)
    pull(app, "One", songs[:3])
    pull(app, "Two", songs[:3])
    for p in songs_in(cfg, "One"):
        p.unlink()
    assert {r.status for r in pull(app, "Two", songs[:3]).results} == {"skipped"}
    assert all(Path(t.path).parent.name == "Two" and Path(t.path).is_file() for t in app.store.tracks())


def test_a_track_taken_off_one_playlist_leaves_only_that_folder(make, cfg):
    app, songs = make("playlist"), rows(cfg)
    pull(app, "One", songs[:3])
    pull(app, "Two", songs[:3])
    pull(app, "One", songs[1:3], prune=True)
    assert len(songs_in(cfg, "One")) == 2 and len(songs_in(cfg, "Two")) == 3
    pull(app, "Two", songs[1:3], prune=True)
    assert len(songs_in(cfg, "Two")) == 2 and len(app.store.tracks()) == 2


def test_songs_already_on_the_computer_are_linked_in_and_left_alone(make, cfg):
    app, songs = make("playlist"), rows(cfg)
    app.pipeline.skip_owned = True
    crate = {p.name: p.read_bytes() for p in cfg.crate_folders[0].iterdir()}
    report = pull(app, "Mine", songs[:3])
    assert report.counts == {"owned": 3} and len(songs_in(cfg, "Mine")) == 3
    assert all(p.stat().st_nlink == 2 for p in songs_in(cfg, "Mine"))
    assert {p.name: p.read_bytes() for p in cfg.crate_folders[0].iterdir()} == crate
    pull(app, "Mine", songs[:3])
    assert len(songs_in(cfg, "Mine")) == 3


def test_lists_that_share_a_title_do_not_share_a_folder(make, cfg):
    app, songs = make("playlist"), rows(cfg)
    a = app.pipeline.pull(Resolved(kind="playlist", key="a", title="Favorites", intents=songs[:2]))
    b = app.pipeline.pull(Resolved(kind="playlist", key="b", title="favorites", intents=songs[2:4]))
    c = app.pipeline.pull(Resolved(kind="playlist", key="c", title="Singles", intents=songs[4:5]))
    assert len({a.folder.casefold(), b.folder.casefold(), c.folder.casefold(), str(cfg.library / "Singles").casefold()}) == 4
    renamed = app.pipeline.pull(Resolved(kind="playlist", key="a", title="New name", intents=songs[:2]))
    assert renamed.folder == a.folder  # a list keeps its folder


def test_albums_carry_their_artist_and_single_tracks_go_together(make, cfg):
    app, songs = make("playlist"), rows(cfg)
    album = pull(app, "Debut", songs[:2], kind="album")
    assert Path(album.folder).name == f"{songs[0].primary_artist} - Debut"
    assert pull(app, songs[3].title, songs[3:4], kind="track").folder is None
    assert len(songs_in(cfg, "Singles")) == 1


def test_tempo_and_flat(make, cfg):
    songs = rows(cfg)
    app = make("tempo")
    pull(app, "One", songs[:3])
    for t in app.store.tracks():
        low = int(Path(t.path).parent.name.split("-")[0])
        assert low <= round(t.analysis.bpm) <= low + 9
        assert Path(t.path).name.startswith(f"{round(t.analysis.bpm):03d} {t.analysis.camelot} - ")
    make("flat").pipeline.arrange()
    assert len(songs_in(cfg, ".")) == 3


@pytest.mark.parametrize("start", ["artist", "playlist", "flat"])
@pytest.mark.parametrize("to", READY)
def test_the_library_moves_between_layouts_without_losing_anything(make, cfg, start, to):
    songs = rows(cfg)[:5]
    app = make(start, analysis=cfg.analysis)
    pull(app, "One", songs[:3])
    pull(app, "Two", songs[2:5])
    saved = app.save_set("Late", [t.id for t in app.store.tracks()])
    sound = {t.id: Path(t.path).read_bytes() for t in app.store.tracks()}
    first = tree(cfg)
    other = make(to)
    preview = other.pipeline.arrange(dry_run=True)
    assert tree(cfg) == first
    report = other.pipeline.arrange()
    assert report.counts == preview.counts and "failed" not in report.counts
    assert {t.id: Path(t.path).read_bytes() for t in other.store.tracks()} == sound
    if to == "playlist":
        assert len(songs_in(cfg, "One")) == len(songs_in(cfg, "Two")) == 3
    if to != "artist":
        assert not [x for x in tree(cfg) if x.endswith((".json", ".jpg", ".lrc"))]
    for playlist in [saved, *(cfg.library / "playlists").glob("*.m3u8")]:
        refs = [x for x in playlist.read_text().splitlines() if not x.startswith("#")]
        assert refs and all((playlist.parent / x).is_file() for x in refs)
    assert not [d for d in cfg.library.rglob("*") if d.is_dir() and ".mixcrate" not in d.parts and not any(d.iterdir())]
    again = tree(cfg)
    assert set(other.pipeline.arrange().counts) == {"skipped"} and tree(cfg) == again
    make(start).pipeline.arrange()
    assert tree(cfg) == first


def test_files_someone_else_put_there_stay(make, cfg):
    app = make("artist")
    pull(app, "One", rows(cfg)[:1])
    folder = Path(app.store.tracks()[0].path).parent
    (folder / "my notes.txt").write_text("keep")
    (cfg.library / "metadata.json").write_text('{"mine": 1}')
    make("flat").pipeline.arrange()
    assert (folder / "my notes.txt").read_text() == "keep" and (cfg.library / "metadata.json").read_text() == '{"mine": 1}'


def test_two_songs_with_one_name_keep_their_own_files(make, cfg):
    app, songs = make("artist"), rows(cfg)[:2]
    same = [s.model_copy(update={"album": f"Album {n}"}) for n, s in enumerate(songs)]
    pull(app, "One", same)
    for t in app.store.tracks():
        app.store.db.execute("UPDATE tracks SET intent=? WHERE id=?", (t.intent.model_copy(
            update={"title": "Same", "primary_artist": "Name"}).model_dump_json(), t.id))
    app.store.db.commit()
    flat = make("flat")
    flat.pipeline.arrange()
    names = sorted(p.stem for p in songs_in(cfg, "."))
    assert names == ["Name - Same", "Name - Same (2)"]
    assert flat.pipeline.arrange().counts == {"skipped": 2}


def test_which_layout_is_used(tmp_path):
    naming = lambda **kw: Config.model_validate({"naming": kw}).naming
    assert chosen(None, naming()).id == "playlist"
    assert chosen("artist", naming()).id == "artist"
    assert chosen(None, naming(folder="{genre}")).id == "custom"  # a template someone wrote wins until they pick another
    assert chosen("flat", naming(folder="{genre}")).id == "flat"
    p = tmp_path / "c.yaml"
    p.write_text("quality: best\n")
    save_setting(p, "layout", "tempo")
    assert load_config(p).layout == "tempo"


def test_a_layout_of_your_own(make, cfg):
    naming = cfg.naming.model_copy(update={"folder": "Sets/{playlist}/{camelot}", "file": "{bpm:03d} {title}", "extras": False})
    app, songs = make("custom", naming=naming), rows(cfg)
    report = pull(app, "One", songs[:3])
    pull(app, "Two", songs[:3])
    assert report.folder == str(cfg.library / "Sets" / "One")
    music = [p for p in (cfg.library / "Sets").rglob("*") if p.is_file()]
    assert len(music) == 6 and all(p.suffix.lstrip(".") in AUDIO_EXTS for p in music)
    t = app.store.tracks()[0]
    assert Path(t.path).name.startswith(f"{round(t.analysis.bpm):03d} {t.intent.title}.")


# how, when and where

def test_every_track_remembers_how_it_arrived(make, cfg):
    app, songs = make("playlist"), rows(cfg)
    songs = [s.model_copy(update={"source_url": f"https://music.test/{n}"}) for n, s in enumerate(songs)]
    pull(app, "One", songs[:2])
    pull(app, "Two", songs[:1])
    t = app.store.by_key(songs[0].key)
    assert t.origin.how == "imported" and t.origin.link == "https://music.test/0" and t.origin.list == "One"
    assert Path(t.origin.original).parent == cfg.crate_folders[0]
    assert abs((datetime.now(timezone.utc) - datetime.fromisoformat(t.origin.added)).total_seconds()) < 120
    table = list(csv.DictReader((cfg.library / CATALOG).open(encoding="utf-8-sig")))
    row = next(r for r in table if r["Title"] == songs[0].title)
    assert len(table) == 2 and row["Playlists"] == "One, Two" and row["Link"] == "https://music.test/0"
    assert row["Came with"] == "One" and (cfg.library / row["File"]).is_file() and row["How"] == "Copied from this computer"
    was = t.origin
    make("flat").pipeline.arrange()
    assert app.store.by_id(t.id).origin == was  # moving a file does not change its story


@pytest.mark.parametrize("ext", ["mp3", "flac", "m4a", "ogg"])
def test_the_story_travels_inside_the_file(tmp_path, ext):
    import subprocess

    import mutagen

    from mixcrate.tagging import write_tags
    p = tmp_path / f"a.{ext}"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", *(["-c:a", "libvorbis"] if ext == "ogg" else []),
                    str(p)], check=False)
    if not p.exists() or not p.stat().st_size:
        pytest.skip("this ffmpeg cannot write that format")
    origin = Origin(added="2026-12-24T20:00:00Z", link="https://music.test/1", list="Friday Warmup")
    assert write_tags(p, TrackIntent(source_platform="x", title="T", primary_artist="A"), origin=origin)
    inside = str({k: v for k, v in mutagen.File(p).tags.items()} if ext != "ogg" else dict(mutagen.File(p).tags))
    assert "https://music.test/1" in inside and "2026-12-24T20:00:00Z" in inside and "Friday Warmup" in inside


def test_a_track_from_before_records_were_kept_uses_its_file_date(make, cfg):
    app = make("month")
    pull(app, "One", rows(cfg)[:1])
    app.store.db.execute("DELETE FROM origins")
    app.store.db.commit()
    assert app.pipeline.arrange().counts == {"skipped": 1}
    assert Path(app.store.tracks()[0].path).parent.name == datetime.now(timezone.utc).strftime("%Y-%m")


def test_a_title_cannot_run_as_a_formula(make, cfg):
    app = make("flat")
    pull(app, "One", rows(cfg)[:1])
    t = app.store.tracks()[0]
    app.store.db.execute("UPDATE tracks SET intent=?", (t.intent.model_copy(update={"title": "=1+1"}).model_dump_json(),))
    app.store.db.commit()
    app.pipeline.arrange()
    assert next(csv.DictReader((cfg.library / CATALOG).open(encoding="utf-8-sig")))["Title"] == "'=1+1"


def test_a_cleared_library_starts_again_in_the_layout_in_use(make, cfg):
    """Songs deleted by hand are gone from every list, and come back in the new folders."""
    import shutil
    songs = rows(cfg)[:4]
    old = make("artist")
    pull(old, "One", songs)
    for folder in cfg.library.iterdir():
        if folder.is_dir() and folder.name not in (".mixcrate", "playlists"):
            shutil.rmtree(folder)
    app = make("playlist")
    assert app.store.tracks() == [] and app.store.count() == 0
    report = pull(app, "One", songs)
    assert report.counts == {"imported": 4} and len(songs_in(cfg, "One")) == 4
    assert app.store.count() == 4 and tree(cfg) == sorted([f"One/{p.name}" for p in songs_in(cfg, "One")] + ["playlists/One.m3u8"])


def test_the_length_the_source_gave_is_kept(make, cfg):
    app = make("playlist")
    song = rows(cfg)[0]
    pull(app, "One", [song.model_copy(update={"duration": song.duration + 1.5})])
    t = app.store.tracks()[0]
    assert t.origin.wanted == pytest.approx(song.duration + 1.5) and t.intent.duration == pytest.approx(song.duration, abs=0.2)


def dead(cfg):
    """Playlist lines that lead nowhere."""
    return [line for p in (cfg.library / "playlists").rglob("*.m3u8") for line in p.read_text().splitlines()
            if line and not line.startswith("#") and not (p.parent / line).is_file()]


def test_a_deleted_file_does_not_hold_its_place(make, cfg):
    import shutil
    songs = rows(cfg)[:2]
    pull(make("playlist"), "One", songs)
    shutil.rmtree(cfg.library / "One")
    pull(make("artist"), "One", songs)
    app = make("playlist")
    assert {r.status for r in app.pipeline.arrange().results} == {"moved"}
    assert app.store.count() == 2 and not dead(cfg)


def test_a_list_pulled_again_after_its_folder_was_deleted(make, cfg):
    import shutil
    song = rows(cfg)[:1]
    app = make("playlist")
    pull(app, "One", song)
    shutil.rmtree(cfg.library / "One")
    pull(app, "Two", song)
    pull(app, "One", song)
    assert len(app.store.tracks()) == 1
    shutil.rmtree(cfg.library / "Two")
    assert len(app.store.tracks()) == 1


def test_stopping_a_move_leaves_no_dead_playlist_entries(make, cfg):
    songs = rows(cfg)[:4]
    old = make("artist")
    pull(old, "One", songs)
    old.save_set("Late", [t.id for t in old.store.tracks()])
    app, seen = make("playlist"), []

    def stop(event):
        seen.append(event.kind)
        if seen.count("start") == 3:
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        app.pipeline.arrange(stop)
    assert not dead(cfg)
    app.pipeline.arrange()
    assert not dead(cfg) and len(songs_in(cfg, "One")) == 4


def test_playlists_catch_up_with_a_move_that_was_cut_off(make, cfg, monkeypatch):
    songs = rows(cfg)[:3]
    pull(make("artist"), "One", songs)
    app = make("playlist")
    with monkeypatch.context() as m:
        m.setattr(type(app.pipeline), "_repoint", lambda self: None)  # as if the power went
        app.pipeline.arrange()
    assert dead(cfg)
    make("playlist").pipeline.arrange()
    assert not dead(cfg)


def test_songs_linked_from_elsewhere_stay_and_can_be_pruned(make, cfg):
    songs = rows(cfg)[:3]
    app = make("playlist")
    app.pipeline.skip_owned = True
    assert pull(app, "One", songs).counts == {"owned": 3}
    app.pipeline.arrange()
    assert len(songs_in(cfg, "One")) == 3
    report = pull(app, "One", songs[1:], prune=True)
    assert len(report.pruned) == 1 and len(songs_in(cfg, "One")) == 2


def test_an_edited_copy_is_kept(make, cfg):
    import mutagen
    import shutil
    songs = rows(cfg)[:1]
    app = make("playlist")
    pull(app, "One", songs)
    pull(app, "Two", songs)
    copy = songs_in(cfg, "Two")[0]
    spare = copy.with_name("spare" + copy.suffix)
    shutil.copy2(copy, spare)
    f = mutagen.File(spare, easy=True)
    f["title"] = "MY CUES"
    f.save()
    spare.replace(copy)
    report = app.pipeline.arrange()
    assert mutagen.File(copy, easy=True)["title"] == ["MY CUES"] and any("edited" in w for w in report.warnings)


def test_a_full_disk_leaves_no_broken_song(make, cfg, monkeypatch):
    from mixcrate import pipeline
    songs = rows(cfg)[:2]
    app = make("playlist")
    pull(app, "One", songs)

    def full(source, to):
        to.write_bytes(b"cut")
        raise OSError(28, "No space left on device")

    def no_links(*_):
        raise OSError(45, "Operation not supported")
    with monkeypatch.context() as m:
        m.setattr(pipeline.os, "link", no_links)
        m.setattr(pipeline.shutil, "copy2", full)
        report = pull(app, "Two", songs)
    assert len(report.warnings) == 2 and not list((cfg.library / "Two").iterdir()) and not dead(cfg)
    pull(app, "Two", songs)
    assert len(songs_in(cfg, "Two")) == 2


@pytest.mark.parametrize("bad", ["<{title>}", "<{disc:>2} - >{title}"])
def test_a_section_that_cuts_a_field_in_half_is_refused(bad):
    from mixcrate.template import validate_template
    with pytest.raises(ValueError, match="bad template"):
        validate_template(bad)
