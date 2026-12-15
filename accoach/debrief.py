"""Post-session debrief, written by Claude from the session's recorded data.

  python coach.py --debrief latest
  python coach.py --debrief "data/sessions/<session>"

Without an API key it writes a plain numbers summary instead.
"""

import json
import logging
import os
from collections import defaultdict

from .llm import ClaudeClient, LLMError, find_api_key
from .replay import load_events

log = logging.getLogger("accoach")

DEBRIEF_SYSTEM = """You are an experienced driving coach writing a post-session debrief for a sim racer, from the data of one Assetto Corsa session. A physics engine measured every corner against what the car could do, and you (as the live coach) talked to them during the session.

Write for the driver, in plain language, in Markdown:
1. **Headline**: two sentences on how the session went and the single most important thing to work on.
2. **What went well**: 2 to 4 specific points, with corners and numbers where they help.
3. **Biggest opportunities**: the top 3, each with the corner, what's happening (in driving terms, not data terms), roughly how much time it's worth per lap, and exactly what to do differently.
4. **Car balance**: where the car understeered or oversteered (corner and phase, how often), what in their driving causes it, and how to drive it out. If the same balance problem appears in the same place nearly every lap, say it may also be worth a setup change later (don't prescribe setup changes yet).
5. **Braking technique**: how their braking looked overall (timing against the calls, how hard they hit the brake at the start, how they released it), and one drill to improve it.
6. **Themes worked on**: if `session_plan` has entries, for each theme: what it was, at which corners, and whether it held on the test lap with no help. Be honest when it didn't.
7. **Calls you didn't follow**: if `calls_not_followed` has entries, a short list: which corner, which call, and who turned out to be right (`right`, `why`). Be fair both ways. If the driver was right at the same corner repeatedly, say the call there is cautious and will get later as the coach learns the car.
8. **Line**: from `avg_line_vs_ai_m` (metres against the AI racing line, + toward the inside: entry + = turned in early, apex − = missed the apex, exit + = road left on the exit; within 1.5 m is on the line), the 2 or 3 corners where the line costs the most and what to aim at, using the road as the reference (edges, kerbs), not the racing line.
9. **Plan for next session**: 3 short, concrete steps in order, starting with the theme that matters most next (from `skill_cost_s_per_lap` and any theme that didn't stick).

Rules: use metres, km/h and seconds; round numbers; keep it under 650 words; don't invent data that isn't there; if the data is thin (few laps), say so and keep it short. Refer to corners by `name` (official turn numbers where known); `corner` is an internal key, never write it."""


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 3) if xs else None


def _line_avg(rows):
    out = {}
    for zone in ("entry", "apex", "exit"):
        v = _avg([(r.get("line_vs_ai_m") or {}).get(zone) for r in rows])
        if v is not None:
            out[zone] = round(v, 1)
    return out or None


def summarize(folder):
    with open(os.path.join(folder, "meta.json")) as f:
        meta = json.load(f)
    evs = load_events(folder)
    laps = [e for e in evs if e["ev"] == "lap" and e.get("corners")]
    corners = defaultdict(list)
    for e in evs:
        if e["ev"] == "corner":
            corners[e["corner"]].append(e)
    prof = next((e for e in evs if e["ev"] == "profile"), {})
    track_corners = {}
    pj = os.path.join(folder, "profile_v1.json")
    if os.path.isfile(pj):
        with open(pj) as f:
            for c in json.load(f).get("corners", []):
                track_corners[c["number"]] = c
    start = next((e for e in evs if e["ev"] == "session_start"), {})
    names = {int(k): v for k, v in (start.get("corner_names") or {}).items()}
    per_corner = []
    for n in sorted(corners):
        rows = corners[n]
        tc = track_corners.get(n, {})
        per_corner.append({
            "corner": n, "name": names.get(n, f"Turn {n}"), "direction": tc.get("direction"), "starts_m": round(tc.get("start_s", 0)),
            "tightest_radius_m": round(tc.get("min_radius_m", 0)), "attempts": len(rows),
            "avg_loss_s": _avg([r.get("loss_s") for r in rows]),
            "best_loss_s": min((r["loss_s"] for r in rows if r.get("loss_s") is not None), default=None),
            "avg_brake_vs_point_m": _avg([r.get("brake_delta_m") for r in rows]),
            "avg_first_second_brake_use": _avg([r.get("brake_first_second_use") for r in rows]),
            "avg_release_s": _avg([r.get("brake_release_s") for r in rows]),
            "avg_min_kmh": _avg([r.get("v_min") for r in rows]),
            "ideal_min_kmh": _avg([r.get("v_min_ideal") for r in rows]),
            "avg_grip_use": _avg([r.get("grip_use") for r in rows]),
            "avg_exit_room_m": _avg([r.get("exit_margin") for r in rows]),
            "off_tracks": sum(1 for r in rows if r.get("off_track")),
            "slides": sum(1 for r in rows if (r.get("slide_entry_s") or 0) + (r.get("slide_exit_s") or 0) > 0.2),
            "lockups": sum(1 for r in rows if (r.get("lockup_s") or 0) > 0.1),
            "balance_counts": {b: sum(1 for r in rows if b in (r.get("balance") or ""))
                               for b in ("understeer on entry", "understeer mid-corner", "understeer on exit",
                                         "oversteer on entry", "oversteer mid-corner", "oversteer on exit")
                               if any(b in (r.get("balance") or "") for r in rows)},
            "common_rule_tips": sorted({r.get("issue") for r in rows if r.get("issue")}),
            "avg_line_vs_ai_m": _line_avg(rows),
        })
    checks = [{"lap": e.get("lap"), "turn": e.get("name"), "call": e.get("call"), "right": e.get("right"),
               "why": e.get("why")} for e in evs if e["ev"] == "call_check"]
    posts = sum(1 for e in evs if e["ev"] == "marshal_cue")
    calib = [e for e in evs if e["ev"] == "calibration"]
    said = [e["text"] for e in evs if e["ev"] == "tip_spoken"]
    plan = [{k: v for k, v in e.items() if k not in ("t", "ev")} for e in evs
            if e["ev"] in ("plan_phase", "plan_test", "guidance_faded")]
    ranking = next((e.get("ranking") for e in reversed(evs) if e["ev"] == "plan_phase" and e.get("ranking")), None)
    notes = ""
    llm_path = os.path.join(folder, "llm.jsonl")
    if os.path.isfile(llm_path):
        with open(llm_path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("response") and r["response"].get("notes"):
                    notes = r["response"]["notes"]
    return {
        "car": meta.get("car"), "track": meta.get("track"), "layout": meta.get("layout"),
        "laps": [{"lap": e["lap"], "time_s": e.get("lap_time_s"), "ideal_s": round(e.get("ideal_lap_s") or 0, 2),
                  "valid": e.get("valid"), "push": e.get("push")} for e in laps],
        "first_ideal_lap_s": round(prof.get("ideal_lap_s") or 0, 2),
        "reaction_time_s": calib[-1]["reaction_s"] if calib else None,
        "corners": per_corner, "coach_notes": notes, "things_said_live": said[-25:],
        "session_plan": plan[-20:], "skill_cost_s_per_lap": ranking,
        "calls_not_followed": checks, "flag_post_cues": posts,
    }


def offline_debrief(s):
    lines = [f"# Session debrief: {s['car']} at {s['track']}", ""]
    valid = [l for l in s["laps"] if l["valid"] and l["time_s"]]
    if valid:
        best = min(valid, key=lambda l: l["time_s"])
        lines.append(f"Best lap {best['time_s']:.2f} s (ideal at that push level {best['ideal_s']:.2f} s), "
                     f"{len(s['laps'])} laps recorded.")
    lines += ["", "| Turn | Avg loss | Brake vs point | Brake bite | Release | Min vs ideal | Grip used | Offs | Balance |",
              "|---|---|---|---|---|---|---|---|---|"]
    for c in sorted(s["corners"], key=lambda c: -(c["avg_loss_s"] or 0)):
        def f(x, fmt):
            return "-" if x is None else fmt.format(x)
        bvp = None if c["avg_brake_vs_point_m"] is None else round(c["avg_brake_vs_point_m"]) + 0
        lines.append(f"| {c.get('name') or c['corner']} | {f(c['avg_loss_s'], '{:+.2f} s')} | {f(bvp, '{:+d} m')} | "
                     f"{f(c['avg_first_second_brake_use'], '{:.0%}')} | {f(c['avg_release_s'], '{:.2f} s')} | "
                     f"{f(c['avg_min_kmh'], '{:.0f}')}/{f(c['ideal_min_kmh'], '{:.0f}')} km/h | "
                     f"{f(c['avg_grip_use'], '{:.0%}')} | {c['off_tracks']} | "
                     f"{', '.join(f'{k} x{n}' for k, n in c['balance_counts'].items()) or 'neutral'} |")
    if s.get("calls_not_followed"):
        lines += ["", "## Calls you didn't follow", "", "| Lap | Turn | Call | Who was right | Why |", "|---|---|---|---|---|"]
        for c in s["calls_not_followed"]:
            lines.append(f"| {c['lap']} | {c['turn']} | {c['call']} | {'coach' if c['right'] == 'coach' else 'you'} | {c['why']} |")
    lines += ["", "_Written without an LLM (no API key). Add a key for a full coach's debrief._"]
    return "\n".join(lines)


def write_debrief(folder, cfg, data_dir, client=None):
    """Writes debrief.md into the session folder and returns its text."""
    s = summarize(folder)
    if not s["corners"]:
        text = "# Session debrief\n\nNot enough driving was recorded for a debrief."
    else:
        profile = None
        if client is None and cfg.get("llm_mode") not in ("off", "mock"):
            from .providers import ProfileStore, make_client
            profile = cfg.get("llm_profile") or ProfileStore(data_dir).active_profile()
            if profile:
                client = make_client(profile, timeout=120.0)
                cfg = dict(cfg, llm_debrief_model=profile.get("debrief_model") or profile.get("model"))
        key = None if (client or profile) else find_api_key(cfg, data_dir)
        if client is None and key and cfg.get("llm_mode") not in ("off", "mock"):
            client = ClaudeClient(key, cfg.get("llm_debrief_model", "claude-sonnet-5-5"),
                                  url=cfg.get("llm_api_url") or "https://api.anthropic.com/v1/messages")
        if client is None:
            text = offline_debrief(s)
        else:
            try:
                text, usage, _rid = client.write(DEBRIEF_SYSTEM, json.dumps(s, separators=(",", ":")),
                                                 model=cfg.get("llm_debrief_model"))
                log.info("Debrief written by %s (%s tokens in, %s out)", cfg.get("llm_debrief_model"),
                         (usage or {}).get("input_tokens"), (usage or {}).get("output_tokens"))
            except LLMError as e:
                log.warning("Couldn't get a written debrief (%s); writing the numbers summary instead.", e)
                text = offline_debrief(s)
    with open(os.path.join(folder, "debrief.md"), "w", encoding="utf-8") as f:
        f.write(text)
    return text
