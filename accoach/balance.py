"""Car balance: understeer and oversteer, measured every frame.

Understeer means the car turns less than the steering asks for. In normal,
low-grip-use driving the app learns how much path curvature each unit of
steering gives at each speed (that includes the car's natural understeer, so
"neutral" means "as the car normally behaves"). Near the limit, if the car
turns much less than that, the front has run out of grip.

Oversteer means the rear is rotating the car more than its path: a large body
slip angle, a yaw rate well above the path's turn rate, or the driver
counter-steering (steering against the direction of the turn).

Steering units don't matter (AC reports a raw steering value), because the
gain is learned from the car itself.
"""

import math

READY_SAMPLES = 200


class BalanceState:
    __slots__ = ("ready", "understeer", "understeer_on", "oversteer_on", "countersteer", "yaw_excess")


class BalanceTracker:
    """Steering model (bicycle model): steer = A * curvature + B * speed^2 * curvature.
    A covers wheelbase and steering ratio, B the car's natural understeer
    gradient. Fitted by least squares on normal driving across all speeds."""

    def __init__(self, us_threshold=0.25, us_hold=0.3, os_hold=0.15, lag=0.06):
        from collections import deque
        self._steer_hist = deque()     # (t, steer): the path estimate lags ~lag s behind the steering
        self._kap_hist = deque()       # (t, curvature, steer) for the saturation check
        self.lag = lag
        self._srs_t = 0.0
        self.s = [0.0] * 5            # sums: kk, kq, qq, sk, sq   (k = curvature, q = v^2 * curvature)
        self.count = 0
        self.yaw_sign_votes = 0.0
        self.us_threshold, self.us_hold, self.os_hold = us_threshold, us_hold, os_hold
        self._us_t = self._os_t = 0.0
        self._last_t = None
        self._AB = None
        self._fit_at = 0

    # ---------- learned steering model ----------
    def _learn(self, kappa, v, steer):
        q = v * v * kappa
        decay = 0.9998 if self.count > 20000 else 1.0
        kk, kq, qq, sk, sq = self.s
        self.s = [kk * decay + kappa * kappa, kq * decay + kappa * q, qq * decay + q * q,
                  sk * decay + steer * kappa, sq * decay + steer * q]
        self.count += 1
        if self.count >= READY_SAMPLES and self.count - self._fit_at >= 50:
            self._fit_at = self.count
            self._AB = self._solve()

    def _solve(self):
        kk, kq, qq, sk, sq = self.s
        if kk <= 0:
            return None
        A0 = sk / kk                                   # single-parameter fallback
        ridge = 1e-3 * qq + 1e-12
        det = kk * (qq + ridge) - kq * kq
        if det <= 1e-18 * max(kk * qq, 1e-30):
            return (A0, 0.0)
        A = (sk * (qq + ridge) - sq * kq) / det
        B = (kk * sq - kq * sk) / det
        if A * A0 <= 0 or abs(A) < 1e-9:              # nonsense fit (too little speed variety)
            return (A0, 0.0)
        return (A, B)

    def gain(self, v):
        """Curvature per unit of steering at speed v (None until learned)."""
        if not self._AB:
            return None
        A, B = self._AB
        lever = A + B * v * v
        if lever * A <= 0:
            return 1.0 / A
        return 1.0 / lever

    def to_dict(self):
        return {"sums": list(self.s), "count": self.count, "yaw_sign": self.yaw_sign_votes}

    def load(self, d):
        if d and len(d.get("sums", [])) == 5:
            self.s, self.count = list(d["sums"]), int(d.get("count", 0))
            self.yaw_sign_votes = d.get("yaw_sign", 0.0)
            if self.count >= READY_SAMPLES:
                self._AB = self._solve()

    # ---------- per frame ----------
    def update(self, t, v, a_lat, steer, yaw_rate, beta_sliding, lat_cap):
        """a_lat: signed lateral acceleration from the car's path (m/s^2)."""
        dt = 0.0 if self._last_t is None else max(0.0, min(0.1, t - self._last_t))
        self._last_t = t
        st = BalanceState()
        st.understeer, st.understeer_on, st.oversteer_on, st.countersteer, st.yaw_excess = 0.0, False, False, False, 0.0
        st.ready = False
        if v < 12.0 or steer is None:
            self._us_t = self._os_t = 0.0
            return st
        kappa = a_lat / (v * v)                       # how sharply the car is actually turning (1/m)
        omega_path = v * kappa                        # the path's turn rate (rad/s)
        # line the steering up with the (slightly delayed) path estimate
        self._steer_hist.append((t, steer))
        while self._steer_hist and t - self._steer_hist[0][0] > 0.3:
            self._steer_hist.popleft()
        steer_aligned = next((sv for ts, sv in reversed(self._steer_hist) if t - ts >= self.lag), steer)
        old = next((sv for ts, sv in self._steer_hist if t - ts <= 0.15), steer)
        steady = abs(steer - old) / 0.15 < 1.0 * abs(steer) + 1e-6
        linear = 0.8 < abs(a_lat) < 0.6 * lat_cap and abs(kappa) > 1.0 / 1000.0 and not beta_sliding
        if linear and steady and self._AB:
            # once the model exists, ignore samples it can't explain (a slide, a kerb, a fumble)
            G0 = self.gain(v)
            asked0 = G0 * steer_aligned if G0 else 0.0
            if asked0 == 0 or abs(1.0 - kappa / asked0) > 0.3:
                linear = False
        if linear and steady and self._us_t == 0 and self._srs_t == 0:
            self._learn(kappa, v, steer_aligned)
            if yaw_rate is not None:
                self.yaw_sign_votes += math.copysign(1.0, yaw_rate * omega_path) if yaw_rate * omega_path else 0.0
        steer = steer_aligned
        # steering-response saturation: more lock going on, but the car isn't turning
        # any tighter, while the tyres are loaded. Needs no learning at all.
        self._kap_hist.append((t, kappa, steer))
        while self._kap_hist and t - self._kap_hist[0][0] > 0.4:
            self._kap_hist.popleft()
        t0, k0, s0 = self._kap_hist[0]
        saturating = (t - t0 > 0.25 and abs(a_lat) > 0.6 * lat_cap and steer * s0 > 0 and kappa * k0 > 0
                      and abs(steer) > 1.12 * abs(s0) and abs(kappa) < 1.03 * abs(k0))
        self._srs_t = self._srs_t + dt if saturating else max(0.0, self._srs_t - dt)
        G = self.gain(v)
        if G is None:
            st.understeer_on = self._srs_t > 0.15
            return st
        st.ready = True
        asked = G * steer                             # curvature the steering is asking for
        loaded = abs(a_lat) > 0.5 * lat_cap
        # understeer: turning much less than asked, while working the tyres
        if loaded and abs(asked) > 1.0 / 400.0 and asked * kappa > 0:
            st.understeer = max(0.0, 1.0 - kappa / asked)
        self._us_t = self._us_t + dt if st.understeer > self.us_threshold else 0.0
        st.understeer_on = self._us_t > self.us_hold or self._srs_t > 0.15
        # counter-steer: steering against the turn while the car is clearly turning
        st.countersteer = abs(kappa) > 1.0 / 300.0 and asked * kappa < 0 and abs(asked) > 1.0 / 2000.0
        # yaw excess: the body rotating faster than the path
        if yaw_rate is not None and self.yaw_sign_votes != 0:
            r = yaw_rate * (1 if self.yaw_sign_votes > 0 else -1)
            if r * omega_path > 0:
                st.yaw_excess = abs(r) - abs(omega_path)
        rotating = st.countersteer or beta_sliding or st.yaw_excess > 0.15
        self._os_t = self._os_t + dt if rotating else 0.0
        st.oversteer_on = self._os_t > self.os_hold
        return st
