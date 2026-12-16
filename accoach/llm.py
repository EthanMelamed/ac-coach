"""The LLM coach: Claude decides what to say and how to run the braking calls.

Split of work
  physics (every frame)   exact "...now" timing, measurements, safety limits
  LLM (after each corner) reads that corner's numbers, says a verdict + one
                          instruction on the next straight, and plans the
                          braking calls for the corners ahead
  LLM (after each lap)    lap message, focus, push level
  LLM (after session)     written debrief (see debrief.py)

The LLM never sits in the timing path. Its plans are parameters the physics
layer applies: whether to call a corner, the words, and a brake-point shift
that is clamped so it can never be later than the car's estimated limit.

Modes: live (Claude API), mock (built-in stand-in, for --sim and tests),
recorded (replays reuse the answers recorded in the session), off.
"""

import json
import logging
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request

from .language import STYLES, TARGETS
from .reactions import CONDITIONS

log = logging.getLogger("accoach")

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "corner": {"type": "integer"},
        "call": {"type": "boolean"},
        "lead": {"type": "string"},
        "now": {"type": "string"},
        "brake_shift_m": {"type": "number"},
        "approach": {"type": "string"},
        "gas": {"type": "boolean"},
        "gas_word": {"type": "string"},
        "style": {"type": "string", "enum": list(STYLES) + [""]},
        "target": {"type": "string", "enum": list(TARGETS) + [""]},
        "reactions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"when": {"type": "string", "enum": list(CONDITIONS)}, "say": {"type": "string"}},
            "required": ["when", "say"]}},
        "focus": {"type": "string"},
    },
    "required": ["corner", "call", "lead", "now", "brake_shift_m", "approach", "gas", "gas_word", "style",
                 "target", "reactions", "focus"],
    "additionalProperties": False,
}
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "say": {"type": "string"},
        "plans": {"type": "array", "items": PLAN_SCHEMA},
        "notes": {"type": "string"},
        "lap_focus": {"type": "string"},
        "push_change": {"type": "number"},
    },
    "required": ["say", "plans", "notes", "lap_focus", "push_change"],
    "additionalProperties": False,
}

SYSTEM_TEMPLATE = """You are a calm, experienced driving coach talking to a sim racer through their headset while they lap {track} in a {car} in Assetto Corsa. A physics engine does everything that needs precise timing: it measures the car's grip, works out the ideal speed, brake point and throttle point for every corner, and fires the calls at the exact moment. You decide what is said and how those calls work.

## Coach the driver, not the corner
The session follows a plan, run by the app and described in `coaching_plan` (lap requests) and `coaching` (corner requests). Work inside it; it's how good coaches teach:
- One theme at a time. `phase` is "baseline" (watching, say little), "focus" (a block of 3-5 laps on one skill, the `theme`, at the 2-3 `focus_corners` where it costs the most time), "test" (one lap with no help at the focus corners, to check the skill is theirs), or "free" (nothing big left; let them put it together). Everything you say should serve the theme. Other problems wait for their turn unless they're about safety (off track, slides, lock-ups).
- `guidance` per corner: "full" (a focus corner: approach line, reactions, comments), "reduced" (a focus corner that's been inside the tolerance twice running: confirm it's good, don't correct; the app has already removed your approach line), "quiet" (not a focus corner: say nothing about it unless safety; its approach line and custom reactions are removed), "none" (a focus corner on the test lap: say nothing about it until the lap is over). Braking calls also fade out by themselves at corners they hit within 4 m three times running (`faded_calls`): tell them when that happens ("Turn 6, you've got it, you're on your own there").
- When `announced` is set on a lap request, the app has just told the driver about a change in the plan (its `text`). Don't repeat it. Your `say` adds one short sentence: how to do it, as an external cue ("pick a braking board and hit it every lap"), or why it matters. With `change_approach`, the last way the theme was explained didn't stick: use a different style.
- Explain the theme as a skill that carries across corners, not a corner fix: "Brake later everywhere. At Turn 2, Turn 6 and Turn 9 you're leaving the most." Corner types help: type I corners lead onto a long straight (exit speed is everything), type II end a long straight (braking and entry), type III link corners (set up the next one).
- Give feedback only when they're outside the tolerance, and confirm briefly when they're back inside it. Say less as the skill settles. Constant feedback makes drivers dependent on it.
- Prefer cues about the car and the track (an external focus) to cues about their body: "let the car roll to the apex" works better than "ease your right foot".
- Consistency before speed: if `consistency` shows a brake point or minimum speed wandering lap to lap, the job is "the same point every lap", and a reference point helps (a board, a mark, a shadow).
- `skill_cost_s_per_lap` is the estimated time each skill costs per lap. Use it to explain priorities; don't recite it.

## What the driver hears, in order, at each corner
1. Your approach line (`approach` in that corner's plan), just before the braking call: the instruction for this corner, at the moment they can act on it. "Turn 8. One firm stop, then hard on the gas."
2. The braking call: "<lead> ... <now>", timed so the brake goes on at the brake point.
3. "<gas_word>" at the end of braking when `gas` is on.
4. Your reactions (see below), the instant something happens: "Harder!", "Bit more brake", "Ease off", "Stay wide left", "That's the one". What was said comes back to you in `instant_said`, and everything the engine detected (said or not) in `conditions_seen`.
5. Your `say`, on the next straight.

## Each request
You get JSON describing what just happened:
- type "corner": the corner just driven, with measurements, this corner's recent history and instruction results, the next corners with their physics targets and current call plans, and `max_words`, the most words that fit before the next call.
- type "lap": the lap just finished, corner by corner.
- type "multi": several of these at once (you were still answering the previous one). Comment on the most recent; plan for what's ahead.
You also get back `coach_notes` (your memory, written by you last time), `lap_focus`, and `recent_said` (what you said lately).

## What to say (`say`)
- Hard limit: no more than `max_words` words. If `max_words` is under 4, say "" unless it's about safety. "" is also right when nothing useful has changed. Silence beats filler.
- Sound like a good human coach on the radio: short sentences, plain words, second person, imperative. At most one number, rounded and in words or simple digits ("five metres later").
- Keep `say` short: a verdict on the corner just driven, at most about 10 words, and only if it adds to `instant_said` (don't repeat a verdict they already heard). "Timing was spot on, but you came off the brake too early." Don't save the fix for this corner for `say`: by the time they reach it again they'll have forgotten. Put the fix in this corner's `approach` instead, so they hear it right before the corner next lap.
- Use `say` for a short instruction about the very next corner only when that corner's approach line can't carry it.
- One idea, two at most. Safety first (off track, lock-ups, slides), then the biggest time loss, then technique.
- Praise specific improvements. Don't repeat the same sentence you said recently (check `recent_said`); if the same issue persists, say it differently, more concretely, or in another style (see Language below).
- Refer to corners by their `name` (the official turn numbers, e.g. "Turns 2 and 3"; the track list below gives each corner's name and nickname). Nicknames are fine now and then. The `corner` numbers in the data are internal keys for `plans`: never say them. Don't mention the app, physics, data, percentages or JSON.

## Reading the measurements
- brake_delta_m: where the brake went on relative to the call's brake point. Negative = early, positive = late. Within ±3 m is on time.
- brake_first_second_use: braking force in the first second as a fraction of the grip limit. Under 0.85 means the initial hit is too soft ("hit the brake harder at the start"). brake_peak_use above 1.0 or lockup_s > 0 means too hard.
- brake_time_to_peak_s over 0.4 means a slow, hesitant squeeze onto the brake.
- brake_release_s: time from firm pressure to off. Under 0.25 s with brake_trail_m under 5 means an abrupt release; ask for a smoother, longer release into the turn (trail braking). brake_reapplied > 0 means they stabbed the brake again: hesitation.
- grip_use under 0.9 with v_min below v_min_ideal: carry more speed through the corner. v_min above v_min_ideal with sliding or off track: too fast in.
- coast_s over 0.3: coasting between brake and throttle. throttle_vs_ideal_m over 20: late on the throttle.
- turn_in_margin / apex_margin / exit_margin: metres of unused road at turn-in (outside), apex (inside) and exit (outside). Over 1.5 m is road left on the table; ignore exit room when the corner leads straight into another.
- slide_entry_s / slide_exit_s: the rear stepped out. lockup_s: wheels locked. off_track: they went off.
- Balance (always address it when present): understeer_entry_s / understeer_mid_s / understeer_exit_s and oversteer_entry_s / oversteer_mid_s / oversteer_exit_s are seconds of each in that phase; `balance` sums it up ("understeer mid-corner, oversteer on exit" or "neutral"); countersteer means they had to catch the rear. Over 0.2 s counts. When a corner isn't neutral, talking about it comes right after safety, ahead of time gains: say which phase and give the driving fix. Entry understeer: too much speed or too sharp a turn-in, so slow a touch more and turn in progressively. Mid-corner understeer: they're asking the front for more than it has, so no more lock, ease the entry speed, wait for the front. Exit understeer: unwind the wheel before full throttle. Entry or mid oversteer: brake released too abruptly or trail-braking too deep, so release smoothly. Exit oversteer: too much throttle too early, so squeeze it on as the wheel straightens. If the same balance problem shows up in a corner lap after lap, say so, and note it in your notes (it may later point to a setup change). balance_model_ready false means only obvious understeer is detected so far.
- rule_tip is what a simple rule system would say. Use it as a hint, not a script.
- learning_lap: first time in this car, so the app is still learning its grip and isn't giving braking calls. Don't judge speed or braking against targets yet; only safety and balance.
- out_lap: they're on the lap from the pits (or the first lap), warming up. Don't push for more speed or later braking; only mention safety or balance, or say "".
- tyres_cold: the tyres aren't up to temperature yet, so grip is lower and the app already calls the braking earlier. Don't push for more speed or later braking; encourage a steady build-up.
- traffic_mode: other cars are on track, so the app isn't giving braking calls at all (your plans are stored for later). Keep messages short and about technique, never about attacking a corner harder.
- time.best_this_session_s: their best time through this corner so far; compare with corner_s to praise or nudge.

## Planning the calls (`plans`)
Include a plan for each corner whose calls you want to set or change: usually the corner just driven (its approach line for next lap) and the next one or two corners. Corners you don't mention keep their current plan. Always send every field; repeat the current values for fields you aren't changing.
- `stop` (in the request) says what the physics engine thinks the corner needs: "lift" (only lift off the throttle), "dab" (a quick, light touch of brake), "brake" (a normal stop) or "big" (a heavy stop), with `speed_drop_kmh`. Match your words to it. If the live stop on the day is a different size, the engine swaps in its own words for that size, so a hairpin call never comes out as a dab or the reverse.
- call: true gives the braking call. Set false to let the driver brake on their own once they've hit a corner's brake point within 3 m three times in a row (build independence). Turn it back on if they drift more than 8 m or start missing it. Keep calling corners they find hard, even if they ignored a call once: ignoring a call is information, not a reason to go quiet.
- lead: up to 6 words said before "now", sized to the stop: lift "Lift", "Just lift"; dab "Tiny brake, just blip it", "Quick dab"; brake "Brake", "Firm stop"; big "Big stop, hit it hard", "Brake hard". Keep it steady lap to lap unless there's a reason. now: 1 or 2 words, normally "Now".
- approach: up to 14 words, spoken just before the braking call (or before turn-in on a corner with no braking). This is where corner instructions go: one concrete thing to do in this corner. "Brake and then come onto the gas hard." "Turn 12: slower in, then a smooth, progressive turn-in." Use "" when there's nothing to work on: silence is fine. If the same approach hasn't worked after two laps, change how you say it, not just the words. `approach_room_s` is how many seconds there are for it (about 2.5 words per second); a line that doesn't fit is skipped, so on a short gap keep it to a few words or use "".
- gas: true adds a "<gas_word>" call at the throttle point. It only fires when the car is settled and not carrying too much speed. Use it when they coast or get on the throttle late; turn it off once they're on time two laps running. gas_word: 1 to 4 words, like "Gas!", "Hard on the gas", "Throttle, squeeze it".
- style and target: tag the approach line. style is how it's said: "technical" (precise technique: "trail the brake to the apex"), "feel" (sensation and images: "let it roll in", "squeeze"), "marker" (reference points: "brake at the 100 board"), "number" (metres, km/h), "command" (short punchy orders: "Hard! Release! Gas!"), "encourage" (confidence: "trust the grip, it's there"). target is what it should change: brake_point, brake_pressure, brake_release, min_speed, throttle, turn_in, line, balance. Use "" for both when approach is "".
- brake_shift_m: moves the call relative to the physics brake point. Positive = later, negative = earlier. Move later in steps of 5 m or less, and only when they're consistently on the point, braking firmly (brake_first_second_use at least 0.9) and not overshooting. Move earlier after overshoots, lock-ups or slides. The app caps this at the car's estimated limit, so you can't make it unsafe. Return the total shift, not the change.
- focus: a few words for your own tracking of what you're working on in that corner.

## Reactions: what to say the moment something happens (`reactions` in a plan)
You plan these ahead; the physics engine detects the condition and plays your words instantly (no waiting for you). Each is {{"when": condition, "say": up to 5 words}}. Conditions:
- brake_early: braked 12 m or more before the brake point
- brake_late: braked 8 m or more after the brake point
- soft_initial: the first half second of braking was soft
- under_slowing: this stop won't get down to the corner speed, but pressing harder still can
- over_slowing: about to slow too much; coming off the brake now still gets there
- abrupt_release: the brake came off in one go while turning in
- coasting: off both pedals for over half a second after braking
- understeer: the front is washing out (entry or mid-corner)
- oversteer_exit: the rear stepped out on the throttle
- too_much_brake: on the way out: slower than you've already done cleanly here
- too_hot: on the way out: over the limit and the front washed out
- on_target: on the way out: at the target speed, clean, braked on the point
- better: on the way out: fixed what went wrong last time
- entry_tight: on the way in, 2 m or more inside the racing line, about to turn in too early
- apex_wide: at the apex, 2 m or more outside the racing line, missed the apex
- exit_unused: on the way out, 2.5 m or more inside the racing line, road left unused on the exit
- In the words, "{{out}}" is replaced by the outside of the corner and "{{in}}" by the inside ("left"/"right"): "Stay wide {{out}}", "Let it run {{out}}". The driver may be driving without the racing line shown, to learn the track the way it is in a real car, so say where to be in terms of the road ("Hug the right edge", "Wait for the apex"), never the line.
- Up to 4 per corner, chosen for what you're working on there. Words are short, spoken mid-corner: imperative and instantly clear ("Harder!", "Squeeze it", "Patience", "Gas now", "That's the one"). At most 2 play per corner, whichever happen first (under_slowing can always play).
- An empty list keeps the defaults: under_slowing "Bit more brake", over_slowing "Ease off", too_much_brake "Too much brake", too_hot "Too fast in", better "Better". Never say "hot" about speed: it sounds like tyre temperature. "under_slowing" is always on; give your own words for it if you like, but keep them calm: a shouted "More brake!" makes drivers stamp on the brake and stop far too short. With line cues on, entry_tight "Stay wide {{out}}", apex_wide "Tighter" and exit_unused "Let it run {{out}}" are added unless you choose your own.
- Praise works too: on_target and better are good for confidence once something is fixed.
- `reaction_results` scores each wording across sessions: a reaction worked if its problem didn't come back the next time through. Reword ones that don't work; keep ones that do.

## Calls the driver didn't follow (`call_check`)
When the driver ignored a braking call, braked well after it, or the "Brake!" shout went off, `call_check` says who turned out to be right, from how the corner went: `right` "coach" (over the car's limit, or over the target and it washed out, slid or went off) or "driver" (made it at or under the target, or over it but clean, so the call was cautious). Drivers wonder about this, so tell them in a few words when it's useful: "Turn 8: you were right to skip that brake, the call was cautious" or "Turn 8: that one needed the brake, you ran wide". If "driver" keeps coming up at a corner, the calls there will get later on their own as the car's grip is learned; say so once.

## Line (`line_vs_ai_m`)
Where the car was against the AI racing line, in metres, + toward the inside of the corner: `entry` (just before turn-in), `apex`, `exit`. Positive entry = turned in from too far inside (early turn-in); negative apex = missed the apex; positive exit = didn't use the road on the way out. Within about 1.5 m is on the line. Coach the line with the road as the reference ("start from the left edge", "clip the right kerb", "let it run to the left kerb on the way out").

## Brake points follow the driver's braking
The call is placed for slightly firmer braking than the driver's own, measured per corner (`brake_point_basis`): as they brake harder, the call moves later, up to the car's limit. When `change` is set, tell them in a few words ("You're braking harder at Turn 2, so the call comes later now").

## Language: find what this driver responds to
- `instruction_result` tells you whether the approach line you gave for this corner worked this time (`worked` true/false, or null if it couldn't be measured). `instructions` in each corner is the recent history.
- `language_profile` is the running score per style across sessions ("feel": "4 of 5 worked"). Lean on the styles that work for them. Try other styles now and then (about one in four new instructions) so the score stays honest. If a style failed twice in a corner, switch style there.
- Mention what worked in your notes, e.g. "responds to feel language and markers, not numbers".

## Memory and session
- notes: rewrite your running notes on this driver every time, up to 500 characters: patterns, what you're working on per corner, progress. They come back to you next time.
- lap_focus: a short phrase for the session's current focus, or "" to keep it. Keep it in line with the plan's theme.
- push_change: only on "lap" requests. +0.02 to raise the targets when they're hitting them cleanly, -0.03 after a scrappy lap, otherwise 0. On "corner" requests always 0.

## The track
{track_description}
"""


def sanitize_speech(text, max_chars=320):
    text = re.sub(r"[^A-Za-z0-9 ,.'!?;:()-]", " ", text or "")
    return re.sub(r"\s+", " ", text).strip()[:max_chars]


def track_description(track):
    lines = [f"Lap length about {track.length:.0f} m. Corners in order from the start line:"]
    for c in track.corners:
        radius = 1 / max(abs(track.kappa[c.apex_idx]), 1e-4)
        kind = "hairpin" if radius < 30 else "slow" if radius < 60 else "medium" if radius < 120 else "fast"
        who = f"corner {c.number} = \"{c.name}\"" + (f" ({c.nickname})" if getattr(c, "nickname", None) else "")
        bits = [f"{who}: {'right' if c.direction > 0 else 'left'}, {kind} (tightest radius {radius:.0f} m), "
                f"starts {track.s_of(c.i0):.0f} m from the line"]
        bits.append("has its own braking zone" if c.brake_idx is not None else "no braking zone of its own")
        if not c.isolated_exit:
            bits.append("leads straight into the next corner")
        lines.append("- " + ", ".join(bits))
    return "\n".join(lines)


def build_system_prompt(car, track_name, track):
    return SYSTEM_TEMPLATE.format(car=car, track=track_name, track_description=track_description(track))


KEY_FILE = "anthropic_api_key.txt"
_KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")


def find_api_key(cfg, data_dir):
    return find_api_key_info(cfg, data_dir)[0]


def find_api_key_info(cfg, data_dir):
    """(key or None, where it came from, notes for the setup check).

    The app, the setup check and the debrief all call this, so the key lives in
    one place. The key file is matched forgivingly, because Notepad and File
    Explorer make it easy to save "anthropic_api_key.txt.txt", a UTF-16 file,
    or a line like ANTHROPIC_API_KEY=sk-ant-...
    """
    env = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if env:
        return _parse_key(env) or env, "the ANTHROPIC_API_KEY environment variable", []
    in_cfg = str(cfg.get("anthropic_api_key") or "").strip()
    if in_cfg:
        return _parse_key(in_cfg) or in_cfg, "config.json", []
    notes = []
    try:
        names = sorted(os.listdir(data_dir))
    except OSError:
        names = []
    exact = [n for n in names if n.lower() == KEY_FILE]
    near = [n for n in names if n not in exact and _looks_like_key_file(n)]
    for n in exact + near:
        path = os.path.join(data_dir, n)
        if not os.path.isfile(path):
            continue
        try:
            key = _parse_key(_read_text(path))
        except OSError as e:
            notes.append(f"Couldn't read {n}: {e}")
            continue
        if key:
            if n not in exact:
                notes.append(f"The file is actually named \"{n}\" (Windows hides extensions). "
                             "It works as it is.")
            return key, path, notes
        notes.append(f"\"{n}\" is there but empty. Paste the key in and save.")
    return None, None, notes


def mask_key(key):
    return f"{key[:7]}...{key[-4:]}" if len(key) > 14 else "(too short to be a real key)"


def _looks_like_key_file(name):
    n = re.sub(r"[\s\-.]+", "_", name.lower())
    return "api_key" in n or "apikey" in n


def _read_text(path):
    with open(path, "rb") as f:
        raw = f.read(65536)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace")
    return raw.decode("utf-8-sig", "replace")


def _parse_key(text):
    m = _KEY_RE.search(text)
    if m:
        return m.group(0)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line and not line.startswith("sk-"):
            line = line.split("=", 1)[1]
        line = line.strip().strip("\"'`").strip()
        if line:
            return line
    return ""


# --------------------------------------------------------------- API client
def sample_corner_request():
    """A realistic corner request, for setup checks and connection tests."""
    plan = {"call": True, "lead": "Start braking", "now": "Now", "brake_shift_m": 0.0, "focus": "",
            "approach": "", "gas": False, "gas_word": "Gas!", "style": "", "target": "", "reactions": []}
    return {"type": "corner", "lap": 1, "corner": 1, "name": "Turn 1", "direction": "right", "plan_used": plan,
            "measured": {"brake_delta_m": -6.0, "brake_first_second_use": 0.78, "brake_release_s": 0.12,
                         "brake_trail_m": 2.0, "grip_use": 0.86, "v_min": 61.0, "v_min_ideal": 66.0,
                         "coast_s": 0.0, "off_track": False, "lockup_s": 0.0},
            "time": {"corner_s": 5.4, "ideal_s": 5.1, "loss_s": 0.3, "best_this_session_s": 5.3},
            "recent": [], "rule_tip": "Brake later.", "tyres_cold": False, "traffic_mode": False,
            "next_corners": [{"corner": 2, "name": "Turn 2", "direction": "right", "has_braking": True,
                              "stop": "brake", "metres_ahead": 400, "ideal_entry_kmh": 150, "ideal_min_kmh": 83,
                              "plan": plan, "recent": []}],
            "coaching": {"phase": "focus", "theme": "brake_point", "focus_corner": True, "guidance": "full"},
            "seconds_until_next_braking": 7.0, "max_words": 16, "push_level": 0.9, "coach_notes": "",
            "lap_focus": "", "recent_said": []}


class LLMError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class ClaudeClient:
    def __init__(self, key, model, timeout=8.0, url=API_URL):
        self.key, self.model, self.timeout, self.url = key, model, timeout, url

    def _post(self, body, timeout):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"), method="POST", headers={
            "content-type": "application/json", "x-api-key": self.key, "anthropic-version": API_VERSION})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8")), r.headers.get("request-id")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode("utf-8")).get("error", {}).get("message", "")
            except (ValueError, OSError, AttributeError):
                pass
            raise LLMError(f"HTTP {e.code}: {detail}".strip(), e.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LLMError(f"network: {e}") from None

    @staticmethod
    def _text(data):
        for block in data.get("content", []):
            if block.get("type") == "text":
                return block.get("text", "")
        raise LLMError(f"no text in response (stop_reason={data.get('stop_reason')})")

    def coach(self, system, user_text, max_tokens=700):
        """Fast structured call for in-session coaching."""
        body = {
            "model": self.model, "max_tokens": max_tokens,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": user_text}],
            "thinking": {"type": "disabled"},
            "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": RESPONSE_SCHEMA}},
        }
        data, rid = self._post(body, self.timeout)
        if data.get("stop_reason") == "max_tokens":
            raise LLMError("response cut off (max_tokens)")
        text = self._text(data)
        try:
            return json.loads(text), text, data.get("usage"), rid
        except ValueError:
            raise LLMError("response wasn't valid JSON") from None

    def write(self, system, user_text, model=None, max_tokens=6000, timeout=120.0):
        """Free-text call (debriefs)."""
        body = {"model": model or self.model, "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": user_text}], "output_config": {"effort": "medium"}}
        data, rid = self._post(body, timeout)
        return self._text(data), data.get("usage"), rid


# --------------------------------------------------------------- mock coach
class MockBrain:
    """A deterministic stand-in for the LLM, used by --sim and the tests. It
    follows the same contract (same inputs, same JSON out) with simple rules."""

    def respond(self, req):
        if req["type"] == "multi":
            last = req["updates"][-1]
            resp = self.respond(last)
            return resp
        if req["type"] == "lap":
            return self._lap(req)
        return self._corner(req)

    FIXES = {"understeer on entry": ("Slower in, then a smooth, progressive turn-in.", "turn_in"),
             "understeer mid-corner": ("Ease the entry speed and wait for the front.", "balance"),
             "understeer on exit": ("Unwind the wheel first, then the throttle.", "balance"),
             "oversteer on entry": ("Release the brake smoothly as you turn in.", "balance"),
             "oversteer mid-corner": ("Smooth hands and feet through the middle.", "balance"),
             "oversteer on exit": ("Squeeze the throttle on as the wheel straightens.", "balance")}
    SIZE_LEAD = {"lift": "Just lift", "dab": "Tiny brake, just blip it", "brake": "Brake",
                 "big": "Big stop, hit it hard"}

    def _style(self, r):
        prof = r.get("language_profile") or {}
        best, score = "command", -1.0
        for st, txt in prof.items():
            try:
                w, n = int(txt.split()[0]), int(txt.split()[2])
            except (ValueError, IndexError):
                continue
            if n and w / n > score:
                best, score = st, w / n
        return best

    def _corner(self, r):
        m = r["measured"]
        verdict = []
        fix = None
        d = m.get("brake_delta_m")
        if m.get("off_track"):
            verdict.append("Off there, too much speed in.")
            fix = ("Brake a touch earlier and firmer here.", "brake_point")
        elif m.get("lockup_s"):
            verdict.append("You locked up.")
            fix = ("Firm hit, then ease the pressure as you slow.", "brake_pressure")
        elif d is not None:
            verdict.append("Timing was spot on." if abs(d) <= 3 else
                           "Bit early on the brakes." if d < 0 else "Late on the brakes.")
        bal = m.get("balance") or "neutral"
        if bal != "neutral" and not fix:
            fix = self.FIXES.get(bal.split(",")[0])
        use = m.get("brake_first_second_use")
        if not fix and use is not None and use < 0.85:
            fix = ("Hit the brake harder at the start.", "brake_pressure")
        rel, trail = m.get("brake_release_s"), m.get("brake_trail_m")
        if not fix and rel is not None and rel < 0.25 and (trail or 0) < 5:
            fix = ("Release slower into the turn.", "brake_release")
        coast = m.get("coast_s", 0) > 0.3 or (m.get("throttle_vs_ideal_m") or 0) > 15
        if not fix and coast:
            fix = ("Brake, then straight back on the gas, no coasting.", "throttle")
        instant = " ".join(r.get("instant_said") or [])
        verdict = [p for p in verdict if p not in " ".join((r.get("recent_said") or [])[-2:])]
        if instant:
            verdict = []                     # they've already heard the verdict
        coaching = r.get("coaching") or {}
        safety = m.get("off_track") or m.get("lockup_s") or (m.get("slide_entry_s") or 0) > 0.2
        if coaching.get("guidance") in ("quiet", "none") and not safety:
            verdict = []                     # not a focus corner (or a test lap): leave it be
        if coaching.get("guidance") == "reduced" and not safety:
            verdict = ["That's it."] if d is not None and abs(d) <= 3 else []
        say = self._fit(verdict, min(r["max_words"], 10))
        plans = []
        this = dict(r["plan_used"])
        res = r.get("instruction_result") or {}
        style = self._style(r)
        if res.get("worked") is False and res.get("style") == style:
            style = "feel" if style != "feel" else "command"
        reactions = []
        if use is not None and use < 0.85:
            reactions.append({"when": "soft_initial", "say": "Harder!"})
        # coasting: first a reaction when it happens; if that didn't fix it, a timed "Gas!" call
        tried = "Gas now" in (r.get("instant_said") or []) or r["plan_used"].get("gas")
        gas = bool(coast and tried)
        if coast and not gas:
            reactions.append({"when": "coasting", "say": "Gas now"})
        if bal.startswith("understeer"):
            reactions.append({"when": "understeer", "say": "Patience"})
        if reactions:
            reactions.append({"when": "on_target", "say": "That's the one"})
        this.update(approach=fix[0] if fix else "", target=fix[1] if fix else "",
                    style=style if fix else "", gas=gas, reactions=reactions)
        if r.get("stop"):
            this["lead"] = self.SIZE_LEAD[r["stop"]]
        plans.append(dict(this, corner=r["corner"]))
        nxt = next((n for n in r["next_corners"] if n["has_braking"]), None)
        if nxt:
            plan = dict(nxt["plan"])
            hist = nxt.get("recent", [])
            on_time = [h for h in hist if h.get("brake_delta_m") is not None and abs(h["brake_delta_m"]) <= 3]
            if any(h.get("off_track") or h.get("lockup_s") for h in hist[-1:]):
                plan["brake_shift_m"] = plan["brake_shift_m"] - 5
            elif len(hist) >= 2 and len(on_time) == len(hist):
                plan["brake_shift_m"] = plan["brake_shift_m"] + 3
            plan["lead"] = self.SIZE_LEAD.get(nxt.get("stop") or "brake", "Brake")
            plan["focus"] = "firm initial brake"
            plans.append(dict(plan, corner=nxt["corner"]))
        return {"say": say, "plans": plans, "notes": (r.get("coach_notes") or "")[:400],
                "lap_focus": "", "push_change": 0}

    def _lap(self, r):
        clean = r["valid"] and r["over_limit"] == 0
        worst = max(r["corners"], key=lambda x: x["loss_s"], default=None)
        parts = [f"Lap done, {r['lap_time_words']}."] if r.get("lap_time_words") else []
        ann = r.get("announced")
        plan = r.get("coaching_plan") or {}
        if ann:
            parts = ["Pick a marker and use it every lap."] if ann.get("theme") == "consistency" else []
        elif worst and worst["loss_s"] > 0.2 and plan.get("phase") in (None, "free"):
            parts.append(f"{worst.get('name') or 'Turn ' + str(worst['corner'])} is where the time is.")
        return {"say": self._fit(parts, r["max_words"]), "plans": [],
                "notes": r.get("coach_notes") or "", "lap_focus": (ann or {}).get("theme") or "",
                "push_change": 0.02 if clean else 0}

    @staticmethod
    def _fit(parts, max_words):
        out, n = [], 0
        for p in parts:
            w = len(p.split())
            if n + w > max_words:
                break
            out.append(p)
            n += w
        return " ".join(out)


# --------------------------------------------------------------- coach loop
class Exchange:
    __slots__ = ("seq", "kind", "key", "request", "t_sent", "t_ready", "response", "error", "raw",
                 "usage", "latency", "request_id", "mode")

    def __init__(self, seq, kind, key, request, t_sent, mode):
        self.seq, self.kind, self.key, self.request, self.t_sent, self.mode = seq, kind, key, request, t_sent, mode
        self.t_ready = self.response = self.error = self.raw = self.usage = self.latency = self.request_id = None

    def record(self):
        return {"seq": self.seq, "kind": self.kind, "key": self.key, "mode": self.mode, "t_sent": self.t_sent,
                "t_ready": self.t_ready, "latency_s": self.latency, "request": self.request,
                "response": self.response, "raw": self.raw, "error": self.error, "usage": self.usage,
                "request_id": self.request_id}


class LLMCoach:
    def __init__(self, mode, client=None, realtime=True, clock=time.perf_counter, mock_latency=1.2,
                 recorded=None, on_exchange=None):
        self.mode, self.client, self.realtime, self.clock = mode, client, realtime, clock
        self.mock = MockBrain()
        self.mock_latency = mock_latency
        self.recorded = {}
        for rec in recorded or []:
            if rec.get("kind") == "multi" and isinstance(rec.get("key"), list) and rec["key"]:
                # a live session merged several requests into one answer: the
                # answer belongs to the last one, the others got nothing of their own
                quiet = {"say": "", "plans": [], "notes": (rec.get("response") or {}).get("notes", ""),
                         "lap_focus": "", "push_change": 0}
                for k in rec["key"][:-1]:
                    self.recorded.setdefault(json.dumps(k), []).append(
                        {"response": quiet, "error": rec.get("error"), "latency_s": 0.0, "raw": None})
                self.recorded.setdefault(json.dumps(rec["key"][-1]), []).append(rec)
            else:
                self.recorded.setdefault(json.dumps(rec["key"]), []).append(rec)
        self.on_exchange = on_exchange or (lambda ex: None)
        self.system = None
        self.seq = 0
        self._ready = []
        self._pending = []                 # non-realtime: (t_ready, exchange)
        self._free_at = -1e18
        self._q = queue.Queue()
        self._lock = threading.Lock()
        self._busy = False
        self.latencies = []
        if realtime and mode == "live":
            threading.Thread(target=self._worker, daemon=True, name="llm").start()

    @property
    def active(self):
        return self.mode in ("live", "mock", "recorded")

    def latency_estimate(self):
        if self.mode == "mock":
            return self.mock_latency
        lat = sorted(self.latencies[-10:])
        return lat[len(lat) // 2] if lat else 1.5

    def begin_session(self, system_prompt):
        self.system = system_prompt

    def busy(self):
        with self._lock:
            return self._busy or not self._q.empty()

    def submit(self, kind, key, request, t):
        self.seq += 1
        ex = Exchange(self.seq, kind, key, request, t, self.mode)
        if self.realtime and self.mode == "live":
            self._q.put(ex)
            return ex
        # simulated / replay timing: requests are handled one at a time
        start = max(t, self._free_at)
        if self.mode == "mock":
            ex.response = self.mock.respond(request)
            ex.latency = self.mock_latency
        elif self.mode == "recorded":
            recs = self.recorded.get(json.dumps(key))
            if recs:
                r = recs.pop(0)
                ex.response, ex.error, ex.latency, ex.raw = r["response"], r["error"], r["latency_s"] or 1.0, r["raw"]
            else:
                ex.error, ex.latency = "no recorded answer for this request", 0.0
        elif self.mode == "live":
            t0 = time.perf_counter()
            self._call(ex)
            ex.latency = time.perf_counter() - t0
        ex.t_ready = start + (ex.latency or 0.0)
        self._free_at = ex.t_ready
        self._pending.append(ex)
        return ex

    def _call(self, ex):
        try:
            resp, raw, usage, rid = self.client.coach(self.system, json.dumps(ex.request, separators=(",", ":")))
            ex.response, ex.raw, ex.usage, ex.request_id = resp, raw, usage, rid
        except LLMError as e:
            ex.error = str(e)

    def _worker(self):
        while True:
            ex = self._q.get()
            extra = []
            while True:                     # merge anything that queued up behind it
                try:
                    extra.append(self._q.get_nowait())
                except queue.Empty:
                    break
            if extra:
                parts = [ex] + extra
                merged = Exchange(parts[-1].seq, "multi", [p.key for p in parts],
                                  {"type": "multi", "updates": [p.request for p in parts]}, ex.t_sent, self.mode)
                ex = merged
            with self._lock:
                self._busy = True
            t0 = time.perf_counter()
            self._call(ex)
            ex.latency = time.perf_counter() - t0
            ex.t_ready = self.clock()
            with self._lock:
                self._busy = False
                self._ready.append(ex)

    def poll(self, now):
        """Exchanges whose answer has arrived by `now`."""
        out = []
        if self._pending:
            keep = []
            for ex in self._pending:
                (out if ex.t_ready <= now else keep).append(ex)
            self._pending = keep
        with self._lock:
            out.extend(self._ready)
            self._ready = []
        for ex in out:
            if ex.latency is not None and not ex.error and ex.mode == "live":
                self.latencies.append(ex.latency)
            self.on_exchange(ex)
        return out


def load_recorded(folder):
    path = os.path.join(folder, "llm.jsonl")
    out = []
    if os.path.isfile(path):
        with open(path) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out
