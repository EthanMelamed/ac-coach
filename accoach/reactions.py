"""The conditions a coach can react to the moment they happen.

The coach (Claude) picks, per corner, which of these to react to and the
words to say. The physics engine is the one that detects them, every frame,
so the words land at the right moment and the coach can't ask for something
the engine can't measure.
"""

G = 9.81

CONDITIONS = {
    "brake_early": "braked 12 m or more before the brake point",
    "brake_late": "braked 8 m or more after the brake point",
    "soft_initial": "the first half second of braking was soft",
    "under_slowing": "this stop won't get down to the corner speed, but pressing harder still can",
    "over_slowing": "about to slow too much; coming off the brake now still gets there",
    "abrupt_release": "the brake came off in one go while turning in",
    "coasting": "off both pedals for over half a second after braking",
    "understeer": "the front is washing out (entry or mid-corner)",
    "oversteer_exit": "the rear stepped out on the throttle",
    "too_much_brake": "on the way out: slower than you've already done cleanly here",
    "too_hot": "on the way out: over the limit and the front washed out",
    "on_target": "on the way out: at the target speed, clean, braked on the point",
    "better": "on the way out: fixed what went wrong last time",
}
EXIT = {"too_much_brake", "too_hot", "on_target", "better"}
POSITIVE = {"on_target", "better"}
ALWAYS_ON = ("under_slowing",)        # a stop that won't make the corner always gets "More brake!"

DEFAULT_REACTIONS = [("under_slowing", "More brake!"), ("over_slowing", "Ease off"),
                     ("too_much_brake", "Too much brake"), ("too_hot", "Too hot"), ("better", "Better")]


def clean_reactions(raw, limit=4, max_words=5):
    """Validate the coach's reaction list: known conditions, short words, at most `limit`."""
    out, seen = [], set()
    for r in raw or []:
        if not isinstance(r, dict):
            continue
        cond, say = r.get("when"), " ".join(str(r.get("say") or "").split())
        if cond not in CONDITIONS or cond in seen or not say or len(say.split()) > max_words:
            continue
        seen.add(cond)
        out.append({"when": cond, "say": say})
        if len(out) >= limit:
            break
    return out
