"""Tests for the track-sense features: finding flag stands in a track model,
the "Flag post left/right" cues, line cues against the AI line, and the check
of calls the driver didn't follow. Also replays a simulated session to make sure
it all runs together. No AC install, key or network needed.
Run:  python tests/test_track_sense.py"""

import math
import os
import shutil
import struct
import sys
import tempfile
from types import SimpleNamespace as NS

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import coach as C  # noqa: E402
from accoach.app import DEFAULTS as _DEFAULTS, Coach  # noqa: E402
from accoach.kn5 import find_objects  # noqa: E402
from accoach.marshals import MarshalCues, load_posts  # noqa: E402
from accoach.reactions import side_words  # noqa: E402
from accoach.replay import load_events  # noqa: E402
from accoach.track import TrackModel  # noqa: E402

DEFAULTS = dict(_DEFAULTS, learning_lap=False)


# ---------- a tiny .kn5 writer, just enough for the reader ----------
def _s(text):
    b = text.encode()
    return struct.pack("<i", len(b)) + b


def _dummy(name, x, z, children=b"", n_children=0):
    m = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, x, 2.0, z, 1]
    return struct.pack("<i", 1) + _s(name) + struct.pack("<i", n_children) + b"\x01" + struct.pack("<16f", *m) + children


def _mesh(name, cx, cz):
    out = struct.pack("<i", 2) + _s(name) + struct.pack("<i", 0) + b"\x01" + b"\x01\x01\x00"
    out += struct.pack("<i", 1) + b"\x00" * 44                 # one vertex
    out += struct.pack("<i", 3) + b"\x00" * 6                  # three indices
    out += struct.pack("<ii", 0, 0) + struct.pack("<2f", 0, 1000)
    out += struct.pack("<3f", cx, 1.0, cz) + struct.pack("<f", 2.0) + b"\x01"
    return out


def write_kn5(path, stands):
    body = b"".join(_dummy(n, x, z) for n, x, z in stands) + _mesh("Tree_007", 5, 5) + _mesh("MARSHAL_post_B", 40, -30)
    root = struct.pack("<i", 1) + _s("root") + struct.pack("<i", len(stands) + 2) + b"\x01" \
        + struct.pack("<16f", 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 100, 0, 0, 1) + body   # root moved +100 in x
    data = b"sc6969" + struct.pack("<i", 5) + struct.pack("<i", 1) + struct.pack("<i", 1) + _s("tex.dds") \
        + struct.pack("<i", 4) + b"DDS " + struct.pack("<i", 0) + root
    with open(path, "wb") as f:
        f.write(data)


def test_flag_stands_found_in_a_track_model():
    d = tempfile.mkdtemp()
    try:
        tdir = os.path.join(d, "content", "tracks", "t1")
        os.makedirs(tdir)
        write_kn5(os.path.join(tdir, "bldg.kn5"), [("flagstandold.001", 10, 20), ("flagstandnew.002", -50, 7)])
        objs = dict((n, p) for n, p in find_objects(os.path.join(tdir, "bldg.kn5"), "flag.?stand|marshal"))
        assert set(objs) == {"flagstandold.001", "flagstandnew.002", "MARSHAL_post_B"}, objs
        x, y, z = objs["flagstandold.001"]
        assert abs(x - 110) < 1e-3 and abs(z - 20) < 1e-3 and abs(y - 2) < 1e-3, objs   # parent transform applied
        x, _, z = objs["MARSHAL_post_B"]
        assert abs(x - 140) < 1e-3 and abs(z + 30) < 1e-3, objs      # a mesh: its bounding sphere's centre
        posts, path, how = load_posts(d, "t1", "", os.path.join(d, "data"))
        assert how == "model" and len(posts) == 3 and os.path.isfile(path)
        os.remove(os.path.join(tdir, "bldg.kn5"))
        again, _, how = load_posts(d, "t1", "", os.path.join(d, "data"))
        assert how == "saved" and again == [(round(x, 1), round(z, 1)) for x, z in posts]   # searched once
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_side_words():
    assert side_words("Stay wide {out}", 1) == "Stay wide left"     # right-hander: outside is the left
    assert side_words("Let it run {out}", -1) == "Let it run right"
    assert side_words("Clip the {in} kerb", -1) == "Clip the left kerb"


class _Clip:
    def __init__(self, label):
        self.label, self.duration = label, 0.8


class _Sched:
    def __init__(self):
        self.busy_until, self.played, self.due = -1.0, [], None

    def play_now(self, clip, priority=0):
        self.played.append(clip.label)
        return True

    def next_time(self, tag):
        return None

    def pending(self, tag):
        return False


def _ring(n=400, r=200.0):
    pts = [(r * math.cos(2 * math.pi * k / n), 0.0, r * math.sin(2 * math.pi * k / n)) for k in range(n)]
    return TrackModel(pts)


def test_flag_post_cues_side_timing_and_fading():
    tr = _ring()
    sched, caller = _Sched(), NS(muted=False, next_cue_time=lambda: None)
    clips = NS(usable=lambda text: _Clip(text))
    mc = MarshalCues(sched, clips, caller)
    # one post outside the ring, one inside, a third 20 m from the first (merged)
    out = (215 * math.cos(1.0), 215 * math.sin(1.0))
    inn = (185 * math.cos(3.0), 185 * math.sin(3.0))
    near = (215 * math.cos(1.1), 215 * math.sin(1.1))
    mc.world = [out, inn, near]
    mc.set_track(tr)
    assert len(mc.cues) == 2, mc.cues
    sides = {i: side for i, side, _ in mc.cues}
    i_out = min(range(tr.n), key=lambda k: (tr.x[k] - out[0]) ** 2 + (tr.z[k] - out[1]) ** 2)
    i_in = min(range(tr.n), key=lambda k: (tr.x[k] - inn[0]) ** 2 + (tr.z[k] - inn[1]) ** 2)
    turn = 1 if tr.kappa[i_out] > 0 else -1          # outside of the bend is the side away from its turn
    assert sides[i_out] == -turn and sides[i_in] == turn, (sides, turn)

    def lap(no, v=30.0):
        sched.played.clear()
        t = 0.0
        for step in range(int(tr.length / (v * 0.02)) + 1):
            s = (step * v * 0.02) % tr.length
            idx = int(s / tr.ds)
            mc.update(t, idx, s / tr.ds - idx, v, no)
            t += 0.02
        return list(sched.played)

    assert len(lap(1)) == 2 and len(lap(2)) == 2      # every post on the first laps
    assert lap(3) == [] and len(lap(4)) == 2          # then every other lap
    assert lap(7) == [] and len(lap(9)) == 2          # then every third


def test_call_check_says_who_was_right():
    corner = NS(number=4, name="Turn 8", min_idx=10)
    stub = NS(caller=NS(call_log=[], zone_corner={10: 4}), _calls_seen={}, events=[],
              limit_profile=NS(speed=[90 / 3.6] * 20))
    stub.emit = lambda ev, **k: stub.events.append(k)
    stub.info = lambda msg: None

    def check(o, v_min, ideal, pushed=False, off=False):
        stub.caller.call_log.append(dict(o, zone=10, seq=len(stub.caller.call_log) + 1))
        res = NS(log=NS(corner=corner), details={"v_min": v_min, "v_min_ideal": ideal, "off_track": off})
        return Coach._check_calls(stub, res, {"pushed": pushed, "slid": False})

    r = check({"urgent": True, "cued": False, "delta_m": None}, 96, 86, pushed=True)
    assert r["right"] == "coach" and "over what the car can do" in r["why"], r
    r = check({"cued": True, "delta_m": None}, 73, 87, pushed=True)
    assert r["right"] == "driver" and "something else" in r["why"], r
    r = check({"cued": True, "delta_m": 20}, 88, 84, pushed=True)
    assert r["right"] == "coach" and "washed out" in r["why"], r
    r = check({"cued": True, "delta_m": 20}, 87, 84)
    assert r["right"] == "driver" and "cautious" in r["why"], r
    assert check({"cued": True, "delta_m": 4}, 80, 84) is None          # followed the call: nothing to check
    assert len(stub.events) == 4


def test_line_cues_in_a_simulated_session():
    d = tempfile.mkdtemp()
    try:
        cfg = dict(DEFAULTS, llm_mode="mock", session_plan=False)
        C.run_sim(cfg, 3, d, quiet=True)
        sess = os.path.join(d, "sessions", sorted(os.listdir(os.path.join(d, "sessions")))[-1])
        evs = load_events(sess)
        corners = [e for e in evs if e["ev"] == "corner"]
        assert corners and all(e.get("line_vs_ai_m") for e in corners), corners[:2]
        for e in corners:
            for zone, off in e["line_vs_ai_m"].items():
                assert abs(off) < 6, (zone, off)         # the sim driver follows the line
        bad = [e for e in evs if e["ev"] == "brake_onset" and (e.get("delta_m") or 0) < -60]
        assert not bad, bad
    finally:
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
