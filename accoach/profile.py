"""Ideal speed along the racing line for this car, at a chosen fraction of its
grip ("push level"). Classic quasi-steady-state lap model:
  1. cornering limit from curvature and lateral grip,
  2. backward pass with braking grip (what speed you may carry and still make
     every corner ahead): the *brake curve*,
  3. forward pass with drive acceleration: the *ideal speed*.
Grip is shared between cornering and braking/accelerating (friction ellipse).

Floors: the slowest speed you've already carried cleanly through a corner. The
model works from the AI line's curvature, and your line can be wider than the
AI's, so a corner can be faster than the model thinks. A target below what
you've already done cleanly would call for braking you don't need, so each
corner's limit is raised to at least its floor.
"""

import math

V_CAP = 95.0


class Profile:
    def __init__(self, track, env, push, min_drop_ms=4.0, floors=None, floor_margin=1.0):
        self.track, self.push = track, push
        n, ds, k = track.n, track.ds, [abs(x) for x in track.kappa]
        vlim = []
        for i in range(n):
            v = V_CAP
            if k[i] > 1e-6:
                for _ in range(4):
                    v = min(V_CAP, math.sqrt(push * env.lat_max(v) / k[i]))
            vlim.append(v)
        self.floor_scale = {}
        for c in track.corners:
            f = (floors or {}).get(c.number)
            if not f:
                continue
            span = [(c.i0 + j) % n for j in range(track.gap(c.i0, c.i1) + 1)]
            lo = min(vlim[i] for i in span)
            scale = min(1.25, f * floor_margin / lo) if lo > 0 else 1.0
            if scale > 1.0:
                self.floor_scale[c.number] = scale
                for i in span:
                    vlim[i] = min(V_CAP, vlim[i] * scale)
        self.vlim = vlim

        vb = list(vlim)
        for _ in range(2):
            for i in range(n - 1, -1, -1):
                vn = vb[(i + 1) % n]
                cap = push * env.lat_max(vn)
                frac = 1.0 - (vn * vn * k[i] / cap) ** 2 if cap > 0 else 0.0
                a = push * env.brake_max(vn) * math.sqrt(max(0.0, frac))
                vb[i] = min(vlim[i], math.sqrt(vn * vn + 2.0 * a * ds))
        self.brake_curve = vb

        vf = list(vb)
        for _ in range(2):
            for i in range(n):
                vp = vf[(i - 1) % n]
                cap = push * env.lat_max(vp)
                frac = 1.0 - (vp * vp * k[i] / cap) ** 2 if cap > 0 else 0.0
                grip_left = push * env.brake_max(vp) * math.sqrt(max(0.0, frac))
                a = min(env.accel_max(vp), grip_left)
                vf[i] = min(vb[i], math.sqrt(vp * vp + 2.0 * max(0.0, a) * ds))
        self.speed = vf
        self.lap_time = sum(ds / max(v, 1.0) for v in vf)
        self.zones = self._braking_zones(min_drop_ms)
        self._attach_to_corners()

    def _braking_zones(self, min_drop):
        """(brake_idx, min_idx) for each meaningful slow-down on the ideal lap."""
        v, n = self.speed, self.track.n
        start = max(range(n), key=lambda i: v[i])       # begin scan at the fastest point
        zones, i, steps = [], start, 0
        while steps < n:
            j = (i + 1) % n
            if v[j] < v[i] - 1e-3:
                b, first_min = i, i
                while steps < n and v[(i + 1) % n] <= v[i] + 1e-3:
                    i = (i + 1) % n
                    steps += 1
                    if v[i] < v[first_min] - 1e-3:
                        first_min = i
                if v[b] - v[first_min] >= min_drop:
                    zones.append((b, first_min))
            else:
                i = j
                steps += 1
        return zones

    def _attach_to_corners(self):
        tr = self.track
        for c in tr.corners:
            c.brake_idx = None
            span = [(c.i0 + j) % tr.n for j in range(tr.gap(c.i0, c.i1) + 1)]
            c.min_idx = min(span, key=lambda i: self.speed[i])
        for b, m in self.zones:
            best = None
            for c in tr.corners:
                d = min(tr.gap(m, c.min_idx), tr.gap(c.min_idx, m))
                if d * tr.ds < 60 and (best is None or d < best[0]):
                    best = (d, c)
            if best:
                best[1].brake_idx = b
                best[1].min_idx = m

    # ---------- queries ----------
    def at(self, curve, i, frac=0.0):
        n = self.track.n
        a, b = curve[i % n], curve[(i + 1) % n]
        return a + (b - a) * frac

    def throttle_idx(self, corner):
        """Where the ideal lap starts accelerating after the corner's slowest point."""
        n, v = self.track.n, self.speed
        i = corner.min_idx
        for _ in range(int(150 / self.track.ds)):
            j = (i + 1) % n
            if v[j] > v[i] + 0.02:
                return i
            i = j
        return corner.min_idx

    def time_between(self, i0, i1):
        n, ds = self.track.n, self.track.ds
        return sum(ds / max(self.speed[(i0 + j) % n], 1.0) for j in range(self.track.gap(i0, i1)))
