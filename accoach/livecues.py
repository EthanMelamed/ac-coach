"""Live cues around the corner itself, after the braking call:

- "Gas!" where the ideal lap stops slowing down (the end of braking, where
  the throttle should be picked up again), played early by your reaction time.
  Only when the car is settled (no slide, no understeer, off the brake) and
  not carrying too much speed, so it never asks for power at the wrong moment.
- Reactions: the coach plans, per corner, what to say if a particular thing
  happens ("soft first hit on the brake" -> "Harder!"). The physics engine
  watches for those conditions every frame and plays the coach's words the
  moment one happens. Clips are made in advance, so there's no delay.
- The coach's approach line for corners with no braking zone ("Turn 7 is
  flat, trust it"), just before you turn in.
- Line cues, for driving with the racing line hidden: where you are against
  the AI line before turn-in, at the apex and on the exit ("Stay wide left",
  "Tighter", "Let it run right").
"""

from .reactions import (ALWAYS_ON, CONDITIONS, DEFAULT_REACTIONS, EXIT, G, LINE, LINE_DEFAULTS, POSITIVE,
                        side_words)


class LiveCues:
    def __init__(self, sched, clips, caller, gas=True, verdicts=True, line=True):
        self.sched, self.clips, self.caller = sched, clips, caller
        self.gas_on, self.reactions_on, self.line_on = gas, verdicts, line
        self.events = lambda *a, **k: None
        self.on_approach = lambda corner: None
        self.on_pass_done = lambda corner, said, seen: None
        self.floor_of = lambda corner: None     # fastest clean minimum speed you've shown (m/s)
        self.track = self.profile = self.limit = self.env = None
        self.passes = {}          # corner -> state for the current time through
        self.last_exit = {}       # corner -> exit condition last time ("too_hot", ...)
        self.said = {}            # corner -> cues said this time through
        self.results = {}         # corner -> gas cue and reaction outcome for the LLM
        self._line_rec = {}       # corner -> line samples, for corners without a braking zone
        self._appr_done = {}

    def texts(self):
        line = [side_words(w, d) for w in LINE_DEFAULTS.values() for d in (1, -1)] if self.line_on else []
        return ["Gas!"] + [say for _, say in DEFAULT_REACTIONS] + sorted(set(line))

    def set_profile(self, track, profile, limit, env=None):
        self.track, self.profile, self.limit, self.env = track, profile, limit, env
        ds, n = track.ds, track.n
        self.windows = []
        for c in track.corners:
            T = profile.throttle_idx(c)            # where the ideal speed starts rising
            wb = ((c.brake_idx if c.brake_idx is not None else c.i0) - int(40 / ds)) % n
            w0 = (c.i0 - int(150 / ds)) % n              # far enough back to judge the line before turn-in
            if track.gap(w0, c.min_idx) < track.gap(wb, c.min_idx):
                w0 = wb                                      # (the brake point can be after the turn starts)
            w1 = (T + int(60 / ds)) % n
            w_exit = (c.i1 + int(45 / ds)) % n              # far enough on to judge the exit line
            if track.gap(T, w_exit) > track.gap(T, w1) and track.gap(T, w_exit) < n // 2:
                w1 = w_exit
            self.windows.append((c, w0, w1, T, c.min_idx, wb))

    def _busy(self, t, need):
        if t < self.sched.busy_until:
            return True
        for nxt in (self.sched.next_time("brake"), self.caller.next_cue_time()):
            if nxt is not None and nxt - t < need:
                return True
        return False

    def active_reactions(self, corner):
        """condition -> words for this corner: the coach's list, or the defaults."""
        plan = self.caller.plan_for(corner)
        chosen = [(r["when"], r["say"]) for r in plan.get("reactions") or []]
        out = dict(chosen or DEFAULT_REACTIONS)
        mode = plan.get("reaction_mode", "full")
        if mode == "safety":
            out = {}                              # test lap: no help
        elif mode == "praise":
            out = {k: v for k, v in out.items() if k in POSITIVE}   # it's going well: only confirm it
        for cond in ALWAYS_ON:
            out.setdefault(cond, dict(chosen or DEFAULT_REACTIONS).get(cond) or dict(DEFAULT_REACTIONS)[cond])
        if self.line_on and mode != "safety":
            c = self._corner(corner)
            for cond, words in LINE_DEFAULTS.items():
                out.setdefault(cond, side_words(words, c.direction if c else 1))
        elif not self.line_on:
            out = {k: v for k, v in out.items() if k not in LINE}
        return out

    def _corner(self, number):
        return next((c for c in (self.track.corners if self.track else []) if c.number == number), None)

    def update(self, t, idx, frac, v, gas, brake, st, lat=None):
        if not self.profile:
            return
        tr = self.track
        for c, w0, w1, T, Tg, wb in self.windows:
            span = tr.gap(w0, w1)
            pos = tr.gap(w0, idx)
            inside = pos <= span
            ps = self.passes.get(c.number)
            if not inside:
                if ps is not None:
                    self._close(c, ps)
                continue
            if ps is None:
                if pos > 10:
                    continue                      # joined mid-corner (pits, teleport)
                ps = self.passes[c.number] = {"v_min": 1e9, "gas": "idle", "lifted": False, "exit_done": False,
                                              "slid": False, "pushed": False, "t_fired": None, "reaction": None,
                                              "seen": set(), "spoken": [], "onset_t": None, "onset_s": None,
                                              "dec": [], "peak": 0.0, "hi_t": None, "coast_t": None,
                                              "us_t": None, "released": False, "delta": None,
                                              "carry": brake > 0.2, "line": {}}
            # the braking part starts at the old window (40 m before the brake point):
            # earlier than that, the car may still be braking for the corner before
            if tr.gap(wb, idx) > tr.gap(wb, w1):
                continue
            if not ps.get("brk"):
                ps["brk"], ps["carry"] = True, brake > 0.2
            pre_T = pos <= tr.gap(w0, T)
            if pre_T or tr.gap(T, idx) * tr.ds < 10:
                ps["v_min"] = min(ps["v_min"], v)
            if st.sliding or st.oversteer_on or getattr(st, "lockup", False):
                ps["slid"] = True
            in_span = tr.gap((c.i0 - int(10 / tr.ds)) % tr.n, idx) <= tr.gap(c.i0, c.i1) + int(10 / tr.ds)
            dt = 0.0 if ps.get("t_last") is None else min(0.1, t - ps["t_last"])
            ps["t_last"] = t
            if st.understeer_on and in_span:
                ps["push_s"] = ps.get("push_s", 0.0) + dt
                if ps["push_s"] >= 0.3:
                    ps["pushed"] = True            # this corner's front, for a moment, not one twitch
            if ps["carry"] and brake < 0.05:
                ps["carry"] = False
            if gas < 0.2 or brake > 0.2:
                ps["lifted"] = True
            if c.brake_idx is not None:
                self._gas(c, ps, t, idx, frac, v, gas, brake, st, Tg, pos <= tr.gap(w0, Tg))
                self._watch(c, ps, t, idx, frac, v, gas, brake, st, T, Tg, pos <= tr.gap(w0, Tg))
                self._exit(c, ps, t, idx, T)
        if lat is not None:
            self._line(t, idx, frac, v, lat)
        self._approaches(t, idx, frac, v)

    # ---------- "Gas!" ----------
    def _gas(self, c, ps, t, idx, frac, v, gas, brake, st, T, pre_T):
        tr, p = self.track, self.profile
        plan = self.caller.plan_for(c.number)
        if not (self.gas_on and plan.get("gas")) or self.caller.muted or not ps["lifted"]:
            return
        state = ps["gas"]
        if state in ("done", "early", "skipped"):
            return
        if state == "fired":
            if gas > 0.5:
                ps["reaction"] = t - ps["t_fired"]
                ps["gas"] = "done"
                self.events("gas_reaction", corner=c.number, reaction_s=round(ps["reaction"], 3))
            return
        near_min = tr.gap(c.min_idx, idx) * tr.ds < tr.length / 2 or tr.gap(idx, c.min_idx) * tr.ds < 25
        if gas > 0.4 and near_min and brake < 0.1:
            if state == "armed":
                self.sched.cancel("gas")
            ps["gas"] = "early"
            return
        settled = not (st.sliding or st.understeer_on or st.oversteer_on) and brake < 0.15
        not_hot = v <= 1.08 * p.speed[T]
        ok = settled and not_hot
        if pre_T:
            dist = tr.gap(idx, T) * tr.ds - frac * tr.ds
        else:
            past = tr.gap(T, idx) * tr.ds
            if past > 15:
                if state == "armed":
                    self.sched.cancel("gas")
                ps["gas"] = "skipped"
                return
            dist = 0.0
        t_cue = t + max(0.0, dist) / max(v, 5.0) - self.caller.offset
        clip = self.clips.usable(plan.get("gas_word") or "Gas!") or self.clips.usable("Gas!")
        if not clip:
            return
        if state == "idle":
            if ok and t_cue - t < 0.35 and not self.sched.pending("brake_now"):
                self.sched.schedule("gas", max(t_cue, t), clip, priority=2)
                ps["gas"] = "armed"
                self.events("gas_armed", corner=c.number, v_kmh=round(v * 3.6, 1),
                            ideal_kmh=round(p.speed[T] * 3.6, 1), t_cue=round(max(t_cue, t), 4))
        elif state == "armed":
            if not self.sched.pending("gas"):
                ps["gas"], ps["t_fired"] = "fired", t
                self.said.setdefault(c.number, []).append(clip.label)
            elif not ok:
                self.sched.cancel("gas")
                ps["gas"] = "idle"
                self.events("gas_cancelled", corner=c.number,
                            reason="sliding or understeer" if not settled else "carrying too much speed")
            else:
                self.sched.move("gas", max(t_cue, t))

    # ---------- reactions during the corner ----------
    def _watch(self, c, ps, t, idx, frac, v, gas, brake, st, T, Tg, pre_min):
        tr = self.track
        prof, lim = self.caller._active()
        z = self.caller.zone if self.caller.zone and self.caller.zone.get("corner") == c.number else None
        s = (idx + frac) * tr.ds
        rem = tr.gap(idx, c.min_idx) * tr.ds - frac * tr.ds if pre_min else 0.0
        v_t = prof.speed[c.min_idx]
        a = -st.a_lon

        # brake onset: early, late
        if brake > 0.2 and ps["onset_t"] is None and pre_min:
            ps["onset_t"], ps["onset_s"] = t, s
            if z is not None and z.get("s_bp") is not None and not ps["carry"]:
                L = tr.length
                d = ((s - z["s_bp"] + L / 2) % L) - L / 2
                ps["delta"] = d
                if d <= -12:
                    self._hit(c, ps, "brake_early", t)
                elif d >= 8:
                    self._hit(c, ps, "brake_late", t)
        if ps["onset_t"] is not None and not ps["released"]:
            if t - ps["onset_t"] <= 0.5:
                ps["dec"].append(a)
                ps["peak"] = max(ps["peak"], brake)
            elif ps["dec"] is not None:
                mean = sum(ps["dec"]) / len(ps["dec"]) if ps["dec"] else 0.0
                model = prof.push * self.caller.env.brake_max(v)
                if mean < 0.65 * model and ps["peak"] < 0.8:
                    self._hit(c, ps, "soft_initial", t)
                ps["dec"] = None

        # during the stop: not enough, or too much
        if ps["onset_t"] is not None and t - ps["onset_t"] > 0.4:
            ps["a_s"] = a if ps.get("a_s") is None else ps["a_s"] + 0.2 * (a - ps["a_s"])   # smoothed decel
        if brake > 0.05 and pre_min and rem >= 25 and ps.get("a_s") is not None:
            need = (v * v - v_t * v_t) / (2.0 * rem)
            can = lim.push * self.caller.env.brake_max(v) if lim else prof.push * self.caller.env.brake_max(v) / 0.9
            if v > 1.08 * v_t and need > 1.25 * max(ps["a_s"], 1.0) and need <= 0.9 * can:
                ps["under_n"] = ps.get("under_n", 0) + 1
                if ps["under_n"] >= 10:                  # held for a moment, not one noisy frame
                    self._hit(c, ps, "under_slowing", t, urgent=True)
            else:
                ps["under_n"] = 0
            h = 0.6
            v1, d1 = v - a * h, v * h - 0.5 * a * h * h
            coast2 = v * v - 2.0 * self.caller.env.coast_decel(v) * rem
            if brake >= 0.3 and a > 3.0 and d1 < rem and v1 < 0.9 * v_t and coast2 >= (0.95 * v_t) ** 2:
                self._hit(c, ps, "over_slowing", t)

        # how the brake comes off
        if brake >= 0.4:
            ps["hi_t"] = t
        if ps["onset_t"] is not None and brake < 0.05 and not ps["released"]:
            ps["released"] = True
            near = pre_min or tr.gap(c.min_idx, idx) * tr.ds < 10
            if ps["hi_t"] is not None and t - ps["hi_t"] < 0.15 and abs(st.a_lat) > 0.4 * G and near:
                self._hit(c, ps, "abrupt_release", t)

        # coasting between brake and throttle
        before_exit = pre_min or tr.gap(T, idx) * tr.ds < 10 or tr.gap(idx, T) * tr.ds < tr.length / 2
        if ps["released"] and before_exit and gas < 0.1 and brake < 0.05 and ps["gas"] in ("idle", "skipped"):
            ps["coast_t"] = ps["coast_t"] or t
            if t - ps["coast_t"] > 0.5:
                self._hit(c, ps, "coasting", t)
        else:
            ps["coast_t"] = None

        # balance
        if st.understeer_on and before_exit:
            ps["us_t"] = ps["us_t"] or t
            if t - ps["us_t"] > 0.25:
                self._hit(c, ps, "understeer", t)
        else:
            ps["us_t"] = None
        if st.oversteer_on and gas > 0.3 and not pre_min:
            self._hit(c, ps, "oversteer_exit", t)

    # ---------- on the way out ----------
    def _exit(self, c, ps, t, idx, T):
        if ps["exit_done"]:
            return
        tr, p = self.track, self.profile
        past = tr.gap(T, idx) * tr.ds
        if past > tr.length / 2 or past < 12:
            return
        if ps["gas"] == "armed":
            return
        v_min, ideal = ps["v_min"], p.speed[c.min_idx]
        lim = self.limit.speed[c.min_idx] if self.limit else ideal / 0.9
        shown = self.floor_of(c.number) or 0.0
        cond = None
        bad = ps["seen"] & {"under_slowing", "understeer", "oversteer_exit", "abrupt_release"}
        if ps["slid"]:
            cond = None                            # the coach's tip covers slides
        elif v_min > lim and v_min > 1.04 * ideal and v_min > shown and ps["pushed"]:
            cond = "too_hot"                       # over the limit, faster than you've managed, and it pushed
        elif v_min < 0.92 * ideal and shown >= 0.97 * ideal and "over_slowing" not in ps["seen"]:
            cond = "too_much_brake"                # you've carried the speed here before
        elif abs(v_min / ideal - 1.0) < 0.03 and not bad and not ps["pushed"]:
            if self.last_exit.get(c.number) in ("too_much_brake", "too_hot"):
                cond = "better"
            elif ps["delta"] is None or abs(ps["delta"]) <= 6:
                cond = "on_target"
        if cond is None or past > 60 or self._hit(c, ps, cond, t, need=1.5) is not False:
            ps["exit_done"] = True
            self.last_exit[c.number] = cond or "ok"

    def _hit(self, c, ps, cond, t, urgent=False, need=0.6):
        """A condition happened. Speak the coach's words for it if it's on for this corner.
        Returns False when it should be tried again in a moment (channel busy)."""
        retry = ps.setdefault("retry", {})
        if cond in ps["seen"] and cond not in EXIT and cond not in retry:
            return None
        ps["seen"].add(cond)
        words = self.active_reactions(c.number).get(cond)
        if not words or not self.reactions_on or self.caller.muted:
            return None
        if len(ps["spoken"]) >= 2 and not urgent:
            return None
        blocked = self.sched.pending("brake_now") or (self.sched.next_time("gas") or 1e18) - t < need \
            or (not urgent and self._busy(t, need))
        if blocked:
            # the channel is busy: keep trying for a moment, it's only worth saying straight away
            first = retry.setdefault(cond, t)
            if cond in EXIT or t - first < 0.8:
                return False
            retry.pop(cond, None)
            return None
        retry.pop(cond, None)
        clip = self.clips.usable(words)
        if not clip:
            return None
        self.sched.play_now(clip, priority=2 if urgent else 1)
        ps["spoken"].append((cond, words))
        self.said.setdefault(c.number, []).append(words)
        self.events("reaction", corner=c.number, when=cond, say=words, meaning=CONDITIONS[cond])
        return True

    # ---------- line, against the AI racing line ----------
    def _line(self, t, idx, frac, v, lat):
        """+ is toward the inside of the corner. Entry is judged 1 to 2.5 s before
        turn-in (time to fix it), the apex within 12 m of it, the exit 10-40 m after."""
        if not self.line_on or not self.reactions_on:
            return
        tr = self.track
        for c in tr.corners:
            inside = lat if c.direction > 0 else -lat
            to_turn = tr.gap(idx, c.i0) * tr.ds - frac * tr.ds
            from_end = tr.gap(c.i1, idx) * tr.ds
            near_apex = min(tr.gap(idx, c.apex_idx), tr.gap(c.apex_idx, idx)) * tr.ds < 12
            if to_turn < tr.length / 2 and v * 1.0 <= to_turn <= v * 2.5:
                zone, cond, bad = "entry", "entry_tight", inside > 2.0
            elif near_apex:
                zone, cond, bad = "apex", "apex_wide", inside < -2.0
            elif 10 < from_end < 40:
                zone, cond, bad = "exit", "exit_unused", inside > 2.5
            else:
                continue
            ps = self.passes.get(c.number)
            rec = ps["line"] if ps is not None else self._line_rec.setdefault(c.number, {})
            k = zone + "_n"
            rec[k] = rec.get(k, 0) + 1 if bad else 0
            rec.setdefault(zone, []).append(inside)
            if ps is not None and rec[k] == 8 and cond not in ps["seen"]:   # held, not one noisy frame
                self._hit(c, ps, cond, t, need=0.9)

    def line_offsets(self, corner):
        """Median offset from the AI line (m, + = inside) at entry, apex, exit."""
        ps = self.passes.get(corner)
        rec = (ps or {}).get("line") or self._line_rec.get(corner) or {}
        out = {}
        for zone in ("entry", "apex", "exit"):
            xs = sorted(rec.get(zone) or [])
            if xs:
                out[zone] = round(xs[len(xs) // 2], 1)
        return out

    # ---------- approach lines for corners without a braking zone ----------
    def _approaches(self, t, idx, frac, v):
        tr = self.track
        for c in tr.corners:
            if c.brake_idx is not None:
                continue
            if tr.gap(c.i1, idx) * tr.ds < 20:
                self._appr_done.pop(c.number, None)
            plan = self.caller.plan_for(c.number)
            text = plan.get("approach")
            if not text or self._appr_done.get(c.number) or self.caller.muted:
                continue
            clip = self.clips.usable(text)
            if not clip:
                continue
            dist = tr.gap(idx, c.i0) * tr.ds - frac * tr.ds
            secs = dist / max(v, 5.0)
            if clip.duration + 0.2 < secs < clip.duration + 1.4 and not self._busy(t, clip.duration + 0.4):
                self.sched.play_now(clip, priority=1)
                self._appr_done[c.number] = True
                self.on_approach(c.number)
                self.events("approach_spoken", corner=c.number, text=text)

    def _summary(self, ps):
        line = {}
        for zone in ("entry", "apex", "exit"):
            xs = sorted(ps["line"].get(zone) or [])
            if xs:
                line[zone] = round(xs[len(xs) // 2], 1)
        return {"line_vs_ai_m": line or None, "pushed": ps["pushed"], "slid": ps["slid"],"gas_cue": ps["gas"] if ps["gas"] != "idle" else None,
                "gas_reaction_s": None if ps["reaction"] is None else round(ps["reaction"], 3),
                "conditions_seen": sorted(ps["seen"]), "reactions_said": [w for _, w in ps["spoken"]]}

    def _close(self, c, ps):
        self.results[c.number] = self._summary(ps)
        self.on_pass_done(c.number, list(ps["spoken"]), set(ps["seen"]))
        del self.passes[c.number]

    def take(self, corner):
        """What was said and what happened in this corner so far (clears it)."""
        said = self.said.pop(corner, [])
        res = self.results.pop(corner, None)
        ps = self.passes.get(corner)
        if res is None and ps is not None:
            res = self._summary(ps)
        return said, res or {}

    def reset(self):
        self.sched.cancel("gas")
        self.passes.clear()
