"""LLM providers for the coach, and saved connections ("profiles").

The coach needs one thing from a model: fast, structured JSON answers. Two
kinds of API cover almost everything:

- Anthropic's Messages API (native: structured outputs, prompt caching).
- The OpenAI-style Chat Completions API, which OpenAI, Google Gemini,
  OpenRouter, GitHub Copilot, Ollama, LM Studio and most other services and
  local servers speak.

Different services accept different options, so the OpenAI-style client
adapts: if a service rejects an option (strict JSON schemas, reasoning effort,
the name of the token limit), it's dropped or swapped and remembered for the
rest of the session. Weaker models that don't follow the schema exactly get
their answer repaired into the shape the coach expects.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid

from . import keystore
from .llm import RESPONSE_SCHEMA, ClaudeClient, LLMError

PROVIDERS = {
    "anthropic": {
        "label": "Anthropic (Claude)", "kind": "anthropic", "base_url": "https://api.anthropic.com/v1",
        "key": "API key", "key_url": "https://platform.claude.com/settings/keys",
        "fast": ["haiku"], "smart": ["sonnet", "opus"],
        "note": "Needs an API key from the Claude Console, billed per use. A Claude.ai Pro or Max plan doesn't include API access.",
    },
    "openai": {
        "label": "OpenAI", "kind": "openai", "base_url": "https://api.openai.com/v1",
        "key": "API key", "key_url": "https://platform.openai.com/api-keys",
        "fast": ["luna", "mini", "nano", "flash"], "smart": ["sol", "astra"], "reasoning": "low",
        "token_param": "max_completion_tokens",
        "note": "Needs an API key from the OpenAI platform, billed per use. A ChatGPT Plus or Pro plan doesn't include API access.",
    },
    "gemini": {
        "label": "Google Gemini", "kind": "openai", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key": "API key", "key_url": "https://aistudio.google.com/apikey",
        "fast": ["flash-lite", "flash"], "smart": ["pro"], "reasoning": "low",
        "note": "Needs a Gemini API key from Google AI Studio. There's a free tier with rate limits.",
    },
    "copilot": {
        "label": "GitHub Copilot (experimental)", "kind": "openai", "base_url": "https://api.githubcopilot.com",
        "key": "GitHub sign-in token", "key_url": "https://cli.github.com/",
        "headers": {"Copilot-Integration-Id": "vscode-chat", "Editor-Version": "ac-coach/1"},
        "fast": ["haiku", "flash", "luna", "mini"], "smart": ["sonnet", "sol"],
        "note": "Uses your Copilot subscription. Install the GitHub CLI, run 'gh auth login', then press "
                "'Use GitHub CLI sign-in'. Experimental: this is Copilot's chat API as other third-party "
                "tools use it, and GitHub can change it.",
    },
    "openrouter": {
        "label": "OpenRouter (hundreds of models)", "kind": "openai", "base_url": "https://openrouter.ai/api/v1",
        "key": "API key", "key_url": "https://openrouter.ai/keys",
        "fast": ["haiku", "flash", "mini", "luna"], "smart": ["sonnet", "pro", "sol"],
        "note": "One key for models from many companies, billed per use.",
    },
    "ollama": {
        "label": "Ollama (local, free)", "kind": "openai", "base_url": "http://localhost:11434/v1",
        "key": None, "key_url": "https://ollama.com/download", "local": True, "timeout": 20.0,
        "note": "Runs on your PC. Install Ollama, then pull a model (for example: ollama pull qwen3:8b). "
                "It competes with the game for your graphics card, and small models coach less well.",
    },
    "lmstudio": {
        "label": "LM Studio (local, free)", "kind": "openai", "base_url": "http://localhost:1234/v1",
        "key": None, "key_url": "https://lmstudio.ai/", "local": True, "timeout": 20.0,
        "note": "Runs on your PC. In LM Studio, load a model and start the local server (Developer tab).",
    },
    "custom": {
        "label": "Other (OpenAI-compatible endpoint)", "kind": "openai", "base_url": "",
        "key": "API key (if needed)", "key_url": None, "optional_key": True, "timeout": 20.0,
        "note": "Any service or server that speaks the OpenAI Chat Completions API: Groq, Together, "
                "DeepSeek, Mistral, vLLM, LiteLLM, Azure, and so on. Enter its base URL (ending in /v1 for most).",
    },
}


# --------------------------------------------------------------- OpenAI-style client
SCHEMA_HINT = ("\n\nReply with one JSON object only, no other text, matching this JSON schema:\n"
               + json.dumps(RESPONSE_SCHEMA, separators=(",", ":")))


class OpenAICompatClient:
    def __init__(self, base_url, key, model, timeout=8.0, headers=None, reasoning=None, token_param="max_tokens"):
        self.base = base_url.rstrip("/")
        self.key, self.model, self.timeout = key, model, timeout
        self.headers = dict(headers or {})
        # options that this service may or may not accept; adjusted on the fly
        self.opts = {"format": "json_schema", "reasoning": reasoning, "token_param": token_param}

    def _post(self, path, body, timeout):
        h = {"content-type": "application/json", **self.headers}
        if self.key:
            h["authorization"] = f"Bearer {self.key}"
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode("utf-8"), method="POST", headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8")), r.headers.get("x-request-id")
        except urllib.error.HTTPError as e:
            raise LLMError(f"HTTP {e.code}: {_error_text(e)}".strip(), e.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LLMError(f"network: {e}") from None

    def _body(self, system, user_text, max_tokens, model, structured):
        fmt = self.opts["format"] if structured else None
        sys_text = system + (SCHEMA_HINT if structured and fmt != "json_schema" else "")
        body = {"model": model or self.model,
                "messages": [{"role": "system", "content": sys_text}, {"role": "user", "content": user_text}],
                self.opts["token_param"]: max_tokens}
        if fmt == "json_schema":
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "coach_reply", "strict": True, "schema": RESPONSE_SCHEMA}}
        elif fmt == "json_object":
            body["response_format"] = {"type": "json_object"}
        if self.opts["reasoning"] and structured:
            body["reasoning_effort"] = self.opts["reasoning"]
        return body

    def _adapt(self, err):
        """A 400 about an option: drop or swap it. Returns False if there's nothing left to try."""
        msg = str(err).lower()
        if self.opts["reasoning"] and ("reasoning" in msg):
            self.opts["reasoning"] = None
            return True
        if ("max_tokens" in msg or "max_completion_tokens" in msg) and not self.opts.get("swapped"):
            self.opts["token_param"] = "max_completion_tokens" if self.opts["token_param"] == "max_tokens" \
                else "max_tokens"
            self.opts["swapped"] = True
            return True
        if "response_format" in msg or "json_schema" in msg or "schema" in msg or "json" in msg:
            if self.opts["format"] == "json_schema":
                self.opts["format"] = "json_object"
                return True
            if self.opts["format"] == "json_object":
                self.opts["format"] = None
                return True
        if self.opts["reasoning"]:
            self.opts["reasoning"] = None
            return True
        if self.opts["format"] == "json_schema":
            self.opts["format"] = "json_object"
            return True
        return False

    def _call(self, system, user_text, max_tokens, model, timeout, structured):
        last = None
        for _ in range(5):
            try:
                return self._post("/chat/completions", self._body(system, user_text, max_tokens, model, structured),
                                  timeout)
            except LLMError as e:
                last = e
                if e.status not in (400, 422) or not self._adapt(e):
                    raise
        raise last

    def coach(self, system, user_text, max_tokens=700):
        # reasoning models count their thinking against the limit, so give them room
        limit = max_tokens * (4 if self.opts["reasoning"] else 1)
        data, rid = self._call(system, user_text, limit, None, self.timeout, True)
        text, finish = _message_text(data)
        if finish == "length":
            raise LLMError("response cut off (token limit)")
        resp = parse_reply(text)
        usage = data.get("usage") or {}
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        usage = dict(usage, cache_read_input_tokens=cached, input_tokens=usage.get("prompt_tokens"),
                     output_tokens=usage.get("completion_tokens"))
        return resp, text, usage, rid

    def write(self, system, user_text, model=None, max_tokens=6000, timeout=120.0):
        data, rid = self._call(system, user_text, max_tokens, model, timeout, False)
        text, _ = _message_text(data)
        usage = data.get("usage") or {}
        return text, dict(usage, input_tokens=usage.get("prompt_tokens"),
                          output_tokens=usage.get("completion_tokens")), rid

    def list_models(self, timeout=10.0):
        h = dict(self.headers)
        if self.key:
            h["authorization"] = f"Bearer {self.key}"
        req = urllib.request.Request(self.base + "/models", headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise LLMError(f"HTTP {e.code}: {_error_text(e)}".strip(), e.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LLMError(f"network: {e}") from None
        items = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
        out = []
        for m in items or []:
            mid = m.get("id") if isinstance(m, dict) else str(m)
            if not mid:
                continue
            eps = m.get("supported_endpoints") if isinstance(m, dict) else None
            if eps and not any("chat/completions" in e for e in eps):
                continue
            if isinstance(m, dict) and m.get("model_picker_enabled") is False and "githubcopilot" in self.base:
                continue
            out.append(mid.removeprefix("models/"))
        return sorted(set(out))


class AnthropicClient(ClaudeClient):
    def __init__(self, base_url, key, model, timeout=8.0):
        super().__init__(key, model, timeout, url=base_url.rstrip("/") + "/messages")
        self.base = base_url.rstrip("/")

    def list_models(self, timeout=10.0):
        from .llm import API_VERSION
        req = urllib.request.Request(self.base + "/models?limit=100",
                                     headers={"x-api-key": self.key, "anthropic-version": API_VERSION})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise LLMError(f"HTTP {e.code}: {_error_text(e)}".strip(), e.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LLMError(f"network: {e}") from None
        return sorted({m["id"] for m in data.get("data", []) if m.get("id")})


def _error_text(e):
    try:
        body = e.read().decode("utf-8", "replace")
    except OSError:
        return ""
    try:
        d = json.loads(body)
    except ValueError:
        return body[:300]
    err = d.get("error", d) if isinstance(d, dict) else d
    if isinstance(err, list) and err:
        err = err[0].get("error", err[0]) if isinstance(err[0], dict) else err[0]
    if isinstance(err, dict):
        return str(err.get("message") or err)[:400]
    return str(err)[:400]


def _message_text(data):
    try:
        choice = data["choices"][0]
    except (KeyError, IndexError, TypeError):
        raise LLMError(f"unexpected response: {str(data)[:200]}") from None
    msg = choice.get("message") or {}
    text = msg.get("content")
    if isinstance(text, list):       # some servers return content parts
        text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
    if not text:
        raise LLMError(f"empty answer (finish_reason={choice.get('finish_reason')})")
    return text, choice.get("finish_reason")


REPLY_DEFAULTS = {"say": "", "plans": [], "notes": "", "lap_focus": "", "push_change": 0}


def parse_reply(text):
    """The coach's JSON from a model's answer, repaired into the expected shape."""
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    s = re.sub(r"<think>.*?</think>", "", s, flags=re.S).strip()     # local reasoning models
    try:
        d = json.loads(s)
    except ValueError:
        start, end = s.find("{"), s.rfind("}")
        if start < 0 or end <= start:
            raise LLMError("response wasn't JSON") from None
        try:
            d = json.loads(s[start:end + 1])
        except ValueError:
            raise LLMError("response wasn't valid JSON") from None
    if not isinstance(d, dict):
        raise LLMError("response wasn't a JSON object")
    out = dict(REPLY_DEFAULTS)
    out.update({k: d[k] for k in REPLY_DEFAULTS if k in d and d[k] is not None})
    if not isinstance(out["plans"], list):
        out["plans"] = []
    out["plans"] = [p for p in out["plans"] if isinstance(p, dict) and isinstance(p.get("corner"), int)]
    try:
        out["push_change"] = float(out["push_change"])
    except (TypeError, ValueError):
        out["push_change"] = 0.0
    for k in ("say", "notes", "lap_focus"):
        out[k] = str(out[k])
    return out


# --------------------------------------------------------------- clients and model choice
def make_client(profile, timeout=None, model=None):
    p = PROVIDERS.get(profile["provider"], PROVIDERS["custom"])
    base = (profile.get("base_url") or p["base_url"]).rstrip("/")
    key = profile.get("api_key") or ""
    model = model or profile.get("model") or ""
    t = timeout or profile.get("timeout") or p.get("timeout") or 8.0
    if p["kind"] == "anthropic":
        return AnthropicClient(base, key, model, t)
    return OpenAICompatClient(base, key, model, t, headers=p.get("headers"), reasoning=p.get("reasoning"),
                              token_param=p.get("token_param", "max_tokens"))


def rank_models(provider, models, purpose="fast"):
    """Order models with the likeliest good choice first."""
    p = PROVIDERS.get(provider, {})
    words = p.get("fast" if purpose == "fast" else "smart") or \
        (["haiku", "flash", "luna", "mini", "nano", "small"] if purpose == "fast" else ["sonnet", "pro", "large", "sol"])
    skip = ("embed", "tts", "whisper", "audio", "image", "realtime", "transcribe", "moderation", "search",
            "dall-e", "vision-preview", "guard")

    def score(m):
        low = m.lower()
        bad = any(w in low for w in skip)
        hit = next((i for i, w in enumerate(words) if w in low), len(words))
        dated = bool(re.search(r"\d{4}-?\d{2}-?\d{2}", low))       # prefer aliases over dated snapshots
        return (bad, hit, dated, -_version_key(low), low)
    return sorted(models, key=score)


def _version_key(name):
    nums = re.findall(r"\d+(?:\.\d+)?", name)
    try:
        return float(nums[0]) if nums else 0.0
    except ValueError:
        return 0.0


# --------------------------------------------------------------- verification
def verify(profile, progress=lambda msg: None):
    """Two real coaching requests (and one for the debrief model). Returns a result dict."""
    from .llm import build_system_prompt, sample_corner_request
    from .sim import build_test_track
    from .track import TrackModel, read_ai_spline
    import tempfile
    tmp = tempfile.mkdtemp(prefix="accoach_verify_")
    track = TrackModel(*read_ai_spline(build_test_track(os.path.join(tmp, "t.ai"))))
    system = build_system_prompt("test car", "test track", track)
    req = sample_corner_request()
    client = make_client(profile, timeout=max(20.0, profile.get("timeout") or 0))
    result = {"ok": False, "times": [], "sample": None, "cached": False, "error": None, "debrief_ok": None}
    try:
        for n in range(2):
            progress(f"Asking the coach a test question ({n + 1} of 2)...")
            t0 = time.perf_counter()
            resp, _raw, usage, _rid = client.coach(system, json.dumps(req))
            result["times"].append(time.perf_counter() - t0)
            result["cached"] = result["cached"] or bool((usage or {}).get("cache_read_input_tokens"))
        result["sample"] = resp.get("say") or "(the coach chose to say nothing, which is allowed)"
        result["ok"] = True
        result["options"] = dict(getattr(client, "opts", {}))
    except LLMError as e:
        result["error"] = explain_error(profile, e)
        return result
    dm = profile.get("debrief_model")
    if dm and dm != profile.get("model"):
        progress("Checking the debrief model...")
        try:
            client.write("Reply with the single word OK.", "Ready?", model=dm, max_tokens=50, timeout=60.0)
            result["debrief_ok"] = True
        except LLMError as e:
            result["debrief_ok"] = False
            result["debrief_error"] = explain_error(profile, e)
    best = min(result["times"])
    result["speed"] = ("great for live coaching" if best < 2.5 else
                       "fine; tips may come a little late on short straights" if best < 4.5 else
                       "slow; many tips will come too late to use. A faster model is a good idea")
    return result


def explain_error(profile, e):
    msg, code = str(e), getattr(e, "status", None)
    p = PROVIDERS.get(profile["provider"], {})
    if code in (401, 403):
        return f"The service refused the {p.get('key') or 'key'} ({msg}). Check it's copied in full and still active."
    if code == 404:
        return f"Not found ({msg}). Check the model name" + (" and the base URL." if p.get("local") or
                                                             profile["provider"] == "custom" else ".")
    if code == 429:
        return f"Rate limited or out of credit ({msg}). Check your plan or billing with the provider."
    if "network" in msg:
        if p.get("local"):
            return f"Couldn't reach {profile.get('base_url') or p['base_url']}. Is {p['label'].split(' (')[0]} running?"
        return f"Couldn't reach the service ({msg}). Check your internet connection."
    return msg


# --------------------------------------------------------------- saved connections
class ProfileStore:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "llm_profiles.json")
        self.active, self.profiles = None, []
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            self.active, self.profiles = d.get("active"), list(d.get("profiles", []))
        except (OSError, ValueError):
            pass

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "active": self.active, "key_storage": keystore.scheme(),
                       "profiles": self.profiles}, f, indent=2)
        os.replace(tmp, self.path)

    def get(self, pid, with_key=True):
        for p in self.profiles:
            if p["id"] == pid:
                out = dict(p)
                if with_key:
                    try:
                        out["api_key"] = keystore.unprotect(p.get("key", ""))
                    except (OSError, ValueError):
                        out["api_key"] = ""
                out.pop("key", None)
                return out
        return None

    def put(self, profile, verified=None):
        """Save a connection (the key encrypted). Returns its id."""
        p = {k: v for k, v in profile.items() if k != "api_key"}
        p["key"] = keystore.protect(profile.get("api_key") or "")
        p.setdefault("id", uuid.uuid4().hex[:10])
        if verified is not None:
            p["verified"] = verified
        self.profiles = [q for q in self.profiles if q["id"] != p["id"]]
        self.profiles.insert(0, p)
        self.active = p["id"]
        self.save()
        return p["id"]

    def delete(self, pid):
        self.profiles = [q for q in self.profiles if q["id"] != pid]
        if self.active == pid:
            self.active = self.profiles[0]["id"] if self.profiles else None
        self.save()

    def active_profile(self):
        return self.get(self.active) if self.active else None


def describe(profile):
    p = PROVIDERS.get(profile.get("provider"), {})
    return f"{p.get('label', profile.get('provider')).split(' (')[0]} · {profile.get('model')}"


def import_legacy_key(store, data_dir, cfg):
    """An Anthropic key from earlier versions (data/anthropic_api_key.txt) becomes a saved connection."""
    from .llm import find_api_key_info
    if any(p.get("provider") == "anthropic" for p in store.profiles):
        return None
    key, source, _ = find_api_key_info(cfg, data_dir)
    if not key:
        return None
    return store.put({"provider": "anthropic", "base_url": PROVIDERS["anthropic"]["base_url"],
                      "model": cfg.get("llm_model") or "claude-haiku-5-5",
                      "debrief_model": cfg.get("llm_debrief_model") or "claude-sonnet-5-5",
                      "api_key": key, "imported_from": source})
