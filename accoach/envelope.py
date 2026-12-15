"""The car's grip envelope: how much lateral, braking and drive acceleration it
can make at each speed. Starts from a guess, rises when you exceed it without
sliding, and falls when the car slides below it."""

import json
import math
import os
from collections import deque

G = 9.81
BIN = 5.0      # m/s per speed bin
NBINS = 20     # up to 100 m/s


RAISE_RATE = 0.15 * G          # once a speed band is known: slow, careful updates
FIRST_RAISE_RATE = 1.5 * G     # a speed band never driven before: learn it within a corner


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else 0.5 * (xs[n // 2 - 1] + xs[n // 2])


def _bin(v):
    return max(0, min(NBINS - 1, int(v / BIN)))


class Envelope:
    def __init__(self, lat_g=1.0, brake_g=None, power_to_weight=100.0):
        brake_g = brake_g if brake_g is not None else 0.95 * lat_g
        self.lat = [lat_g * G] * NBINS
        self.brk = [brake_g * G] * NBINS
        self.acc = [min(4.5, power_to_weight / max(v * BIN + BIN / 2, 1.0)) for v in range(NBINS)]
        # slowing with no pedals (drag + engine braking), for "lift" calls
        self.coast = [0.9 + 0.00035 * (b * BIN + BIN / 2) ** 2 for b in range(NBINS)]
        self.lat_seen = [False] * NBINS
        self.brk_seen = [False] * NBINS
        self._lat_win = deque()
        self._lon_win = deque()
        self._last_t = None
        self._was_sliding = False
        self.changed = False

    # ---------- lookups (m/s^2) ----------
    @staticmethod
    def _interp(table, v):
        x = v / BIN - 0.5
        i = int(math.floor(x))
        f = x - i
        a = table[max(0, min(NBINS - 1, i))]
        b = table[max(0, min(NBINS - 1, i + 1))]
        return a + (b - a) * max(0.0, min(1.0, f))

    def lat_max(self, v):
        return self._interp(self.lat, v)

    def brake_max(self, v):
        return self._interp(self.brk, v)

    def accel_max(self, v):
        return self._interp(self.acc, v)

    def coast_decel(self, v):
        return self._interp(self.coast, v)

    # ---------- learning ----------
    def observe(self, t, v, a_lat, a_lon, gas, brake, sliding):
        """a_lat: lateral accel magnitude; a_lon: + accelerating, - braking."""
        if v < 8.0:
            return
        self._lat_win.append((t, abs(a_lat)))
        self._lon_win.append((t, a_lon))
        for w in (self._lat_win, self._lon_win):
            while w and t - w[0][0] > 0.3:
                w.popleft()
        # median of the last 0.3 s: a level the car actually held, not a kerb spike
        lat = _median([a for _, a in self._lat_win])
        lon = _median([a for _, a in self._lon_win])
        dt = 0.0 if self._last_t is None else max(0.0, min(0.05, t - self._last_t))
        self._last_t = t
        b = _bin(v)
        rate_lat = RAISE_RATE if self.lat_seen[b] else FIRST_RAISE_RATE
        rate_brk = RAISE_RATE if self.brk_seen[b] else FIRST_RAISE_RATE
        step = RAISE_RATE * dt           # learning speed limit (m/s^2 per second held)

        if lat > 3.0 and not sliding and lat > self.lat[b]:
            cur = self.lat[b]
            self._raise(self.lat, self.lat_seen, b, cur + min(0.5 * (lat - cur), rate_lat * dt))
        if brake > 0.5 and lon < -3.0 and not sliding and -lon > self.brk[b]:
            cur = self.brk[b]
            self._raise(self.brk, self.brk_seen, b, cur + min(0.5 * (-lon - cur), rate_brk * dt))

        # A slide that starts below the estimate means the estimate is too high.
        # Only pure cornering slides (no throttle, no brake) say anything about
        # lateral grip; a brake lock-up says the same about braking grip.
        if sliding and not self._was_sliding:
            cur = self.lat[b]
            if gas < 0.2 and brake < 0.1 and 0.6 * cur < lat < 0.98 * cur:
                self.lat[b] = cur - 0.3 * (cur - lat)
                self.changed = True
            cur = self.brk[b]
            if brake > 0.5 and 0.6 * cur < -lon < 0.98 * cur:
                self.brk[b] = cur - 0.3 * (cur + lon)
                self.changed = True
        self._was_sliding = sliding

        if gas < 0.03 and brake < 0.03 and lat < 0.25 * G and -6.0 < lon < -0.2 and not sliding and v > 12:
            self.coast[b] += min(0.05 * (-lon - self.coast[b]), step) if -lon > self.coast[b] \
                else max(0.05 * (-lon - self.coast[b]), -step)

        if gas > 0.95 and brake < 0.05 and lat < 0.2 * G and lon > 0.0:
            self.acc[b] += min(0.05 * (lon - self.acc[b]), step)
            self.changed = True

    def _raise(self, table, seen, b, value):
        table[b] = value
        seen[b] = True
        # Speed bands not driven yet take the nearest measured value: grip
        # doesn't fall away with speed (downforce only adds), so leaving the
        # starting guess there made fast corners and high-speed braking far too
        # cautious. Downwards only partly: cars with downforce have less grip at
        # lower speed, and guessing too high there would make calls late.
        for nb in range(b + 1, NBINS):
            if seen[nb]:
                break
            table[nb] = max(table[nb], value)
        for nb in range(b - 1, -1, -1):
            if seen[nb]:
                break
            table[nb] = max(table[nb], 0.92 * value)
        for nb in (b - 1, b + 1):
            if 0 <= nb < NBINS and seen[nb] and table[nb] < value - 0.2:
                table[nb] = value - 0.2
        self.changed = True

    def known(self):
        """True once some cornering grip has been measured for this car."""
        return sum(self.lat_seen) >= 2

    def peak_lat_g(self):
        return max(self.lat) / G

    # ---------- persistence ----------
    def to_dict(self):
        return {"lat": list(self.lat), "brk": list(self.brk), "acc": list(self.acc), "coast": list(self.coast),
                "lat_seen": list(self.lat_seen), "brk_seen": list(self.brk_seen)}

    def fill_unseen(self):
        """Apply the nearest-measured rule to an envelope saved by an older version."""
        for table, seen in ((self.lat, self.lat_seen), (self.brk, self.brk_seen)):
            for b in range(NBINS):
                if seen[b]:
                    v = table[b]
                    for nb in range(b + 1, NBINS):
                        if seen[nb]:
                            break
                        table[nb] = max(table[nb], v)
                    for nb in range(b - 1, -1, -1):
                        if seen[nb]:
                            break
                        table[nb] = max(table[nb], 0.92 * v)

    def save(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(self.to_dict(), f)

    @classmethod
    def load_or_new(cls, path, lat_g, brake_g):
        env = cls(lat_g, brake_g)
        if path and os.path.isfile(path):
            try:
                with open(path) as f:
                    d = json.load(f)
                for k in ("lat", "brk", "acc", "coast", "lat_seen", "brk_seen"):
                    if len(d.get(k, [])) == NBINS:
                        setattr(env, k, d[k])
                env.fill_unseen()
            except (OSError, ValueError):
                pass
        return env
