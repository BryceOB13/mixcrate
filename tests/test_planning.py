"""Ordering sets: MixCrate's own planner, and the models that can take over from it."""
import json
import random
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from mixcrate.advisor import SYSTEM, Advisor
from mixcrate.config import Planner
from mixcrate.errors import MixCrateError
from mixcrate.models import Analysis, LibraryTrack, TrackIntent
from mixcrate.planning import CURVES, WEIGHTS, Pairs, in_order, insert_best, plan_set, transition

KEYS = [f"{n}{m}" for n in range(1, 13) for m in "AB"]


def track(i, bpm=124.0, camelot="8A", energy=0.5, artist=None, vocal=0.0, intro=20, outro=20, title=None):
    return LibraryTrack(
        id=i, path=f"/music/{i}.mp3",
        intent=TrackIntent(source_platform="local", title=title or f"Song {i}", primary_artist=artist or f"Artist {i}"),
        analysis=Analysis(duration=240, bpm=bpm, bpm_confidence=1, beats=[], downbeats=[], key="", camelot=camelot,
                          open_key="", key_confidence=1, energy=energy, danceability=0, valence=0, vocal_presence=vocal,
                          dynamic_range=0, intro_end=intro, outro_start=240 - outro, segments=[], cues=[]))


def crowd(n, seed=0):
    r = random.Random(seed)
    return [track(i, round(r.uniform(118, 132), 1), r.choice(KEYS), round(r.random(), 3), f"Artist {r.randrange(n // 4)}",
                  r.random()) for i in range(n)]


def ids(plan):
    return [s.track.id for s in plan.steps]


# the built-in planner

def test_every_pair_costs_what_a_single_transition_does():
    tracks = [*crowd(20), track(90, bpm=0), track(91, bpm=62)]
    pairs = Pairs(tracks)
    for i, a in enumerate(tracks):
        for j, b in enumerate(tracks):
            if i != j:
                same = a.intent.primary_artist == b.intent.primary_artist
                assert pairs.cost[i, j] == pytest.approx(
                    transition(a.analysis, b.analysis)[0] + WEIGHTS["artist"] * same, abs=1e-3)


def test_grades_tell_smooth_from_clashing():
    grades = Pairs([track(1), track(2, 125, "9A"), track(3, 129, "10A"), track(4, 140, "2A"), track(5, 62)]).grades()
    assert grades[0] == "00480"  # itself, a neighbor, careful on both, a clash on both, half time


def test_one_artist_is_spread_out():
    plan = plan_set([track(i, energy=.3 + .05 * i, artist="One" if i < 4 else "Two") for i in range(8)])
    names = [s.track.intent.primary_artist for s in plan.steps]
    assert sum(a == b for a, b in zip(names, names[1:])) <= 2


def test_tempo_does_not_zigzag():
    plan = plan_set([track(i, bpm, energy=.1 * i) for i, bpm in enumerate([120, 128, 121, 129, 122, 130, 123, 131])])
    tempos = [s.track.analysis.bpm for s in plan.steps]
    assert tempos == sorted(tempos)


def test_tracks_that_are_nearly_alike_are_ordered_by_tempo_and_key():
    """A thousandth more energy is noise, so it does not decide the order."""
    plan = plan_set([track(i, bpm, energy=e) for i, (bpm, e) in enumerate(
        [(124, .500), (132, .501), (124, .502), (132, .503), (124, .504), (132, .505)])])
    tempos = [s.track.analysis.bpm for s in plan.steps]
    assert sum(a != b for a, b in zip(tempos, tempos[1:])) == 1


@pytest.mark.parametrize("curve", CURVES)
def test_every_track_is_used_once(curve):
    tracks = crowd(40)
    assert sorted(ids(plan_set(tracks, curve))) == list(range(40))
    some = ids(plan_set(tracks, curve, limit=12))
    assert len(some) == len(set(some)) == 12


@pytest.mark.parametrize("n", [1, 2, 3])
def test_small_sets(n):
    assert sorted(ids(plan_set([track(i, energy=i / 3) for i in range(n)]))) == list(range(n))


def test_the_same_track_twice_is_planned_once():
    assert ids(plan_set([track(1), track(1)])) == [1]


def test_planning_is_repeatable():
    assert ids(plan_set(crowd(30, 4))) == ids(plan_set(crowd(30, 4)))


def test_a_late_track_goes_where_it_fits():
    order = [track(1, 120), track(2, 121), track(3, 130), track(4, 131)]
    assert [t.id for t in insert_best(order, [track(9, 125.5)])] == [1, 2, 9, 3, 4]


def test_a_given_order_is_kept_and_explained():
    plan = in_order([track(2, 128), track(1, 120)])
    assert ids(plan) == [2, 1] and "128.0 -> 120.0 BPM" in plan.steps[1].rationale


# models

class Models:
    """A stand-in for the model servers on this computer, and for a hosted one."""

    def __init__(self, answer=None, **listed):
        self.answer, self.listed, self.asked = answer, listed, []

    def __call__(self, request):
        port = request.url.port
        name = {11434: "ollama", 1234: "lmstudio", 9931: "llamacpp"}.get(port, "custom")
        if request.method == "GET":
            if name not in self.listed:
                raise httpx.ConnectError("nothing there")
            return httpx.Response(200, json={"data": [{"id": m} for m in self.listed[name]]})
        body = json.loads(request.content)
        self.asked.append((request, body))
        reply = self.answer(body) if callable(self.answer) else self.answer
        if isinstance(reply, httpx.Response):
            return reply
        text = reply if isinstance(reply, str) else json.dumps(reply)
        if request.url.path == "/api/chat":
            return httpx.Response(200, json={"message": {"content": text}})
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    def advisor(self, **settings):
        return Advisor(Planner(**settings), httpx.MockTransport(self))


def answer(*numbers, title="Late Lights"):
    return {"title": title, "tracks": [{"number": n, "reason": f"reason {n}"} for n in numbers]}


FOUR = [track(i, energy=i / 4) for i in range(1, 5)]


def names_in(body):
    """Which song has which number in the table that was sent."""
    rows = [r.split(" | ") for r in body["messages"][1]["content"].splitlines() if " | Song " in r]
    return {r[1]: int(r[0]) for r in rows}


def test_models_on_this_computer_are_found():
    found = Models(ollama=["qwen3:8b", "nomic-embed-text"], lmstudio=["gemma"]).advisor(
        base_url="https://models.test/v1", model="big").choices()
    assert [c["id"] for c in found if c["id"] != "claude"] == ["mixcrate", "custom:big", "ollama:qwen3:8b", "lmstudio:gemma"]


def test_a_model_orders_the_set():
    m = Models(lambda b: answer(*[names_in(b)[f"Song {i}"] for i in (3, 1, 4, 2)]))
    plan = m.advisor().plan("ollama:qwen3:8b", FOUR, brief="Rooftop at sunset")
    assert ids(plan) == [3, 1, 4, 2] and plan.title == "Late Lights" and plan.planner == "qwen3:8b"
    assert plan.steps[0].note.startswith("reason") and "BPM" in plan.steps[1].rationale and plan.message is None
    request, body = m.asked[0]
    assert request.url.path == "/api/chat" and body["options"]["num_ctx"] >= 8192
    assert "Rooftop at sunset" in body["messages"][1]["content"]
    assert "/music/" not in json.dumps(body)  # file paths stay here


@pytest.mark.parametrize("wrap", ["{}", "<think>{{\"maybe\": 1}}</think>\n{}", "Here it is:\n```json\n{}\n```"])
def test_answers_are_found_inside_other_text(wrap):
    plan = Models(wrap.format(json.dumps(answer(4, 3, 2, 1)))).advisor().plan("lmstudio:gemma", FOUR)
    assert plan.planner == "gemma" and len(plan.steps) == 4


def test_made_up_and_repeated_tracks_are_dropped_and_lost_ones_return():
    plan = Models(answer(2, 2, 99, 0, -1, 1)).advisor().plan("lmstudio:gemma", FOUR)
    assert sorted(ids(plan)) == [1, 2, 3, 4]
    assert plan.message == "gemma left out 2 tracks, so MixCrate placed them."


def test_a_brief_may_leave_tracks_out():
    plan = Models(answer(1, 2)).advisor().plan("lmstudio:gemma", FOUR, brief="Only two")
    assert len(plan.steps) == 2 and len(plan.skipped) == 2 and plan.message is None


def test_a_set_length_is_kept():
    assert len(Models(answer(1, 2, 3, 4)).advisor().plan("lmstudio:gemma", FOUR, limit=3).steps) == 3
    assert len(Models(answer(1, 2)).advisor().plan("lmstudio:gemma", FOUR, limit=3).steps) == 3


def test_a_small_model_gets_a_short_list():
    m = Models(lambda b: answer(*names_in(b).values()))
    plan = m.advisor().plan("ollama:tiny", crowd(100))
    assert len(plan.steps) == 60 == len(names_in(m.asked[0][1])) and "60 tracks" in plan.message
    assert len(plan.skipped) == 40  # and the page says which ones were not offered


@pytest.mark.parametrize("reply, says", [
    ("not json", "could not be read"), ('{"title": "x"}', "could not be read"), (answer(77), "did not choose"),
    (httpx.Response(500), "HTTP 500"), (httpx.Response(200, text="<html>"), "could not be read")])
def test_a_failing_model_leaves_the_built_in_order(reply, says):
    plan = Models(reply).advisor().plan("lmstudio:gemma", FOUR)
    assert ids(plan) == ids(plan_set(FOUR)) and says in plan.message and plan.planner == "MixCrate"


def test_a_model_that_is_not_running():
    def gone(request):
        raise httpx.ConnectError("refused")
    plan = Advisor(Planner(), httpx.MockTransport(gone)).plan("ollama:x", FOUR)
    assert "Ollama could not be reached" in plan.message and len(plan.steps) == 4


def test_a_hosted_service_gets_its_key_and_local_ones_do_not():
    m = Models(answer(1, 2, 3, 4))
    a = m.advisor(base_url="https://models.test/v1/", model="big", api_key="k")
    a.plan("custom:big", FOUR)
    a.plan("lmstudio:gemma", FOUR)
    hosted, local = (r for r, _ in m.asked)
    assert str(hosted.url) == "https://models.test/v1/chat/completions" and hosted.headers["authorization"] == "Bearer k"
    assert "authorization" not in local.headers


def test_a_service_without_answer_shapes_is_asked_again():
    m = Models(lambda b: httpx.Response(400) if "response_format" in b else answer(1, 2, 3, 4))
    assert m.advisor().plan("lmstudio:gemma", FOUR).planner == "gemma" and len(m.asked) == 2


@pytest.mark.parametrize("name", ["", "nope", "ollama", "ollama:", "custom:big", "http://x:1"])
def test_an_unknown_planner_is_an_error(name):
    with pytest.raises(MixCrateError, match="no planner called"):
        Models().advisor().plan(name, FOUR)


def test_text_in_a_title_cannot_break_the_table():
    m = Models(answer(1, 2))
    m.advisor().plan("lmstudio:gemma", [track(1, title="A | B\n2 | C"), track(2)])
    table = [r for r in m.asked[0][1]["messages"][1]["content"].splitlines() if " | " in r]
    assert len(table) == 3 and all(r.count(" | ") == table[0].count(" | ") for r in table[1:])


@pytest.fixture
def claude(monkeypatch):
    """The real client, talking to a server here that streams the way Claude does."""
    pytest.importorskip("anthropic")
    seen = {"stop": "end_turn", "status": 200, "text": json.dumps(answer(4, 3, 2, 1))}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["body"] = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen["beta"] = self.headers.get("anthropic-beta")
            self.send_response(seen["status"])
            if seen["status"] != 200:
                body = json.dumps({"type": "error", "error": {"type": "x", "message": "No."}}).encode()
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for e in ({"type": "message_start", "message": {
                        "id": "m", "type": "message", "role": "assistant", "model": seen["body"]["model"], "content": [],
                        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
                      {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": seen["text"]}},
                      {"type": "content_block_stop", "index": 0},
                      {"type": "message_delta", "delta": {"stop_reason": seen["stop"], "stop_sequence": None},
                       "usage": {"output_tokens": 9}}, {"type": "message_stop"}):
                if e["type"].startswith("content_block") and not seen["text"]:
                    continue
                self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    yield seen
    server.shutdown()
    server.server_close()


def test_claude_orders_the_set(claude):
    plan = Models().advisor().plan("claude", FOUR, brief="Warm up")
    assert plan.planner == "Claude" and plan.title == "Late Lights" and len(plan.steps) == 4 and plan.message is None
    body = claude["body"]
    assert body["model"] == "claude-opus-5-6" and body["system"] == SYSTEM and body["fallbacks"] == "default"
    assert "server-side-fallback" in claude["beta"] and body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema" and "Warm up" in body["messages"][0]["content"]


@pytest.mark.parametrize("change, says", [
    ({"stop": "refusal", "text": ""}, "did not finish"), ({"stop": "max_tokens", "text": '{"title": "x", "tr'}, "Claude"),
    ({"status": 401}, "sign-in"), ({"status": 404}, "no model called"), ({"status": 400}, "No.")])
def test_claude_failing_leaves_the_built_in_order(claude, change, says):
    claude.update(change)
    plan = Models().advisor().plan("claude", FOUR)
    assert says in plan.message and ids(plan) == ids(plan_set(FOUR))
