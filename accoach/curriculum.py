"""The session plan: coach the driver, not the corner.

A corner-by-corner coach reacts to whatever went wrong last. Good coaches
work differently, and this module does what they do:

1. Skill picture. Every corner pass is broken into skills (braking point,
   first brake pressure, release, minimum speed, throttle, track use,
   balance), each with an estimate of the time it cost. Summed over the lap,
   "late on the throttle in 6 corners" shows up as one habit worth 0.4 s, not
   six separate problems.
2. Priorities by lap time. The time estimates include what follows the
   corner: exit speed is carried down the next straight, so a slow exit onto a
   long straight costs far more than one onto a short squirt. Corners are also
   typed the classic way: Type I leads onto a long straight (exit matters
   most), Type II ends a long straight (braking and entry matter most), Type
   III links corners (a compromise).
3. One theme at a time. The session runs baseline -> focus block on one
   skill (3-5 laps, at the 2-3 corners where it costs most) -> a test lap
   with no help on those corners -> the next theme. People can work on one
   thing at a time, and the test lap checks the skill is theirs, not the
   coach's.
4. Fading guidance. Feedback only when outside a tolerance band, and less of
   it as the skill settles: approach lines and corrections stop at a focus
   corner once it's been inside the band twice running, and braking calls
   stop at corners you've hit within 4 m three times running. Constant
   feedback makes drivers dependent on it; fading makes the skill stick.
5. Consistency before speed. If a corner's brake point or minimum speed
   wanders a lot from lap to lap, the theme is consistency ("same point every
   lap"), not pace.

The coach (Claude) is told the plan and works inside it. The plan is also
enforced here: guidance that the phase doesn't allow is switched off.
"""

import statistics

SKILLS = {
    "brake_point": "braking at the right place, not early",
    "brake_pressure": "a hard, fast first hit on the brake",
    "brake_release": "a smooth, progressive release into the turn (trail braking)",
    "min_speed": "carrying speed to the apex, trusting the grip",
    "throttle": "back to the throttle as soon as the car allows, no coasting",
    "track_use": "using all the track width: turn-in, apex and exit",
    "balance": "keeping the car balanced, no understeer or oversteer",
}
TYPE_MEANING = {
    "I": "leads onto a long straight: exit speed matters most",
    "II": "ends a long straight: braking and entry matter most",
    "III": "links corners: a compromise, set up the next one",
}
MIN_THEME_COST = 0.12          # s per lap: below this a skill isn't worth a block
BLOCK_MIN, BLOCK_MAX = 3, 5
BASELINE_LAPS = 2
BAND = {"brake_point": 4.0, "min_speed": 3.0}   # tolerance: metres, km/h


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


class CornerGeo:
    def __init__(self, corner, before_m, after_m, v_after, arc_m):
        self.corner, self.before_m, self.after_m, self.v_after = corner, before_m, after_m, v_after
        self.arc_m = arc_m
        if after_m >= 250 and after_m >= 1.5 * before_m:
            self.type = "I"
        elif before_m >= 250 and before_m >= 1.5 * after_m:
            self.type = "II"
        else:
            self.type = "III"


def corner_geometry(track, profile):
    cs = track.corners
    out = {}
    for k, c in enumerate(cs):
        prev, nxt = cs[k - 1], cs[(k + 1) % len(cs)]
        start = c.brake_idx if c.brake_idx is not None else c.i0
        nxt_start = nxt.brake_idx if nxt.brake_idx is not None else nxt.i0
        before = track.gap(prev.i1, start) * track.ds
        after = track.gap(c.i1, nxt_start) * track.ds
        span = max(1, track.gap(c.i1, nxt_start))
        v_after = sum(profile.speed[(c.i1 + j) % track.n] for j in range(span)) / span
        out[c.number] = CornerGeo(c, before, after, v_after, track.gap(c.i0, c.i1) * track.ds)
    return out


def skill_costs(d, geo, env, loss=None):
    """Estimated seconds each skill cost in one corner pass, scaled so they
    don't add up to more than the time actually lost there."""
    c = {}
    v_e = (_num(d.get("v_entry_ideal")) or d["v_entry"]) / 3.6
    v_t = d["v_min_ideal"] / 3.6
    v_m = d["v_min"] / 3.6
    v_b = max(5.0, (v_e + v_t) / 2)
    va = max(10.0, geo.v_after)
    delta = _num(d.get("brake_delta_m"))
    if delta is not None and delta < -3 and v_e > v_b:
        c["brake_point"] = abs(delta) * (1 / v_b - 1 / v_e)
    use = _num(d.get("brake_first_second_use"))
    if use is not None and use < 0.85 and v_e > v_t:
        c["brake_pressure"] = (0.85 - use) * 0.35 * (v_e - v_t) / v_e
    rel, trail = _num(d.get("brake_release_s")), _num(d.get("brake_trail_m"))
    if rel is not None and rel < 0.25 and (trail or 0) < 5:
        c["brake_release"] = 0.04 + 0.1 * (d.get("understeer_entry_s") or 0)
    dv = v_t - v_m
    if dv > 0.5 and not d.get("off_track"):
        arc = max(20.0, geo.arc_m)
        c["min_speed"] = arc * dv / (v_t * v_t) + geo.after_m * 0.5 * dv / (va * va)
    late = max(0.0, _num(d.get("throttle_vs_ideal_m")) or 0.0)
    t_late = max(d.get("coast_s") or 0.0, late / max(v_m, 5.0))
    if t_late > 0.15:
        dv_exit = min(8.0, env.accel_max(v_m) * t_late)
        c["throttle"] = min(0.6, geo.after_m * 0.5 * dv_exit / (va * va) + 0.5 * dv_exit * t_late / max(v_m, 5))
    unused = sum(max(0.0, (_num(d.get(k)) or 0.0) - 0.6) for k in ("turn_in_margin", "apex_margin", "exit_margin"))
    if unused > 0.5:
        c["track_use"] = 0.01 * unused * (1 + geo.after_m / 300)
    bal = sum((d.get(f"understeer_{p}_s") or 0) + (d.get(f"oversteer_{p}_s") or 0) for p in ("entry", "mid", "exit"))
    if bal > 0.15:
        c["balance"] = 0.12 * bal
    total = sum(c.values())
    if loss is not None and total > 0:
        cap = max(0.0, loss) if loss > 0 else 0.3 * total
        if total > cap:
            k = cap / total if cap > 0 else 0.3
            c = {s: x * k for s, x in c.items()}
    return c


class Curriculum:
    def __init__(self, prior=None, enabled=True):
        self.enabled = enabled
        self.phase = "baseline"
        self.theme = None
        self.focus = []               # corner numbers
        self.block_laps = 0
        self.cycles = 0               # focus/test cycles on the current theme
        self.baseline_cost = None     # theme cost per lap before the block
        self.laps = []                # [{lap, costs: {skill: s}, per_corner: {corner: {skill: s}}, passes}]
        self.passes = {}              # corner -> list of details (recent)
        self.stints = []              # history of themes
        self.fade_calls = set()       # corners where braking calls have faded out
        self.in_band = {}             # corner -> consecutive passes inside the tolerance for the theme
        self.done = set()
        self.geo = {}
        self.events = lambda *a, **k: None
        self.prior = prior or {}
        self.announce = None          # set when the phase changes: what to tell the driver
        self.baseline_target = 1 if self.prior.get("skills") else BASELINE_LAPS

    # ---------- inputs ----------
    def set_track(self, track, profile):
        self.geo = corner_geometry(track, profile)
        self.length = track.length

    def _onsets(self, c, n):
        """Where the brake actually went on, last n passes (metres along the lap).
        Absolute positions, so a coaching point that moved doesn't look like inconsistency."""
        xs = [_num(p.get("brake_onset_s")) for p in (self.passes.get(c) or [])[-n:]]
        xs = [x for x in xs if x is not None]
        L = getattr(self, "length", 0.0)
        if xs and L and max(xs) - min(xs) > L / 2:
            xs = [x + L if x < L / 2 else x for x in xs]
        return xs

    def corner_done(self, res, env):
        c = res.log.corner.number
        geo = self.geo.get(c)
        if geo is None:
            return
        costs = skill_costs(res.details, geo, env, res.loss)
        lst = self.passes.setdefault(c, [])
        lst.append(dict(res.details, _costs=costs))
        del lst[:-6]
        if self.phase == "focus" and c in self.focus and self.theme:
            if self._inside_band(c, res.details):
                self.in_band[c] = self.in_band.get(c, 0) + 1
            else:
                self.in_band[c] = 0
        delta = _num(res.details.get("brake_delta_m"))
        recent = [_num(p.get("brake_delta_m")) for p in lst[-3:]]
        if len(recent) == 3 and all(x is not None and abs(x) <= 4 for x in recent):
            if c not in self.fade_calls:
                self.fade_calls.add(c)
                self.events("guidance_faded", corner=c, what="braking call", why="within 4 m three times running")
        elif c in self.fade_calls and delta is not None and abs(delta) > 8:
            prev = [_num(p.get("brake_delta_m")) for p in lst[-2:]]
            if all(x is not None and abs(x) > 8 for x in prev):
                self.fade_calls.discard(c)
                self.events("guidance_restored", corner=c, what="braking call", why="more than 8 m off twice")

    def _inside_band(self, c, d):
        t = self.theme
        if t == "brake_point":
            x = _num(d.get("brake_delta_m"))
            return x is not None and abs(x) <= BAND["brake_point"]
        if t == "min_speed":
            return abs(d["v_min"] - d["v_min_ideal"]) <= BAND["min_speed"]
        costs = skill_costs(d, self.geo[c], _NoEnv())
        return costs.get(t, 0.0) < 0.02

    def lap_done(self, lap_no, results, usable=True):
        """Returns an announcement when the phase changes, else None."""
        self.announce = None
        if not self.enabled:
            return None
        per_corner, total = {}, {s: 0.0 for s in SKILLS}
        for r in results:
            c = r.log.corner.number
            p = self.passes.get(c)
            costs = p[-1]["_costs"] if p else {}
            per_corner[c] = costs
            for s, x in costs.items():
                total[s] += x
        if usable:
            self.laps.append({"lap": lap_no, "costs": total, "per_corner": per_corner, "phase": self.phase,
                              "theme": self.theme})
        if not usable:
            return None
        if self.phase == "baseline":
            n = sum(1 for x in self.laps if x["phase"] == "baseline")
            if n >= self.baseline_target:
                self._next_theme(lap_no)
        elif self.phase == "focus":
            self.block_laps += 1
            now = self._theme_cost(self.laps[-2:])
            improved = self.baseline_cost and now <= 0.7 * self.baseline_cost
            if (self.block_laps >= BLOCK_MIN and (improved or now < MIN_THEME_COST)) or self.block_laps >= BLOCK_MAX:
                self.phase = "test"
                self.announce = {"change": "test lap", "theme": self.theme, "corners": list(self.focus),
                                 "text": f"Test lap next. No help at {self._corner_list()}. "
                                         f"Show me {self._short(self.theme)} on your own."}
                self.events("plan_phase", phase="test", theme=self.theme, corners=self.focus)
        elif self.phase == "test":
            test = self._theme_cost(self.laps[-1:])
            kept = test <= 0.75 * (self.baseline_cost or test) or test < MIN_THEME_COST
            self.cycles += 1
            self.events("plan_test", theme=self.theme, baseline_s=round(self.baseline_cost or 0, 3),
                        test_s=round(test, 3), kept=kept)
            if kept or self.cycles >= 2:
                self.stints.append({"theme": self.theme, "corners": list(self.focus), "laps": self.block_laps,
                                    "before_s_per_lap": round(self.baseline_cost or 0, 3),
                                    "test_s_per_lap": round(test, 3), "kept": kept})
                self.done.add(self.theme)
                result = "kept it" if kept else "not there yet, we'll come back to it"
                prev = self.theme
                self._next_theme(lap_no, lead=f"{self._short(prev).capitalize()}: {result}. ")
            else:
                self.phase, self.block_laps = "focus", 0
                self.in_band = {}
                self.announce = {"change": "back to focus", "theme": self.theme, "corners": list(self.focus),
                                 "text": f"Not quite without help yet. Two more laps on {self._short(self.theme)}, "
                                         "and I'll say it differently.", "change_approach": True}
                self.events("plan_phase", phase="focus", theme=self.theme, corners=self.focus,
                            why="test not kept")
        return self.announce

    # ---------- choosing what to work on ----------
    def ranking(self, laps=None):
        laps = laps if laps is not None else self.laps[-3:]
        if not laps:
            return []
        avg = {s: sum(x["costs"].get(s, 0.0) for x in laps) / len(laps) for s in SKILLS}
        return sorted(avg.items(), key=lambda kv: -kv[1])

    def consistency(self):
        """Corners where the brake point or minimum speed wanders lap to lap."""
        out = {}
        for c, lst in self.passes.items():
            deltas = self._onsets(c, 4)
            vmins = [p["v_min"] for p in lst[-4:]]
            note = {}
            if len(deltas) >= 3 and statistics.pstdev(deltas) > 8:
                note["brake_point_spread_m"] = round(statistics.pstdev(deltas), 1)
            if len(vmins) >= 3 and statistics.pstdev(vmins) > 4:
                note["min_speed_spread_kmh"] = round(statistics.pstdev(vmins), 1)
            if note:
                out[c] = note
        return out

    def _theme_cost(self, laps):
        if not laps or not self.theme:
            return 0.0
        if self.theme == "consistency":
            spreads = []
            for c in self.focus:
                ds = self._onsets(c, 3)
                if len(ds) >= 2:
                    spreads.append(statistics.pstdev(ds))
            return sum(spreads) / len(spreads) / 100.0 if spreads else 0.0
        return sum(sum(x["per_corner"].get(c, {}).get(self.theme, 0.0) for c in self.focus) for x in laps) / len(laps)

    def _next_theme(self, lap_no, lead=""):
        rank = [(s, x) for s, x in self.ranking() if s not in self.done and x >= MIN_THEME_COST]
        wobbly = self.consistency()
        spread = [c for c, n in wobbly.items() if "brake_point_spread_m" in n]
        if len(spread) >= 2 and "consistency" not in self.done:
            theme, corners = "consistency", sorted(spread, key=lambda c: -wobbly[c]["brake_point_spread_m"])[:3]
        elif rank:
            theme = rank[0][0]
            recent = self.laps[-3:]
            by_c = {}
            for x in recent:
                for c, cs in x["per_corner"].items():
                    by_c[c] = by_c.get(c, 0.0) + cs.get(theme, 0.0) / len(recent)
            corners = [c for c, v in sorted(by_c.items(), key=lambda kv: -kv[1]) if v >= 0.02][:3]
        else:
            theme, corners = None, []
        self.theme, self.focus, self.block_laps, self.cycles, self.in_band = theme, corners, 0, 0, {}
        if theme is None:
            self.phase = "free"
            self.announce = {"change": "free practice", "theme": None, "corners": [],
                             "text": lead + "Nothing big left to fix. Free laps: put it together and push."}
            self.events("plan_phase", phase="free")
            return
        self.phase = "focus"
        if theme == "consistency":
            self.baseline_cost = sum(wobbly[c]["brake_point_spread_m"] for c in corners) / 100.0
        else:
            self.baseline_cost = self._theme_cost(self.laps[-3:])
        gain = self.baseline_cost if theme != "consistency" else None
        self.announce = {"change": "new focus", "theme": theme, "meaning": SKILLS.get(theme, "the same brake point every lap"),
                         "corners": corners, "worth_s_per_lap": None if gain is None else round(gain, 2),
                         "text": lead + f"Next few laps, one job: {self._short(theme)}, at {self._corner_list()}."
                         + (f" Worth about {gain:.1f} seconds a lap." if gain and gain >= 0.1 else "")}
        self.events("plan_phase", phase="focus", theme=theme, corners=corners,
                    worth_s=None if gain is None else round(gain, 3),
                    ranking=[(s, round(x, 3)) for s, x in self.ranking()])

    def _short(self, theme):
        return {"brake_point": "braking later", "brake_pressure": "a harder first hit on the brake",
                "brake_release": "a smoother brake release", "min_speed": "carrying more speed to the apex",
                "throttle": "getting back on the gas sooner", "track_use": "using all the track",
                "balance": "a balanced car", "consistency": "the same brake point every lap"}.get(theme, theme or "")

    def _corner_list(self):
        names = [self.geo[c].corner.name if c in self.geo else f"Turn {c}" for c in self.focus]
        return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else (names[0] if names else "every corner")

    # ---------- what's allowed right now ----------
    def guidance(self, corner):
        """full / reduced / quiet / none, for a corner right now."""
        if not self.enabled:
            return "full"
        if self.phase == "test" and corner in self.focus:
            return "none"
        if self.phase in ("focus",) and corner in self.focus:
            return "reduced" if self.in_band.get(corner, 0) >= 2 else "full"
        if self.phase in ("baseline", "focus", "test"):
            return "quiet"
        return "full"

    def apply(self, corner, plan):
        """Switch off guidance the plan doesn't allow at this corner right now."""
        if not self.enabled:
            return plan
        g = self.guidance(corner)
        if corner in self.fade_calls or g == "none":
            plan["call"] = False
        if g == "none":
            plan.update(approach="", gas=False, reaction_mode="safety")
        elif g == "reduced":
            plan.update(approach="", reaction_mode="praise")
        elif g == "quiet":
            if plan.get("target") not in ("balance",):
                plan["approach"] = ""
            plan["reactions"] = []           # the defaults only
        return plan

    def state(self):
        """What the coach (Claude) is told about the plan."""
        return {"phase": self.phase, "theme": self.theme,
                "theme_meaning": SKILLS.get(self.theme, "the same brake point every lap") if self.theme else None,
                "focus_corners": list(self.focus), "lap_in_block": self.block_laps,
                "skill_cost_s_per_lap": {s: round(x, 2) for s, x in self.ranking()},
                "consistency": self.consistency(), "stints": list(self.stints),
                "faded_calls": sorted(self.fade_calls)}

    def corner_state(self, corner):
        geo = self.geo.get(corner)
        return {"phase": self.phase, "theme": self.theme, "focus_corner": corner in self.focus,
                "guidance": self.guidance(corner),
                "corner_type": geo.type if geo else None,
                "corner_type_meaning": TYPE_MEANING.get(geo.type) if geo else None,
                "straight_after_m": round(geo.after_m) if geo else None,
                "skill_costs_here_s": {s: round(x, 3) for s, x in
                                       ((self.passes.get(corner) or [{}])[-1].get("_costs") or {}).items()}}

    def to_prior(self):
        return {"skills": {s: round(x, 3) for s, x in self.ranking(self.laps[-4:])},
                "stints": self.stints[-6:]}


class _NoEnv:
    @staticmethod
    def accel_max(v):
        return 3.0

