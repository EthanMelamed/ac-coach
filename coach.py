"""AC Coach - real-time voice coaching for Assetto Corsa.

  python coach.py                    coach live (Windows, with Assetto Corsa running)
  python coach.py --sim              demo on a simulated car and track, no game needed
  python coach.py --replay FOLDER    run a recorded session through the current code
  python coach.py --compare A B      compare two runs (sessions or replays)
  python coach.py --check            check your setup before driving
  python coach.py --debrief latest   write a debrief for a session
"""

import argparse
import json
import logging
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from accoach.app import Coach, load_config  # noqa: E402
from accoach.recorder import setup_logging  # noqa: E402

log = logging.getLogger("accoach")


class SimClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def run_sim(cfg, laps, data_dir, quiet=False, driver_kw=None, dt=0.01, track_path=None, menu_after_s=0.0):
    from accoach.audio import ConsoleOut
    from accoach.sim import SimSource, build_test_track

    setup_logging(data_dir, quiet)
    os.makedirs(data_dir, exist_ok=True)
    path = track_path or build_test_track(os.path.join(data_dir, "sim_fast_lane.ai"))
    sim_path = build_test_track(os.path.join(data_dir, "sim_physics_lane.ai")) if track_path else path
    cfg = dict(cfg, ai_spline_override=path)
    kw = {"exit_short": {6: 2.0}, "coast_after": {2: 0.8}, "slide_at": 1, "lock_at": None}
    kw.update(driver_kw or {})
    src = SimSource(sim_path, kw, laps=laps, dt=dt, menu_after_s=menu_after_s)
    clock = SimClock()
    out = ConsoleOut(clock, quiet=quiet)
    out.listeners.append(src.driver.hear)
    coach = Coach(cfg, src, data_dir, clock=clock, realtime=False, out=out, verbose=not quiet)
    while True:
        f = src.read()
        if f is None:
            break
        clock.t = f.t
        coach.step(f)
    coach.close()
    return coach, src


def latest_session(data_dir):
    root = os.path.join(data_dir, "sessions")
    if not os.path.isdir(root):
        return None
    runs = sorted(d for d in os.listdir(root) if os.path.isfile(os.path.join(root, d, "frames.csv.gz")))
    return os.path.join(root, runs[-1]) if runs else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sim", action="store_true", help="run on a simulated car and track")
    ap.add_argument("--laps", type=int, default=5, help="laps to simulate (with --sim)")
    ap.add_argument("--replay", metavar="FOLDER", help="session folder to replay ('latest' = newest session)")
    ap.add_argument("--set", metavar="KEY=VALUE", action="append", default=[],
                    help="override a setting for a replay, e.g. --set push_level=0.95 (repeatable)")
    ap.add_argument("--compare", nargs=2, metavar=("A", "B"), help="compare two run folders")
    ap.add_argument("--quiet", action="store_true", help="only print warnings and the summary")
    ap.add_argument("--check", action="store_true", help="check your setup before driving")
    ap.add_argument("--get-voice", nargs="?", const="", metavar="VOICE",
                    help="download the natural voice (default: piper_voice from config.json)")
    ap.add_argument("--debrief", metavar="FOLDER", help="write a coach's debrief for a session ('latest' = newest)")
    ap.add_argument("--llm", choices=["auto", "live", "mock", "off"],
                    help="LLM coach mode for --sim (default mock: a built-in stand-in, no API calls)")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    args = ap.parse_args()
    data = os.path.join(HERE, "data")

    if args.get_voice is not None:
        from accoach.voices import download_voice, piper_installed
        setup_logging(data)
        if not piper_installed():
            log.error("Piper isn't installed. Start AC Coach once: it installs it (or: python -m pip install piper-tts).")
            sys.exit(1)
        voice = args.get_voice or load_config(args.config)["piper_voice"]
        log.info("Downloading voice %s (about 60 MB)...", voice)
        try:
            name = download_voice(voice, os.path.join(data, "voices"))
        except Exception as e:
            log.error("Couldn't download %s: %s", voice, e)
            sys.exit(1)
        log.info("Voice %s is ready.", name)
        return
    if args.check:
        from accoach.check import run_check
        setup_logging(data, quiet=True)
        run_check(load_config(args.config), data, HERE)
        return
    if args.debrief:
        from accoach.debrief import write_debrief
        setup_logging(data, args.quiet)
        folder = latest_session(data) if args.debrief == "latest" else args.debrief
        if not folder or not os.path.isfile(os.path.join(folder, "events.jsonl")):
            log.error("No session found at %s", args.debrief)
            sys.exit(1)
        print(write_debrief(folder, load_config(args.config), data))
        print(f"\nSaved to {os.path.join(folder, 'debrief.md')}")
        return
    if args.compare:
        from accoach.replay import compare_runs
        compare_runs(*args.compare)
        return
    if args.replay:
        from accoach.replay import run_replay
        setup_logging(data, args.quiet)
        folder = latest_session(data) if args.replay == "latest" else args.replay
        if not folder or not os.path.isfile(os.path.join(folder, "frames.csv.gz")):
            log.error("No recorded session found at %s", args.replay)
            sys.exit(1)
        overrides = {}
        for kv in args.set:
            k, _, v = kv.partition("=")
            try:
                overrides[k] = json.loads(v)
            except ValueError:
                overrides[k] = v
        _, out = run_replay(folder, data, overrides, quiet=args.quiet)
        print(f"\nReplay written to {out}\nCompare with:  python coach.py --compare \"{folder}\" \"{out}\"")
        return

    cfg = load_config(args.config)
    if args.sim:
        run_sim(dict(cfg, llm_mode=args.llm or "mock"), args.laps, os.path.join(data, "sim"), quiet=args.quiet)
        return
    setup_logging(data, args.quiet)
    from accoach.shm import LiveSource
    try:
        src = LiveSource()
    except RuntimeError as e:
        log.error("%s", e)
        sys.exit(1)
    try:
        Coach(cfg, src, data).run()
    except Exception:
        log.exception("AC Coach stopped because of an error. The details are in data/coach.log.")
        sys.exit(1)


if __name__ == "__main__":
    main()
