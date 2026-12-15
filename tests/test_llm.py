"""LLM coach tests: API request shape, failures, plans and safety limits,
fallback to rules, recorded replays, debriefs. Uses a local fake API server,
so no key or network is needed.  Run:  python tests/test_llm.py"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import coach as C  # noqa: E402
from accoach.app import DEFAULTS as _DEFAULTS  # noqa: E402

DEFAULTS = dict(_DEFAULTS, learning_lap=False)   # most tests start coaching on lap one
from accoach.llm import ClaudeClient, LLMError  # noqa: E402
from accoach.replay import compare_runs, load_events, run_replay  # noqa: E402


class FakeAPI:
    """Stands in for api.anthropic.com/v1/messages."""

    def __init__(self):
        self.requests = []
        self.mode = "ok"            # ok | error | slow
        self.coach_reply = lambda body: {"say": "Good stop. Turn 2 next, same again.", "plans": [],
                                         "notes": "test notes", "lap_focus": "", "push_change": 0}
        api = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("content-length", 0))
                body = json.loads(self.rfile.read(n))
                api.requests.append({"headers": dict(self.headers), "body": body})
                if api.mode == "error":
                    self.send_response(529)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": {"message": "Overloaded"}}).encode())
                    return
                if api.mode == "slow":
                    time.sleep(1.5)
                if "format" in body.get("output_config", {}):
                    text = json.dumps(api.coach_reply(body))
                else:
                    text = "# Debrief\n\nGreat session."
                out = {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                       "usage": {"input_tokens": 100, "output_tokens": 20}}
                data = json.dumps(out).encode()
                try:
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("request-id", "req_test")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass                     # the client gave up (timeout test)

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/messages"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def sim(cfg, laps=3, driver=None):
    d = tempfile.mkdtemp()
    coach, src = C.run_sim(dict(DEFAULTS, **cfg), laps, d, quiet=True, driver_kw=driver)
    sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
    return coach, sess, d


def test_request_shape():
    api = FakeAPI()
    try:
        cl = ClaudeClient("sk-test", "claude-haiku-5-5", 5.0, url=api.url)
        resp, raw, usage, rid = cl.coach("system prompt", '{"type":"corner"}')
        assert resp["say"].startswith("Good stop") and rid == "req_test"
        req = api.requests[-1]
        h = {k.lower(): v for k, v in req["headers"].items()}
        assert h["x-api-key"] == "sk-test" and h["anthropic-version"] == "2026-10-21"
        b = req["body"]
        assert b["model"] == "claude-haiku-5-5"
        assert b["thinking"] == {"type": "disabled"}
        assert b["output_config"]["effort"] == "low"
        assert b["output_config"]["format"]["type"] == "json_schema"
        assert b["system"][0]["cache_control"] == {"type": "ephemeral"}
        for banned in ("temperature", "top_p", "top_k"):
            assert banned not in b
    finally:
        api.close()


def test_api_failures_raise():
    api = FakeAPI()
    try:
        api.mode = "error"
        try:
            ClaudeClient("k", "m", 5.0, url=api.url).coach("s", "u")
            raise AssertionError("expected an error")
        except LLMError as e:
            assert e.status == 529 and "Overloaded" in str(e)
        api.mode = "slow"
        try:
            ClaudeClient("k", "m", 0.5, url=api.url).coach("s", "u")
            raise AssertionError("expected a timeout")
        except LLMError as e:
            assert "network" in str(e)
    finally:
        api.close()


def test_realtime_worker_merges_backlog():
    from accoach.llm import LLMCoach
    api = FakeAPI()
    api.mode = "slow"                         # 1.5 s per call, so requests pile up
    try:
        got = []
        co = LLMCoach("live", ClaudeClient("k", "m", 5.0, url=api.url), realtime=True,
                      on_exchange=lambda ex: got.append(ex))
        co.begin_session("system")
        for n in range(3):
            co.submit("corner", {"kind": "corner", "lap": 0, "corner": n + 1}, {"type": "corner", "corner": n + 1}, 0.0)
            time.sleep(0.05)
        out, t0 = [], time.time()
        while len(out) < 2 and time.time() - t0 < 8:
            out += co.poll(time.perf_counter())
            time.sleep(0.05)
        kinds = [ex.kind for ex in out]
        assert kinds == ["corner", "multi"], kinds
        merged = json.loads(api.requests[-1]["body"]["messages"][0]["content"])
        assert merged["type"] == "multi" and len(merged["updates"]) == 2
        assert all(ex.response and ex.latency > 1.0 for ex in out)
    finally:
        api.close()


def test_live_mode_plans_are_clamped_and_spoken():
    api = FakeAPI()
    os.environ["ANTHROPIC_API_KEY"] = "sk-test-123"
    try:
        def reply(body):
            req = json.loads(body["messages"][0]["content"])
            nxt = [n["corner"] for n in req.get("next_corners", []) if n["has_braking"]][:1]
            return {"say": "Good stop. Same again.", "notes": "n", "lap_focus": "", "push_change": 0,
                    "plans": [{"corner": c, "call": True, "lead": "Big stop", "now": "Now",
                               "brake_shift_m": 50.0, "focus": "late"} for c in nxt]}
        api.coach_reply = reply
        coach, sess, d = sim({"llm_mode": "live", "llm_api_url": api.url}, laps=3)
        evs = load_events(sess)
        plans = [e for e in evs if e["ev"] == "plan_set"]
        assert plans and all(e["plan"]["brake_shift_m"] <= 15.0 for e in plans), plans[:2]
        armed = [e for e in evs if e["ev"] == "cue_armed" and e["lap"] >= 1 and e["size"] != "lift"]
        assert armed and all(e["limit_dist_m"] is None or e["shift_m"] <= e["limit_dist_m"] - e["physics_dist_m"] + 0.02
                             for e in armed), armed[:2]
        assert any(e["words"][0] == "Big stop" for e in armed)
        assert any(e["ev"] == "tip_spoken" and e["text"] == "Good stop. Same again." for e in evs)
        assert os.path.isfile(os.path.join(sess, "llm.jsonl"))
        assert os.path.isfile(os.path.join(sess, "llm_system_prompt.txt"))
        with open(os.path.join(sess, "meta.json")) as f:
            assert "sk-test-123" not in f.read()
        # the request carried the corner measurements and the talk budget
        req = json.loads(api.requests[0]["body"]["messages"][0]["content"])
        for k in ("measured", "next_corners", "max_words", "coach_notes", "recent_said"):
            assert k in req, k
        assert "brake_first_second_use" in req["measured"]
        shutil.rmtree(d, ignore_errors=True)
    finally:
        os.environ.pop("ANTHROPIC_API_KEY", None)
        api.close()


def test_uncalled_corner_still_measured():
    api = FakeAPI()
    os.environ["ANTHROPIC_API_KEY"] = "k"
    try:
        api.coach_reply = lambda body: {"say": "", "notes": "", "lap_focus": "", "push_change": 0,
                                        "plans": [{"corner": 2, "call": False, "lead": "Brake", "now": "Now",
                                                   "brake_shift_m": 0, "focus": "on your own"}]}
        coach, sess, d = sim({"llm_mode": "live", "llm_api_url": api.url}, laps=3,
                             driver={"follow_coach": False, "slide_at": None})
        evs = load_events(sess)
        armed2 = [e for e in evs if e["ev"] == "cue_armed" and e.get("corner") == 2 and e["lap"] >= 1]
        assert not armed2, armed2
        onsets2 = [e for e in evs if e["ev"] == "brake_onset" and e.get("corner") == 2 and e["lap"] >= 1]
        assert onsets2 and all(not e["called"] for e in onsets2)
        shutil.rmtree(d, ignore_errors=True)
    finally:
        os.environ.pop("ANTHROPIC_API_KEY", None)
        api.close()


def test_falls_back_to_rules_when_api_fails():
    api = FakeAPI()
    api.mode = "error"
    os.environ["ANTHROPIC_API_KEY"] = "k"
    try:
        coach, sess, d = sim({"llm_mode": "live", "llm_api_url": api.url}, laps=2)
        evs = load_events(sess)
        assert any(e["ev"] == "llm_fallback" for e in evs)
        spoken = [e["text"] for e in evs if e["ev"] == "tip_spoken"]
        assert any(t.startswith("Turn 1. Rear stepped out") for t in spoken), spoken
        assert sum(1 for e in evs if e["ev"] == "sound" and e.get("tag") == "brake_now") > 5
        shutil.rmtree(d, ignore_errors=True)
    finally:
        os.environ.pop("ANTHROPIC_API_KEY", None)
        api.close()


def test_mock_coach_moves_brake_points_within_limits():
    coach, sess, d = sim({"llm_mode": "mock"}, laps=6)
    evs = load_events(sess)
    shifts = [e for e in evs if e["ev"] == "cue_armed" and e.get("corner") == 2]
    assert max(e["shift_m"] for e in shifts) > 2.0, [e["shift_m"] for e in shifts]
    for e in shifts:
        if e["limit_dist_m"] is not None:
            assert e["dist_m"] <= e["limit_dist_m"] + 0.01
    shutil.rmtree(d, ignore_errors=True)


def test_recorded_coach_replays_exactly():
    coach, sess, d = sim({"llm_mode": "mock"}, laps=3)
    _, out = run_replay(sess, d, quiet=True)
    res = compare_runs(sess, out, out=lambda *_: None)
    assert res["tips_same"] and not res["changed"], res["changed"][:3]
    assert all(abs(x) < 0.002 for x in res["cue_pairs"])
    shutil.rmtree(d, ignore_errors=True)


def test_setup_check_talks_to_the_api():
    from accoach.check import Checker, check_api
    api = FakeAPI()
    os.environ["ANTHROPIC_API_KEY"] = "k"
    try:
        lines = []
        c = Checker(out=lines.append)
        check_api(c, dict(DEFAULTS, llm_api_url=api.url), tempfile.mkdtemp())
        assert [st for st, _ in c.results][:3] == ["--", "ok", "--"], lines
        assert "environment variable" in c.results[0][1]
        assert any("Debrief model" in m for _, m in c.results), lines
        api.mode = "error"
        c = Checker(out=lines.append)
        check_api(c, dict(DEFAULTS, llm_api_url=api.url), tempfile.mkdtemp())
        assert c.results[1][0] == "XX" and "529" in c.results[1][1]
    finally:
        os.environ.pop("ANTHROPIC_API_KEY", None)
        api.close()


def test_key_file_is_found_however_notepad_saved_it():
    from accoach.check import Checker, check_api
    from accoach.llm import find_api_key_info
    key = "sk-ant-api03-" + "Ab3_x-" * 12 + "wxyz"
    old = os.environ.pop("ANTHROPIC_API_KEY", None)
    cases = [("anthropic_api_key.txt", key.encode()),
             ("anthropic_api_key.txt.txt", key.encode()),                        # hidden extension
             ("anthropic_api_key.txt", b"\xef\xbb\xbf" + key.encode() + b"\r\n"),  # UTF-8 with BOM
             ("anthropic_api_key.txt", ("\ufeff" + key + "\r\n").encode("utf-16-le")),   # Notepad "Unicode"
             ("anthropic_api_key.txt", f'ANTHROPIC_API_KEY="{key}"\n'.encode()),
             ("Anthropic API key.txt", f"  {key}  \n".encode())]
    try:
        for name, raw in cases:
            d = tempfile.mkdtemp()
            with open(os.path.join(d, name), "wb") as f:
                f.write(raw)
            got, src, notes = find_api_key_info({}, d)
            assert got == key, (name, raw[:20], got)
            assert (name == "anthropic_api_key.txt") == (not notes), (name, notes)
            shutil.rmtree(d)
        d = tempfile.mkdtemp()
        open(os.path.join(d, "anthropic_api_key.txt.txt"), "w").close()
        open(os.path.join(d, "notes.txt"), "w").close()
        assert find_api_key_info({}, d)[0] is None
        out = []
        c = Checker(out=out.append)
        check_api(c, dict(DEFAULTS), d)
        text = "\n".join(out)
        assert c.results[0][0] == "!!" and "empty" in text, text
        assert os.path.join(d, "anthropic_api_key.txt") in text and "notes.txt" not in text, text
        shutil.rmtree(d)
        d = tempfile.mkdtemp()
        open(os.path.join(d, "key.txt"), "w").close()
        out = []
        c = Checker(out=out.append)
        check_api(c, dict(DEFAULTS), d)
        assert any("Files in that folder: key.txt" in s for s in out), out
        shutil.rmtree(d)
    finally:
        if old is not None:
            os.environ["ANTHROPIC_API_KEY"] = old


def test_debriefs():
    from accoach.debrief import write_debrief
    coach, sess, d = sim({"llm_mode": "mock"}, laps=3)
    text = write_debrief(sess, dict(DEFAULTS, llm_mode="off"), d)
    assert "| Turn |" in text and os.path.isfile(os.path.join(sess, "debrief.md"))
    api = FakeAPI()
    try:
        text = write_debrief(sess, dict(DEFAULTS), d, client=ClaudeClient("k", "claude-sonnet-5-5", url=api.url))
        assert text.startswith("# Debrief")
        body = api.requests[-1]["body"]
        assert body["model"] == "claude-sonnet-5-5" and "corners" in body["messages"][0]["content"]
    finally:
        api.close()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS  {name}")
            except AssertionError as e:
                failed += 1
                print(f"FAIL  {name}: {e}")
    sys.exit(1 if failed else 0)
