"""Provider tests: the OpenAI-style client against a local fake server (strict
schemas, services that reject options, sloppy local models), model ranking,
saved connections, connection tests, and a full simulated session coached
through an OpenAI-style endpoint. No key or network needed.
Run:  python tests/test_providers.py"""

import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import coach as C  # noqa: E402
from accoach import providers as pv  # noqa: E402
from accoach.app import DEFAULTS as _DEFAULTS  # noqa: E402
from accoach.llm import LLMError  # noqa: E402
from accoach.replay import load_events  # noqa: E402

DEFAULTS = dict(_DEFAULTS, learning_lap=False)
REPLY = {"say": "Good stop. Same again.", "plans": [], "notes": "n", "lap_focus": "", "push_change": 0}


class FakeOpenAI:
    """Stands in for any OpenAI-style /v1/chat/completions service."""

    def __init__(self, reject=(), wrap=None, models=None, status=None):
        self.requests, self.reject, self.wrap, self.status = [], set(reject), wrap, status
        self.models = models or ["text-embedding-3", "gpt-6.2-astra", "gpt-6-luna", "gpt-6-luna-2026-05-01"]
        api = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                api.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}})
                self._send(200, {"data": [{"id": m} for m in api.models]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
                api.requests.append({"path": self.path, "body": body,
                                     "headers": {k.lower(): v for k, v in self.headers.items()}})
                if api.status:
                    return self._send(api.status, {"error": {"message": "bad key"}})
                fmt = (body.get("response_format") or {}).get("type")
                if "json_schema" in api.reject and fmt == "json_schema":
                    return self._send(400, {"error": {"message": "response_format json_schema is not supported"}})
                if "reasoning" in api.reject and "reasoning_effort" in body:
                    return self._send(400, {"error": {"message": "Unrecognized request argument: reasoning_effort"}})
                if "max_tokens" in api.reject and "max_tokens" in body:
                    return self._send(400, {"error": {"message": "Unsupported parameter: 'max_tokens'. "
                                                                 "Use 'max_completion_tokens' instead."}})
                if body.get("response_format") or "JSON schema" in body["messages"][0]["content"]:
                    text = json.dumps(REPLY)
                else:
                    text = "# Debrief\n\nGood."
                if api.wrap:
                    text = api.wrap(text)
                self._send(200, {"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                                 "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                                           "prompt_tokens_details": {"cached_tokens": 64}}})

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def test_openai_style_request_shape():
    api = FakeOpenAI()
    try:
        cl = pv.OpenAICompatClient(api.base, "sk-test", "gpt-6-luna", reasoning="low",
                                   token_param="max_completion_tokens")
        resp, _raw, usage, _ = cl.coach("SYSTEM", '{"type": "corner"}')
        assert resp["say"] == REPLY["say"] and usage["cache_read_input_tokens"] == 64
        r = api.requests[-1]
        assert r["path"] == "/v1/chat/completions"
        assert r["headers"]["authorization"] == "Bearer sk-test"
        b = r["body"]
        assert b["response_format"]["type"] == "json_schema" and b["response_format"]["json_schema"]["strict"]
        assert b["messages"][0] == {"role": "system", "content": "SYSTEM"} and b["reasoning_effort"] == "low"
        assert "max_completion_tokens" in b and "max_tokens" not in b
        text, _u, _ = cl.write("S", "U", model="gpt-6.2-astra")
        assert text.startswith("# Debrief") and api.requests[-1]["body"]["model"] == "gpt-6.2-astra"
        assert "response_format" not in api.requests[-1]["body"]
    finally:
        api.close()


def test_client_adapts_to_what_a_service_accepts():
    api = FakeOpenAI(reject={"json_schema", "reasoning", "max_tokens"}, wrap=lambda t: f"```json\n{t}\n```")
    try:
        cl = pv.OpenAICompatClient(api.base, "", "local-model", reasoning="low")
        resp, *_ = cl.coach("SYSTEM", "{}")
        assert resp["say"] == REPLY["say"]
        assert cl.opts["format"] == "json_object" and cl.opts["reasoning"] is None
        assert cl.opts["token_param"] == "max_completion_tokens"
        assert "authorization" not in api.requests[-1]["headers"]          # no key: no auth header
        assert "JSON schema" in api.requests[-1]["body"]["messages"][0]["content"]   # schema in the prompt instead
        n = len(api.requests)
        cl.coach("SYSTEM", "{}")
        assert len(api.requests) == n + 1                                     # remembered: no more retries
    finally:
        api.close()


def test_sloppy_answers_are_repaired():
    r = pv.parse_reply('<think>hmm</think>Sure! {"say": "Brake later", "plans": [{"corner": 2}, {"x": 1}, 3], '
                       '"push_change": "0.02"} hope that helps')
    assert r["say"] == "Brake later" and r["plans"] == [{"corner": 2}] and r["push_change"] == 0.02
    assert r["notes"] == "" and r["lap_focus"] == ""
    for bad in ("no json here", "[1, 2]"):
        try:
            pv.parse_reply(bad)
            raise AssertionError("should fail: " + bad)
        except LLMError:
            pass


def test_models_are_listed_and_ranked():
    api = FakeOpenAI()
    try:
        models = pv.OpenAICompatClient(api.base, "k", "").list_models()
        assert models == sorted(api.models)
        fast = pv.rank_models("openai", models, "fast")
        assert fast[0] == "gpt-6-luna" and fast[-1] == "text-embedding-3", fast   # alias before dated, no embeddings
        assert pv.rank_models("openai", models, "smart")[0] == "gpt-6.2-astra"
        assert pv.rank_models("anthropic", ["claude-sonnet-5-5", "claude-haiku-5-5"])[0] == "claude-haiku-5-5"
    finally:
        api.close()


def test_saved_connections_keep_keys_out_of_plain_sight():
    d = tempfile.mkdtemp()
    try:
        st = pv.ProfileStore(d)
        pid = st.put({"provider": "openai", "base_url": "https://api.openai.com/v1", "api_key": "sk-secret-123",
                      "model": "gpt-6-luna", "debrief_model": ""}, verified={"at": "now", "first_s": 1, "second_s": 1})
        raw = open(os.path.join(d, "llm_profiles.json")).read()
        assert "sk-secret-123" not in raw
        again = pv.ProfileStore(d)
        assert again.active == pid and again.active_profile()["api_key"] == "sk-secret-123"
        assert pv.describe(again.active_profile()) == "OpenAI · gpt-6-luna"
        again.delete(pid)
        assert pv.ProfileStore(d).active_profile() is None
        with open(os.path.join(d, "anthropic_api_key.txt"), "w") as f:      # an older version's key file
            f.write("sk-ant-api03-" + "x" * 40)
        st = pv.ProfileStore(d)
        pid = pv.import_legacy_key(st, d, dict(_DEFAULTS))
        assert pid and st.get(pid)["provider"] == "anthropic" and st.get(pid)["api_key"].startswith("sk-ant-")
        assert pv.import_legacy_key(st, d, dict(_DEFAULTS)) is None            # only once
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_connection_test_reports_speed_and_problems():
    api = FakeOpenAI()
    try:
        prof = {"provider": "custom", "base_url": api.base, "api_key": "", "model": "m", "debrief_model": "big"}
        res = pv.verify(prof)
        assert res["ok"] and len(res["times"]) == 2 and res["sample"] == REPLY["say"] and res["debrief_ok"]
        assert "great" in res["speed"]
    finally:
        api.close()
    bad = FakeOpenAI(status=401)
    try:
        res = pv.verify({"provider": "openai", "base_url": bad.base, "api_key": "x", "model": "m"})
        assert not res["ok"] and "refused" in res["error"]
    finally:
        bad.close()
    res = pv.verify({"provider": "ollama", "base_url": "http://127.0.0.1:9/v1", "api_key": "", "model": "m"})
    assert not res["ok"] and "Is Ollama running" in res["error"], res


def test_a_session_coached_through_an_openai_style_endpoint():
    api = FakeOpenAI(reject={"json_schema"})
    d = tempfile.mkdtemp()
    try:
        prof = {"provider": "custom", "base_url": api.base, "api_key": "sk-secret-xyz", "model": "m",
                "debrief_model": ""}
        C.run_sim(dict(DEFAULTS, llm_mode="live", llm_profile=prof), 2, d, quiet=True)
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = load_events(sess)
        said = [e["text"] for e in evs if e["ev"] == "tip_spoken"]
        assert REPLY["say"] in said, said[:5]
        posts = [r for r in api.requests if r.get("body")]
        assert len(posts) >= 5 and all(r["body"]["model"] == "m" for r in posts)
        meta = json.load(open(os.path.join(sess, "meta.json")))
        assert "api_key" not in json.dumps(meta)                                 # the key never reaches recordings
        for name in os.listdir(sess):
            if not name.endswith(".gz"):
                assert "sk-secret-xyz" not in open(os.path.join(sess, name), errors="replace").read(), name
        assert meta["config"]["llm_profile"]["model"] == "m"
    finally:
        api.close()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as e:
                failed += 1
                import traceback
                traceback.print_exc()
                print("FAIL", name, e)
    sys.exit(1 if failed else 0)
