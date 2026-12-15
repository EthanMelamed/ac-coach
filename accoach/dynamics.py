"""Turns raw frames into the quantities a coach watches: longitudinal and
lateral acceleration, body slip angle (is the rear stepping out?), and wheel
slip ratios (lock-ups, wheelspin).

Accelerations are derived from the world velocity vector rather than AC's
G-sensor channel, so they don't depend on axis/sign conventions. A short
least-squares fit smooths out timing jitter from polling.
"""

import math
from collections import deque


class State:
    __slots__ = ("v", "a_lon", "a_lat", "beta", "slip", "sliding", "lockup", "wheelspin",
                 "understeer", "understeer_on", "oversteer_on", "countersteer", "balance_ready")


def _slope(samples):
    n = len(samples)
    if n < 3:
        return 0.0
    mt = sum(t for t, _ in samples) / n
    my = sum(y for _, y in samples) / n
    num = sum((t - mt) * (y - my) for t, y in samples)
    den = sum((t - mt) ** 2 for t, _ in samples)
    return num / den if den > 1e-9 else 0.0


class Dynamics:
    def __init__(self, beta_limit_deg=7.0, window=0.12):
        self.window = window
        self.beta_limit = math.radians(beta_limit_deg)
        self._v = deque()
        self._chi = deque()
        self._chi_unwrapped = None
        self._fwd_axis = None
        self._axis_votes = [0, 0]
        self._beta_hold = 0.0
        self._lock_hold = 0.0
        self._spin_hold = 0.0
        self._last_t = None

    def _fwd(self, lv, v):
        if self._fwd_axis is None:
            if v > 10:
                self._axis_votes[0 if abs(lv[0]) > abs(lv[2]) else 1] += 1
                if sum(self._axis_votes) >= 50:
                    self._fwd_axis = 0 if self._axis_votes[0] > self._axis_votes[1] else 2
            return 2 if self._fwd_axis is None else self._fwd_axis
        return self._fwd_axis

    def update(self, f):
        t, v = f.t, f.speed
        dt = 0.0 if self._last_t is None else max(0.0, min(0.1, t - self._last_t))
        self._last_t = t
        vx, vz = f.vel[0], f.vel[2]
        chi = math.atan2(vz, vx)
        if self._chi_unwrapped is None or math.hypot(vx, vz) < 1.0:
            self._chi_unwrapped = chi
        else:
            prev = self._chi_unwrapped
            d = (chi - prev + math.pi) % (2 * math.pi) - math.pi
            self._chi_unwrapped = prev + d
        self._v.append((t, v))
        self._chi.append((t, self._chi_unwrapped))
        for q in (self._v, self._chi):
            while q and t - q[0][0] > self.window:
                q.popleft()

        s = State()
        s.v = v
        s.a_lon = _slope(self._v)
        s.a_lat = v * _slope(self._chi) if v > 5 else 0.0

        lv = f.local_vel or (0.0, 0.0, v)
        fa = self._fwd(lv, v)
        la = 0 if fa == 2 else 2
        s.beta = math.atan2(lv[la], abs(lv[fa])) if v > 8 else 0.0

        s.slip = [0.0] * 4
        if f.wheel_omega and f.tyre_radius and v > 5:
            for w in range(4):
                r = f.tyre_radius[w]
                if r > 0.05:
                    s.slip[w] = (abs(f.wheel_omega[w]) * r - v) / v

        # hold flags for a short time so one noisy sample can't trigger them
        self._beta_hold = self._beta_hold + dt if abs(s.beta) > self.beta_limit else 0.0
        locked = f.brake > 0.2 and min(s.slip[0], s.slip[1]) < -0.2
        self._lock_hold = self._lock_hold + dt if locked else 0.0
        spin = f.gas > 0.3 and max(s.slip) > 0.2
        self._spin_hold = self._spin_hold + dt if spin else 0.0
        s.lockup = self._lock_hold > 0.1
        s.wheelspin = self._spin_hold > 0.15
        s.sliding = self._beta_hold > 0.15 or s.lockup
        s.understeer, s.understeer_on, s.oversteer_on, s.countersteer, s.balance_ready = 0.0, False, False, False, False
        return s
