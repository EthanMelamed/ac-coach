"""Track model built from the track's AI line (ai/fast_lane.ai).

The AI line gives the racing line plus, per point, how far the track edges are
to its left and right. File format (version 7) and the edge convention
(right = cross(direction, up)) follow Content Manager's AiSpline reader.
"""

import math
import os
import struct

RESAMPLE_M = 2.0


def read_ai_spline(path):
    with open(path, "rb") as f:
        data = f.read()
    version, count, _lap_time, _samples = struct.unpack_from("<4i", data, 0)
    if version != 7:
        raise ValueError(f"AI spline version {version} not supported (expected 7)")
    off = 16
    pts = []
    for _ in range(count):
        x, y, z, _length, _id = struct.unpack_from("<4fi", data, off)
        pts.append((x, y, z))
        off += 20
    left = right = None
    if off + 4 <= len(data):
        n_extra = struct.unpack_from("<i", data, off)[0]
        off += 4
        if n_extra == count and off + 72 * count <= len(data):
            left, right = [], []
            for _ in range(count):
                vals = struct.unpack_from("<18f", data, off)
                off += 72
                left.append(vals[5])
                right.append(vals[6])
            if not _plausible_sides(left, right):
                left = right = None
    return pts, left, right


def _plausible_sides(left, right):
    good = sum(1 for a, b in zip(left, right) if 0.3 < a < 60 and 0.3 < b < 60)
    return good > 0.8 * len(left)


def write_ai_spline(path, pts, left, right):
    """Writes a version-7 AI spline (used by the simulator and tests)."""
    n = len(pts)
    out = [struct.pack("<4i", 7, n, 0, 0)]
    dist = 0.0
    for i, (x, y, z) in enumerate(pts):
        if i:
            px, _, pz = pts[i - 1]
            dist += math.hypot(x - px, z - pz)
        out.append(struct.pack("<4fi", x, y, z, dist, i))
    out.append(struct.pack("<i", n))
    for i in range(n):
        out.append(struct.pack("<18f", 0, 0, 0, 0, 0, left[i], right[i], *([0.0] * 11)))
    out.append(struct.pack("<i", 0))
    with open(path, "wb") as f:
        f.write(b"".join(out))


def find_ai_spline(ac_root, track, layout):
    base = os.path.join(ac_root, "content", "tracks", track)
    candidates = []
    if layout:
        candidates.append(os.path.join(base, layout, "ai", "fast_lane.ai"))
    candidates.append(os.path.join(base, "ai", "fast_lane.ai"))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


class Corner:
    def __init__(self, number, i0, i1, direction, apex_idx):
        self.number = number
        self.i0, self.i1 = i0, i1          # sample index range of the curved section
        self.direction = direction         # +1 right-hander, -1 left-hander
        self.apex_idx = apex_idx
        self.brake_idx = None              # ideal brake point (set by the profile)
        self.min_idx = apex_idx            # ideal minimum-speed point
        self.isolated_exit = True          # no other corner right after it
        self.isolated_entry = True         # no other corner right before it
        self.label = None                  # official name, e.g. "Turns 2 and 3" (see trackinfo)
        self.nickname = None               # e.g. "Jacques and Gilles"

    @property
    def name(self):
        return self.label or f"Turn {self.number}"


class TrackModel:
    def __init__(self, pts, left=None, right=None, ds=RESAMPLE_M, chord_m=6.0, smooth_m=4.0):
        self.ds = ds
        self.chord_m, self.smooth_m = chord_m, smooth_m
        self.has_edges = left is not None and right is not None
        self._resample(pts, left, right)
        self._geometry()
        self.edge_warning = None
        if self.has_edges:
            self._check_edge_convention()
        self.corners = self._find_corners()

    # ---------- construction ----------
    def _resample(self, pts, left, right):
        xs = [p[0] for p in pts]
        zs = [p[2] for p in pts]
        n = len(pts)
        cum = [0.0]
        for i in range(1, n + 1):
            a, b = i - 1, i % n
            cum.append(cum[-1] + math.hypot(xs[b] - xs[a], zs[b] - zs[a]))
        total = cum[-1]
        m = max(16, int(total // self.ds))
        self.ds = total / m
        self.length = total
        self.x, self.z, self.left, self.right = [], [], [], []
        j = 0
        for k in range(m):
            s = k * self.ds
            while cum[j + 1] < s:
                j += 1
            seg = cum[j + 1] - cum[j]
            f = 0.0 if seg <= 1e-9 else (s - cum[j]) / seg
            a, b = j, (j + 1) % n
            self.x.append(xs[a] + f * (xs[b] - xs[a]))
            self.z.append(zs[a] + f * (zs[b] - zs[a]))
            if self.has_edges:
                self.left.append(left[a] + f * (left[b] - left[a]))
                self.right.append(right[a] + f * (right[b] - right[a]))
        self.n = m

    def _geometry(self):
        n, x, z = self.n, self.x, self.z
        self.tx, self.tz, self.nx, self.nz = [], [], [], []
        for i in range(n):
            a, b = (i - 1) % n, (i + 1) % n
            dx, dz = x[b] - x[a], z[b] - z[a]
            L = math.hypot(dx, dz) or 1.0
            tx, tz = dx / L, dz / L
            self.tx.append(tx)
            self.tz.append(tz)
            self.nx.append(-tz)   # right-hand side = cross(direction, up)
            self.nz.append(tx)
        # signed curvature via circumcircle over a short baseline, then lightly smoothed
        m = max(1, int(round(self.chord_m / self.ds)))
        raw = []
        for i in range(n):
            a, c = (i - m) % n, (i + m) % n
            abx, abz = x[i] - x[a], z[i] - z[a]
            bcx, bcz = x[c] - x[i], z[c] - z[i]
            acx, acz = x[c] - x[a], z[c] - z[a]
            cross = abx * bcz - abz * bcx
            den = math.hypot(abx, abz) * math.hypot(bcx, bcz) * math.hypot(acx, acz)
            raw.append(0.0 if den < 1e-9 else 2.0 * cross / den)
        if self.smooth_m > 0:
            # median of 5 first, so a single bad AI point can't fake a corner
            raw = [sorted(raw[(i + k) % n] for k in range(-2, 3))[2] for i in range(n)]
        w = max(0, int(round(self.smooth_m / self.ds)))
        self.kappa = [sum(raw[(i + k) % n] for k in range(-w, w + 1)) / (2 * w + 1) for i in range(n)]

    def _check_edge_convention(self):
        """The racing line hugs the inside edge at apexes. If the data says the
        opposite on most corners, the left/right fields are swapped."""
        agree = total = 0
        for c in self._find_corners():
            i = c.apex_idx
            inside = self.right[i] if c.direction > 0 else self.left[i]
            outside = self.left[i] if c.direction > 0 else self.right[i]
            if abs(inside - outside) > 1.0:
                total += 1
                agree += inside < outside
        if total >= 3 and agree < 0.3 * total:
            self.left, self.right = self.right, self.left
            self.edge_warning = "Track edge sides looked swapped in the AI file; corrected."

    def _find_corners(self):
        n, k = self.n, self.kappa
        thresh = 1.0 / 300.0
        runs = []
        start_scan = next((j for j in range(n) if abs(k[j]) < thresh), 0)
        idx = [(start_scan + j) % n for j in range(n)]
        cur = None
        for j in idx:
            sign = 1 if k[j] > 0 else -1
            if abs(k[j]) >= thresh:
                if cur and cur["sign"] == sign:
                    cur["end"] = j
                else:
                    if cur:
                        runs.append(cur)
                    cur = {"start": j, "end": j, "sign": sign}
            elif cur:
                runs.append(cur)
                cur = None
        if cur:
            runs.append(cur)
        merged = []
        gap_n = int(25.0 / self.ds)
        for r in runs:
            if merged and merged[-1]["sign"] == r["sign"] and (r["start"] - merged[-1]["end"]) % n <= gap_n:
                merged[-1]["end"] = r["end"]
            else:
                merged.append(dict(r))
        corners = []
        for r in merged:
            span = [(r["start"] + j) % n for j in range(((r["end"] - r["start"]) % n) + 1)]
            peak = max(span, key=lambda j: abs(k[j]))
            if len(span) * self.ds < 10.0 and abs(k[peak]) < 1.0 / 150.0:
                continue
            corners.append(Corner(0, r["start"], r["end"], r["sign"], peak))
        corners.sort(key=lambda c: c.i0)
        for num, c in enumerate(corners, 1):
            c.number = num
        for a, b in zip(corners, corners[1:] + corners[:1]):
            far = len(corners) == 1 or self.gap(a.i1, b.i0) * self.ds > 120.0
            a.isolated_exit = far
            b.isolated_entry = len(corners) == 1 or self.gap(a.i1, b.i0) * self.ds > 80.0
        return corners

    # ---------- queries ----------
    def gap(self, i, j):
        """Samples from index i forward to index j."""
        return (j - i) % self.n

    def s_of(self, i):
        return i * self.ds

    def locate(self, x, z, hint=None):
        """Nearest point on the line: returns (index, fraction, lateral offset).
        Offset is positive to the right of the line."""
        n = self.n
        if hint is None:
            cand = range(n)
        else:
            w = int(120.0 / self.ds)
            cand = [(hint + j) % n for j in range(-w // 3, w)]
        best = None
        for i in cand:
            j = (i + 1) % n
            ax, az = self.x[i], self.z[i]
            bx, bz = self.x[j] - ax, self.z[j] - az
            L2 = bx * bx + bz * bz or 1e-9
            f = max(0.0, min(1.0, ((x - ax) * bx + (z - az) * bz) / L2))
            px, pz = ax + f * bx, az + f * bz
            d2 = (x - px) ** 2 + (z - pz) ** 2
            if best is None or d2 < best[0]:
                best = (d2, i, f, px, pz)
        d2, i, f, px, pz = best
        if hint is not None and d2 > 30.0 ** 2:
            return self.locate(x, z, None)
        lat = (x - px) * self.nx[i] + (z - pz) * self.nz[i]
        return i, f, lat

    def reversed(self):
        """The same track driven the other way (left and right edges swap)."""
        pts = [(self.x[i], 0.0, self.z[i]) for i in range(self.n - 1, -1, -1)]
        left = right = None
        if self.has_edges:
            left, right = self.right[::-1], self.left[::-1]
        return TrackModel(pts, left, right, chord_m=self.chord_m, smooth_m=self.smooth_m)

    def margins(self, i, lat, half_width):
        """Free road (m) to the right and left of the car body."""
        if not self.has_edges:
            return None, None
        return self.right[i] - lat - half_width, self.left[i] + lat - half_width


def load_track(ac_root, track, layout, override_path=None):
    path = override_path or find_ai_spline(ac_root, track, layout)
    if not path:
        return None, None
    pts, left, right = read_ai_spline(path)
    return TrackModel(pts, left, right), path
