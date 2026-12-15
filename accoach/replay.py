"""Replay a recorded session through the current code, and compare two runs.

  python coach.py --replay data/sessions/<session>
  python coach.py --compare <run A folder> <run B folder>

A replay starts from the exact state the session started with (grip
estimate, push level, cue timing, settings, AI line), so any difference in
the output comes from code or settings you changed. The recorded driver can't
react to new cues, so a replay shows what the coach would have *said and
judged*, not how you would have driven.
"""

import csv
import gzip
import json
import logging
import os
import time
import zlib

from .shm import Frame

log = logging.getLogger("accoach")


class ReplaySource:
    def __init__(self, folder):
        self.folder = folder
        with open(os.path.join(folder, "meta.json")) as f:
            self.meta = json.load(f)
        st = self.meta["static"]
        self.static = (st["car"], st["track"], st["layout"], tuple(st.get("tyre_radius") or (0.3,) * 4))
        self._fh = gzip.open(os.path.join(folder, "frames.csv.gz"), "rt", newline="")
        self._rows = csv.reader(self._fh)
        header = next(self._rows)
        self._i = {name: k for k, name in enumerate(header)}
        self.count = 0
        self.truncated = False

    def read(self):
        try:
            row = next(self._rows)
        except StopIteration:
            return None
        except (EOFError, OSError, zlib.error, csv.Error):
            self.truncated = True        # the app was closed mid-write: replay what's there
            return None
        self.count += 1
        i = self._i

        def fl(name, default=0.0):
            return float(row[i[name]]) if name in i else default

        def it(name, default=0):
            return int(float(row[i[name]])) if name in i else default

        def opt(name):
            return float(row[i[name]]) if name in i and row[i[name]] != "" else None

        car, track, layout, radius = self.static
        return Frame(
            t=fl("t"), status=it("status"), packet=it("packet"), speed=fl("speed"), gas=fl("gas"),
            brake=fl("brake"), gear=it("gear"), rpm=it("rpm"),
            vel=(fl("vel_x"), fl("vel_y"), fl("vel_z")), pos=(fl("pos_x"), fl("pos_y"), fl("pos_z")),
            local_vel=(fl("lvel_x"), fl("lvel_y"), fl("lvel_z")),
            wheel_omega=(fl("omega_fl"), fl("omega_fr"), fl("omega_rl"), fl("omega_rr")),
            tyres_out=it("tyres_out"), npos=fl("npos"), laps=it("laps"), in_pit=bool(it("in_pit")),
            lap_ms=it("lap_ms"), last_lap_ms=it("last_lap_ms"), car=car, track=track, layout=layout,
            tyre_radius=radius, acc_g=(fl("accg_x"), fl("accg_y"), fl("accg_z")),
            session=it("session_type"), num_cars=it("num_cars", 1), tyre_core=fl("tyre_core_c", 80.0),
            steer=opt("steer"), yaw_rate=opt("yaw_rate"),
        )

    def close(self):
        self._fh.close()


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def run_replay(folder, data_root, overrides=None, quiet=False):
    """Returns (coach, output folder)."""
    from .app import Coach, DEFAULTS
    from .audio import ConsoleOut

    src = ReplaySource(folder)
    meta = src.meta
    cfg = dict(DEFAULTS)
    cfg.update(meta.get("config", {}))
    cfg.update(overrides or {})
    local_ai = os.path.join(folder, "fast_lane.ai")
    if os.path.isfile(local_ai):
        cfg["ai_spline_override"] = local_ai
    cfg["record_sessions"] = True
    from .llm import load_recorded
    recorded = load_recorded(folder)
    if "llm_mode" not in (overrides or {}):
        cfg["llm_mode"] = "recorded" if recorded else "off"
    start = dict(meta["start_state"])
    start["llm_recorded"] = recorded
    start["clip_durations"] = meta.get("clip_durations", {})
    start["cue_mode"] = meta.get("cue_mode_used", cfg["cue_mode"])
    ov = overrides or {}
    if ov and "auto_calibrate" not in ov:
        # the recorded driver reacted to the *original* calls, so learning a
        # reaction time from shifted calls would be wrong
        cfg["auto_calibrate"] = False
        log.info("Cue-timing learning is off for this replay (settings changed). "
                 "Use --set auto_calibrate=true to keep it on.")
    # settings you override win over the recorded starting state
    if "push_level" in ov:
        start["push"] = ov["push_level"]
    if "cue_offset_s" in ov:
        start["cue_offset"] = ov["cue_offset_s"]
    if "cue_mode" in ov:
        start["cue_mode"] = ov["cue_mode"]
    if "tyre_grip_g" in ov or "brake_grip_g" in ov:
        start.pop("envelope", None)          # start from a fresh grip guess
    clock = _Clock()
    out = ConsoleOut(clock, quiet=quiet)
    coach = Coach(cfg, src, os.path.join(data_root, "replays"), clock=clock, realtime=False, out=out,
                  verbose=not quiet, session_kind=".", start_state=start)
    t0 = time.perf_counter()
    while True:
        f = src.read()
        if f is None:
            break
        clock.t = f.t
        coach.step(f)
    out_folder = coach.rec.folder if coach.rec else None
    if coach.rec:
        coach.rec.write_meta(replay_of=os.path.abspath(folder), replay_overrides=overrides or {},
                             source_app_version=meta.get("app_version"), truncated_source=src.truncated)
    coach.close()
    src.close()
    log.info("Replayed %d frames in %.1f s%s -> %s", src.count, time.perf_counter() - t0,
             " (recording was cut short)" if src.truncated else "", out_folder)
    return coach, out_folder


# ---------------------------------------------------------------- compare
def load_events(folder):
    evs = []
    with open(os.path.join(folder, "events.jsonl")) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    evs.append(json.loads(line))
                except ValueError:
                    pass
    return evs


def _summary(evs):
    s = {"cues": {}, "onsets": {}, "corners": {}, "tips": [], "laps": {}, "profiles": [], "calib": []}
    for e in evs:
        k = e["ev"]
        if k == "sound" and e.get("tag") == "brake_now":
            s["cues"].setdefault(e["lap"], []).append(e["t"])
        elif k == "zone_done":
            s["onsets"][(e["lap"], e["zone"])] = e.get("delta_m")
        elif k == "corner":
            s["corners"][(e["lap"], e["corner"])] = e
        elif k == "tip_spoken":
            s["tips"].append((e["lap"], e["text"]))
        elif k == "lap":
            s["laps"][e["lap"]] = e
        elif k == "profile":
            s["profiles"].append(round(e["ideal_lap_s"], 3))
        elif k == "calibration":
            s["calib"].append(e["offset_after"])
    return s


def compare_runs(a, b, out=print):
    ea, eb = load_events(a), load_events(b)
    sa, sb = _summary(ea), _summary(eb)
    out(f"A: {a}\nB: {b}\n")
    try:
        ma = json.load(open(os.path.join(a, "meta.json")))
        mb = json.load(open(os.path.join(b, "meta.json")))
        out(f"app version   A {ma.get('app_version')}   B {mb.get('app_version')}")
        diff = {k: (ma["config"].get(k), mb["config"].get(k)) for k in set(ma["config"]) | set(mb["config"])
                if ma["config"].get(k) != mb["config"].get(k) and k != "ai_spline_override"}
        for k, (x, y) in sorted(diff.items()):
            out(f"setting {k}:  A {x}   B {y}")
    except (OSError, ValueError, KeyError):
        pass

    # brake cue timing
    ca = [t for lap in sorted(sa["cues"]) for t in sa["cues"][lap]]
    cb = [t for lap in sorted(sb["cues"]) for t in sb["cues"][lap]]
    pairs, j = [], 0
    for t in ca:
        while j < len(cb) and cb[j] < t - 1.0:
            j += 1
        if j < len(cb) and abs(cb[j] - t) <= 1.0:
            pairs.append(cb[j] - t)
            j += 1
    out(f"\n'Now' cues     A {len(ca)}   B {len(cb)}   matched {len(pairs)}")
    if pairs:
        mx = max(pairs, key=abs)
        out(f"cue timing B-A  mean {1000 * sum(pairs) / len(pairs):+.1f} ms   max {1000 * mx:+.1f} ms")
    if sa["calib"] or sb["calib"]:
        out(f"cue offset end  A {sa['calib'][-1] if sa['calib'] else '-'}   B {sb['calib'][-1] if sb['calib'] else '-'}")
    out(f"ideal lap(s)   A {sa['profiles']}\n               B {sb['profiles']}")

    # per corner
    keys = sorted(set(sa["corners"]) | set(sb["corners"]))
    changed = []
    for key in keys:
        x, y = sa["corners"].get(key), sb["corners"].get(key)
        if not x or not y:
            changed.append((key, "only in " + ("A" if x else "B"), "", ""))
            continue
        fields = []
        if x.get("issue") != y.get("issue"):
            fields.append(f"tip: {x.get('issue')!r} -> {y.get('issue')!r}")
        for name, fmt in (("brake_delta_m", "{:+.1f} m"), ("grip_use", "{:.0%}"), ("v_min_ideal", "{:.1f} km/h")):
            vx, vy = x.get(name), y.get(name)
            if vx is None and vy is None:
                continue
            if vx is None or vy is None or abs(vx - vy) > (0.5 if name == "brake_delta_m" else 0.01 if name == "grip_use" else 0.2):
                fx = "-" if vx is None else fmt.format(vx)
                fy = "-" if vy is None else fmt.format(vy)
                fields.append(f"{name}: {fx} -> {fy}")
        if fields:
            changed.append((key, "; ".join(fields), "", ""))
    out(f"\nCorners judged  A {len(sa['corners'])}   B {len(sb['corners'])}   differing {len(changed)}")
    for (lap, corner), text, _, _ in changed[:60]:
        out(f"  lap {lap} turn {corner}: {text}")
    if len(changed) > 60:
        out(f"  ... {len(changed) - 60} more")
    ta, tb = sa["tips"], sb["tips"]
    if ta != tb:
        out(f"\nTips spoken    A {len(ta)}   B {len(tb)}")
        only_a = [t for t in ta if t not in tb]
        only_b = [t for t in tb if t not in ta]
        for lap, text in only_a[:15]:
            out(f"  only A  lap {lap}: {text}")
        for lap, text in only_b[:15]:
            out(f"  only B  lap {lap}: {text}")
    else:
        out(f"\nTips spoken    identical ({len(ta)})")
    return {"cue_pairs": pairs, "changed": changed, "cues_a": len(ca), "cues_b": len(cb),
            "tips_same": ta == tb}
