"""A simulated car and driver on a made-up circuit, for trying the coach (and
testing it) without Assetto Corsa. The simulated driver listens for the
"now" cue and brakes after a human-like reaction delay."""

import math

from .envelope import Envelope
from .profile import Profile
from .shm import AC_LIVE, Frame
from .track import TrackModel, read_ai_spline, write_ai_spline

G = 9.81


def build_test_track(path):
    """Rounded rectangle with four right-handers of different radii and a
    left-right-left chicane. Writes it as an AC AI line with edge data."""
    def run(L3b, L4):
        segs = [("S", 700), ("A", 25, 90), ("S", 300), ("A", 60, 90), ("S", 250),
                ("A", -45, 25), ("A", 45, 50), ("A", -45, 25), ("S", L3b), ("A", 40, 90),
                ("S", L4), ("A", 110, 90)]
        pts, arcs = [], []
        x = z = h = 0.0
        for seg in segs:
            if seg[0] == "S":
                for _ in range(int(round(seg[1]))):
                    pts.append((x, 0.0, z))
                    x += math.cos(h)
                    z += math.sin(h)
            else:
                r, ang = seg[1], math.radians(seg[2])
                steps = max(1, int(round(abs(r) * ang)))
                dh, step = math.copysign(ang / steps, r), abs(r) * ang / steps
                i0 = len(pts)
                for _ in range(steps):
                    pts.append((x, 0.0, z))
                    hm = h + 0.5 * dh
                    x += step * math.cos(hm)
                    z += step * math.sin(hm)
                    h += dh
                arcs.append((i0, len(pts) - 1, 1 if r > 0 else -1))
        return pts, arcs, (x, z)

    L3b, L4 = 300.0, 200.0
    for _ in range(3):
        pts, arcs, (ex, ez) = run(L3b, L4)
        L3b += ex
        L4 += ez
    pts, arcs, _ = run(L3b, L4)
    n = len(pts)
    inside = [5.5] * n                  # distance from line to the inside edge
    for i0, i1, _sign in arcs:
        for k in range(-60, (i1 - i0) + 61):
            i = (i0 + k) % n
            if k < 0:                                     # approach: line out wide
                val = 5.5 + 4.5 * (1 - abs(k) / 60.0)
            elif k > i1 - i0:                             # exit: line out wide
                val = 5.5 + 4.5 * (1 - (k - (i1 - i0)) / 60.0)
            else:                                         # through the corner: clip the apex
                mid = (i1 - i0) / 2.0
                val = 1.0 + 9.0 * abs(k - mid) / max(mid, 1.0)
            inside[i] = min(inside[i], val) if 0 <= k <= i1 - i0 else max(inside[i], val)
    left, right = [], []
    for i in range(n):
        sign = next((s for a, b, s in arcs if a - 60 <= i <= b + 60), 1)
        ins, out = inside[i], 12.0 - inside[i]
        right.append(ins if sign > 0 else out)
        left.append(out if sign > 0 else ins)
    write_ai_spline(path, pts, left, right)
    return path


class SimDriver:
    def __init__(self, track, physics_track, skill=0.88, reaction=0.22, follow_coach=True,
                 early_m=0.0, late_m=12.0, exit_short={}, coast_after={}, slide_at=None, lock_at=None,
                 true_grip_g=1.05, now_labels=("Now", "beep_high"), cold_start=False, session=0, num_cars=1,
                 understeer_at=None, outlap_pace=None):
        self.track = track
        self.true_env = Envelope(true_grip_g, true_grip_g * 0.97, power_to_weight=115.0)
        self.plan = Profile(physics_track, self.true_env, skill)
        # an easy first lap (like a real out-lap) when outlap_pace is set, e.g. 0.6
        self.outlap = Profile(physics_track, self.true_env, skill * outlap_pace) if outlap_pace else None
        self.true_lim = Profile(physics_track, self.true_env, 1.0).vlim
        self.reaction, self.follow, self.early_m, self.late_m = reaction, follow_coach, early_m, late_m
        self.exit_short, self.coast_after = exit_short, coast_after
        self.slide_at, self.lock_at = slide_at, lock_at
        self.now_labels = now_labels
        self.cold_start, self.session, self.num_cars = cold_start, session, num_cars
        self.understeer_at = understeer_at          # (corner number, "entry" | "mid" | "exit")
        self.physics_track = physics_track
        self.brake_at_t = None
        self.braking = False
        self.brake_start = 0.0
        self.target = (0.0, 0.0)
        self.coast_until = 0.0
        self.cue_log = []

    def hear(self, t, label):
        if label in self.now_labels and self.follow and not self.braking:
            self.brake_at_t = min(self.brake_at_t or 1e18, t + self.reaction)
            self.cue_log.append(t)


class SimSource:
    def __init__(self, track_path, driver_kw=None, dt=0.01, laps=6, t0=1000.0, menu_after_s=0.0):
        pts, left, right = read_ai_spline(track_path)
        self.track = TrackModel(pts, left, right)
        # the car's physics uses the exact (unsmoothed) geometry
        raw = TrackModel(pts, left, right, chord_m=1.0, smooth_m=0.0)
        self.driver = SimDriver(self.track, raw, **(driver_kw or {}))
        self.dt, self.max_laps = dt, laps
        self.t = t0
        self.s = 0.0
        self.v = 25.0
        self.laps = 0
        self.lap_start = t0
        self.last_lap_ms = 0
        self.beta = 0.0
        self.event_t = 0.0
        self.event = None
        self.done = False
        self.menu_after_s, self._menu_t = menu_after_s, None

    def _interp(self, arr, s):
        tr = self.track
        x = (s % tr.length) / tr.ds
        i = int(x) % tr.n
        f = x - int(x)
        return arr[i] + (arr[(i + 1) % tr.n] - arr[i]) * f

    def _corner_at(self, s):
        tr = self.track
        i = int((s % tr.length) / tr.ds) % tr.n
        for c in tr.corners:
            if tr.gap(c.i0, i) <= tr.gap(c.i0, c.i1) + int(50 / tr.ds):
                return c, i
        return None, i

    def _plan(self):
        d = self.driver
        return d.outlap if (d.outlap is not None and self.laps == 0) else d.plan

    def _next_min(self, s):
        tr, plan = self.track, self._plan()
        i = int((s % tr.length) / tr.ds) % tr.n
        best = min(plan.zones, key=lambda z: tr.gap(i, z[1]))
        return plan.speed[best[1]], best[1] * tr.ds

    def read(self):
        if self.done and self.menu_after_s > 0:
            # back in the AC menu: status off, nothing moving
            self._menu_t = self.t if self._menu_t is None else self._menu_t
            if self.t - self._menu_t > self.menu_after_s:
                return None
            t = self.t
            self.t += self.dt
            return Frame(t=t, status=0, packet=int(t * 1000), speed=0.0, gas=0.0, brake=0.0, gear=0, rpm=0,
                         vel=(0, 0, 0), pos=(0, 0, 0), local_vel=(0, 0, 0), wheel_omega=(0, 0, 0, 0), tyres_out=0,
                         npos=0.0, laps=self.laps, in_pit=False, lap_ms=0, last_lap_ms=self.last_lap_ms,
                         car="sim_rx8", track="sim_ring", layout="", tyre_radius=(0.31,) * 4, acc_g=(0, 0, 0))
        if self.done:
            return None
        d, tr, dt = self.driver, self.track, self.dt
        t, s, v = self.t, self.s, self.v
        vb_plan = self._plan().brake_curve
        vlim_plan = self._plan().vlim
        gas = brake = 0.0
        # --- driver decides ---
        corner, i = self._corner_at(s)
        if d.follow:
            # follows the coach; if no call comes, brakes late_m after its own point
            if not d.braking and d.brake_at_t is None and v > self._interp(vb_plan, s) + 0.2:
                d.brake_at_t = t + d.late_m / max(v, 1.0)
            want_brake = d.brake_at_t is not None and t >= d.brake_at_t
        else:
            want_brake = v > self._interp(vb_plan, s + d.early_m) + 0.2
        if want_brake and not d.braking:
            d.braking = True
            d.brake_start = t
            d.target = self._next_min(s)
        if d.braking:
            # brake to arrive at the planned corner speed at the corner; a call
            # that turns out not to be needed gets a short dab, then a release
            v_t, dist = d.target[0], ((d.target[1] - s) % tr.length)
            need = (v * v - v_t * v_t) / (2 * max(dist, 1.0))
            want_brake = v > v_t + 0.2 and dist < tr.length / 2 and (need >= 1.5 or t - d.brake_start < 0.4)
        if want_brake:
            need = (v * v - v_t * v_t) / (2 * max(dist, 1.0))
            a = -max(2.0, min(0.95 * G * 0.97, need))
            brake = min(1.0, -a / (0.95 * G * 0.97))
        else:
            if d.braking:
                d.braking = False
                d.brake_at_t = None
                if corner and corner.number in d.coast_after:
                    d.coast_until = t + d.coast_after[corner.number]
            if t < d.coast_until:
                a = -0.4 - 0.00035 * v * v
            else:
                gas = 1.0
                a = min(d.true_env.accel_max(v), 4.5) - 0.00035 * v * v - 0.15
        v_new = max(5.0, v + a * dt)
        cap = self._interp(vlim_plan, s)
        if v_new > cap and not want_brake:
            v_new = max(cap, v - 3 * dt)
            gas = 0.4
        # over the true limit -> slide / off track
        over = v_new > self._interp(d.true_lim, s) * 1.02
        self.v = v_new
        self.s = s + v_new * dt
        if self.s >= tr.length:
            self.s -= tr.length
            self.laps += 1
            self.last_lap_ms = int((t - self.lap_start) * 1000)
            self.lap_start = t
            if self.laps >= self.max_laps:
                self.done = True
        # --- events ---
        beta = math.radians(1.2) * (1 if corner else 0)
        omega_scale = [1.0, 1.0, 1.0, 1.0]
        tyres_out = 0
        if over:
            beta = math.radians(10)
            tyres_out = 4
        if corner and d.slide_at == corner.number and gas > 0.3 and tr.gap(corner.min_idx, i) * tr.ds < 40 \
                and tr.gap(corner.min_idx, i) > 0:
            beta = math.radians(9.5)
        if corner and d.lock_at == corner.number and brake > 0.5:
            omega_scale[0] = omega_scale[1] = 0.6
        # --- steering: what the path needs, plus injected understeer / counter-steer ---
        kap = self._interp(tr.kappa, self.s)          # curvature of the path the car actually follows
        steer = kap * (2.7 + 0.0015 * v_new * v_new) * 15.0 / 7.85
        yaw = v_new * kap
        if corner and d.understeer_at and d.understeer_at[0] == corner.number:
            to_min = tr.gap(i, corner.min_idx) * tr.ds
            past_min = tr.gap(corner.min_idx, i) * tr.ds
            phase = ("mid" if min(to_min, past_min) < 10 else "entry" if to_min < tr.length / 2 else "exit")
            if phase == d.understeer_at[1] and v_new * v_new * abs(kap) > 0.6 * 1.05 * G:
                steer *= 1.8                          # more lock, same path: the front isn't gripping
        if corner and d.slide_at == corner.number and beta > math.radians(5) and not over:
            steer = -0.3 * steer                     # catching the slide
            yaw += 0.35 if kap >= 0 else -0.35
        # --- line offset (positive = right of the AI line) ---
        lat = 0.0
        if corner and corner.number in d.exit_short:
            g_exit = tr.gap(corner.i1, i) * tr.ds
            if 0 < g_exit < 45 and tr.gap(corner.i1, i) < tr.n // 2:
                inward = d.exit_short[corner.number] * math.sin(math.pi * g_exit / 45)
                lat = inward * corner.direction        # right-hander: inside is to the right
        x = self._interp(tr.x, self.s) + self._interp(tr.nx, self.s) * lat
        z = self._interp(tr.z, self.s) + self._interp(tr.nz, self.s) * lat
        tx, tz = self._interp(tr.tx, self.s), self._interp(tr.tz, self.s)
        r = 0.31
        f = Frame(t=t, status=AC_LIVE, packet=int(t * 1000), speed=v_new, gas=gas, brake=brake, gear=3,
                  rpm=int(v_new * 120), vel=(tx * v_new, 0.0, tz * v_new), pos=(x, 0.0, z),
                  local_vel=(v_new * math.sin(beta), 0.0, v_new * math.cos(beta)),
                  wheel_omega=tuple(v_new / r * k for k in omega_scale), tyres_out=tyres_out,
                  npos=self.s / tr.length, laps=self.laps, in_pit=False,
                  lap_ms=int((t - self.lap_start) * 1000), last_lap_ms=self.last_lap_ms,
                  car="sim_rx8", track="sim_ring", layout="", tyre_radius=(r, r, r, r), acc_g=(0, 0, 0),
                  session=d.session, num_cars=d.num_cars,
                  tyre_core=(28.0 + 57.0 * (1 - math.exp(-(t - 1000.0) / 40.0))) if d.cold_start else 85.0,
                  steer=steer, yaw_rate=yaw)
        self.t = t + dt
        return f
