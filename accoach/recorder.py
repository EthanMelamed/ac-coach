"""Everything a session leaves behind for development.

data/sessions/<date>_<time>_<car>_<track>/
  meta.json          version, settings, car/track, AI line, start state
  frames.csv.gz      every telemetry frame the coach saw (full rate) -> replayable
  events.jsonl       every decision: cue scheduled/moved/fired, brake onset,
                     calibration, corner results, tips (spoken and dropped), laps,
                     grip-limit and push-level changes, warnings, errors
  telemetry.csv      50 Hz analysis table: actual vs ideal speed, edge margins, slip...
  profile_vN.csv/.json   the ideal lap each time it was rebuilt
  envelope_start.json / envelope_end.json
  fast_lane.ai       copy of the AI line, so the session replays anywhere
  coach.log          console output, warnings and crash tracebacks
"""

import csv
import gzip
import json
import logging
import os
import platform
import shutil
import sys
import threading
import time

from . import __version__

log = logging.getLogger("accoach")

FRAME_FIELDS = [
    "t", "status", "packet", "speed", "gas", "brake", "gear", "rpm",
    "vel_x", "vel_y", "vel_z", "pos_x", "pos_y", "pos_z", "lvel_x", "lvel_y", "lvel_z",
    "omega_fl", "omega_fr", "omega_rl", "omega_rr", "tyres_out", "npos", "laps", "in_pit",
    "lap_ms", "last_lap_ms", "accg_x", "accg_y", "accg_z", "session_type", "num_cars", "tyre_core_c", "steer", "yaw_rate",
]


def frame_row(f):
    v, p, lv, w, a = f.vel, f.pos, f.local_vel or (0, 0, 0), f.wheel_omega or (0, 0, 0, 0), f.acc_g or (0, 0, 0)
    g = _g
    return [f"{f.t:.9f}", f.status, f.packet, g(f.speed), g(f.gas), g(f.brake), f.gear, f.rpm,
            g(v[0]), g(v[1]), g(v[2]), g(p[0]), g(p[1]), g(p[2]), g(lv[0]), g(lv[1]), g(lv[2]),
            g(w[0]), g(w[1]), g(w[2]), g(w[3]),
            f.tyres_out, g(f.npos), f.laps, int(bool(f.in_pit)), f.lap_ms, f.last_lap_ms,
            g(a[0]), g(a[1]), g(a[2]), f.session, f.num_cars, g(f.tyre_core),
            "" if f.steer is None else g(f.steer), "" if f.yaw_rate is None else g(f.yaw_rate)]


def _g(x):
    # AC sends 32-bit floats: 9 significant digits store them exactly
    return f"{x:.9g}"


def _safe(name):
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name) or "unknown"


def _json_default(o):
    if isinstance(o, float):
        return round(o, 5)
    return str(o)


class SessionRecorder:
    def __init__(self, root, car, track, layout, cfg, kind="sessions", record_frames=True, extra_meta=None):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        base = os.path.normpath(os.path.join(root, kind, f"{stamp}_{_safe(car)}_{_safe(track)}"))
        folder, k = base, 1
        while os.path.exists(folder):
            k += 1
            folder = f"{base}_{k}"
        os.makedirs(folder)
        self.folder = folder
        self._lock = threading.Lock()
        self._profile_n = 0
        self._frames_n = 0
        self._last_flush = time.monotonic()
        self.meta = {
            "app_version": __version__, "kind": kind, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "python": sys.version.split()[0], "platform": platform.platform(),
            "car": car, "track": track, "layout": layout,
            "config": _public_config(cfg),
            "frame_fields": FRAME_FIELDS,
        }
        self.meta.update(extra_meta or {})
        self._frames = None
        if record_frames:
            self._frames_fh = gzip.open(os.path.join(folder, "frames.csv.gz"), "wt", newline="", compresslevel=6)
            self._frames = csv.writer(self._frames_fh)
            self._frames.writerow(FRAME_FIELDS)
        self._events = open(os.path.join(folder, "events.jsonl"), "w")
        self._tel_fh = open(os.path.join(folder, "telemetry.csv"), "w", newline="")
        self._tel = csv.writer(self._tel_fh)
        self._tel_header = None
        self._llm = None
        self._log_handler = logging.FileHandler(os.path.join(folder, "coach.log"), encoding="utf-8")
        self._log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(self._log_handler)
        self.write_meta()

    # ---------- writers ----------
    def write_meta(self, **more):
        self.meta.update(more)
        self.write_json("meta.json", self.meta)

    def write_json(self, name, obj):
        with open(os.path.join(self.folder, name), "w") as f:
            json.dump(obj, f, indent=1, default=_json_default)

    def copy_in(self, src, name):
        try:
            shutil.copyfile(src, os.path.join(self.folder, name))
            return True
        except OSError as e:
            log.warning("Couldn't copy %s into the session folder: %s", src, e)
            return False

    def frame(self, f):
        if self._frames is None:
            return
        with self._lock:
            self._frames.writerow(frame_row(f))
            self._frames_n += 1
            now = time.monotonic()
            if now - self._last_flush > 5.0:          # keeps the file readable after a crash
                self._last_flush = now
                self._frames_fh.flush()
                self._events.flush()
                self._tel_fh.flush()

    def event(self, _ev, t, **data):
        rec = {"t": round(t, 5), "ev": _ev}
        rec.update(data)
        line = json.dumps(rec, default=_json_default)
        with self._lock:
            self._events.write(line + "\n")

    def llm(self, record):
        line = json.dumps(record, default=_json_default)
        with self._lock:
            if self._llm is None:
                self._llm = open(os.path.join(self.folder, "llm.jsonl"), "w")
            self._llm.write(line + "\n")
            self._llm.flush()

    def write_text(self, name, text):
        with open(os.path.join(self.folder, name), "w", encoding="utf-8") as f:
            f.write(text)

    def telemetry(self, row):
        """row: dict; the first call fixes the column order."""
        with self._lock:
            if self._tel_header is None:
                self._tel_header = list(row)
                self._tel.writerow(self._tel_header)
            self._tel.writerow([row.get(k, "") for k in self._tel_header])

    def profile(self, track, profile, env, reason):
        self._profile_n += 1
        n = self._profile_n
        rows = []
        for i in range(track.n):
            rows.append([i, f"{track.s_of(i):.1f}", f"{track.x[i]:.3f}", f"{track.z[i]:.3f}",
                         f"{track.kappa[i]:.6f}",
                         f"{track.left[i]:.2f}" if track.has_edges else "",
                         f"{track.right[i]:.2f}" if track.has_edges else "",
                         f"{profile.vlim[i] * 3.6:.2f}", f"{profile.brake_curve[i] * 3.6:.2f}",
                         f"{profile.speed[i] * 3.6:.2f}"])
        with open(os.path.join(self.folder, f"profile_v{n}.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["idx", "s_m", "x", "z", "curvature", "edge_left_m", "edge_right_m",
                        "corner_limit_kmh", "brake_curve_kmh", "ideal_kmh"])
            w.writerows(rows)
        info = {
            "version": n, "reason": reason, "push": profile.push, "ideal_lap_s": profile.lap_time,
            "track_length_m": track.length, "has_edges": track.has_edges,
            "zones": [{"brake_s": track.s_of(b), "min_s": track.s_of(m), "brake_idx": b, "min_idx": m,
                       "v_entry_kmh": profile.speed[b] * 3.6, "v_min_kmh": profile.speed[m] * 3.6}
                      for b, m in profile.zones],
            "corners": [{"number": c.number, "start_s": track.s_of(c.i0), "end_s": track.s_of(c.i1),
                         "direction": "right" if c.direction > 0 else "left",
                         "min_radius_m": 1 / max(abs(track.kappa[c.apex_idx]), 1e-4),
                         "brake_idx": c.brake_idx, "min_idx": c.min_idx,
                         "isolated_entry": c.isolated_entry, "isolated_exit": c.isolated_exit}
                        for c in track.corners],
            "envelope": env.to_dict(),
        }
        self.write_json(f"profile_v{n}.json", info)
        return n

    def close(self, env=None):
        if env is not None:
            self.write_json("envelope_end.json", env.to_dict())
        self.write_meta(ended=time.strftime("%Y-%m-%d %H:%M:%S"), frames=self._frames_n)
        with self._lock:
            if self._frames is not None:
                self._frames_fh.close()
                self._frames = None
            self._events.close()
            self._tel_fh.close()
            if self._llm:
                self._llm.close()
        log.removeHandler(self._log_handler)
        self._log_handler.close()


def _public_config(cfg):
    """The settings, minus anything secret (API keys, including inside a saved connection)."""
    out = {}
    for k, v in cfg.items():
        if "api_key" in k or k == "key":
            continue
        if k == "llm_profile" and isinstance(v, dict):
            v = {pk: pv for pk, pv in v.items() if pk not in ("api_key", "key")}
        out[k] = v
    return out


def setup_logging(data_dir, quiet=False):
    """Console + a persistent data/coach.log (also catches crashes in threads)."""
    log.setLevel(logging.INFO)
    if getattr(log, "_configured", False):
        for h in log.handlers:
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                h.setLevel(logging.WARNING if quiet else logging.INFO)
        return
    log._configured = True
    log.propagate = False
    con = logging.StreamHandler(sys.stdout)
    con.setFormatter(logging.Formatter("%(message)s"))
    con.setLevel(logging.WARNING if quiet else logging.INFO)
    log.addHandler(con)
    try:
        os.makedirs(data_dir, exist_ok=True)
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(os.path.join(data_dir, "coach.log"), maxBytes=5_000_000, backupCount=3,
                                 encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(fh)
    except OSError:
        pass

    def thread_hook(args):
        log.error("Crash in background thread %s", args.thread.name if args.thread else "?",
                  exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    threading.excepthook = thread_hook
