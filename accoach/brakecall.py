"""Live braking calls: "<approach line> ... <lead> ... now".

For the next braking zone, the brake point is recomputed every frame from
your *current* speed and acceleration against the car's brake curve (the
fastest speed at each point that still makes the corner at the current push
level). Arrive faster and the call comes earlier, automatically.

Each zone only looks at its own stretch of track, from the previous corner's
slowest point to its own. (Looking further back once made the coach shout
"Brake!" for a corner you had just finished.)

The call is sized to how much speed you need to lose: a lift, a dab of brake,
a normal stop or a big stop, each with its own words, so a borderline corner
doesn't get the same "Start braking... now!" as a hairpin.

"Now" is played early by `offset` seconds (your reaction time plus audio
delay). After each call the app measures when your brake actually went down
and adjusts the offset, so the brake goes on at the brake point.

Zone states: watch -> armed (sounds scheduled) -> await ("now" played) ->
braking (onset seen) -> done. A short dab that's released while a real stop is
still needed goes back to watch, but a real stop is never called twice.

The brake point is placed for how hard *you* brake, not just for what the car
can do. After each real stop the coach compares the distance you took with the
distance the model needed for the same speed drop. The call is then placed for
slightly firmer braking than yours (8% more), so it moves later as your
braking gets stronger, up to the car's limit at the current push level.

The urgent "Brake!" only fires when you're past the point where even the
car's full grip can't make the corner, not merely past the coaching point.
"""

from collections import deque

from .reactions import clean_reactions, side_words

BRAKE_ON = 0.2
LIFT_GAS = 0.15

SIZE_KMH = (("lift", 14.0), ("dab", 28.0), ("brake", 60.0))   # below each limit; "big" above
SIZE_ORDER = {"lift": 0, "dab": 1, "brake": 2, "big": 3}


def size_for(drop_ms, lift_fits=True):
    kmh = drop_ms * 3.6
    for name, lim in SIZE_KMH:
        if kmh < lim and (name != "lift" or lift_fits):
            return name
    return "big"


class BrakeCaller:
    def __init__(self, sched, clips, mode="voice", offset=0.30, auto_calibrate=True,
                 min_drop_ms=4.0, lead_text="Start braking", now_text="Now", urgent_text="Brake!",
                 approach=True):
        self.sched, self.clips, self.mode = sched, clips, mode
        self.offset, self.auto_cal = offset, auto_calibrate
        self.min_drop = min_drop_ms
        self.call_drop = 8.0 / 3.6          # under this, no call at all
        self.texts = (lead_text, now_text, urgent_text)
        self.size_words = {"lift": ("Lift", now_text), "dab": ("Just a dab", now_text),
                           "brake": (lead_text, now_text), "big": ("Big stop", now_text)}
        self.use_approach = approach
        self.brake_skill = {}     # corner -> your braking vs the model's (1.0 = as hard as the model)
        self.on_skill = lambda corner, old, new: None
        self.override = lambda corner, plan: plan     # the session plan switches guidance off here
        self.track = self.profile = self.env = None
        self.zone = None
        self.done_min = None
        self.outcomes = {}        # zone min index -> dict
        self.call_log = deque(maxlen=60)   # every finished zone, for checking calls that weren't followed
        self.calibrations = []
        self.events = lambda *a, **k: None
        self.request_clips = lambda texts: None
        self.on_approach = lambda corner: None
        self.limit = None         # profile at 100% of the estimated grip: the hard limit for any plan
        self.plans = {}           # corner number -> plan (from the LLM coach)
        self.zone_corner = {}
        self.region_start = {}
        self.max_earlier_m, self.max_later_m = 30.0, 15.0
        self.muted = False        # other cars around: no calls at all, only measuring
        self.cold = False         # cold tyres: use the cold profiles below
        self.cold_profiles = None # (profile, limit) with less grip

    def all_texts(self):
        out = list(self.texts)
        for lead, now in self.size_words.values():
            out += [lead, now]
        return list(dict.fromkeys(out))

    def prepare(self):
        """Render cue clips. Returns False if voice clips couldn't be made."""
        self.clips.beeps()
        self.clips.ensure(self.all_texts())
        return all(self.clips.get(t).path for t in self.texts)

    def next_cue_time(self):
        """When the next brake cue sequence will start (or None), so other
        messages can stay out of its way."""
        z = self.zone
        if not z or z.get("t_now") is None or z["state"] not in ("watch", "armed"):
            return None
        if z.get("first_t") is not None:
            return z["first_t"]
        lead = self.clips.get(self.texts[0])
        start = z["t_now"] - (1.0 if self.mode == "beep" else lead.duration + 0.25)
        appr = self._approach_clip(z)
        if appr is not None:
            start -= appr.duration + 0.5
        return start

    def set_profile(self, track, profile, env, limit=None):
        self.track, self.profile, self.env, self.limit = track, profile, env, limit
        self.cold_profiles = None
        self.zone_corner = {c.min_idx: c.number for c in track.corners if c.brake_idx is not None}
        self.main_zone = set(self.zone_corner)
        for _b, m in profile.zones:
            if m not in self.zone_corner:
                # a second slow-down in a corner complex (or just before one): it
                # belongs to the corner it's in, or the next one within 150 m
                inside = [c for c in track.corners if track.gap(c.i0, m) <= track.gap(c.i0, c.i1)]
                ahead = [c for c in track.corners if track.gap(m, c.i0) * track.ds <= 150.0]
                pick = inside or sorted(ahead, key=lambda c: track.gap(m, c.i0))
                if pick:
                    self.zone_corner[m] = pick[0].number
        ms = sorted(m for _, m in profile.zones)
        self.region_start = {}
        for k, m in enumerate(ms):
            prev = ms[k - 1] if len(ms) > 1 else m
            self.region_start[m] = (prev + 1) % track.n
        self.zone_b = {m: b for b, m in profile.zones}
        self._curves = {}
        if self.zone and self.zone["state"] in ("armed", "await", "braking"):
            return                     # let the call that's in progress finish
        self._reset("new profile")

    # ---------- plans ----------
    def default_plan(self):
        return {"call": True, "lead": self.texts[0], "now": self.texts[1], "brake_shift_m": 0.0, "focus": "",
                "approach": "", "gas": False, "gas_word": "Gas!", "style": "", "target": "", "size": None,
                "custom_words": False, "reactions": []}

    def plan_for(self, corner):
        """The plan as it applies right now (no calls while muted)."""
        p = self.override(corner, self.stored_plan(corner))
        if self.muted:
            p["call"] = False
        return p

    def stored_plan(self, corner):
        """The coach's plan, whatever the muting (this is what the coach sees and edits)."""
        return dict(self.plans.get(corner) or self.default_plan())

    def _active(self):
        """(profile, limit) to use right now."""
        if self.cold and self.cold_profiles:
            return self.cold_profiles
        return self.profile, self.limit

    def set_plan(self, corner, plan, size=None):
        """Store a plan for a corner. Returns the plan as it will be applied."""
        p = self.default_plan()
        old = self.plans.get(corner) or {}
        p.update({k: plan[k] for k in ("call", "lead", "now", "brake_shift_m", "focus", "approach", "gas",
                                       "gas_word", "style", "target") if k in plan})
        p["brake_shift_m"] = max(-self.max_earlier_m, min(self.max_later_m, float(p["brake_shift_m"] or 0.0)))
        for k, limit, fallback in (("lead", 6, self.texts[0]), ("now", 2, self.texts[1]),
                                   ("gas_word", 4, "Gas!")):
            words = str(p[k] or "").split()
            p[k] = " ".join(words) if 0 < len(words) <= limit else fallback
        words = str(p["approach"] or "").split()
        p["approach"] = " ".join(words[:16]) if words else ""
        p["gas"] = bool(p["gas"])
        p["reactions"] = clean_reactions(plan.get("reactions"))
        c = next((c for c in (self.track.corners if self.track else []) if c.number == corner), None)
        for r in p["reactions"]:
            r["say"] = side_words(r["say"], c.direction if c else 1)
        p["size"] = size or old.get("size")
        p["custom_words"] = "lead" in plan and p["lead"] != self.texts[0]
        self.plans[corner] = p
        self.request_clips([t for t in (p["lead"], p["now"], p["approach"], p["gas_word"]) if t]
                           + [r["say"] for r in p["reactions"]])
        return p

    def _reset(self, reason=""):
        if self.zone and self.zone["state"] in ("armed", "await"):
            self.events("cue_cancelled", zone=self.zone["m"], state=self.zone["state"], reason=reason)
        self.sched.cancel("brake")
        self.zone = None

    # ---------- geometry helpers ----------
    def _signed_m(self, s_from, s_to):
        L = self.track.length
        return ((s_to - s_from + L / 2) % L) - L / 2

    def _first_k(self, idx, m):
        """First step ahead that belongs to this zone's own stretch of track."""
        tr = self.track
        r = self.region_start.get(m)
        if r is None:
            return 1
        gr, gm = tr.gap(idx, r), tr.gap(idx, m)
        return max(1, gr) if gr <= gm else 1

    def _predict(self, idx, frac, v, a, curve=None, m=None):
        """Distance (m) ahead where you must start slowing for the current zone,
        and your speed when you get there. `curve` is an array or a function of
        the sample index."""
        tr = self.track
        curve = curve if curve is not None else self.profile.brake_curve
        at = curve if callable(curve) else curve.__getitem__
        m = self.zone["m"] if m is None else m
        steps = tr.gap(idx, m)
        k0 = self._first_k(idx, m)
        prev_g = None
        for k in range(k0, steps + 1):
            j = (idx + k) % tr.n
            D = (k - frac) * tr.ds
            vp2 = v * v + 2.0 * a * D
            vp = vp2 ** 0.5 if vp2 > 0 else 0.0
            g = vp - at(j)
            if g >= 0:
                if prev_g is None:
                    return max(0.0, D), vp
                f = prev_g / (prev_g - g)
                return max(0.0, D - tr.ds * (1 - f)), vp
            prev_g = g
        return None, None

    def call_scale(self, corner):
        """How hard the call assumes you'll brake, as a share of the model's braking."""
        k = self.brake_skill.get(corner)
        if k is None:
            known = sorted(self.brake_skill.values())
            k = known[len(known) // 2] if known else None
        if k is None:
            return 1.0
        return max(0.55, min(1.0, k * 1.08))

    def _zone_curve(self, prof, m, scale=1.0):
        """Fastest speed at each point that still makes *this* zone's corner,
        from braking alone. Unlike the lap's brake curve it ignores the
        corners before it, so a fast previous corner can't trigger this call."""
        scale = round(scale, 2)
        key = (id(prof), m, scale)
        cur = self._curves.get(key)
        if cur is not None:
            return cur
        tr, env, push = self.track, self.env, prof.push
        r = self.region_start.get(m, (m + 1) % tr.n)
        b = self.zone_b.get(m, m)
        own = tr.gap(b, m) + int(10 / tr.ds)          # the corner's own stretch keeps its limit
        span = tr.gap(r, m)
        vals = {m: prof.brake_curve[m]}
        vn = prof.brake_curve[m]
        k = [abs(x) for x in tr.kappa]
        for step in range(1, span + 1):
            i = (m - step) % tr.n
            cap = push * env.lat_max(vn)
            frac = 1.0 - (vn * vn * k[i] / cap) ** 2 if cap > 0 else 0.0
            a = scale * push * env.brake_max(vn) * max(0.0, frac) ** 0.5
            v = (vn * vn + 2.0 * a * tr.ds) ** 0.5
            if step <= own:
                v = min(v, prof.vlim[i])
            vals[i] = vn = v

        def at(j):
            return vals.get(j, 1e9)
        self._curves[key] = at
        return at

    def _lift_curve(self, m, v_t):
        tr, a = self.track, max(0.3, self.env.coast_decel(v_t))

        def at(j):
            d = tr.gap(j, m) * tr.ds
            return (v_t * v_t + 2.0 * a * d) ** 0.5
        return at

    @staticmethod
    def _time_to(D, v, a):
        if abs(a) > 0.05:
            disc = v * v + 2 * a * D
            if disc > 0:
                return (-v + disc ** 0.5) / a
        return D / max(v, 1.0)

    def _pick_zone(self, idx, v):
        tr = self.track
        look = max(250.0, v * 9.0)
        best = None
        for b, m in self.profile.zones:
            if m == self.done_min:
                continue
            r = self.region_start.get(m)
            if r is not None and tr.gap(r, idx) > tr.gap(r, m):
                continue                    # still in the previous corner
            gm = tr.gap(idx, m) * tr.ds
            gb = tr.gap(idx, b) * tr.ds
            if gm <= look and gb <= gm + 1e-6 and (best is None or gm < best[0]):
                best = (gm, b, m)
        if best:
            _, b, m = best
            corner = self.zone_corner.get(m)
            return {"b": b, "m": m, "corner": corner, "state": "watch", "D": None, "s_bp": None,
                    "t_now": None, "now_fired": None, "urgent": False, "logged_t_now": None,
                    "plan": self.plan_for(corner), "shift": 0.0, "D_lim": None, "size": None,
                    "braked": False, "rearmed": False, "first_t": None, "approach_ok": True,
                    "words": None}
        return None

    def _approach_clip(self, z):
        if not (self.use_approach and z.get("approach_ok") and not z.get("rearmed")) or self.mode == "beep":
            return None
        return self.clips.usable((z.get("plan") or {}).get("approach"))

    def _words(self, z, size):
        """The words for this call: the coach's, unless today's stop is a different size."""
        plan = z["plan"]
        if not plan.get("custom_words"):
            return self.size_words[size]
        planned = plan.get("size")
        if planned is None or planned == size:
            return plan["lead"], plan["now"]
        if "lift" in (size, planned) or abs(SIZE_ORDER[planned] - SIZE_ORDER[size]) > 1:
            return self.size_words[size]     # the coach's words were for a different kind of stop
        return plan["lead"], plan["now"]

    # ---------- main update ----------
    def update(self, t, idx, frac, v, a_lon, gas, brake):
        if not self.profile:
            return
        tr = self.track
        s = (idx + frac) * tr.ds
        z = self.zone
        if z and (tr.gap(idx, z["m"]) * tr.ds > tr.length - 30.0):
            # passed the zone's slowest point
            if z["state"] in ("armed", "await"):
                self._record(z, None, "passed without braking")
            elif z["state"] == "braking":
                if not z.get("lift_only"):
                    self._learn_braking(z, s, v)
                self._record(z, z["onset_s"], "passed corner")
            self._finish(z)
            z = None
        if z is None:
            if self.done_min is not None and tr.gap(idx, self.done_min) * tr.ds > tr.length - 30.0:
                self.done_min = None
            self.zone = z = self._pick_zone(idx, v)
            if z is None:
                return
            self.events("cue_zone", zone=z["m"], corner=z["corner"], brake_idx=z["b"], s=round(s, 1),
                        v_kmh=round(v * 3.6, 1), ideal_brake_s=round(tr.s_of(z["b"]), 1),
                        ideal_min_kmh=round(self.profile.speed[z["m"]] * 3.6, 1))

        braking = brake > BRAKE_ON
        if z.get("carry") is None:
            z["carry"] = braking            # already braking when this zone came up
        elif z["carry"] and brake < 0.05:
            z["carry"] = False
        lifted = z.get("size") == "lift" and gas < LIFT_GAS and z.get("gas_was_on")
        if z["state"] == "armed" and not self.sched.pending("brake_now"):
            z["state"] = "await"
            z["now_fired"] = next((ft for tag, ft in reversed(self.sched.fired) if tag == "brake_now"), t)
        if z["state"] in ("watch", "armed"):
            if braking or (lifted and z["state"] == "armed"):
                self._on_brake(z, t, s, v, early_D=z["D"], lift=not braking)
                return
            z["gas_was_on"] = gas > 0.5
            a_pred = max(0.0, min(a_lon, 1.1 * self.env.accel_max(v))) if gas > 0.3 else max(-3.0, min(a_lon, 0.5))
            prof, lim = self._active()
            v_t = prof.speed[z["m"]]
            D_phys, v_at = self._predict(idx, frac, v, a_pred,
                                         self._zone_curve(prof, z["m"], self.call_scale(z["corner"])))
            remaining = tr.gap(idx, z["m"]) * tr.ds
            if D_phys is None or v_at - v_t < self.call_drop or (z["braked"] and remaining < 40.0):
                z["D"] = None
                if z["state"] == "armed":
                    self.events("cue_cancelled", zone=z["m"], state="armed",
                                reason="no braking needed at current speed")
                    self.sched.cancel("brake")
                    z["state"] = "watch"
                return
            size = size_for(v_at - v_t)
            if size == "lift":
                D_lift, v_lift = self._predict(idx, frac, v, a_pred, self._lift_curve(z["m"], v_t))
                k0 = self._first_k(idx, z["m"])
                at_region_start = D_lift is not None and D_lift <= (k0 - frac) * tr.ds + tr.ds
                if D_lift is None or (at_region_start and k0 > 1) or gas < 0.5:
                    size = "dab" if gas >= 0.5 or v_at - v_t >= 10 / 3.6 else None
                else:
                    D_phys, v_at = D_lift, v_lift
            if size is None:
                z["D"] = None
                return                      # already off the gas and only a few km/h to lose
            if z["state"] == "watch":
                z["plan"] = self.plan_for(z["corner"])        # newest plan until the call is armed
                z["size"] = size
            plan = z["plan"]
            shift = plan["brake_shift_m"] if size != "lift" else 0.0
            D_lim = None
            if lim is not None:
                D_lim, _ = self._predict(idx, frac, v, a_pred, self._zone_curve(lim, z["m"]))
                if D_lim is not None and size != "lift":
                    shift = min(shift, D_lim - D_phys)       # never later than the car's limit
            z["shift"], z["D_lim"] = shift, D_lim
            D = max(0.0, D_phys + shift)
            z["D"] = D
            z["s_bp"] = (s + D) % tr.length
            t_bp = t + self._time_to(D, v, a_pred)
            t_now = t_bp - self.offset
            z["t_now"] = t_now
            if not plan["call"]:
                # the coach is letting the driver brake on their own; only the
                # safety call remains, at the car's limit
                self._maybe_urgent(z, t, idx, frac, s, v, "past the limit point on an uncalled corner")
                return
            if z["state"] == "watch":
                z["words"] = self._words(z, z["size"])
            lead = self._lead_events(t_now, z)
            if z["state"] == "watch":
                first = lead[0]
                if first[0] == "brake_appr" and (first[1] < t + 0.05 or self.sched.busy_until > first[1]):
                    z["approach_ok"] = False                  # not enough room for it this time
                    self.events("approach_skipped", zone=z["m"], corner=z["corner"],
                                reason="no time" if first[1] < t + 0.05 else "channel busy")
                    lead = self._lead_events(t_now, z)
                    first = lead[0]
                if first[1] - t < 0.4:
                    for tag, when, clip in lead:
                        if when >= t + 0.03 or tag == "brake_now":
                            self.sched.schedule(tag, max(when, t), clip, priority=2)
                    z["state"] = "armed"
                    z["logged_t_now"] = t_now
                    z["first_t"] = max(first[1], t)
                    if lead[0][0] == "brake_appr":
                        self.on_approach(z["corner"])
                    self.events("cue_armed", zone=z["m"], corner=z["corner"], s=round(s, 1), v_kmh=round(v * 3.6, 2),
                                a_pred=round(a_pred, 3), brake_point_s=round(z["s_bp"], 2), dist_m=round(D, 2),
                                physics_dist_m=round(D_phys, 2), shift_m=round(shift, 2),
                                limit_dist_m=None if D_lim is None else round(D_lim, 2),
                                size=z["size"], drop_kmh=round((v_at - v_t) * 3.6, 1),
                                words=list(z["words"]), approach=plan.get("approach") if lead[0][0] == "brake_appr" else "",
                                t_brake_point=round(t_bp, 4), t_now=round(t_now, 4), offset=round(self.offset, 4),
                                v_at_brake_point_kmh=round(v_at * 3.6, 2),
                                lead=[(tag, round(max(when, t), 4)) for tag, when, _ in lead])
            else:
                if t_now - t > 0.08:
                    for tag, when, _clip in lead:
                        self.sched.move(tag, max(when, t))
                    if abs(t_now - z["logged_t_now"]) > 0.02:
                        self.events("cue_moved", zone=z["m"], s=round(s, 1), v_kmh=round(v * 3.6, 2),
                                    a_pred=round(a_pred, 3), t_now=round(t_now, 4),
                                    shift_ms=round((t_now - z["logged_t_now"]) * 1000, 1),
                                    brake_point_s=round(z["s_bp"], 2))
                        z["logged_t_now"] = t_now
            return

        if z["state"] == "braking":
            if z.get("lift_only"):
                if braking:
                    z["lift_only"] = False
                elif gas > 0.5 or v <= self.profile.speed[z["m"]] + 1.0:
                    self._record(z, z["onset_s"], "released" if gas > 0.5 else "reached corner speed")
                    self._finish(z)
                return
            if brake >= 0.05:
                z["release_t"] = None
                if v <= self.profile.speed[z["m"]] + 1.0:
                    self._learn_braking(z, s, v)
                    self._record(z, z["onset_s"], "reached corner speed")
                    self._finish(z)
                return
            if z["release_t"] is None:
                z["release_t"], z["release_s"], z["release_v"] = t, s, v
            elif t - z["release_t"] > 0.4:
                # brakes released: was that the real stop, or just a dab?
                a_pred = max(0.0, min(a_lon, 1.1 * self.env.accel_max(v)))
                D, v_at = self._predict(idx, frac, v, a_pred, self._zone_curve(self._active()[0], z["m"]))
                short = (z["release_t"] - z["onset_t"]) < 0.6 and (z["onset_v"] - v) < 10 / 3.6
                remaining = tr.gap(idx, z["m"]) * tr.ds
                if short and remaining > 40.0 and D is not None and v_at - self.profile.speed[z["m"]] >= self.min_drop:
                    self.events("brake_dab", zone=z["m"], s=round(s, 1), v_kmh=round(v * 3.6, 1),
                                onset_s=round(z["onset_s"], 1), still_needed_m=round(D, 1))
                    z.update(state="watch", D=None, onset_s=None, release_t=None, rearmed=True, first_t=None)
                else:
                    self._learn_braking(z, z.get("release_s", s), z.get("release_v", v))
                    self._record(z, z["onset_s"], "released")
                    self._finish(z)
            return

        if z["state"] == "await":
            if braking or lifted:
                self._on_brake(z, t, s, v, lift=not braking)
                return
            self._maybe_urgent(z, t, idx, frac, s, v, "past the limit point")

    def _maybe_urgent(self, z, t, idx, frac, s, v, why):
        """'Brake!' only when even the car's full grip can't make the corner from here."""
        if z["urgent"] or self.muted or z["braked"] or z.get("size") in ("lift", "dab"):
            return                          # a few km/h over costs a wide line, not a crash: no shout
        tr = self.track
        if tr.gap(idx, z["m"]) * tr.ds < 30.0:
            return                          # at turn-in, a shout does more harm than good
        _prof, lim = self._active()
        if lim is None:
            return
        D_lim, _ = self._predict(idx, frac, v, 0.0, self._zone_curve(lim, z["m"]))
        if D_lim is not None and D_lim < tr.ds:
            past = 0.0 if z["s_bp"] is None else self._signed_m(z["s_bp"], s)
            self._urgent(z, s, v, past, why)

    def _urgent(self, z, s, v, past, why):
        clip = self.clips.get(self.texts[2] if self.mode == "voice" else "beep_high")
        self.sched.play_now(clip, priority=2)
        z["urgent"] = True
        self.events("cue_urgent", zone=z["m"], corner=z.get("corner"), s=round(s, 1),
                    past_brake_point_m=round(past, 1), v_kmh=round(v * 3.6, 1), why=why)

    def _lead_events(self, t_now, z=None):
        if self.mode == "beep":
            lo, hi = self.clips.get("beep_low"), self.clips.get("beep_high")
            return [("brake_b1", t_now - 1.0, lo), ("brake_b2", t_now - 0.5, lo), ("brake_now", t_now, hi)]
        words = (z or {}).get("words") or (self.texts[0], self.texts[1])
        lead = self.clips.usable(words[0]) or self.clips.get(self.texts[0])   # custom words not rendered yet
        now = self.clips.usable(words[1]) or self.clips.get(self.texts[1])
        t_lead = t_now - lead.duration - 0.25
        out = [("brake_lead", t_lead, lead), ("brake_now", t_now, now)]
        appr = self._approach_clip(z) if z else None
        if appr is not None:
            out.insert(0, ("brake_appr", t_lead - appr.duration - 0.5, appr))
        return out

    def _on_brake(self, z, t, s, v, early_D=None, lift=False):
        state = z["state"]
        lam = None
        if state == "await" and z["now_fired"] is not None and not lift:
            lam = t - z["now_fired"]
            if self.auto_cal and 0.03 < lam < 0.8:
                old = self.offset
                self.offset = max(0.05, min(0.6, self.offset + 0.3 * (lam - self.offset)))
                self.calibrations.append(lam)
                self.events("calibration", zone=z["m"], reaction_s=round(lam, 4), offset_before=round(old, 4),
                            offset_after=round(self.offset, 4))
            elif self.auto_cal:
                self.events("calibration_skipped", zone=z["m"], reaction_s=round(lam, 4))
        ahead = early_D if early_D is not None else (
            None if z["s_bp"] is None else self._signed_m(s, z["s_bp"]))
        if z.get("carry") or (state == "watch" and ahead is not None and ahead > max(60.0, 1.5 * v)):
            # the brake never came off since the last corner, or this stop is for
            # something well before this zone's point: not an early brake for it
            z["s_bp"], z["continued"] = None, True
        elif state in ("watch", "armed") and early_D is not None:
            z["s_bp"] = (s + early_D) % self.track.length
        if state == "armed":
            self.events("cue_cancelled", zone=z["m"], state=state, reason="braked before the call")
        self.sched.cancel("brake")
        z["cued"] = state in ("armed", "await")
        self.events("brake_onset", zone=z["m"], corner=z.get("corner"), state=state, s=round(s, 2),
                    continued=bool(z.get("continued")),
                    v_kmh=round(v * 3.6, 2), called=bool(z.get("plan", {}).get("call", True)),
                    shift_m=round(z.get("shift") or 0.0, 2), size=z.get("size"), lift=lift,
                    brake_point_s=None if z["s_bp"] is None else round(z["s_bp"], 2),
                    delta_m=None if z["s_bp"] is None else round(self._signed_m(z["s_bp"], s), 2),
                    reaction_s=None if lam is None else round(lam, 4))
        if z.get("onset_s_first") is None:
            z["onset_s_first"], z["s_bp_first"] = s, z["s_bp"]
        z.update(state="braking", onset_s=s, onset_t=t, onset_v=v, release_t=None, braked=True, lift_only=lift)

    def _learn_braking(self, z, s_end, v_end):
        """Compare this stop with the model: same speed drop, how much road?"""
        tr, prof = self.track, self._active()[0]
        corner = z.get("corner")
        if corner is None or z.get("onset_s") is None or z["m"] not in self.main_zone:
            return
        v_on = z["onset_v"]
        v_end = max(v_end, prof.speed[z["m"]])
        d_you = (s_end - z["onset_s"]) % tr.length
        if v_on - v_end < 15 / 3.6 or d_you < 8.0 or d_you > 600.0:
            return
        curve = self._zone_curve(prof, z["m"])
        r = self.region_start.get(z["m"], z["m"])
        sa = sb = None
        for step in range(tr.gap(r, z["m"]) + 1):
            j = (r + step) % tr.n
            c = curve(j)
            if sa is None and c <= v_on:
                sa = step
            if sa is not None and c <= v_end:
                sb = step
                break
        if sa is None or sb is None or sb <= sa:
            return
        ratio = max(0.4, min(1.3, (sb - sa) * tr.ds / d_you))
        old = self.brake_skill.get(corner)
        new = ratio if old is None else 0.5 * old + 0.5 * ratio
        self.brake_skill[corner] = new
        self.events("brake_skill", corner=corner, ratio=round(ratio, 3), skill=round(new, 3),
                    call_scale=round(self.call_scale(corner), 3), stop_m=round(d_you, 1),
                    model_m=round((sb - sa) * tr.ds, 1))
        self.on_skill(corner, old, new)

    def _finish(self, z):
        self.done_min = z["m"]
        self.zone = None
        self.sched.cancel("brake")

    def _record(self, z, s_onset, how):
        if z.get("onset_s_first") is not None:
            s_onset = z["onset_s_first"]
            z["s_bp"] = z.get("s_bp_first") if z.get("s_bp_first") is not None else z["s_bp"]
        if z["s_bp"] is None:
            self.events("zone_done", zone=z["m"], how=how, delta_m=None, cued=False)
            if z.get("urgent"):
                self._seq = getattr(self, "_seq", 0) + 1
                self.call_log.append(dict(zone=z["m"], delta_m=None, cued=False, size=z.get("size"),
                                          seq=self._seq, urgent=True))
            return
        delta = None if s_onset is None else self._signed_m(z["s_bp"], s_onset)
        cued = z.get("cued", z["state"] in ("armed", "await"))
        self._seq = getattr(self, "_seq", 0) + 1
        self.outcomes[z["m"]] = {"ideal_s": z["s_bp"], "actual_s": s_onset, "delta_m": delta, "cued": cued,
                                 "size": z.get("size"), "seq": self._seq,
                                 "urgent": z.get("urgent", False)}
        self.call_log.append(dict(self.outcomes[z["m"]], zone=z["m"]))
        self.events("zone_done", zone=z["m"], how=how, brake_point_s=round(z["s_bp"], 2),
                    onset_s=None if s_onset is None else round(s_onset, 2),
                    delta_m=None if delta is None else round(delta, 2), cued=cued, size=z.get("size"))
