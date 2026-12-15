"""Which kind of coaching language this driver responds to.

Every instruction the coach gives for a corner is tagged with a style (how
it's said) and a target (what it's trying to change). After the corner is
driven again with that instruction spoken, the target is measured against the
attempt before it. The running score per style goes back to the coach, so it
leans on what works for you and drops what doesn't. Kept across sessions in
data/driver.json.
"""

import json
import os

STYLES = ("technical", "feel", "marker", "number", "command", "encourage")
TARGETS = ("brake_point", "brake_pressure", "brake_release", "min_speed", "throttle", "turn_in", "line",
           "balance")


def _num(d, k):
    v = d.get(k)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def improved(target, before, after):
    """True / False, or None when the target can't be measured on these two attempts."""
    b, a = before, after
    if target == "brake_point":
        x, y = _num(b, "brake_delta_m"), _num(a, "brake_delta_m")
        if x is None or y is None:
            return None
        return abs(y) <= 3.0 or abs(y) <= abs(x) - 3.0
    if target == "brake_pressure":
        x, y = _num(b, "brake_first_second_use"), _num(a, "brake_first_second_use")
        if x is None or y is None:
            return None
        return y >= 0.85 or y >= x + 0.05
    if target == "brake_release":
        x, y = _num(b, "brake_release_s"), _num(a, "brake_release_s")
        if x is None or y is None:
            return None
        return y >= 0.35 if x < 0.35 else y >= 0.3
    if target == "min_speed":
        if a.get("slide_entry_s", 0) > 0.2 or a.get("off_track"):
            return False
        gb = abs(b["v_min"] - b["v_min_ideal"])
        ga = abs(a["v_min"] - a["v_min_ideal"])
        return ga <= 2.0 or ga <= gb - 2.0
    if target == "throttle":
        cb, ca = b.get("coast_s") or 0.0, a.get("coast_s") or 0.0
        tb, ta = _num(b, "throttle_vs_ideal_m"), _num(a, "throttle_vs_ideal_m")
        if ca <= 0.2 and cb > 0.2 or ca <= cb - 0.2:
            return True
        if tb is not None and ta is not None:
            return ta <= 5.0 or ta <= tb - 5.0
        return ca <= 0.2
    if target in ("turn_in", "balance"):
        phases = ("entry",) if target == "turn_in" else ("entry", "mid", "exit")
        x = sum((b.get(f"understeer_{p}_s") or 0) + (b.get(f"oversteer_{p}_s") or 0) for p in phases)
        y = sum((a.get(f"understeer_{p}_s") or 0) + (a.get(f"oversteer_{p}_s") or 0) for p in phases)
        if x < 0.15 and y < 0.15:
            return None
        return y <= 0.1 or y <= x - 0.15
    if target == "line":
        keys = ("turn_in_margin", "apex_margin", "exit_margin")
        x = [_num(b, k) for k in keys]
        y = [_num(a, k) for k in keys]
        pairs = [(p, q) for p, q in zip(x, y) if p is not None and q is not None]
        if not pairs:
            return None
        return all(q <= 1.0 for _, q in pairs) or sum(q for _, q in pairs) <= sum(p for p, _ in pairs) - 0.5
    return None


class LanguageTracker:
    def __init__(self, path=None, snapshot=None):
        self.path = path
        self.styles = {s: [0, 0] for s in STYLES}     # style -> [tried, worked]
        self.reactions = {}       # words said the moment something happened -> [tried, worked]
        self.last_said = {}       # corner -> reactions said last time through
        if snapshot:
            self._load(snapshot)
        elif path and os.path.isfile(path):
            try:
                with open(path) as f:
                    self._load(json.load(f))
            except (OSError, ValueError):
                pass
        self.pending = {}         # corner -> instruction waiting to be spoken / measured
        self.log = {}             # corner -> recent outcomes this session

    def _load(self, d):
        for s, v in (d.get("styles") or {}).items():
            if s in self.styles and isinstance(v, list) and len(v) == 2:
                self.styles[s] = [int(v[0]), int(v[1])]
        for s, v in (d.get("reactions") or {}).items():
            if isinstance(v, list) and len(v) == 2:
                self.reactions[str(s)] = [int(v[0]), int(v[1])]

    def to_dict(self):
        return {"styles": {s: list(v) for s, v in self.styles.items()},
                "reactions": {s: list(v) for s, v in self.reactions.items()}}

    def reactions_done(self, corner, said, seen):
        """A pass through a corner ended. A reaction said last time worked if its
        problem didn't come back this time."""
        from .reactions import POSITIVE
        out = []
        for cond, words in self.last_said.get(corner, []):
            if cond in POSITIVE:
                continue
            worked = cond not in seen
            r = self.reactions.setdefault(f"{words.lower()} ({cond})", [0, 0])
            r[0] += 1
            r[1] += int(worked)
            out.append({"said": words, "for": cond, "worked": worked})
        self.last_said[corner] = list(said)
        return out

    def reaction_summary(self, limit=12):
        rows = sorted(self.reactions.items(), key=lambda kv: -kv[1][0])[:limit]
        return {k: f"{w} of {n} worked" for k, (n, w) in rows if n}

    def save(self):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w") as f:
                json.dump(self.to_dict(), f, indent=2)
        except OSError:
            pass

    def instruct(self, corner, text, style, target, before):
        """The coach set an approach line for this corner."""
        if not text:
            self.pending.pop(corner, None)
            return
        style = style if style in STYLES else None
        target = target if target in TARGETS else None
        self.pending[corner] = {"text": text, "style": style, "target": target, "before": before,
                                "spoken": False}

    def spoken(self, corner):
        p = self.pending.get(corner)
        if p:
            p["spoken"] = True

    def corner_done(self, corner, details):
        """Measure a spoken instruction. Returns the outcome, or None."""
        p = self.pending.get(corner)
        if not p:
            return None
        if not p["spoken"]:
            p["before"] = details        # not said this time: compare with this attempt next time
            return None
        result = improved(p["target"], p["before"], details) if (p["target"] and p["before"]) else None
        out = {"instruction": p["text"], "style": p["style"], "target": p["target"], "worked": result}
        if p["style"] and result is not None:
            st = self.styles[p["style"]]
            st[0] += 1
            st[1] += int(bool(result))
        self.log.setdefault(corner, []).append(out)
        self.log[corner] = self.log[corner][-4:]
        # the same line stays planned for next lap unless the coach changes it
        p.update(before=details, spoken=False)
        return out

    def summary(self):
        return {s: f"{w} of {n} worked" for s, (n, w) in self.styles.items() if n}

    def history(self, corner):
        return list(self.log.get(corner, []))
