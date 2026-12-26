"""The list of songs that are on a playlist and not in the library, and why."""
from pathlib import Path

import pytest

from mixcrate.errors import AcquisitionUnavailable
from mixcrate.models import Resolved, TrackIntent
from mixcrate.pipeline import Result
from mixcrate.store import Store


def song(n: int, isrc: str | None = None) -> TrackIntent:
    return TrackIntent(source_platform="demo", platform_id=str(n), title=f"Song {n}", primary_artist="Artist One",
                       all_artists=["Artist One"], isrc=isrc, source_url=f"https://music.example.test/{n}")


def listing(*songs: TrackIntent, key="demo:list", title="Friday Warmup", **more) -> Resolved:
    return Resolved(kind="playlist", key=key, title=title, url="https://music.example.test/list", intents=list(songs), **more)


@pytest.fixture
def outcomes(app, monkeypatch, tmp_path):
    """Songs end the way the test says: a reason to raise, or a file that is saved."""
    ends = {}

    def one(i, *_, **__):
        end = ends[i.platform_id]
        if isinstance(end, BaseException):
            raise end
        if end == "owned":
            return Result(key=i.key, label=i.label, status="owned", detail=str(tmp_path / "have.mp3"))
        path = Path(app.cfg.library) / f"{i.platform_id}.mp3"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        app.store.archive(i.key, app.store.add_track(path, i, i.key, i.key, ""))
        return Result(key=i.key, label=i.label, status="imported", path=str(path))

    monkeypatch.setattr(app.pipeline, "_one", one)
    return ends


def said(store: Store) -> dict[str, tuple[str, str]]:
    return {m["label"].split(" - ")[-1]: (m["status"], m["reason"]) for m in store.missing()}


def test_reasons_are_kept_and_the_rest_carries_on(app, outcomes):
    outcomes |= {"1": AcquisitionUnavailable("Nothing close enough."), "2": OSError("disk is full"), "3": "saved"}
    report = app.pipeline.pull(listing(song(1), song(2), song(3)))
    assert report.counts == {"missing": 1, "failed": 1, "imported": 1}
    assert said(app.store) == {"Song 1": ("missing", "Nothing close enough."), "Song 2": ("failed", "disk is full")}
    first = app.store.missing()[0]
    assert first["link"].endswith("/1") and first["at"] and first["lists"] == [{"key": "demo:list", "title": "Friday Warmup"}]


def test_a_song_leaves_once_it_is_saved_and_returns_when_its_file_goes(app, outcomes):
    outcomes["1"] = AcquisitionUnavailable("Nothing yet.")
    app.pipeline.pull(listing(song(1)))
    outcomes["1"] = "saved"
    app.pipeline.pull(listing(song(1)))
    assert app.store.missing() == []
    (Path(app.cfg.library) / "1.mp3").unlink()
    assert said(app.store) == {"Song 1": ("gone", "")}


def test_a_song_saved_from_another_link_is_not_missing(app, outcomes):
    outcomes |= {"1": AcquisitionUnavailable("Nothing yet."), "2": "saved"}
    app.pipeline.pull(listing(song(1, "USTST2600001")))
    app.pipeline.pull(listing(song(2, "US-TST-26-00001"), key="demo:other", title="Late Room"))
    assert app.store.missing() == []


def test_a_song_on_two_lists_is_shown_once_with_its_last_reason(app, outcomes, monkeypatch):
    when = iter(["2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z"])
    monkeypatch.setattr("mixcrate.origins.stamp", lambda *_: next(when))
    for reason, key in (("second", "demo:a"), ("first", "demo:b"), ("last", "demo:c")):
        outcomes["1"] = AcquisitionUnavailable(reason)
        app.pipeline.pull(listing(song(1), key=key, title=key[-1]))
    [only] = app.store.missing()
    assert only["reason"] == "last" and [x["title"] for x in only["lists"]] == ["a", "b", "c"]


def test_reasons_survive_a_stopped_pull(app, outcomes):
    class Stop(BaseException):
        pass

    outcomes |= {"1": AcquisitionUnavailable("Nothing yet."), "2": Stop()}
    app.pipeline.cfg.network.concurrency = 1
    with pytest.raises(Stop):
        app.pipeline.pull(listing(song(1), song(2)))
    assert said(app.store) == {"Song 1": ("missing", "Nothing yet.")}


def test_songs_taken_off_the_list_or_already_on_the_device_are_not_missing(app, outcomes, tmp_path):
    outcomes |= {"1": AcquisitionUnavailable("Nothing yet."), "2": "owned"}
    (tmp_path / "have.mp3").write_bytes(b"x")
    app.pipeline.pull(listing(song(1), song(2)))
    assert set(said(app.store)) == {"Song 1"}
    app.pipeline.pull(listing(song(2)))
    assert app.store.missing() == []
    (tmp_path / "have.mp3").unlink()
    assert said(app.store) == {"Song 2": ("gone", "")}


def test_searches_and_dry_runs_leave_no_trace(app, outcomes):
    outcomes["1"] = AcquisitionUnavailable("Nothing yet.")
    app.pipeline.pull(listing(song(1)), dry_run=True)
    app.pipeline.pull(listing(song(1)).model_copy(update={"kind": "search"}))
    assert app.store.missing() == []


def test_a_song_found_through_one_list_is_not_missing_on_another(app, outcomes, tmp_path):
    outcomes["1"] = AcquisitionUnavailable("Nothing yet.")
    app.pipeline.pull(listing(song(1), key="demo:a"))
    (tmp_path / "have.mp3").write_bytes(b"x")
    outcomes["1"] = "owned"
    app.pipeline.pull(listing(song(1), key="demo:b"))
    assert app.store.missing() == []


def test_a_file_that_went_after_it_was_saved_does_not_bring_back_an_old_reason(app, outcomes):
    outcomes["1"] = AcquisitionUnavailable("Nothing yet.")
    app.pipeline.pull(listing(song(1), key="demo:a"))
    outcomes["1"] = "saved"
    app.pipeline.pull(listing(song(1), key="demo:b"))
    (Path(app.cfg.library) / "1.mp3").unlink()
    assert said(app.store) == {"Song 1": ("gone", "")}


def test_an_owned_song_is_known_by_its_own_file_not_by_the_link_to_it(app, outcomes, tmp_path):
    own, link = tmp_path / "own.mp3", tmp_path / "have.mp3"
    own.write_bytes(b"x")
    link.write_bytes(b"x")
    app.store.add_also(link, "demo:list", own, None, song(1).key)
    outcomes["1"] = "owned"
    app.pipeline.pull(listing(song(1)))
    link.unlink()  # what a change of folder structure does
    app.store.drop_also(link)
    assert app.store.missing() == []


def test_older_lists_do_not_call_songs_in_the_checked_folders_missing(app, tmp_path):
    have = tmp_path / "Artist One - Song 1.mp3"
    have.write_bytes(b"x")
    app.store.crate_put(str(have), "s", {"title": "Song 1", "artist": "Artist One"})
    app.store.update_collection("demo:list", "Friday Warmup", "", [song(1), song(2)])
    assert [m["label"] for m in app.missing()] == [song(2).label]
    have.unlink()
    assert len(app.missing()) == 2


def test_a_library_from_before_reasons_were_kept(tmp_path):
    store = Store(tmp_path / "i.sqlite3")
    store.update_collection("demo:list", "Friday Warmup", "", [song(1), song(2)])
    store.archive(song(2).key, store.add_track(tmp_path / "gone.mp3", song(2), "h", "h", ""))
    assert said(store) == {"Song 1": ("unknown", ""), "Song 2": ("gone", "")}
