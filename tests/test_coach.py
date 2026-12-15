"""Scenario tests on the simulated car. Run:  python tests/test_coach.py"""

import math
import os
import shutil
import sys
import tempfile
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import coach as C  # noqa: E402
from accoach.app import DEFAULTS as _DEFAULTS  # noqa: E402

DEFAULTS = dict(_DEFAULTS, learning_lap=False)   # most tests start coaching on lap one
from accoach.audio import trim_leading_silence, write_tone  # noqa: E402
from accoach.envelope import Envelope  # noqa: E402
from accoach.profile import Profile  # noqa: E402
from accoach.sim import build_test_track  # noqa: E402
from accoach.track import TrackModel, read_ai_spline, write_ai_spline  # noqa: E402


def run(laps=4, cfg=None, driver=None):
    d = tempfile.mkdtemp()
    try:
        return C.run_sim(dict(DEFAULTS, **(cfg or {})), laps, d, quiet=True, driver_kw=driver)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def spoken(coach):
    return [label for _, label in coach.out.log]


def test_ai_spline_roundtrip_and_edges():
    d = tempfile.mkdtemp()
    p = build_test_track(os.path.join(d, "a.ai"))
    pts, left, right = read_ai_spline(p)
    tr = TrackModel(pts, left, right)
    assert 2300 < tr.length < 2400, tr.length
    assert len(tr.corners) == 7
    assert tr.edge_warning is None
    hairpin = tr.corners[0]
    assert hairpin.direction == 1 and abs(1 / tr.kappa[hairpin.apex_idx] - 25) < 3
    # a file with left/right swapped is detected and corrected
    write_ai_spline(os.path.join(d, "b.ai"), pts, right, left)
    tr2 = TrackModel(*read_ai_spline(os.path.join(d, "b.ai")))
    assert tr2.edge_warning and abs(tr2.right[hairpin.apex_idx] - tr.right[hairpin.apex_idx]) < 1e-6
    shutil.rmtree(d)


def test_projection():
    d = tempfile.mkdtemp()
    tr = TrackModel(*read_ai_spline(build_test_track(os.path.join(d, "a.ai"))))
    for i in range(0, tr.n, 97):
        for off in (-3.0, 0.0, 2.5):
            x, z = tr.x[i] + tr.nx[i] * off, tr.z[i] + tr.nz[i] * off
            j, f, lat = tr.locate(x, z, i)
            assert min((j - i) % tr.n, (i - j) % tr.n) <= 1 and abs(lat - off) < 0.15, (i, j, lat, off)
    shutil.rmtree(d)


def test_profile_physics():
    d = tempfile.mkdtemp()
    tr = TrackModel(*read_ai_spline(build_test_track(os.path.join(d, "a.ai"))))
    p = Profile(tr, Envelope(1.0, 0.95), push=0.9)
    v_hairpin = p.speed[tr.corners[0].min_idx]
    expect = math.sqrt(0.9 * 9.81 * 25)
    assert abs(v_hairpin - expect) / expect < 0.06, (v_hairpin, expect)
    # braking distance into the hairpin matches v^2 / (2 a)
    b, m = p.zones[0]
    v0, v1 = p.speed[b], p.speed[m]
    dist = tr.gap(b, m) * tr.ds
    assert abs(dist - (v0 ** 2 - v1 ** 2) / (2 * 0.9 * 0.95 * 9.81)) < 15, dist
    shutil.rmtree(d)


def test_cue_lands_on_brake_point_and_calibrates():
    coach, src = run(4, cfg={"cue_offset_s": 0.10}, driver={"reaction": 0.30, "slide_at": None})
    # offset learns the driver's reaction time
    assert abs(coach.caller.offset - 0.30) < 0.03, coach.caller.offset
    cues = spoken(coach).count("Now")
    assert cues >= 4 * 4, cues
    # once calibrated, the brake goes on within a few metres of the brake point
    late = [r for r in coach.caller.calibrations[-8:]]
    assert all(abs(x - 0.30) < 0.02 for x in late), late
    deltas = [r.details["brake_delta_m"] for lap, r in coach.history
              if lap >= 2 and r.details["brake_delta_m"] is not None]
    assert len(deltas) >= 8 and all(abs(d) < 3.0 for d in deltas), deltas


def test_early_braker_told_to_brake_later():
    coach, _ = run(3, driver={"follow_coach": False, "early_m": 30.0, "slide_at": None, "coast_after": {}})
    msgs = spoken(coach)
    assert any("Turn 1. Brake later." == m for m in msgs), msgs


def test_late_braker_gets_urgent_call():
    coach, _ = run(2, driver={"follow_coach": False, "early_m": -25.0, "slide_at": None, "coast_after": {}})
    assert "Brake!" in spoken(coach)


def test_beep_mode_rhythm():
    coach, _ = run(2, cfg={"cue_mode": "beep"}, driver={"now_labels": ("beep_high",), "slide_at": None})
    fired = coach.sched.fired
    b1 = [t for tag, t in fired if tag == "brake_b1"]
    now = [t for tag, t in fired if tag == "brake_now"]
    assert len(now) >= 6
    gaps = [n - b for b, n in zip(b1, now) if 0 < n - b < 2]
    assert gaps and all(abs(g - 1.0) < 0.05 for g in gaps), gaps


def test_grip_learning_raises_low_guess():
    coach, _ = run(3, cfg={"tyre_grip_g": 0.8},
                   driver={"follow_coach": False, "skill": 0.95, "slide_at": None, "coast_after": {}})
    assert coach.env.peak_lat_g() > 0.95, coach.env.peak_lat_g()


def test_slide_and_coast_and_width_feedback():
    coach, _ = run(3)
    msgs = " | ".join(spoken(coach))
    assert "Turn 1. Rear stepped out on exit" in msgs
    issues = {i for lap in coach.lap_summaries for i in lap["issues"]}
    assert (2, "Don't coast. Get back to the throttle sooner.") in issues, issues
    assert (6, "Use all the road on exit.") in issues, issues
    assert "Turn 6. Use all the road on exit." in msgs


def test_session_recording_and_replay_match():
    from accoach.replay import compare_runs, load_events, run_replay
    d = tempfile.mkdtemp()
    try:
        C.run_sim(dict(DEFAULTS), 3, d, quiet=True)
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        for name in ("meta.json", "frames.csv.gz", "events.jsonl", "telemetry.csv", "profile_v1.csv",
                     "profile_v1.json", "envelope_start.json", "envelope_end.json", "fast_lane.ai", "coach.log"):
            assert os.path.isfile(os.path.join(sess, name)), name
        kinds = {e["ev"] for e in load_events(sess)}
        for k in ("session_start", "profile", "cue_zone", "cue_armed", "sound", "brake_onset", "calibration",
                  "zone_done", "corner", "tip_queued", "tip_spoken", "lap", "session_end"):
            assert k in kinds, k
        with open(os.path.join(sess, "telemetry.csv")) as f:
            header = f.readline()
        for col in ("ideal_kmh", "brake_curve_kmh", "margin_left_m", "grip_use", "slip_rr", "cue_in_s"):
            assert col in header, col
        _, out = run_replay(sess, d, quiet=True)
        res = compare_runs(sess, out, out=lambda *_: None)
        assert res["cues_a"] == res["cues_b"] > 0
        assert all(abs(x) < 0.002 for x in res["cue_pairs"]), res["cue_pairs"]
        assert not res["changed"] and res["tips_same"], res["changed"]
        # a different push level changes the calls, and compare shows it
        _, out2 = run_replay(sess, d, {"push_level": 0.8, "auto_push": False}, quiet=True)
        res2 = compare_runs(sess, out2, out=lambda *_: None)
        assert res2["changed"], "expected differences at a lower push level"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_replay_survives_cut_short_recording():
    import gzip
    from accoach.replay import ReplaySource
    d = tempfile.mkdtemp()
    try:
        C.run_sim(dict(DEFAULTS), 1, d, quiet=True)
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        p = os.path.join(sess, "frames.csv.gz")
        with open(p, "rb") as f:
            data = f.read()
        with open(p, "wb") as f:
            f.write(data[: len(data) // 2])          # as if the app was killed mid-session
        src = ReplaySource(sess)
        n = 0
        while src.read() is not None:
            n += 1
        assert n > 1000 and src.truncated, (n, src.truncated)
        assert gzip  # imported for clarity
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_reversed_ai_line_is_fixed():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        pts, left, right = read_ai_spline(build_test_track(os.path.join(d, "fwd.ai")))
        rev = os.path.join(d, "rev.ai")
        write_ai_spline(rev, pts[::-1], right[::-1], left[::-1])     # same track, AI line backwards
        coach, _ = C.run_sim(dict(DEFAULTS), 2, d, quiet=True, track_path=rev)
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = load_events(sess)
        assert any(e["ev"] == "track_reversed" for e in evs)
        assert sum(1 for e in evs if e["ev"] == "sound" and e.get("tag") == "brake_now") >= 6
        assert sum(1 for e in evs if e["ev"] == "corner") >= 7
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_cold_tyres_call_earlier_then_warm_up():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        coach, _ = C.run_sim(dict(DEFAULTS), 3, d, quiet=True, driver_kw={"cold_start": True, "slide_at": None})
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = load_events(sess)
        said = [e["text"] for e in evs if e["ev"] == "tip_spoken"]
        assert any(t.startswith("Tyres are cold") for t in said), said
        assert "Tyres are up to temperature." in said, said
        armed = [e for e in evs if e["ev"] == "cue_armed" and e.get("corner") == 2]
        cold_bp, warm_bp = armed[0]["brake_point_s"], armed[-1]["brake_point_s"]
        assert cold_bp < warm_bp - 3, (cold_bp, warm_bp)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_traffic_mutes_braking_calls():
    coach, _ = run(2, driver={"num_cars": 6, "follow_coach": False, "slide_at": None})
    labels = spoken(coach)
    assert "Now" not in labels and "Brake!" not in labels, labels[:10]
    assert any(x.startswith("Other cars on track") for x in labels)
    assert len(coach.history) >= 7                 # corners are still judged


def test_session_ends_when_back_in_menu():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        coach, _ = C.run_sim(dict(DEFAULTS), 2, d, quiet=True, menu_after_s=12.0)
        assert coach.session is None
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        kinds = [e["ev"] for e in load_events(sess)]
        assert "session_end_reason" in kinds and kinds[-1] == "session_end"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_balance_understeer_and_oversteer_detected():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        C.run_sim(dict(DEFAULTS), 4, d, quiet=True,
                  driver_kw={"understeer_at": (2, "mid"), "outlap_pace": 0.6, "slide_at": 6})
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = [e for e in load_events(sess) if e["ev"] == "corner" and e["lap"] >= 1]
        t2 = [e for e in evs if e["corner"] == 2]
        t6 = [e for e in evs if e["corner"] == 6]
        others = [e for e in evs if e["corner"] not in (2, 6)]
        assert t2 and all("understeer" in e["balance"] for e in t2), [e["balance"] for e in t2]
        assert any("understeer mid-corner" in e["balance"] for e in t2), [e["balance"] for e in t2]
        assert t6 and all("oversteer" in e["balance"] for e in t6), [e["balance"] for e in t6]
        assert all(e["balance"] == "neutral" for e in others), [(e["corner"], e["balance"]) for e in others]
        spoken_txt = [e["text"] for e in load_events(sess) if e["ev"] == "tip_spoken"]
        assert any("nderstee" in t for t in spoken_txt), spoken_txt
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_out_lap_gets_no_speed_nagging():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        C.run_sim(dict(DEFAULTS), 2, d, quiet=True, driver_kw={"outlap_pace": 0.6, "slide_at": None})
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = load_events(sess)
        lap0 = [e for e in evs if e["ev"] == "tip_spoken" and e["lap"] == 0]
        assert not any("Carry more speed" in e["text"] or "Brake later" in e["text"] for e in lap0), lap0
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_natural_voice_engine_plumbing():
    import types
    from accoach import voices
    from accoach.audio import ClipLibrary

    class FakeVoice:
        calls = []

        @staticmethod
        def load(path):
            return FakeVoice()

        def synthesize_wav(self, text, wf, syn_config=None):
            FakeVoice.calls.append((text, syn_config))
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(22050)
            wf.writeframes(b"\x00\x00" * 2205 + b"\x10\x27" * 11025)   # 0.1 s silence, then 0.5 s sound

    class FakeCfg:
        def __init__(self, length_scale=None):
            self.length_scale = length_scale

    fake = types.SimpleNamespace(PiperVoice=FakeVoice, SynthesisConfig=FakeCfg)
    real = voices._piper
    voices._piper = lambda: fake
    d = tempfile.mkdtemp()
    try:
        os.makedirs(os.path.join(d, "voices"))
        open(os.path.join(d, "voices", "en_US-test-medium.onnx"), "w").close()
        eng = voices.make_engine({"voice_engine": "auto", "piper_voice": "en_US-test-medium", "voice_speed": 1.25}, d)
        assert isinstance(eng, voices.PiperEngine) and abs(eng.syn.length_scale - 0.8) < 1e-9
        lib = ClipLibrary(os.path.join(d, "clips"), engine=eng)
        lib.ensure(["Timing was spot on.", "Now"])
        clip = lib.get("Now")
        assert clip.path and os.path.isfile(clip.path) and 0.45 < clip.duration < 0.6, clip.duration
        assert [c[0] for c in FakeVoice.calls] == ["Timing was spot on.", "Now"]
        # a different voice gets its own cache
        plain = ClipLibrary(os.path.join(d, "clips"))
        assert plain._path("Now") != lib._path("Now")
        # missing voice file -> falls back to the Windows voice
        assert voices.make_engine({"piper_voice": "en_US-missing-medium"}, d) is None
        assert voices.make_engine({"voice_engine": "windows"}, d) is None
    finally:
        voices._piper = real
        shutil.rmtree(d, ignore_errors=True)


def test_new_car_gets_a_learning_lap():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        coach, _ = C.run_sim(dict(DEFAULTS, learning_lap=True, tyre_grip_g=0.7), 3, d, quiet=True,
                             driver_kw={"slide_at": None, "follow_coach": False, "skill": 0.95})
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = load_events(sess)
        said = [e["text"] for e in evs if e["ev"] == "tip_spoken"]
        assert said[0].startswith("First time in this car"), said[:2]
        assert any(t.startswith("Got it, about") for t in said), said
        nows = [e for e in evs if e["ev"] == "sound" and e.get("tag") == "brake_now"]
        assert nows and all(e["lap"] >= 1 for e in nows), [e["lap"] for e in nows][:5]
        assert coach.env.peak_lat_g() > 0.9          # learned well above the 0.7 g guess in one lap
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _sim_track():
    d = tempfile.mkdtemp()
    tr = TrackModel(*read_ai_spline(build_test_track(os.path.join(d, "a.ai"))))
    shutil.rmtree(d)
    return tr


def test_unseen_speeds_take_the_nearest_measured_grip():
    env = Envelope(1.0)
    env._raise(env.lat, env.lat_seen, 5, 1.6 * 9.81)
    assert all(abs(x - 1.6 * 9.81) < 1e-9 for x in env.lat[6:]), env.lat      # faster: same grip
    assert all(abs(x - 0.92 * 1.6 * 9.81) < 1e-9 for x in env.lat[:5]), env.lat  # slower: a little less
    old = Envelope(1.0)                  # an envelope saved by v2.3 gets the same treatment on load
    old.lat[4], old.lat_seen[4] = 1.5 * 9.81, True
    old.fill_unseen()
    assert old.lat[12] == 1.5 * 9.81


def test_zone_only_looks_at_its_own_stretch():
    """A fast corner just before a braking zone must not trigger that zone's call."""
    from accoach.brakecall import BrakeCaller
    from accoach.audio import ClipLibrary, ConsoleOut, Scheduler
    tr = _sim_track()
    env = Envelope(1.1)
    prof, lim = Profile(tr, env, 0.9, 10 / 3.6), Profile(tr, env, 1.0, 10 / 3.6)
    d = tempfile.mkdtemp()
    bc = BrakeCaller(Scheduler(ConsoleOut(quiet=True)), ClipLibrary(d, render=False))
    bc.set_profile(tr, prof, env, lim)
    ms = sorted(m for _, m in prof.zones)
    for m in ms:
        curve = bc._zone_curve(prof, m)
        r = bc.region_start[m]
        assert abs(curve(m) - prof.brake_curve[m]) < 1e-9
        for step in range(tr.gap(r, m)):
            j = (r + step) % tr.n
            assert curve(j) >= prof.brake_curve[j] - 1e-6        # never stricter than the lap curve
        assert curve((r - 1) % tr.n) > 1e8                       # the previous corner isn't its business
    shutil.rmtree(d)


def test_floors_raise_corners_to_speeds_already_shown():
    tr = _sim_track()
    env = Envelope(1.0)
    base = Profile(tr, env, 0.9)
    c = tr.corners[0]
    shown = base.speed[c.min_idx] * 1.1
    p = Profile(tr, env, 0.9, floors={c.number: shown})
    assert p.speed[c.min_idx] >= shown - 0.05, (p.speed[c.min_idx], shown)
    assert p.floor_scale[c.number] > 1.0
    low = Profile(tr, env, 0.9, floors={c.number: base.speed[c.min_idx] * 0.8})
    assert abs(low.speed[c.min_idx] - base.speed[c.min_idx]) < 1e-9     # a slower floor changes nothing


def test_call_sizes_gas_cue_and_approach_lines():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        C.run_sim(dict(DEFAULTS, llm_mode="mock", session_plan=False), 4, d, quiet=True,
                  driver_kw={"coast_after": {2: 1.0, 4: 1.0}, "slide_at": None})
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = load_events(sess)
        armed = [e for e in evs if e["ev"] == "cue_armed"]
        sizes = {e["size"] for e in armed}
        assert len(sizes) >= 2, sizes                       # not every corner is "start braking"
        for e in armed:
            if e["size"] == "big":
                assert e["drop_kmh"] >= 50, e
            if e["size"] in ("lift", "dab"):
                assert e["words"][0] not in ("Big stop", "Big stop, hit it hard", "Brake hard"), e
        sounds = [e["tag"] for e in evs if e["ev"] == "sound"]
        assert "gas" in sounds, "no gas call for a driver who coasts"
        assert "brake_appr" in sounds or any(e["ev"] == "approach_spoken" for e in evs), "no approach line"
        assert any(e["ev"] == "instruction_result" for e in evs)
        # never "Brake!" once the driver is already braking for that corner
        braked = set()
        for e in evs:
            if e["ev"] == "brake_onset":
                braked.add((e["lap"], e["zone"]))
            if e["ev"] == "zone_done":
                braked.discard((e["lap"], e["zone"]))
            if e["ev"] == "cue_urgent":
                assert (e["lap"], e["zone"]) not in braked, e
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_language_scores_what_worked():
    from accoach.language import LanguageTracker, improved
    before = {"brake_delta_m": -12.0, "coast_s": 0.8, "throttle_vs_ideal_m": 25.0, "v_min": 80, "v_min_ideal": 90}
    after = {"brake_delta_m": -2.0, "coast_s": 0.1, "throttle_vs_ideal_m": 6.0, "v_min": 88, "v_min_ideal": 90}
    assert improved("brake_point", before, after) and improved("throttle", before, after)
    assert improved("min_speed", before, after) and not improved("min_speed", after, before)
    assert improved("brake_pressure", before, after) is None           # not measured
    lt = LanguageTracker()
    lt.instruct(3, "Trust it, let it roll in", "feel", "min_speed", before)
    assert lt.corner_done(3, after) is None                           # not spoken yet: nothing to judge
    lt.instruct(3, "Trust it, let it roll in", "feel", "min_speed", before)
    lt.spoken(3)
    out = lt.corner_done(3, after)
    assert out["worked"] is True and lt.summary() == {"feel": "1 of 1 worked"}


def test_brake_point_follows_your_braking():
    from accoach.brakecall import BrakeCaller
    from accoach.audio import ClipLibrary, ConsoleOut, Scheduler
    tr = _sim_track()
    env = Envelope(1.1)
    prof, lim = Profile(tr, env, 0.9, 10 / 3.6), Profile(tr, env, 1.0, 10 / 3.6)
    d = tempfile.mkdtemp()
    bc = BrakeCaller(Scheduler(ConsoleOut(quiet=True)), ClipLibrary(d, render=False))
    bc.set_profile(tr, prof, env, lim)
    m = sorted(m for _, m in prof.zones)[0]
    full, soft = bc._zone_curve(prof, m, 1.0), bc._zone_curve(prof, m, 0.7)
    r = bc.region_start[m]
    pts = [(r + k) % tr.n for k in range(tr.gap(r, m))]
    assert all(soft(j) <= full(j) + 1e-9 for j in pts) and any(soft(j) < full(j) - 1 for j in pts)
    assert bc.call_scale(5) == 1.0                         # nothing known: the model's braking
    bc.brake_skill = {5: 0.6}
    assert abs(bc.call_scale(5) - 0.648) < 1e-9            # a little firmer than you brake
    assert abs(bc.call_scale(6) - 0.648) < 1e-9            # unknown corners use your typical braking
    bc.brake_skill = {5: 1.2}
    assert bc.call_scale(5) == 1.0                          # never past the model at this push level
    shutil.rmtree(d)


def test_reactions_are_validated_and_scored():
    from accoach.language import LanguageTracker
    from accoach.reactions import clean_reactions
    got = clean_reactions([{"when": "soft_initial", "say": "Harder!"}, {"when": "made_up", "say": "x"},
                           {"when": "coasting", "say": "this is far too many words to say"},
                           {"when": "soft_initial", "say": "Again"}, {"when": "coasting", "say": "Gas now"}])
    assert got == [{"when": "soft_initial", "say": "Harder!"}, {"when": "coasting", "say": "Gas now"}], got
    lt = LanguageTracker()
    assert lt.reactions_done(4, [("soft_initial", "Harder!")], {"soft_initial"}) == []
    res = lt.reactions_done(4, [], {"coasting"})              # next time through: no soft braking
    assert res == [{"said": "Harder!", "for": "soft_initial", "worked": True}]
    assert lt.reaction_summary() == {"harder! (soft_initial)": "1 of 1 worked"}


def test_coach_planned_reactions_play_in_the_corner():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        C.run_sim(dict(DEFAULTS, llm_mode="mock", session_plan=False), 4, d, quiet=True,
                  driver_kw={"coast_after": {2: 1.0, 4: 1.0}, "slide_at": None})
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = load_events(sess)
        planned = {(e["corner"], r["when"]) for e in evs if e["ev"] == "plan_set" for r in e["plan"]["reactions"]}
        fired = [e for e in evs if e["ev"] == "reaction"]
        assert planned and fired, (planned, fired)
        for e in fired:            # only what the coach planned for that corner, or the defaults
            assert (e["corner"], e["when"]) in planned or e["when"] in (
                "under_slowing", "over_slowing", "too_much_brake", "too_hot", "better"), e
        per = {}
        for e in fired:
            if e["when"] != "under_slowing":
                per[(e["lap"], e["corner"])] = per.get((e["lap"], e["corner"]), 0) + 1
        assert max(per.values()) <= 2, per
        assert any(e["ev"] == "brake_skill" for e in evs)
    finally:
        shutil.rmtree(d, ignore_errors=True)


class _Stub:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _pass(corner, delta=0.0, use=0.9, v_min=100.0, v_ideal=100.0, coast=0.0, loss=0.3):
    d = {"v_entry": 160.0, "v_entry_ideal": 160.0, "v_min": v_min, "v_min_ideal": v_ideal,
         "brake_delta_m": delta, "brake_first_second_use": use, "brake_release_s": 0.5, "brake_trail_m": 10,
         "coast_s": coast, "throttle_vs_ideal_m": 0.0, "turn_in_margin": 0.3, "apex_margin": 0.3,
         "exit_margin": 0.3, "off_track": False}
    return _Stub(log=_Stub(corner=_Stub(number=corner)), details=d, loss=loss)


def _plan_with_corners(n=4):
    from accoach.curriculum import CornerGeo, Curriculum
    pl = Curriculum()
    pl.geo = {c: CornerGeo(_Stub(number=c, i0=0, i1=20, name=f"Turn {c}"), 300.0, 300.0 if c != 2 else 600.0, 45.0, 40.0)
              for c in range(1, n + 1)}
    return pl


def test_session_plan_picks_one_theme_then_tests_it():
    env = Envelope(1.0)
    pl = _plan_with_corners()
    def lap(no, early):       # corners 2 and 3 brake early; everything else fine
        rs = [_pass(c, delta=-early if c in (2, 3) else 0.0) for c in range(1, 5)]
        for r in rs:
            pl.corner_done(r, env)
        return pl.lap_done(no, rs)
    assert lap(1, 25) is None and pl.phase == "baseline"
    ann = lap(2, 25)
    assert pl.phase == "focus" and pl.theme == "brake_point" and set(pl.focus) == {2, 3}, (pl.theme, pl.focus)
    assert "one job" in ann["text"] and ann["corners"] == pl.focus
    # outside the focus: approach lines and custom reactions are switched off
    quiet = pl.apply(1, {"call": True, "approach": "Turn in later", "target": "line", "reactions": [{"when": "coasting", "say": "Gas"}]})
    assert quiet["approach"] == "" and quiet["reactions"] == [] and quiet["call"]
    for no in (3, 4, 5):
        lap(no, 2)                 # fixed it
    assert pl.phase == "test", pl.phase
    tested = pl.apply(2, {"call": True, "approach": "Brake at the board", "gas": True, "reactions": []})
    assert tested["call"] is False and tested["approach"] == "" and tested["reaction_mode"] == "safety"
    ann = lap(6, 2)
    assert pl.stints and pl.stints[-1]["theme"] == "brake_point" and pl.stints[-1]["kept"]
    assert pl.phase in ("focus", "free") and "kept it" in ann["text"]
    assert 2 in pl.fade_calls                                # hit within 4 m three times: call fades


def test_session_plan_runs_in_a_sim():
    from accoach.replay import load_events
    d = tempfile.mkdtemp()
    try:
        C.run_sim(dict(DEFAULTS, llm_mode="mock"), 6, d, quiet=True,
                  driver_kw={"coast_after": {2: 1.0, 4: 1.0}, "slide_at": None})
        sess = os.path.join(d, "sessions", os.listdir(os.path.join(d, "sessions"))[0])
        evs = load_events(sess)
        phases = [e for e in evs if e["ev"] == "plan_phase"]
        assert phases and phases[0]["phase"] in ("focus", "free"), phases
        spoken = [e["text"] for e in evs if e["ev"] == "tip_spoken"]
        assert any("one job" in t or "Free laps" in t for t in spoken), spoken
        laps = [e for e in evs if e["ev"] == "lap" and e.get("plan_phase")]
        assert laps[0]["plan_phase"] == "baseline"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_skill_costs_follow_what_comes_after_the_corner():
    from accoach.curriculum import skill_costs
    env = Envelope(1.0)
    pl = _plan_with_corners()
    coast = _pass(1, coast=1.0, loss=5.0).details
    short, long_ = skill_costs(coast, pl.geo[1], env), skill_costs(coast, pl.geo[2], env)
    assert long_["throttle"] > short["throttle"] > 0          # a slow exit onto a long straight costs more
    capped = skill_costs(_pass(1, delta=-40, loss=0.05).details, pl.geo[1], env, loss=0.05)
    assert sum(capped.values()) <= 0.05 + 1e-9                # never more than the time actually lost


def test_official_corner_names_only_when_the_lap_matches():
    from accoach import trackinfo
    tr = _sim_track()
    info = {"length_m": tr.length, "corners": [{"s": [0, tr.length], "label": "Turns 1 and 2", "nickname": "Esses"}]}
    assert trackinfo.apply(tr, info) == len(tr.corners)
    assert tr.corners[0].name == "Turns 1 and 2" and tr.corners[0].nickname == "Esses"
    tr2 = _sim_track()
    assert trackinfo.apply(tr2, dict(info, length_m=tr.length * 1.2)) == 0      # another AI line: own numbers
    assert tr2.corners[0].name == "Turn 1"
    cal, _ = trackinfo.find("lilski_calabogie", "full")
    assert cal and len(cal["corners"]) == 13


def test_audio_trim():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "t.wav")
    write_tone(p, 440, 0.2)
    with wave.open(p, "rb") as w:
        params, frames = w.getparams(), w.readframes(w.getnframes())
    with wave.open(p, "wb") as w:
        w.setparams(params)
        w.writeframes(b"\x00\x00" * 22050 + frames)       # 0.5 s of silence first
    trim_leading_silence(p)
    with wave.open(p, "rb") as w:
        assert w.getnframes() / w.getframerate() < 0.3
    shutil.rmtree(d)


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
