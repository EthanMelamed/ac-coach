"""Per-corner assessment against the car's physics, like a coach watching from
the pit wall: is the driver using the grip, the brakes and the road that are
available, and where is the time going?"""

from collections import deque

G = 9.81


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else 0.5 * (xs[n // 2 - 1] + xs[n // 2])


class CornerLog:
    def __init__(self, corner, t0, i_start, i_end):
        self.corner, self.t0 = corner, t0
        self.i_start, self.i_end = i_start, i_end
        self.v_entry = 0.0
        self.v_min, self.i_min = 1e9, None
        self.peak_lat, self.lat_at_v = 0.0, 0.0
        self.peak_dec = 0.0
        self.coast = 0.0
        self.braked = False
        self.throttle_idx = None
        self.turn_in_margin = None
        self.apex_margin = None
        self.exit_margin = None
        self.slide_entry = self.slide_exit = 0.0
        self.lockup = self.wheelspin = 0.0
        self.off_track = False
        self.t_end = None
        self._t = None
        # braking technique (first stop in the window)
        self.brk = []               # (t, pedal, a_lon, v) from onset to release
        self.brk_state = "none"     # none -> on -> done
        self.brk_reapplied = 0
        self.pedal_at_turn_in = None
        self.trail_m = 0.0
        self._passed_turn_in = False
        # balance per phase (seconds): entry / mid / exit
        self.us = {"entry": 0.0, "mid": 0.0, "exit": 0.0}
        self.os = {"entry": 0.0, "mid": 0.0, "exit": 0.0}
        self.us_peak = 0.0
        self.countersteer = False
        self.balance_ready = False


class Result:
    def __init__(self, log, ideal_t, issue, gain, details, kind="gain"):
        self.log, self.ideal_t, self.issue, self.gain, self.details = log, ideal_t, issue, gain, details
        self.kind = kind          # "safety", "balance" or "gain" (time to find)

    @property
    def time(self):
        return self.log.t_end - self.log.t0

    @property
    def loss(self):
        return self.time - self.ideal_t


class Assessor:
    def __init__(self, track, profile, env, brake_outcomes, half_width=0.9):
        self.track, self.profile, self.env = track, profile, env
        self.outcomes = brake_outcomes
        self.half_width = half_width
        self.active = {}
        self.finished = []         # Results for the current lap
        self._lat = deque()
        self._lon = deque()
        tr, ds = track, track.ds
        self.windows = []
        for c in track.corners:
            start = c.brake_idx if c.brake_idx is not None else c.i0
            i_start = (start - int(60 / ds)) % tr.n
            i_end = (c.i1 + int(40 / ds)) % tr.n
            self.windows.append((c, i_start, i_end, tr.gap(i_start, i_end)))

    def reset(self):
        self.active.clear()

    def update(self, t, idx, lat, f, st):
        tr = self.track
        self._lat.append((t, abs(st.a_lat)))
        self._lon.append((t, st.a_lon))
        for q in (self._lat, self._lon):
            while q and t - q[0][0] > 0.3:
                q.popleft()
        a_lat = _median([a for _, a in self._lat])
        a_lon = _median([a for _, a in self._lon])
        mr, ml = tr.margins(idx, lat, self.half_width)
        done = []
        for c, i0, i1, span in self.windows:
            inside = tr.gap(i0, idx) <= span
            log = self.active.get(c.number)
            if inside and log is None:
                if tr.gap(i0, idx) < 15:          # only start at the window's beginning
                    self.active[c.number] = log = CornerLog(c, t, i0, i1)
            if log is None:
                continue
            if not inside:
                log.t_end = t
                done.append(log)
                del self.active[c.number]
                continue
            self._accumulate(log, c, t, idx, f, st, a_lat, a_lon, mr, ml)
        return [self._judge(log) for log in done]

    def _accumulate(self, log, c, t, idx, f, st, a_lat, a_lon, mr, ml):
        tr, v = self.track, st.v
        a_lon_raw = st.a_lon
        dt = 0.0 if log._t is None else t - log._t
        log._t = t
        before_min = tr.gap(log.i_start, idx) <= tr.gap(log.i_start, c.min_idx)
        if before_min and f.brake < 0.05:
            log.v_entry = max(log.v_entry, v)
        if f.brake > 0.2:
            log.braked = True
        if v < log.v_min:
            log.v_min, log.i_min = v, idx
        if a_lat > log.peak_lat:
            log.peak_lat, log.lat_at_v = a_lat, v
        if f.brake > 0.2:
            log.peak_dec = max(log.peak_dec, -a_lon)
        if log.braked and f.gas < 0.05 and f.brake < 0.05 and v > 12:
            log.coast += dt
        if log.i_min is not None and log.throttle_idx is None and not before_min and f.gas > 0.5:
            log.throttle_idx = idx
        if mr is not None:
            outside = ml if c.direction > 0 else mr
            inside_m = mr if c.direction > 0 else ml
            g_turn = tr.gap(idx, c.i0) * tr.ds
            if g_turn < 8:
                log.turn_in_margin = outside if log.turn_in_margin is None else min(log.turn_in_margin, outside)
            if min(tr.gap(idx, c.apex_idx), tr.gap(c.apex_idx, idx)) * tr.ds < 12:
                log.apex_margin = inside_m if log.apex_margin is None else min(log.apex_margin, inside_m)
            g_exit = tr.gap(c.i1, idx) * tr.ds
            if 10 < g_exit < 40:
                log.exit_margin = outside if log.exit_margin is None else min(log.exit_margin, outside)
        # braking technique
        if log.brk_state == "none" and f.brake > 0.2:
            log.brk_state = "on"
        if log.brk_state == "on":
            log.brk.append((t, f.brake, a_lon_raw, v))
            if f.brake < 0.05:
                log.brk_state = "done"
        elif log.brk_state == "done" and f.brake > 0.2 and before_min:
            log.brk_reapplied += 1
            log.brk_state = "again"
        elif log.brk_state == "again" and f.brake < 0.05:
            log.brk_state = "done"
        if not log._passed_turn_in and tr.gap(c.i0, idx) < tr.n // 2:
            log._passed_turn_in = True
            log.pedal_at_turn_in = f.brake
        if log._passed_turn_in and before_min and f.brake > 0.05:
            log.trail_m += v * dt
        # balance
        phase = self._phase(c, idx)
        if phase:
            if st.understeer_on:
                log.us[phase] += dt
            if st.oversteer_on:
                log.os[phase] += dt
            log.us_peak = max(log.us_peak, st.understeer or 0.0)
            log.countersteer = log.countersteer or bool(st.countersteer)
        log.balance_ready = log.balance_ready or bool(st.balance_ready)
        if st.sliding and not st.lockup:
            if before_min:
                log.slide_entry += dt
            else:
                log.slide_exit += dt
        if st.lockup:
            log.lockup += dt
        if st.wheelspin:
            log.wheelspin += dt
        if f.tyres_out is not None and f.tyres_out >= 3:
            log.off_track = True

    def _judge(self, log):
        c, p, tr = log.corner, self.profile, self.track
        ideal_t = p.time_between(log.i_start, log.i_end)
        v_min_ideal = p.speed[c.min_idx]
        lat_cap = self.env.lat_max(log.lat_at_v or v_min_ideal)
        grip_use = log.peak_lat / lat_cap if lat_cap else 0.0
        outcome = self.outcomes.pop(c.min_idx, None)
        delta = outcome["delta_m"] if outcome else None
        d = {"v_min": log.v_min * 3.6, "v_min_ideal": v_min_ideal * 3.6, "grip_use": grip_use,
             "v_entry": log.v_entry * 3.6, "v_entry_ideal": p.speed[c.brake_idx] * 3.6 if c.brake_idx is not None else None,
             "brake_delta_m": delta, "cued": outcome["cued"] if outcome else None,
             "brake_onset_s": outcome.get("actual_s") if outcome else None,
             "coast_s": log.coast, "exit_margin": log.exit_margin,
             "turn_in_margin": log.turn_in_margin, "apex_margin": log.apex_margin,
             "peak_dec_g": log.peak_dec / G, "slide_entry_s": log.slide_entry, "slide_exit_s": log.slide_exit,
             "lockup_s": log.lockup, "wheelspin_s": log.wheelspin, "off_track": log.off_track}
        d.update(self._braking_technique(log))
        for ph in ("entry", "mid", "exit"):
            d[f"understeer_{ph}_s"] = round(log.us[ph], 2)
            d[f"oversteer_{ph}_s"] = round(log.os[ph], 2)
        d["understeer_peak"] = round(log.us_peak, 2)
        d["countersteer"] = log.countersteer
        d["balance_model_ready"] = log.balance_ready
        d["balance"] = self.balance_summary(d)
        if log.throttle_idx is not None:
            d["throttle_vs_ideal_m"] = tr.gap(p.throttle_idx(c), log.throttle_idx) * tr.ds
            if d["throttle_vs_ideal_m"] > tr.length / 2:
                d["throttle_vs_ideal_m"] -= tr.length
        else:
            d["throttle_vs_ideal_m"] = None

        d["rule_tip"] = None
        res = self._rule_tip(log, ideal_t, d, delta, v_min_ideal, grip_use)
        d["rule_tip"] = res.issue
        return res

    def _phase(self, c, idx):
        tr = self.track
        to_min = tr.gap(idx, c.min_idx) * tr.ds
        past_min = tr.gap(c.min_idx, idx) * tr.ds
        if min(to_min, past_min) <= 15.0:
            return "mid"
        if to_min < tr.length / 2:
            from_turn_in = tr.gap(c.i0, idx) * tr.ds
            return "entry" if (from_turn_in < tr.length / 2 or tr.gap(idx, c.i0) * tr.ds < 10) else None
        return "exit" if tr.gap(c.i1, idx) * tr.ds > tr.length / 2 or tr.gap(c.i1, idx) * tr.ds < 30 else None

    @staticmethod
    def balance_summary(d):
        parts = []
        for ph, label in (("entry", "on entry"), ("mid", "mid-corner"), ("exit", "on exit")):
            if d[f"understeer_{ph}_s"] > 0.2:
                parts.append(f"understeer {label}")
            if d[f"oversteer_{ph}_s"] > 0.2:
                parts.append(f"oversteer {label}")
        return ", ".join(parts) or "neutral"

    def _braking_technique(self, log):
        b = log.brk
        out = {"brake_peak_pedal": None, "brake_time_to_peak_s": None, "brake_first_second_use": None,
               "brake_peak_use": None, "brake_release_s": None, "brake_pedal_at_turn_in": log.pedal_at_turn_in,
               "brake_trail_m": round(log.trail_m, 1), "brake_reapplied": log.brk_reapplied,
               "brake_duration_s": None}
        if len(b) < 5 or log.corner.brake_idx is None:
            # no braking zone of its own (e.g. the middle of a chicane)
            out.update(brake_pedal_at_turn_in=None, brake_trail_m=None, brake_reapplied=None)
            return out
        t0 = b[0][0]
        peak = max(x[1] for x in b)
        t_peak = next(x[0] for x in b if x[1] >= 0.9 * peak)
        first = [-x[2] / max(self.env.brake_max(x[3]), 1.0) for x in b if t0 + 0.15 <= x[0] <= t0 + 1.0]
        uses = [-x[2] / max(self.env.brake_max(x[3]), 1.0) for x in b]
        hold_end = max(x[0] for x in b if x[1] >= 0.8 * peak)
        out.update(brake_peak_pedal=round(peak, 3), brake_time_to_peak_s=round(t_peak - t0, 3),
                   brake_first_second_use=round(sum(first) / len(first), 3) if first else None,
                   brake_peak_use=round(_median(sorted(uses)[-max(3, len(uses) // 5):]), 3),
                   brake_release_s=round(b[-1][0] - hold_end, 3), brake_duration_s=round(b[-1][0] - t0, 3))
        return out

    def _rule_tip(self, log, ideal_t, d, delta, v_min_ideal, grip_use):
        c, p, tr = log.corner, self.profile, self.track
        # safety / over-the-limit first
        if log.off_track:
            hot = (delta is not None and delta > 8) or log.v_min > v_min_ideal * 1.03
            return Result(log, ideal_t, "Off track. Too much speed in." if hot else "Off track.", 1.0, d, "safety")
        if log.lockup > 0.15:
            return Result(log, ideal_t, "Front lock-up. Ease the brake pressure as you slow.", 0.9, d, "safety")
        if log.slide_entry > 0.2:
            return Result(log, ideal_t, "Rear stepped out on entry. Brake a touch earlier and straighter.", 0.8, d, "safety")
        if log.slide_exit > 0.2 or log.wheelspin > 0.3:
            return Result(log, ideal_t, "Rear stepped out on exit. Squeeze the throttle on.", 0.8, d, "safety")
        # balance comes before time-gain tips: it's the car telling you it's past the limit
        if d["understeer_entry_s"] > 0.2:
            return Result(log, ideal_t, "Front pushed on entry. Slow a touch more before you turn in, "
                                        "and turn in smoothly.", 0.7, d, "balance")
        if d["understeer_mid_s"] > 0.2:
            return Result(log, ideal_t, "Understeer mid-corner. Don't add more lock. Ease the speed in and "
                                        "let the front grip.", 0.7, d, "balance")
        if d["understeer_exit_s"] > 0.2:
            return Result(log, ideal_t, "Understeer on exit. Unwind the wheel before full throttle.", 0.7, d, "balance")
        if d["oversteer_entry_s"] > 0.2 or d["oversteer_mid_s"] > 0.2:
            return Result(log, ideal_t, "Rear got loose turning in. Come off the brake more smoothly.", 0.7, d, "balance")
        if d["oversteer_exit_s"] > 0.2:
            return Result(log, ideal_t, "Oversteer on exit. Be more patient with the throttle.", 0.7, d, "balance")

        cands = []
        v_entry = max(log.v_entry, log.v_min + 0.1)
        if delta is not None and delta < -8:
            v_avg = 0.5 * (v_entry + log.v_min)
            cands.append((abs(delta) * (1 / max(v_avg, 1) - 1 / v_entry), "Brake later."))
        if delta is not None and delta > 8 and log.v_min < v_min_ideal - 1.0:
            cands.append((0.15 + 0.01 * delta, "Brake earlier. You're overshooting the corner."))
        if log.v_min < v_min_ideal - 1.0 and grip_use < 0.92:
            span = tr.gap(c.i0, c.i1) * tr.ds + 20
            cands.append((0.6 * span * (1 / max(log.v_min, 1) - 1 / v_min_ideal),
                          f"Carry more speed. You're using {int(round(grip_use * 100))} percent of the grip."))
        if log.coast > 0.5:
            cands.append((0.3 * log.coast, "Don't coast. Get back to the throttle sooner."))
        if log.throttle_idx is not None:
            late_m = tr.gap(p.throttle_idx(c), log.throttle_idx) * tr.ds
            if 20 < late_m < 200:
                cands.append((late_m / max(log.v_min, 5) * 0.12, "Get on the throttle earlier."))
        if c.isolated_exit and log.exit_margin is not None and log.exit_margin > 1.5:
            cands.append((0.04 + 0.025 * log.exit_margin, "Use all the road on exit."))
        if c.isolated_entry and log.turn_in_margin is not None and log.turn_in_margin > 1.5:
            cands.append((0.03 + 0.02 * log.turn_in_margin, "Turn in from wider."))
        if log.apex_margin is not None and log.apex_margin > 1.5:
            cands.append((0.03 + 0.02 * log.apex_margin, "Get closer to the apex."))
        if not cands:
            return Result(log, ideal_t, None, 0.0, d)
        gain, msg = max(cands)
        return Result(log, ideal_t, msg if gain >= 0.05 else None, gain, d)
