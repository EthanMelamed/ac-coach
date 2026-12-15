"""Main coaching loop: telemetry in, voice out, everything recorded."""

import json
import logging
import math
import os
import time

from .assess import Assessor
from .balance import BalanceTracker
from .audio import IS_WIN, ClipLibrary, ConsoleOut, Scheduler, Speaker, WinOut
from .brakecall import BrakeCaller, size_for
from .curriculum import Curriculum
from .language import LanguageTracker
from .livecues import LiveCues
from .dynamics import Dynamics
from collections import deque

from .envelope import G, Envelope
from .llm import ClaudeClient, LLMCoach, build_system_prompt, find_api_key_info, mask_key, sanitize_speech
from .profile import Profile
from .recorder import SessionRecorder
from .shm import AC_LIVE, AC_OFF, AC_PAUSE
from .marshals import MarshalCues
from .track import TrackModel, load_track

log = logging.getLogger("accoach")

DEFAULTS = {
    "ac_root": "C:/Program Files (x86)/Steam/steamapps/common/assettocorsa",
    "ai_spline_override": "",
    "cue_mode": "voice",
    "lead_text": "Start braking",
    "now_text": "Now",
    "cue_offset_s": 0.30,
    "auto_calibrate": True,
    "push_level": 0.90,
    "auto_push": True,
    "tyre_grip_g": 1.0,
    "brake_grip_g": None,
    "min_brake_drop_kmh": 10,
    "push_min": 0.85,
    "approach_lines": True,
    "gas_calls": True,
    "instant_feedback": True,
    "session_plan": True,
    "feedback": "normal",
    "car_half_width_m": 0.9,
    "voice": "",
    "voice_rate": 2,
    "record_sessions": True,
    "record_frames": True,
    "telemetry_hz": 50,
    "llm_mode": "auto",
    "llm_model": "claude-haiku-5-5",
    "llm_debrief_model": "claude-sonnet-5-5",
    "llm_timeout_s": 6.0,
    "llm_mock_latency_s": 1.2,
    "auto_debrief": True,
    "speech_words_per_s": 2.6,
    "voice_engine": "auto",
    "piper_voice": "en_US-lessac-medium",
    "voice_speed": 1.1,
    "learning_lap": True,
    "calls_in_traffic": False,
    "cold_tyre_c": 50.0,
    "cold_push_drop": 0.08,
    "line_cues": True,
    "marshal_cues": True,
}


def load_config(path):
    cfg = dict(DEFAULTS)
    if os.path.isfile(path):
        with open(path) as f:
            cfg.update(json.load(f))
    else:
        with open(path, "w") as f:
            json.dump(DEFAULTS, f, indent=2)
    cfg.pop("log_csv", None)            # replaced by record_sessions in 1.1
    return cfg


def _safe(name):
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name) or "unknown"


def _r(x, n=2):
    return None if x is None else round(x, n)


def fmt_lap(sec):
    m, s = divmod(sec, 60)
    return f"{int(m)}:{s:05.2f}"


class Coach:
    def __init__(self, cfg, source, data_dir, clock=time.perf_counter, realtime=True,
                 out=None, verbose=True, session_kind="sessions", start_state=None):
        self.cfg, self.src, self.data_dir = cfg, source, data_dir
        self.clock, self.realtime, self.verbose = clock, realtime, verbose
        self.session_kind = session_kind
        self.state_path = os.path.join(data_dir, "state.json")
        self.state = self._load_state()
        self.start_state = start_state          # replay: exact state the recorded session started from
        self.rec = None
        self.out = out or (WinOut(clock) if IS_WIN and realtime else ConsoleOut(clock, quiet=not verbose))
        engine = None
        if realtime and start_state is None:
            from .voices import make_engine
            engine = make_engine(cfg, data_dir)
        self.clips = ClipLibrary(os.path.join(data_dir, "voice"), cfg["voice_rate"], cfg["voice"] or None,
                                 render=start_state is None, engine=engine)
        if start_state and start_state.get("clip_durations"):
            self.clips.preset(start_state["clip_durations"])
        self.sched = Scheduler(self.out, clock)
        self.sched.events = self.emit
        self.caller = BrakeCaller(self.sched, self.clips, cfg["cue_mode"],
                                  self.state.get("cue_offset", cfg["cue_offset_s"]), cfg["auto_calibrate"],
                                  cfg["min_brake_drop_kmh"] / 3.6, cfg["lead_text"], cfg["now_text"],
                                  approach=cfg["approach_lines"])
        self.caller.events = self.emit
        self.cues = LiveCues(self.sched, self.clips, self.caller, gas=cfg["gas_calls"],
                             verdicts=cfg["instant_feedback"], line=cfg.get("line_cues", True))
        self.posts = MarshalCues(self.sched, self.clips, self.caller, enabled=cfg.get("marshal_cues", True))
        self.posts.events = self.emit
        self._calls_seen = {}
        self.cues.events = self.emit
        self.caller.on_approach = self._approach_spoken
        self.cues.on_approach = self._approach_spoken
        self.cues.floor_of = lambda n: self.floors.get(n)
        self.cues.on_pass_done = self._pass_done
        self.caller.on_skill = self._skill_changed
        self.plan = Curriculum(enabled=cfg["session_plan"])
        self._announce_keys = set()
        self.caller.override = lambda c, p: self.plan.apply(c, p)
        self._skill_notes = {}
        self.clips.ensure(self.cues.texts() + self.posts.texts())
        self.floors, self._floors_changed = {}, False
        self.lang = LanguageTracker()
        if not self.caller.prepare() and IS_WIN and realtime:
            log.warning("Windows speech didn't render, so brake cues will use beeps. See README > Troubleshooting.")
            self.caller.mode = "beep"
        if start_state and start_state.get("cue_mode"):
            self.caller.mode = start_state["cue_mode"]
        self.speaker = Speaker(self.clips, self.sched, clock, realtime, next_cue=self.caller.next_cue_time)
        self.speaker.events = self.emit
        self.caller.request_clips = self.speaker.prerender
        self.speaker.next_cue = self._next_cue
        self.llm_notes, self.lap_focus = "", ""
        self.llm_said = deque(maxlen=6)
        self._fallback = {}
        self._idx = self._v = None
        self._last_lap_clean = False
        self._last_llm_say_t = -1e9
        self.cold = None
        self.traffic = None
        self.learning = False
        self._dir_votes = []
        self._off_since = None
        self.llm = self._make_llm(start_state)
        self.dyn = Dynamics()
        self.balance = BalanceTracker()
        self.session = None
        self.track = self.profile = self.env = self.assessor = None
        self.push = cfg["push_level"]
        self.hint = None
        self.last_s = None
        self.laps_seen = None
        self.lap_no = 0
        self.trace = None
        self.spoken = {}
        self.lap_results = []
        self.lap_summaries = []
        self.history = []
        self._last_tel_t = -1e9
        self._mapping = False
        self._pending_lap = None
        self._last_tip_t = -1e9
        self._calm_since = None
        self._last_status = None
        self._t = 0.0
        if realtime:
            self.sched.start()

    # ---------- LLM ----------
    def _make_llm(self, start_state):
        cfg = self.cfg
        mode = cfg["llm_mode"]
        recorded = (start_state or {}).get("llm_recorded")
        if mode == "recorded" and not recorded:
            log.info("This recording has no coach answers to replay; using built-in rules.")
            mode = "off"
        client = None
        profile = cfg.get("llm_profile")
        if mode in ("auto", "live") and not profile:
            from .providers import ProfileStore
            profile = ProfileStore(self.data_dir).active_profile()    # a connection saved in the app
        if mode in ("auto", "live") and profile:
            from .providers import PROVIDERS, describe, make_client
            prov = PROVIDERS.get(profile["provider"], {})
            client = make_client(profile, timeout=max(cfg["llm_timeout_s"], prov.get("timeout") or 0))
            mode, self.llm_profile = "live", profile
            cfg["llm_model"] = profile.get("model") or cfg["llm_model"]
            cfg["llm_debrief_model"] = profile.get("debrief_model") or cfg["llm_model"]
            log.info("Coach connection: %s", describe(profile))
        elif mode in ("auto", "live"):
            key, source, _notes = find_api_key_info(cfg, self.data_dir)
            if key:
                mode = "live"
                log.info("Anthropic API key from %s: %s", source, mask_key(key))
                client = ClaudeClient(key, cfg["llm_model"], cfg["llm_timeout_s"],
                                      url=cfg.get("llm_api_url") or "https://api.anthropic.com/v1/messages")
            else:
                if mode == "live":
                    log.warning("llm_mode is 'live' but no Anthropic API key was found. See README > LLM coach.")
                else:
                    log.info("No Anthropic API key found: coaching with the built-in rules only.")
                mode = "off"
        self.llm_mode = mode
        if mode == "off":
            return None
        log.info("LLM coach: %s%s", mode, f" ({cfg['llm_model']})" if mode == "live" else "")
        return LLMCoach(mode, client, self.realtime, self.clock, cfg["llm_mock_latency_s"], recorded,
                        on_exchange=self._on_exchange)

    def _on_exchange(self, ex):
        if self.rec:
            self.rec.llm(ex.record())
        self.emit("llm_response" if not ex.error else "llm_error", t=ex.t_ready, seq=ex.seq, kind=ex.kind,
                  key=ex.key, latency_s=None if ex.latency is None else round(ex.latency, 3),
                  error=ex.error, say=(ex.response or {}).get("say"),
                  plans=len((ex.response or {}).get("plans", [])))

    def _next_cue(self):
        times = [x for x in (self.caller.next_cue_time(), self.sched.next_time("gas")) if x is not None]
        return min(times) if times else None

    def _approach_spoken(self, corner):
        self.lang.spoken(corner)

    def _pass_done(self, corner, said, seen):
        for r in self.lang.reactions_done(corner, said, seen):
            self.emit("reaction_result", corner=corner, **r)

    def _skill_changed(self, corner, old, new):
        """Tell the coach when the brake point moves because your braking changed."""
        if old is None:
            return
        before = max(0.55, min(1.0, old * 1.08))
        after = self.caller.call_scale(corner)
        if abs(after - before) >= 0.05:
            self._skill_notes[corner] = (f"brake call now assumes {round(after * 100)}% of the model's braking "
                                         f"(was {round(before * 100)}%): "
                                         + ("they're braking harder, so the call moved later"
                                            if after > before else "they're braking softer, so the call moved earlier"))

    def _talk_seconds(self):
        """Seconds from now until the next braking call starts."""
        nxt = self.caller.next_cue_time()
        if nxt is not None:
            return max(0.0, nxt - self._t)
        if self._idx is None or not self.profile or not self.profile.zones:
            return 6.0
        tr = self.track
        dist = min(tr.gap(self._idx, b) * tr.ds for b, _ in self.profile.zones)
        return max(0.0, dist / max(self._v or 10.0, 8.0) - 1.5)

    def _max_words(self, secs):
        spare = secs - self.llm.latency_estimate() - 0.8
        return int(max(0.0, min(40.0, spare * self.cfg["speech_words_per_s"])))

    def _attempts(self, corner, n=3):
        out = []
        for lap, r in reversed(self.history):
            if r.log.corner.number != corner:
                continue
            d = r.details
            out.append({"lap": lap, "loss_s": round(r.loss, 2), "brake_delta_m": _r(d.get("brake_delta_m"), 1),
                        "brake_first_second_use": d.get("brake_first_second_use"),
                        "brake_release_s": d.get("brake_release_s"), "v_min_kmh": _r(d["v_min"], 1),
                        "grip_use": _r(d["grip_use"], 2), "off_track": d["off_track"],
                        "lockup_s": _r(d["lockup_s"], 2), "balance": d.get("balance"), "tip": r.issue})
            if len(out) >= n:
                break
        return list(reversed(out))

    def corner_size(self, c):
        """What kind of stop a corner needs on the ideal lap: lift, dab, brake or big."""
        p = self.profile
        if c.brake_idx is None:
            return None
        return size_for(p.speed[c.brake_idx] - p.speed[c.min_idx])

    def _approach_room(self, c):
        """Seconds available for an approach line before this corner's call."""
        p, tr = self.profile, self.track
        cs = tr.corners
        prev = cs[(cs.index(c) - 1) % len(cs)]
        if c.brake_idx is not None:
            start = self.caller.region_start.get(c.min_idx, prev.min_idx)
            return max(0.0, p.time_between(start, c.brake_idx) - 1.6)
        return max(0.0, p.time_between(prev.i1, c.i0) - 0.6)

    def _corner_info(self, c, metres_ahead=None):
        p = self.profile
        plan = {k: v for k, v in self.caller.stored_plan(c.number).items() if k not in ("size", "custom_words")}
        return {"corner": c.number, "name": c.name, "direction": "right" if c.direction > 0 else "left",
                "has_braking": c.brake_idx is not None, "stop": self.corner_size(c),
                "speed_drop_kmh": _r((p.speed[c.brake_idx] - p.speed[c.min_idx]) * 3.6, 0)
                if c.brake_idx is not None else None,
                "metres_ahead": metres_ahead, "approach_room_s": _r(self._approach_room(c), 1),
                "ideal_entry_kmh": _r(p.speed[c.brake_idx] * 3.6, 0) if c.brake_idx is not None else None,
                "ideal_min_kmh": _r(p.speed[c.min_idx] * 3.6, 0),
                "plan": plan, "recent": self._attempts(c.number),
                "instructions": self.lang.history(c.number)}

    def _next_corners(self, after, k=2):
        tr = self.track
        cs = tr.corners
        i = next((j for j, c in enumerate(cs) if c.number == after), -1)
        out = []
        for c in (cs[(i + j) % len(cs)] for j in range(1, len(cs) + 1)):
            if len(out) >= k:
                break
            ahead = tr.gap(self._idx or 0, c.i0) * tr.ds
            if ahead > tr.length - 400:
                ahead = 0.0                     # already into it
            out.append(self._corner_info(c, round(ahead)))
        return out

    def _check_calls(self, res, cue):
        """A call you didn't follow (a "Brake!" shout, or a "Now" you braked well after
        or not at all): who was right? Judged by how the corner actually went: over
        the car's limit, or over the target and the front washed out or the car went
        off, means the call was right. Made it at or under the target, or over it
        but clean, means you were (the call was cautious)."""
        c, d = res.log.corner, res.details
        rank = {"shout": 3, "ignored": 2, "late": 1}
        worst = None
        for o in list(self.caller.call_log):
            if self.caller.zone_corner.get(o["zone"]) != c.number or o["seq"] <= self._calls_seen.get(c.number, 0):
                continue
            self._calls_seen[c.number] = o["seq"]
            delta = o.get("delta_m")
            if o.get("urgent"):
                kind = "shout"
            elif o.get("cued") and (delta is None or delta > 10):
                kind = "ignored" if delta is None else "late"
            else:
                continue
            if worst is None or rank[kind] > rank[worst[0]]:
                worst = (kind, o)
        if worst is None:
            return None
        kind, o = worst
        delta = o.get("delta_m")
        v_min, ideal = d.get("v_min"), d.get("v_min_ideal")
        if v_min is None or ideal is None:
            return None
        lim = self.limit_profile.speed[c.min_idx] * 3.6 if self.limit_profile else ideal / 0.9
        over = v_min - ideal
        if v_min > lim:
            right, why = "coach", f"{v_min:.0f} km/h is over what the car can do there ({lim:.0f})"
        elif over > 2 and (cue.get("pushed") or cue.get("slid") or d.get("off_track")):
            what = "went off" if d.get("off_track") else "the car slid" if cue.get("slid") else "the front washed out"
            right, why = "coach", f"{over:.0f} km/h over the target and {what}"
        elif over > 2:
            right, why = "driver", f"{over:.0f} km/h over the target and still clean: the call was cautious"
        else:
            right = "driver"
            how = "braking later" if kind == "late" else "without that brake"
            why = f"made the corner at {v_min:.0f} km/h (target {ideal:.0f}) {how}"
            if cue.get("pushed") or cue.get("slid"):
                why += "; the " + ("slide" if cue.get("slid") else "understeer") + " there came from something else"
        rec = {"call": {"shout": 'the "Brake!" shout', "ignored": "the braking call (no brake)",
                        "late": f"the braking call (braked {delta or 0:.0f} m after it)"}[kind],
               "size": o.get("size"), "right": right, "why": why,
               "v_min_kmh": round(v_min), "target_kmh": round(ideal), "limit_kmh": round(lim)}
        self.emit("call_check", corner=c.number, name=c.name, **rec)
        self.info(f"  {c.name}: {rec['call']}: {'the coach was' if right == 'coach' else 'you were'} right ({why})")
        return rec

    def _corner_request(self, res, instant=None, outcome=None, check=None):
        c, d = res.log.corner, res.details
        secs = self._talk_seconds()
        measured = {k: (_r(v, 3) if isinstance(v, float) else v) for k, v in d.items() if k != "rule_tip"}
        previous = self._attempts(c.number, 4)[:-1]
        said, cue = instant or ([], {})
        this = self._corner_info(c)
        return {
            "type": "corner", "lap": self.lap_no, "corner": c.number, "name": c.name,
            "direction": "right" if c.direction > 0 else "left",
            "stop": this["stop"], "speed_drop_kmh": this["speed_drop_kmh"],
            "plan_used": this["plan"], "measured": measured,
            "instant_said": said, "gas_cue": cue.get("gas_cue"), "gas_reaction_s": cue.get("gas_reaction_s"),
            "conditions_seen": cue.get("conditions_seen", []),
            "line_vs_ai_m": cue.get("line_vs_ai_m"), "call_check": check,
            "brake_point_basis": {"your_braking_vs_model_pct": None if self.caller.brake_skill.get(c.number) is None
                                  else round(self.caller.brake_skill[c.number] * 100),
                                  "call_assumes_pct": round(self.caller.call_scale(c.number) * 100),
                                  "change": self._skill_notes.pop(c.number, None)},
            "reaction_results": self.lang.reaction_summary(),
            "coaching": self.plan.corner_state(c.number),
            "instruction_result": outcome, "instructions": this["instructions"],
            "language_profile": self.lang.summary(),
            "time": {"corner_s": _r(res.time, 2), "ideal_s": _r(res.ideal_t, 2), "loss_s": _r(res.loss, 2),
                     "best_this_session_s": _r(min((r.time for _, r in self.history
                                                    if r.log.corner.number == c.number), default=res.time), 2)},
            "tyres_cold": bool(self.cold), "traffic_mode": bool(self.traffic), "out_lap": self.lap_no == 0,
            "learning_lap": bool(self.learning),
            "recent": previous, "rule_tip": d.get("rule_tip"), "next_corners": self._next_corners(c.number),
            "seconds_until_next_braking": _r(secs, 1), "max_words": self._max_words(secs),
            "push_level": self.push, "coach_notes": self.llm_notes, "lap_focus": self.lap_focus,
            "recent_said": list(self.llm_said),
        }

    def _apply_llm(self, ex):
        keys = ex.key if ex.kind == "multi" else [ex.key]
        resp = ex.response
        if ex.error or not isinstance(resp, dict):
            self.emit("llm_fallback", seq=ex.seq, reason=ex.error or "bad response")
            for k in keys:
                fb = self._fallback.pop(json.dumps(k), None)
                if fb:
                    fb()
            return
        for k in keys:
            self._fallback.pop(json.dumps(k), None)
        say = sanitize_speech(resp.get("say", ""))
        if say and self.llm_said and say == self.llm_said[-1] and self._t - self._last_llm_say_t < 20:
            self.emit("tip_dropped", text=say, reason="same as last time")
            say = ""
        important = any(json.dumps(k) in self._announce_keys for k in keys)
        for k in keys:
            self._announce_keys.discard(json.dumps(k))
        if say:
            self._last_llm_say_t = self._t
            secs = self._talk_seconds()
            if important:
                # a change in the session plan waits for a gap long enough to say it whole
                self.speaker.say(say, max_age=150.0, source="llm")
            else:
                self.speaker.say(say, max_age=10.0, deadline=self._t + secs + 0.3, source="llm")
            self.llm_said.append(say)
        corners = {c.number: c for c in self.track.corners}
        for plan in resp.get("plans", [])[:4]:
            n = plan.get("corner")
            if n in corners:
                before = self.caller.plans.get(n, {}).get("approach")
                applied = self.caller.set_plan(n, plan, size=self.corner_size(corners[n]))
                if applied["approach"] != before or n not in self.lang.pending:
                    last = next((r.details for _, r in reversed(self.history) if r.log.corner.number == n), None)
                    self.lang.instruct(n, applied["approach"], applied["style"], applied["target"], last)
                self.emit("plan_set", corner=n, plan=applied, asked=plan)
        self.llm_notes = str(resp.get("notes", ""))[:600]
        if resp.get("lap_focus"):
            self.lap_focus = str(resp["lap_focus"])[:80]
        if ex.kind in ("lap", "multi") and self.cfg["auto_push"]:
            change = max(-0.03, min(0.02, float(resp.get("push_change") or 0.0)))
            if change > 0 and not self._last_lap_clean:
                change = 0.0
            if abs(change) >= 0.005:
                self._set_push(round(self.push + change, 2), "coach")

    def _set_push(self, value, why):
        """Returns True if the push level changed (and the ideal lap was rebuilt)."""
        old = self.push
        self.push = max(self.cfg["push_min"], min(1.0, value))
        if self.push == old:
            return False
        self.state.setdefault("push", {})[self._push_key()] = self.push
        self.emit("push", old=old, new=self.push, why=why)
        if not self.llm:
            self.say(f"Push level {int(round(self.push * 100))} percent.", True)
        self._rebuild(f"push level ({why})")
        return True

    # ---------- recording ----------
    def emit(self, _ev, t=None, **data):
        if self.rec:
            if t is None:
                t = self.clock() if self.realtime else self._t
            self.rec.event(_ev, t, lap=self.lap_no, **data)

    def info(self, msg):
        log.info(msg)

    # ---------- persistence ----------
    def _load_state(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        self.state["cue_offset"] = round(self.caller.offset, 4)
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self.state_path, "w") as f:
            json.dump(self.state, f, indent=2)

    def _env_path(self, car):
        return os.path.join(self.data_dir, "cars", _safe(car) + ".json")

    def _steer_path(self, car):
        return os.path.join(self.data_dir, "cars", _safe(car) + ".steering.json")

    def _floors_path(self):
        car, track, layout = self.session
        return os.path.join(self.data_dir, "tracks", _safe(f"{car}__{track}__{layout or 'default'}") + ".json")

    def _save_car(self):
        if self.start_state or not self.session or not self.env:
            return
        self.env.save(self._env_path(self.session[0]))
        self.lang.save()
        try:
            os.makedirs(os.path.dirname(self._floors_path()), exist_ok=True)
            with open(self._floors_path(), "w") as fh:
                json.dump({"floors_kmh": {str(k): round(v * 3.6, 2) for k, v in self.floors.items()},
                           "brake_skill": {str(k): round(v, 4) for k, v in self.caller.brake_skill.items()},
                           "plan": self.plan.to_prior() if self.plan.laps else self.plan.prior},
                          fh, indent=2)
        except OSError:
            pass
        try:
            with open(self._steer_path(self.session[0]), "w") as fh:
                json.dump(self.balance.to_dict(), fh)
        except OSError:
            pass

    def _push_key(self):
        car, track, layout = self.session
        return f"{car}|{track}|{layout}"

    def say(self, text, force=False):
        if self.cfg["feedback"] != "off" or force:
            self.speaker.say(text)

    # ---------- session setup ----------
    def _start_session(self, f):
        self.session = (f.car, f.track, f.layout)
        ss = self.start_state
        self.balance = BalanceTracker()
        if ss:
            self.env = Envelope(self.cfg["tyre_grip_g"], self.cfg["brake_grip_g"])
            for k, v in ss.get("envelope", {}).items():
                setattr(self.env, k, list(v))
            self.env.fill_unseen()
            self.balance.load(ss.get("steer_model"))
            self.floors = {int(k): v / 3.6 for k, v in (ss.get("floors_kmh") or {}).items()}
            self.caller.brake_skill = {int(k): v for k, v in (ss.get("brake_skill") or {}).items()}
            self.plan = Curriculum(ss.get("plan_prior"), enabled=self.cfg["session_plan"])
            self.lang = LanguageTracker(snapshot=ss.get("language"))
            self.push = ss["push"]
            self.caller.offset = ss["cue_offset"]
        else:
            self.env = Envelope.load_or_new(self._env_path(f.car), self.cfg["tyre_grip_g"], self.cfg["brake_grip_g"])
            try:
                with open(self._steer_path(f.car)) as fh:
                    self.balance.load(json.load(fh))
            except (OSError, ValueError):
                pass
            self.push = max(self.cfg["push_min"],
                            self.state.get("push", {}).get(self._push_key(), self.cfg["push_level"]))
            self.floors, self.caller.brake_skill = {}, {}
            try:
                with open(self._floors_path()) as fh:
                    saved = json.load(fh)
                self.floors = {int(k): v / 3.6 for k, v in saved.get("floors_kmh", {}).items()}
                self.caller.brake_skill = {int(k): float(v) for k, v in saved.get("brake_skill", {}).items()}
                prior = saved.get("plan")
            except (OSError, ValueError, AttributeError):
                prior = None
            self.plan = Curriculum(prior, enabled=self.cfg["session_plan"])
            self.lang = LanguageTracker(os.path.join(self.data_dir, "driver.json"))
        self.learning = bool(self.cfg["learning_lap"]) and not self.env.known()
        if self.cfg["record_sessions"]:
            self.rec = SessionRecorder(self.data_dir, f.car, f.track, f.layout, self.cfg, kind=self.session_kind,
                                       record_frames=self.cfg["record_frames"] and self.session_kind == "sessions",
                                       extra_meta={"static": {"car": f.car, "track": f.track, "layout": f.layout,
                                                              "tyre_radius": list(f.tyre_radius or ())},
                                                   "start_state": {"push": self.push,
                                                                   "cue_offset": self.caller.offset,
                                                                   "envelope": self.env.to_dict(),
                                                                   "steer_model": self.balance.to_dict(),
                                                                   "floors_kmh": {str(k): round(v * 3.6, 3)
                                                                                  for k, v in self.floors.items()},
                                                                   "brake_skill": {str(k): v for k, v in
                                                                                   self.caller.brake_skill.items()},
                                                                   "plan_prior": self.plan.prior,
                                                                   "language": self.lang.to_dict()},
                                                   "cue_mode_used": self.caller.mode,
                                                   "clip_durations": self.clips.durations(
                                                       self.caller.all_texts() + self.cues.texts()
                                                       + ["beep_low", "beep_high"])})
            self.rec.write_json("envelope_start.json", self.env.to_dict())
            log.info("Recording to %s", self.rec.folder)
        self.info(f"\nCar: {f.car}   Track: {f.track} {f.layout}")
        track, path = None, None
        try:
            track, path = load_track(self.cfg["ac_root"], f.track, f.layout, self.cfg["ai_spline_override"] or None)
        except (OSError, ValueError) as e:
            log.warning("Couldn't read the AI line: %s", e)
        if track:
            self.info(f"AI line: {path}  ({track.length:.0f} m, {len(track.corners)} corners"
                      f"{', with track edges' if track.has_edges else ', no edge data'})")
            if track.edge_warning:
                log.warning(track.edge_warning)
            from . import trackinfo
            self.posts.load(self.cfg["ac_root"], f.track, f.layout, self.data_dir, background=self.realtime)
            info, ipath = trackinfo.find(f.track, f.layout, self.data_dir)
            named = trackinfo.apply(track, info)
            if info:
                self.info(f"Official corner names: {ipath} ({named} of {len(track.corners)} corners named"
                          + ("" if named else ", lap length doesn't match, using the coach's numbers") + ")")
            for c in track.corners:
                self.info(f"   corner {c.number:2d}  {c.name:16s} slowest point {track.s_of(c.min_idx):6.0f} m, "
                          f"starts {track.s_of(c.i0):6.0f} m from the line, "
                          f"{'right' if c.direction > 0 else 'left'}, tightest radius "
                          f"{1 / max(abs(track.kappa[c.apex_idx]), 1e-4):.0f} m")
            if self.rec:
                self.rec.copy_in(path, "fast_lane.ai")
                self.rec.write_meta(ai_line=path)
            self.emit("session_start", car=f.car, track=f.track, layout=f.layout, ai_line=path,
                      length_m=track.length, corners=len(track.corners), edges=track.has_edges,
                      edge_warning=track.edge_warning, push=self.push, cue_offset=self.caller.offset,
                      corner_names={str(c.number): c.name for c in track.corners})
            self._use_track(track, "session start")
            self._start_llm(f)
            if self.learning:
                self.caller.muted = True
                self.emit("learning_lap", started=True)
                self.say("First time in this car. I'll learn its grip this lap, so no braking calls yet.", True)
            else:
                self.say(f"Coach ready. {len(track.corners)} corners. Push level {int(self.push * 100)} percent.", True)
        else:
            log.warning("No AI line found for this track. Mapping it from your first full lap.")
            self.emit("session_start", car=f.car, track=f.track, layout=f.layout, ai_line=None)
            self.track = None
            self.trace = []
            self.say("No track data. Drive one lap and I'll map it.", True)

    def _ensure_cold_profiles(self):
        if self.caller.cold_profiles is None and self.track is not None:
            drop = self.cfg["cold_push_drop"]
            mdrop = self.cfg["min_brake_drop_kmh"] / 3.6
            cold_lim = Profile(self.track, self.env, 1.0 - drop, mdrop)
            cold = Profile(self.track, self.env, max(0.6, self.push - drop), mdrop)
            self.profile._attach_to_corners()           # corners stay on the normal profile
            self.caller.cold_profiles = (cold, cold_lim)

    def _check_conditions(self, f):
        """Cold tyres and traffic, with announcements when they change."""
        th = self.cfg["cold_tyre_c"]
        core = f.tyre_core if f.tyre_core is not None else 80.0
        cold = core < th if self.cold is None else (core < th + 3.0 if self.cold else core < th)
        if cold != self.cold:
            first = self.cold is None
            self.cold = cold
            self.caller.cold = cold
            self.emit("tyres", cold=cold, core_c=round(core, 1))
            if cold:
                self._ensure_cold_profiles()
                self.say("Tyres are cold. Braking calls will come early until they warm up.", True)
            elif not first:
                self.say("Tyres are up to temperature.", True)
        traffic = (f.session == 2 or (f.num_cars or 1) > 1) and not self.cfg["calls_in_traffic"]
        if traffic != self.traffic:
            first = self.traffic is None
            self.traffic = traffic
            self.caller.muted = traffic or self.learning
            self.emit("traffic", muted=traffic, session_type=f.session, cars=f.num_cars)
            if traffic:
                log.info("Other cars in this session: braking calls are off (set calls_in_traffic to change).")
                self.say("Other cars on track, so no braking calls. Tips only.", True)
            elif not first:
                self.say("Track's clear. Braking calls are back on.", True)

    def _check_direction(self, f, idx, v):
        """Some AI lines run the wrong way round. Spot it in the first seconds."""
        if self._dir_votes is None or v < 10:
            return False
        vx, vz = f.vel[0], f.vel[2]
        self._dir_votes.append((vx * self.track.tx[idx] + vz * self.track.tz[idx]) / max(v, 1.0))
        if len(self._dir_votes) < 150:
            return False
        mean = sum(self._dir_votes) / len(self._dir_votes)
        self._dir_votes = None
        if mean < -0.3:
            log.warning("The track's AI line runs the opposite way to how you're driving; reversing it.")
            self.emit("track_reversed", mean_alignment=round(mean, 3))
            self._use_track(self.track.reversed(), "AI line reversed")
            self._start_llm(f)
            self.hint = self.last_s = None
            return True
        return False

    def _end_session(self, reason):
        """AC went back to the menu or closed: save, debrief, get ready for the next one."""
        if not self.session:
            return
        log.info("Session ended (%s). Waiting for the next one.", reason)
        self.emit("session_end_reason", reason=reason)
        self.close()
        self._auto_debrief()
        self.session = None
        self.track = self.profile = self.assessor = None
        self.laps_seen = None
        self.lap_no = 0
        self.hint = self.last_s = None
        self.history, self.lap_results, self.lap_summaries = [], [], []
        self.spoken, self._fallback = {}, {}
        self.llm_notes, self.lap_focus = "", ""
        self.llm_said.clear()
        self.caller.plans = {}
        self.caller._reset("session ended")
        self.cues.reset()
        self.floors = {}
        self.caller.brake_skill = {}
        self.plan = Curriculum(enabled=self.cfg["session_plan"])
        self.cold = self.traffic = None
        self._dir_votes = []
        self._pending_lap = None
        self.last_session_folder = None

    def _start_llm(self, f):
        if not self.llm:
            return
        name = f.track + (f" ({f.layout})" if f.layout else "")
        system = build_system_prompt(f.car, name, self.track)
        self.llm.begin_session(system)
        if self.rec:
            self.rec.write_text("llm_system_prompt.txt", system)
            self.rec.write_meta(llm_mode=self.llm_mode, llm_model=self.cfg["llm_model"])
        self.speaker.prerender(["Brake hard", "Big stop", "Brake", "Lift and brake"])

    def _use_track(self, track, reason):
        self.track = track
        self._rebuild(reason)

    def _rebuild(self, reason):
        drop = self.cfg["min_brake_drop_kmh"] / 3.6
        self.limit_profile = Profile(self.track, self.env, 1.0, drop, self.floors, 1.03)
        self.profile = Profile(self.track, self.env, self.push, drop, self.floors)
        self._floors_changed = False
        self.caller.set_profile(self.track, self.profile, self.env, self.limit_profile)
        self.cues.set_profile(self.track, self.profile, self.limit_profile, self.env)
        self.posts.set_track(self.track)
        self.plan.events = self.emit
        self.plan.set_track(self.track, self.profile)
        if self.cold:
            self._ensure_cold_profiles()
        old = self.assessor
        self.assessor = Assessor(self.track, self.profile, self.env, self.caller.outcomes,
                                 self.cfg["car_half_width_m"])
        if old is not None and old.track is self.track:
            # keep corners that are being driven right now (rebuilds happen at the line)
            self.assessor.active, self.assessor._lat, self.assessor._lon = old.active, old._lat, old._lon
        self.env.changed = False
        version = self.rec.profile(self.track, self.profile, self.env, reason) if self.rec else None
        self.emit("profile", version=version, reason=reason, push=self.push, ideal_lap_s=self.profile.lap_time,
                  zones=len(self.profile.zones), lat_grip_g=self.env.peak_lat_g(),
                  floors_used={str(k): round(v, 3) for k, v in self.profile.floor_scale.items()})
        self.info(f"Ideal lap at {int(self.push * 100)}% push: {fmt_lap(self.profile.lap_time)}"
                  f"  (lateral grip est. {self.env.peak_lat_g():.2f} g)")

    # ---------- main loop ----------
    def request_stop(self):
        """Ask the main loop to finish (from another thread, e.g. the window's Stop button)."""
        self._stop_requested = True

    def run(self):
        self.info("Waiting for Assetto Corsa... (Ctrl+C to stop)")
        last = time.perf_counter()
        self._stop_requested = False
        try:
            while not self._stop_requested:
                f = self.src.read()
                if f is None:
                    # no new physics (paused, menus, loading): drop any pending cue
                    idle = time.perf_counter() - last
                    if idle > 0.3 and (self.sched.pending("brake") or self.sched.pending("gas")):
                        self.sched.cancel("brake")
                        self.cues.reset()
                        self.caller._reset("no telemetry (paused?)")
                    if self.session and idle > 3.0 and int(idle * 10) % 10 == 0:
                        status = getattr(self.src, "peek_status", lambda: None)()
                        if (status == AC_OFF and idle > 8.0) or (status != AC_PAUSE and idle > 120.0):
                            self._end_session("back to the menu" if status == AC_OFF else "no data from AC")
                    time.sleep(0.002)
                    continue
                last = f.t
                self.step(f)
        except KeyboardInterrupt:
            pass
        except Exception:
            log.exception("Coach crashed")
            self.emit("error", where="main loop")
            raise
        finally:
            self.close()
            self._auto_debrief()

    def _auto_debrief(self):
        folder = getattr(self, "last_session_folder", None)
        if not (folder and self.cfg["auto_debrief"] and self.llm_mode == "live" and self.lap_no >= 2):
            return
        from .debrief import write_debrief
        log.info("Writing your session debrief (this takes a few seconds)...")
        try:
            text = write_debrief(folder, self.cfg, self.data_dir)
            log.info("\n%s\n\nSaved to %s", text, os.path.join(folder, "debrief.md"))
        except Exception:
            log.exception("Debrief failed")

    def close(self):
        self._save_car()
        if not self.start_state:
            self._save_state()
        if self.rec:
            self.emit("session_end", laps=self.lap_no, cue_offset=self.caller.offset, push=self.push)
            self.rec.close(self.env)
            self.last_session_folder = self.rec.folder
            self.rec = None

    def step(self, f):
        self._t = f.t
        if not self.realtime:
            self.sched.pump(f.t)
        if self.rec:
            self.rec.frame(f)
        if f.status != self._last_status:
            self._last_status = f.status
            self.emit("status", status=f.status)
        if f.status != AC_LIVE:
            if self.sched.pending("brake") or self.sched.pending("gas"):
                self.sched.cancel("brake")
                self.cues.reset()
            if f.status == AC_OFF and self.session:
                self._off_since = self._off_since or f.t
                if f.t - self._off_since > 8.0:
                    self._end_session("back to the menu")
            return
        self._off_since = None
        if self.session != (f.car, f.track, f.layout):
            if self.session:
                self.close()
                self.laps_seen = None
                self.hint = self.last_s = None
            self._start_session(f)
            if self.rec:
                self.rec.frame(f)
        self._check_conditions(f)
        st = self.dyn.update(f)
        b = self.balance.update(f.t, st.v, st.a_lat, f.steer, f.yaw_rate, st.sliding, self.env.lat_max(st.v))
        st.understeer, st.understeer_on, st.oversteer_on = b.understeer, b.understeer_on, b.oversteer_on
        st.countersteer, st.balance_ready = b.countersteer, b.ready
        if not self.cold:                       # cold-tyre grip would mislead the estimate
            self.env.observe(f.t, st.v, st.a_lat, st.a_lon, f.gas, f.brake, st.sliding or st.understeer_on)

        if self.laps_seen is None:
            self.laps_seen = f.laps
        if f.laps < self.laps_seen:                # session restarted
            self.emit("session_restart", laps=f.laps)
            self.laps_seen = f.laps
            self.lap_results = []
            if self.assessor:
                self.assessor.reset()
        if f.laps != self.laps_seen:
            self.laps_seen = f.laps
            if self.track is None:
                self._lap_done(f)
            else:
                self._pending_lap = (f.t + 0.5, self.lap_results)
                self.lap_results = []
        if self._pending_lap and f.t >= self._pending_lap[0]:
            _, results = self._pending_lap
            self._pending_lap = None
            self._lap_done(f, results)

        if self.track is None:
            self._map_step(f)
            return
        if f.in_pit:
            if self.hint is not None:
                self.emit("pit")
            self.hint = self.last_s = None
            self.assessor.reset()
            self.cues.reset()
            return

        idx, frac, lat = self.track.locate(f.pos[0], f.pos[2], self.hint)
        if self._check_direction(f, idx, st.v):
            idx, frac, lat = self.track.locate(f.pos[0], f.pos[2], None)
        self.hint = idx
        s = (idx + frac) * self.track.ds
        if self.last_s is not None:
            jump = ((s - self.last_s + self.track.length / 2) % self.track.length) - self.track.length / 2
            if abs(jump) > 60:
                self.emit("teleport", from_s=self.last_s, to_s=s)
                self.assessor.reset()
                self.caller._reset("teleport")
                self.cues.reset()
        self.last_s = s

        self._idx, self._v = idx, st.v
        self.caller.update(f.t, idx, frac, st.v, st.a_lon, f.gas, f.brake)
        self.cues.update(f.t, idx, frac, st.v, f.gas, f.brake, st, lat)
        self.posts.update(f.t, idx, frac, st.v, self.lap_no)
        for res in self.assessor.update(f.t, idx, lat, f, st):
            self._corner_done(res)
        if self.llm:
            for ex in self.llm.poll(f.t):
                self._apply_llm(ex)
        if f.brake < 0.05 and abs(st.a_lat) < 3.0:
            self._calm_since = self._calm_since if self._calm_since is not None else f.t
        else:
            self._calm_since = None
        self.speaker.tick(f.t, calm=self._calm_since is not None and f.t - self._calm_since > 0.8)
        if self.rec and f.t - self._last_tel_t >= 1.0 / self.cfg["telemetry_hz"]:
            self._last_tel_t = f.t
            self._telemetry(f, st, idx, frac, s, lat)

    def _telemetry(self, f, st, idx, frac, s, lat):
        p, tr = self.profile, self.track
        mr, ml = tr.margins(idx, lat, self.cfg["car_half_width_m"])
        lim = self.env.lat_max(st.v)
        comb = math.hypot(st.a_lat, st.a_lon)
        z = self.caller.zone

        def r(x, n=2):
            return "" if x is None else round(x, n)

        self.rec.telemetry({
            "t": round(f.t, 4), "lap": self.lap_no, "s_m": r(s, 1), "idx": idx, "offset_m": r(lat),
            "margin_left_m": r(ml), "margin_right_m": r(mr),
            "speed_kmh": r(st.v * 3.6), "ideal_kmh": r(p.at(p.speed, idx, frac) * 3.6),
            "brake_curve_kmh": r(p.at(p.brake_curve, idx, frac) * 3.6),
            "corner_limit_kmh": r(min(p.at(p.vlim, idx, frac), 999 / 3.6) * 3.6),
            "gas": r(f.gas), "brake": r(f.brake), "gear": f.gear, "rpm": f.rpm,
            "a_lon_g": r(st.a_lon / G, 3), "a_lat_g": r(st.a_lat / G, 3), "combined_g": r(comb / G, 3),
            "grip_limit_g": r(lim / G, 3), "grip_use": r(abs(st.a_lat) / lim if lim else None, 3),
            "body_slip_deg": r(math.degrees(st.beta)),
            "slip_fl": r(st.slip[0], 3), "slip_fr": r(st.slip[1], 3),
            "slip_rl": r(st.slip[2], 3), "slip_rr": r(st.slip[3], 3),
            "sliding": int(st.sliding), "lockup": int(st.lockup), "wheelspin": int(st.wheelspin),
            "steer": "" if f.steer is None else round(f.steer, 4), "understeer": r(st.understeer, 3),
            "understeer_on": int(st.understeer_on), "oversteer_on": int(st.oversteer_on),
            "countersteer": int(st.countersteer),
            "tyres_out": f.tyres_out,
            "cue_state": z["state"] if z else "", "cue_dist_m": r(z.get("D") if z else None, 1),
            "cue_in_s": r(z["t_now"] - f.t if z and z.get("t_now") is not None and z["state"] in ("watch", "armed")
                          else None, 3),
            "cue_offset_s": r(self.caller.offset, 3), "push": self.push,
        })

    def _map_step(self, f):
        if self.trace is None or self.laps_seen is None:
            return
        if self._mapping:
            p = (f.pos[0], f.pos[1], f.pos[2])
            if not self.trace or math.hypot(p[0] - self.trace[-1][0], p[2] - self.trace[-1][2]) > 1.0:
                self.trace.append(p)

    # ---------- feedback ----------
    def _update_floor(self, res):
        """Remember the fastest clean minimum speed through each corner."""
        d, c = res.details, res.log.corner
        clean = (not d["off_track"] and d["slide_entry_s"] < 0.1 and d["slide_exit_s"] < 0.3
                 and d["lockup_s"] < 0.1 and d["understeer_entry_s"] + d["understeer_mid_s"] < 0.3
                 and not self.cold and d["v_min"] > 20)
        if not clean:
            return
        v = d["v_min"] / 3.6
        if v > self.floors.get(c.number, 0.0) + 0.05:
            if self.profile.speed[c.min_idx] < v - 0.2:
                self._floors_changed = True     # the model was below what you've now done cleanly
            self.floors[c.number] = v

    def _corner_done(self, res):
        self.lap_results.append(res)
        self.history.append((self.lap_no, res))
        self._update_floor(res)
        self.plan.corner_done(res, self.env)
        d = res.details
        instant = self.cues.take(res.log.corner.number)
        check = self._check_calls(res, instant[1])
        outcome = self.lang.corner_done(res.log.corner.number, d)
        if outcome:
            self.emit("instruction_result", corner=res.log.corner.number, **outcome)
        bits = [f"min {d['v_min']:.0f}/{d['v_min_ideal']:.0f} km/h", f"grip {d['grip_use'] * 100:.0f}%"]
        if d["brake_delta_m"] is not None:
            bits.append(f"brake {abs(d['brake_delta_m']):.0f} m {'late' if d['brake_delta_m'] > 0 else 'early'}")
        if d.get("brake_first_second_use") is not None:
            bits.append(f"bite {d['brake_first_second_use'] * 100:.0f}%")
        if d.get("brake_release_s") is not None:
            bits.append(f"release {d['brake_release_s']:.2f}s")
        if d["exit_margin"] is not None:
            bits.append(f"exit room {d['exit_margin']:.1f} m")
        if d["coast_s"] > 0.2:
            bits.append(f"coast {d['coast_s']:.1f} s")
        if d.get("balance") and d["balance"] != "neutral":
            bits.append(d["balance"])
        name = res.log.corner.name
        self.info(f"  {name:8s} {res.loss:+5.2f}s  {' | '.join(bits)}" + (f"  -> {res.issue}" if res.issue else ""))

        def speak_rule():
            return self._rule_speech(res)

        if self.llm and self.cfg["feedback"] != "off":
            key = {"kind": "corner", "lap": self.lap_no, "corner": res.log.corner.number}
            self._fallback[json.dumps(key)] = speak_rule
            ex = self.llm.submit("corner", key, self._corner_request(res, instant, outcome, check), self._t)
            said, why = False, f"asked coach (#{ex.seq})"
        else:
            said, why = speak_rule()
        self.emit("corner", corner=res.log.corner.number, issue=res.issue, gain_s=res.gain, loss_s=res.loss,
                  time_s=res.time, ideal_s=res.ideal_t, queued=said, reason=why,
                  line_vs_ai_m=instant[1].get("line_vs_ai_m"), **{k: v for k, v in d.items()})

    def _rule_speech(self, res):
        """The built-in rule tips (used without an LLM, or when it fails)."""
        if not res.issue:
            return False, "no issue"
        if res.kind == "gain" and (self.lap_no == 0 or self.cold):
            return False, "out lap or cold tyres: only safety and balance tips"
        if self.cfg["feedback"] == "off":
            return False, "feedback off"
        key = (res.log.corner.number, res.issue)
        last = self.spoken.get(key)
        urgent = res.gain >= 0.8
        chatty = self.cfg["feedback"] == "chatty"
        fresh = last is None or self.lap_no - last >= 2
        spaced = res.log.t_end - self._last_tip_t >= 10.0 and res.gain >= 0.1
        if urgent or chatty or (fresh and spaced):
            self.spoken[key] = self.lap_no
            self._last_tip_t = res.log.t_end
            self.say(f"{res.log.corner.name}. {res.issue}")
            return True, "urgent" if urgent else "chatty" if chatty else "normal"
        return False, "repeat" if not fresh else "too soon or small"

    def _lap_done(self, f, results=None):
        if self.track is None and self.trace is not None:
            if self._mapping and len(self.trace) > 100:
                self._mapping = False
                self._use_track(TrackModel(self.trace), "mapped from lap")
                self._start_llm(f)
                if self.rec:
                    self.rec.write_json("mapped_line.json", self.trace)
                self.info(f"Track mapped from your lap: {self.track.length:.0f} m, {len(self.track.corners)} corners.")
                self.say(f"Track mapped. {len(self.track.corners)} corners. Coaching starts now.", True)
            else:
                self._mapping = True
                self.trace = []
            return
        self.lap_no += 1
        results = results or []
        lap_s = (f.last_lap_ms or 0) / 1000.0
        was_learning = self.learning
        if self.learning and self.env.known():
            self.learning = False
            self.caller.muted = bool(self.traffic)
            self.emit("learning_lap", started=False, lat_grip_g=self.env.peak_lat_g())
            self.say(f"Got it, about {self.env.peak_lat_g():.1f} g of grip. Braking calls start now."
                     if not self.traffic else "Got the car's grip.", True)
        if not results:
            self.emit("lap", lap_time_s=lap_s, corners=0)
            return
        valid = not any(r.log.off_track for r in results)
        usable = (not was_learning and not self.cold and self.track is not None
                  and len(results) >= 0.6 * len(self.track.corners))
        announce = self.plan.lap_done(self.lap_no, results, usable)
        if announce and self.cfg["feedback"] != "off":
            # said by the app, word for word, so it can't get lost; it waits for a gap long enough
            self.speaker.say(announce["text"], max_age=150.0, source="plan")
        over = sum(1 for r in results if r.gain >= 0.8)
        at_target = [r for r in results if r.details["grip_use"] >= 0.95 * self.push]
        ranked = sorted((r for r in results if r.issue), key=lambda r: -r.gain)
        balance_issues = sum(1 for r in results if r.details.get("balance", "neutral") != "neutral")
        self._last_lap_clean = valid and over == 0 and balance_issues < 2
        self.info(f"\nLap {self.lap_no}: {fmt_lap(lap_s) if lap_s else '--'}   "
                  f"ideal {fmt_lap(self.profile.lap_time)}   cue offset {self.caller.offset * 1000:.0f} ms")
        for r in ranked[:3]:
            self.info(f"   gain ~{r.gain:.2f}s  {r.log.corner.name}: {r.issue}")
        summary = {"lap": self.lap_no, "time": lap_s, "over": over, "valid": valid,
                   "issues": [(r.log.corner.number, r.issue) for r in ranked]}
        self.lap_summaries.append(summary)
        self.emit("lap", lap_time_s=lap_s, ideal_lap_s=self.profile.lap_time, valid=valid, over_limit=over,
                  at_target=len(at_target), corners=len(results), cue_offset=self.caller.offset, push=self.push,
                  issues=summary["issues"], plan_phase=self.plan.phase, plan_theme=self.plan.theme)

        def rule_lap():
            if lap_s and self.cfg["feedback"] != "off":
                msg = f"Lap time, {int(lap_s // 60)} {lap_s % 60:.1f}."
                if announce:
                    pass                                 # the plan change is already queued
                elif ranked and (self.plan.phase == "free" or not self.plan.enabled):
                    msg += f" Biggest gain, {ranked[0].log.corner.name}. {ranked[0].issue}"
                self.say(msg)

        rebuilt = False
        if self.llm and self.cfg["feedback"] != "off":
            key = {"kind": "lap", "lap": self.lap_no}
            self._fallback[json.dumps(key)] = rule_lap

            secs = self._talk_seconds()
            req = {
                "type": "lap", "lap": self.lap_no, "lap_time_s": _r(lap_s, 2),
                "lap_time_words": f"{int(lap_s // 60)} {lap_s % 60:.1f}" if lap_s else "",
                "ideal_lap_s": _r(self.profile.lap_time, 2), "valid": valid, "over_limit": over,
                "corners_with_balance_issues": balance_issues,
                "corners": [{"corner": r.log.corner.number, "name": r.log.corner.name, "loss_s": _r(r.loss, 2),
                             "rule_tip": r.issue,
                             "brake_delta_m": _r(r.details.get("brake_delta_m"), 1),
                             "grip_use": _r(r.details["grip_use"], 2), "balance": r.details.get("balance"),
                             "brake_first_second_use": r.details.get("brake_first_second_use")} for r in results],
                "previous_laps": [{"lap": x["lap"], "time_s": _r(x["time"], 2), "valid": x["valid"]}
                                  for x in self.lap_summaries[-6:-1]],
                "push_level": self.push, "seconds_until_next_braking": _r(secs, 1),
                "tyres_cold": bool(self.cold), "traffic_mode": bool(self.traffic),
                "best_lap_s": _r(min((x["time"] for x in self.lap_summaries if x["valid"] and x["time"]), default=lap_s), 2),
                "max_words": self._max_words(secs), "coach_notes": self.llm_notes, "lap_focus": self.lap_focus,
                "recent_said": list(self.llm_said),
                "coaching_plan": self.plan.state(), "announced": announce,
                "corner_types": {str(n): g.type for n, g in self.plan.geo.items()},
            }
            self.llm.submit("lap", key, req, self._t)
            # safety stays with the rules: a scrappy lap lowers the targets right away
            if self.cfg["auto_push"] and valid and over >= 2:
                rebuilt = self._set_push(round(self.push - 0.03, 2), "over the limit")
        else:
            rule_lap()
            if self.cfg["auto_push"] and valid:
                if self._last_lap_clean and len(at_target) >= 0.6 * len(results):
                    rebuilt = self._set_push(round(self.push + 0.02, 2), "targets hit")
                elif over >= 2:
                    rebuilt = self._set_push(round(self.push - 0.03, 2), "over the limit")
        env_changed = self.env.changed
        if env_changed:
            self.emit("envelope", lat_grip_g=self.env.peak_lat_g(), **self.env.to_dict())
        if (env_changed or self._floors_changed) and not rebuilt:
            if self._floors_changed:
                self.emit("floors", floors_kmh={str(k): round(v * 3.6, 1) for k, v in self.floors.items()})
            self._rebuild(f"after lap {self.lap_no} ({'grip' if env_changed else 'corner speeds you showed'})")
        if not self.start_state:
            self._save_car()
            self._save_state()
