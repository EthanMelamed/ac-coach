"""Setup check: run before your first drive (check_setup.bat).

Tests everything that can't be tested away from your PC: Python, the
Assetto Corsa folder and AI lines, Windows speech and sound, the API key with
real coaching requests (also confirms the request format), and, if AC is
running, the live telemetry.
"""

import json
import os
import shutil
import sys
import tempfile
import time

OK, WARN, FAIL, INFO = "ok", "!!", "XX", "--"


class Checker:
    def __init__(self, out=print):
        self.out, self.results = out, []

    def add(self, status, msg, hint=None):
        self.results.append((status, msg))
        self.out(f"[{status}] {msg}")
        for line in (hint or "").split("\n"):
            if line:
                self.out(f"     {line}")


def check_python(c):
    v = sys.version_info
    if v < (3, 9):
        c.add(FAIL, f"Python {v.major}.{v.minor} is too old", "Install Python 3.11 or newer from python.org.")
    elif v < (3, 11):
        c.add(WARN, f"Python {v.major}.{v.minor}.{v.micro} works, but 3.11+ gives more precise timing on Windows")
    else:
        c.add(OK, f"Python {v.major}.{v.minor}.{v.micro}")


def check_folders(c, here, data_dir):
    if "onedrive" in here.lower():
        c.add(WARN, f"The app is inside OneDrive ({here})",
              "Session recordings (about 90 MB per hour) will sync to the cloud. Move the folder, "
              "or set record_frames to false.")
    try:
        os.makedirs(data_dir, exist_ok=True)
        probe = os.path.join(data_dir, ".write_test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
        free_gb = shutil.disk_usage(data_dir).free / 1e9
        if free_gb < 2:
            c.add(WARN, f"Only {free_gb:.1f} GB free on this drive", "Recordings need about 90 MB per hour.")
        else:
            c.add(OK, f"Data folder is writable ({free_gb:.0f} GB free)")
    except OSError as e:
        c.add(FAIL, f"Can't write to {data_dir}: {e}", "Move the app folder somewhere you own, like Documents.")


def check_ac(c, cfg):
    root = cfg["ac_root"]
    tracks = os.path.join(root, "content", "tracks")
    if not os.path.isdir(tracks):
        c.add(FAIL, f"Assetto Corsa not found at {root}",
              "Set ac_root in config.json (Steam > Assetto Corsa > Manage > Browse local files shows the folder).")
        return
    names = [d for d in os.listdir(tracks) if os.path.isdir(os.path.join(tracks, d))]
    with_ai = 0
    for d in names:
        base = os.path.join(tracks, d)
        if os.path.isfile(os.path.join(base, "ai", "fast_lane.ai")) or any(
                os.path.isfile(os.path.join(base, sub, "ai", "fast_lane.ai"))
                for sub in os.listdir(base) if os.path.isdir(os.path.join(base, sub))):
            with_ai += 1
    c.add(OK, f"Assetto Corsa folder found: {len(names)} tracks, {with_ai} with AI lines")
    if with_ai < len(names):
        c.add(INFO, f"{len(names) - with_ai} tracks have no AI line; on those the coach maps the track from your first lap")


def check_sound(c, data_dir, cfg, play):
    from .audio import IS_WIN, ClipLibrary
    if not IS_WIN:
        c.add(INFO, "Speech and sound can only be checked on Windows")
        return
    import winsound
    folder = tempfile.mkdtemp(prefix="accoach_check_")
    lib = ClipLibrary(folder, cfg["voice_rate"], cfg["voice"] or None)
    text = "Coach check. If you can hear this, speech is working."
    t0 = time.perf_counter()
    lib.ensure([text])
    first = time.perf_counter() - t0
    clip = lib.get(text)
    if not clip or not clip.path:
        c.add(FAIL, "Windows speech didn't produce audio",
              "Details are in data/coach.log. You can still use cue_mode \"beep\"; Claude's tips need speech.")
        return
    t0 = time.perf_counter()
    lib.ensure(["Second phrase."])
    second = time.perf_counter() - t0
    fast = lib._server is not None
    c.add(OK, f"Speech works: first phrase {first:.1f} s (includes start-up), next phrase {second:.2f} s"
              f"{'' if fast else ' (fast renderer unavailable, using the slower one)'}")
    if play:
        c.out("     Playing it now through your default sound device...")
        winsound.PlaySound(clip.path, winsound.SND_FILENAME)
        lib.beeps()
        for name in ("beep_low", "beep_low", "beep_high"):
            winsound.PlaySound(lib.get(name).path, winsound.SND_FILENAME)
            time.sleep(0.35)
        c.add(INFO, "You should have heard the sentence, then beep, beep, BEEP. If not, check the default "
                    "playback device in Windows sound settings.")
    if lib._server:
        lib._server.close()


def check_voice(c, cfg, data_dir, play):
    from .audio import IS_WIN
    from .voices import PiperEngine, piper_installed, voice_path
    if cfg.get("voice_engine") == "windows":
        c.add(INFO, "Natural voice is switched off (voice_engine is \"windows\")")
        return
    voice = cfg.get("piper_voice")
    if not piper_installed():
        c.add(WARN, "The natural voice isn't installed, so the coach uses the Windows voice",
              "Run setup.bat once to install it.")
        return
    if not os.path.isfile(voice_path(os.path.join(data_dir, "voices"), voice)):
        c.add(WARN, f"The natural voice {voice} isn't downloaded yet", "Run setup.bat once to download it (about 60 MB).")
        return
    try:
        t0 = time.perf_counter()
        eng = PiperEngine(voice, os.path.join(data_dir, "voices"), cfg.get("voice_speed", 1.1))
        load = time.perf_counter() - t0
        path = os.path.join(tempfile.mkdtemp(prefix="accoach_voice_"), "v.wav")
        t0 = time.perf_counter()
        eng.render("Timing was spot on. Hit the brake harder at the start, and release slower into the turn.", path)
        took = time.perf_counter() - t0
    except Exception as e:
        c.add(FAIL, f"The natural voice failed: {e}", "The coach will use the Windows voice. Send me this message.")
        return
    c.add(OK, f"Natural voice {voice}: loads in {load:.1f} s, a full tip takes {took:.2f} s to make")
    if took > 1.0:
        c.add(WARN, "That's slow for this PC; tips may be dropped on short straights",
              "Try a '-low' voice, or set voice_engine to \"windows\".")
    if play and IS_WIN:
        import winsound
        c.out("     Playing the natural voice now...")
        winsound.PlaySound(path, winsound.SND_FILENAME)


def check_api(c, cfg, data_dir):
    from .llm import KEY_FILE, ClaudeClient, LLMError, build_system_prompt, find_api_key_info, mask_key
    from .sim import build_test_track
    from .track import TrackModel, read_ai_spline
    key, source, notes = find_api_key_info(cfg, data_dir)
    if not key:
        try:
            files = sorted(n for n in os.listdir(data_dir) if os.path.isfile(os.path.join(data_dir, n)))
        except OSError:
            files = []
        others = [n for n in files if not n.startswith(".") and n != "coach.log"]
        c.add(WARN, "No Anthropic API key found, so coaching will use the built-in rules",
              f"Looked for {os.path.join(data_dir, KEY_FILE)}"
              + "".join(f"\n{n}" for n in notes)
              + (f"\nFiles in that folder: {', '.join(others)}" if others and not notes else "")
              + "\nThe app reads the same file, so that's the only place the key needs to be.")
        return
    c.add(INFO, f"Using the API key from {source}: {mask_key(key)}"
                + "".join(f"\n{n}" for n in notes))
    url = cfg.get("llm_api_url") or "https://api.anthropic.com/v1/messages"
    tmp = tempfile.mkdtemp(prefix="accoach_check_")
    track = TrackModel(*read_ai_spline(build_test_track(os.path.join(tmp, "t.ai"))))
    system = build_system_prompt("test car", "test track", track)
    plan = {"call": True, "lead": "Start braking", "now": "Now", "brake_shift_m": 0.0, "focus": ""}
    req = {"type": "corner", "lap": 1, "corner": 1, "direction": "right", "plan_used": plan,
           "measured": {"brake_delta_m": -6.0, "brake_first_second_use": 0.78, "brake_release_s": 0.12,
                        "brake_trail_m": 2.0, "grip_use": 0.86, "v_min": 61.0, "v_min_ideal": 66.0,
                        "coast_s": 0.0, "off_track": False, "lockup_s": 0.0},
           "time": {"corner_s": 5.4, "ideal_s": 5.1, "loss_s": 0.3, "best_this_session_s": 5.3},
           "recent": [], "rule_tip": "Brake later.", "tyres_cold": False, "traffic_mode": False,
           "next_corners": [{"corner": 2, "direction": "right", "has_braking": True, "metres_ahead": 400,
                             "ideal_entry_kmh": 150, "ideal_min_kmh": 83, "plan": plan, "recent": []}],
           "seconds_until_next_braking": 7.0, "max_words": 16, "push_level": 0.9, "coach_notes": "",
           "lap_focus": "", "recent_said": []}
    client = ClaudeClient(key, cfg["llm_model"], max(cfg["llm_timeout_s"], 20.0), url=url)
    try:
        times, usage = [], None
        for _ in range(2):
            t0 = time.perf_counter()
            resp, _raw, usage, _rid = client.coach(system, json.dumps(req))
            times.append(time.perf_counter() - t0)
        missing = [k for k in ("say", "plans", "notes") if k not in resp]
        if missing:
            c.add(FAIL, f"The coach's answer was missing {missing}", "Send me data/coach.log.")
            return
        cached = (usage or {}).get("cache_read_input_tokens") or 0
        c.add(OK, f"Claude coach ({cfg['llm_model']}) answered: first {times[0]:.1f} s, second {times[1]:.1f} s"
                  f"{', prompt caching on' if cached else ''}")
        c.add(INFO, f"Sample tip: \"{resp['say']}\"")
        if times[1] > 3.0:
            c.add(WARN, "Answers are slow, so tips will only fit on longer straights",
                  "That's often the connection. The braking calls aren't affected.")
    except LLMError as e:
        hint = ("Check the key is right and active in the Claude Console." if e.status in (401, 403)
                else "Your account may be out of credit or rate-limited." if e.status in (402, 429)
                else "Send me this message; the request format may need a fix." if e.status == 400
                else "Check your internet connection.")
        c.add(FAIL, f"Coach request failed: {e}", hint)
        return
    try:
        debrief = ClaudeClient(key, cfg["llm_debrief_model"], 60.0, url=url)
        t0 = time.perf_counter()
        text, _u, _r = debrief.write("Reply with the single word OK.", "Ready?", model=cfg["llm_debrief_model"],
                                     max_tokens=400, timeout=60.0)
        c.add(OK, f"Debrief model ({cfg['llm_debrief_model']}) answered in {time.perf_counter() - t0:.1f} s")
    except LLMError as e:
        c.add(WARN, f"Debrief model request failed: {e}", "Live coaching still works; only the written debrief is affected.")


def check_live(c, cfg, data_dir=None):
    from .audio import IS_WIN
    if not IS_WIN:
        return
    from .shm import AC_LIVE, LiveSource
    from .track import load_track
    src = LiveSource()
    frames = []
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < 4.0 and len(frames) < 400:
        f = src.read()
        if f is not None:
            frames.append(f)
        time.sleep(0.005)
    src.close()
    if not frames:
        c.add(INFO, "Assetto Corsa isn't running. For the live check, start a practice session, drive out "
                    "of the pits, and run this check again while driving (optional).")
        return
    f = frames[-1]
    names = {0: "in the menu", 1: "watching a replay", 2: "driving", 3: "paused"}
    if len(frames) < 3 or f.status != AC_LIVE:
        c.add(INFO, f"AC is open but {names.get(f.status, 'not driving')} (car data isn't updating), so the "
                    f"live check can't run. Any speed or position you see is left over from your last drive.",
              "For the live check: be on track and moving, not paused, then run check_setup.bat.")
        return
    c.add(OK, f"Live data from AC: {f.car} at {f.track} {f.layout}, speed {f.speed * 3.6:.0f} km/h, "
              f"tyres {f.tyre_core:.0f} C, {len(frames) / 4.0:.0f} updates per second")
    if f.session == 2 or (f.num_cars or 1) > 1:
        c.add(WARN, f"This session has {f.num_cars} cars, so braking calls will be off",
              "Use a solo Practice or Hotlap session, or set calls_in_traffic to true.")
    if data_dir:
        from .app import _safe
        path = os.path.join(data_dir, "cars", _safe(f.car) + ".json")
        if os.path.isfile(path):
            try:
                with open(path) as fh:
                    lat = max(json.load(fh)["lat"]) / 9.81
                c.add(OK, f"Grip already learned for this car: about {lat:.1f} g cornering")
            except (OSError, ValueError, KeyError):
                pass
        else:
            c.add(INFO, "First time in this car: the coach spends the first lap learning its grip, with no "
                        "braking calls until that lap is done")
    try:
        track, _path = load_track(cfg["ac_root"], f.track, f.layout, cfg.get("ai_spline_override") or None)
    except (OSError, ValueError) as e:
        c.add(WARN, f"Couldn't read this track's AI line: {e}")
        return
    if not track:
        c.add(INFO, "This track has no AI line; the coach will map it from your first lap")
        return
    c.add(OK, f"Track model: {track.length:.0f} m, {len(track.corners)} corners"
              f"{', with edges' if track.has_edges else ', no edge data (no track-width tips)'}")
    moving = [x for x in frames if x.speed > 5 and not x.in_pit]
    if len(moving) < 20:
        c.add(INFO, "Drive out on track (not in the pits) and run the check again to confirm the car lines up "
                    "with the AI line.")
        return
    offs, align = [], []
    hint = None
    for x in moving[::5]:
        i, _fr, lat = track.locate(x.pos[0], x.pos[2], hint)
        hint = i
        offs.append(abs(lat))
        v = max(x.speed, 1.0)
        align.append((x.vel[0] * track.tx[i] + x.vel[2] * track.tz[i]) / v)
    offs.sort()
    med = offs[len(offs) // 2]
    if med > 25:
        c.add(WARN, f"The car is about {med:.0f} m from the track's AI line while driving",
              "The AI line probably belongs to a different layout. Set ai_spline_override to the right "
              "fast_lane.ai for this layout.")
    else:
        c.add(OK, f"The car lines up with the AI line (within {med:.0f} m)")
    if sum(align) / len(align) < -0.3:
        c.add(INFO, "This AI line runs the opposite way round; the coach flips it automatically")


def run_check(cfg, data_dir, here, play=True, out=print):
    c = Checker(out)
    out("AC Coach setup check\n")
    check_python(c)
    check_folders(c, here, data_dir)
    check_ac(c, cfg)
    check_sound(c, data_dir, cfg, play)
    check_voice(c, cfg, data_dir, play)
    check_api(c, cfg, data_dir)
    check_live(c, cfg, data_dir)
    fails = sum(1 for s, _ in c.results if s == FAIL)
    warns = sum(1 for s, _ in c.results if s == WARN)
    out("")
    if fails:
        out(f"{fails} problem(s) to fix before driving. See the hints above.")
    elif warns:
        out(f"Ready to drive, with {warns} thing(s) worth a look above.")
    else:
        out("All good. Start run_coach.bat, then a practice session in AC.")
    return c.results
