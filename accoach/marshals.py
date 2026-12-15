"""Marshal (flag) post cues: a short "Flag post left" a couple of seconds before
each post, so looking up at the flag stations becomes a habit before a first
track day.

Where the posts come from, in order:
1. data/tracks/<track>__<layout>_posts.json, if it exists. Edit or write it by
   hand for a track whose model has no posts: {"posts": [[x, z], ...]} in AC
   world metres (the car's position in the session's frames.csv works).
2. Otherwise the track's 3D model is searched for objects named like flag
   stands or marshal posts ("flagstand", "marshal", "flag_post"...), and the
   result is saved to that file, so the search only runs once per track.

How often: every post on the first two laps, then every other lap until lap 6,
then every third lap. Never over a braking or gas call: a post that comes up
while the coach is talking is skipped for that lap.
"""

import glob
import json
import logging
import math
import os
import re
import struct
import threading

from .kn5 import find_objects

log = logging.getLogger("accoach")

NAME_RX = r"flag.?stand|flag.?post|flag.?station|marshal|marshall|flagman|flag.?point"
MAX_FROM_LINE_M = 60.0
MERGE_M = 60.0
WORDS = {1: "Flag post right", -1: "Flag post left"}


def _cache_path(data_dir, track, layout):
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{track}__{layout or 'default'}")
    return os.path.join(data_dir, "tracks", safe + "_posts.json")


def _model_files(folder, layout):
    ini = os.path.join(folder, f"models_{layout}.ini" if layout else "models.ini")
    files = []
    if os.path.isfile(ini):
        with open(ini, encoding="utf-8", errors="replace") as f:
            for line in f:
                k, _, v = line.partition("=")
                if k.strip().upper() == "FILE" and v.strip().lower().endswith(".kn5"):
                    files.append(os.path.join(folder, v.strip()))
    if not files:
        files = glob.glob(os.path.join(folder, "*.kn5"))
    return [p for p in files if os.path.isfile(p)]


def scan_track(ac_root, track, layout):
    """[(x, z), ...] of flag stands found in the track's models. Empty if none."""
    folder = os.path.join(ac_root, "content", "tracks", track)
    found = []
    for path in _model_files(folder, layout):
        try:
            for name, (x, _y, z) in find_objects(path, NAME_RX):
                found.append((name, x, z))
        except (OSError, ValueError, struct.error, IndexError) as e:
            log.info("Marshal posts: skipped %s (%s)", os.path.basename(path), e)
    posts = []
    for _name, x, z in found:
        if all(math.hypot(x - px, z - pz) > 8.0 for px, pz in posts):   # one per stand, not one per part
            posts.append((x, z))
    return posts


def load_posts(ac_root, track, layout, data_dir):
    """Posts from the saved file, or found in the track model (and saved)."""
    path = _cache_path(data_dir, track, layout)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                return [tuple(p[:2]) for p in json.load(f).get("posts") or []], path, "saved"
        except (OSError, ValueError) as e:
            log.warning("Marshal posts: couldn't read %s (%s), searching the track again", path, e)
    posts = scan_track(ac_root, track, layout)
    if not posts:
        return [], None, "none"          # nothing saved: a later install of the track gets searched again
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"track": track, "layout": layout, "source": "found in the track's 3D model",
                       "posts": [[round(x, 1), round(z, 1)] for x, z in posts]}, f, indent=1)
    except OSError:
        pass
    return posts, path, "model"


class MarshalCues:
    def __init__(self, sched, clips, caller, enabled=True):
        self.sched, self.clips, self.caller = sched, clips, caller
        self.enabled = enabled
        self.events = lambda *a, **k: None
        self.world = []           # (x, z) posts
        self.track = None
        self.cues = []            # (idx on the line, side +1 right / -1 left, distance from line)
        self.done = {}            # cue index -> lap it was said on

    def texts(self):
        return list(WORDS.values()) if self.enabled else []

    def load(self, ac_root, track, layout, data_dir, background=True):
        """Find the posts (in the background the first time: the search reads the
        whole track model, a few seconds)."""
        if not self.enabled:
            return

        def work():
            try:
                posts, path, how = load_posts(ac_root, track, layout, data_dir)
            except Exception as e:      # never let this stop the coach
                log.warning("Marshal posts: %s", e)
                return
            self.world = posts
            if self.track is not None:
                self.set_track(self.track)
            self.events("marshal_posts", count=len(posts), source=how, file=path)
            if how == "none":
                log.info("Marshal posts: none found in the track model. To add them, write %s",
                         _cache_path(data_dir, track, layout))
            else:
                log.info("Marshal posts: %d %s (%s)", len(posts),
                         "found in the track model" if how == "model" else "from", path)
        if background:
            threading.Thread(target=work, daemon=True).start()
        else:
            work()

    def set_track(self, track):
        self.track = track
        cues = []
        for x, z in self.world:
            i = min(range(track.n), key=lambda k: (track.x[k] - x) ** 2 + (track.z[k] - z) ** 2)
            ox, oz = x - track.x[i], z - track.z[i]
            d = math.hypot(ox, oz)
            if d > MAX_FROM_LINE_M:
                continue
            side = 1 if ox * track.nx[i] + oz * track.nz[i] > 0 else -1
            cues.append((i, side, d))
        cues.sort()
        merged = []
        for c in cues:
            if merged and track.gap(merged[-1][0], c[0]) * track.ds < MERGE_M:
                continue
            merged.append(c)
        self.cues = merged
        self.done = {}

    def _due(self, lap):
        if lap <= 2:
            return True
        if lap <= 6:
            return lap % 2 == 0
        return lap % 3 == 0

    def update(self, t, idx, frac, v, lap):
        if not (self.enabled and self.cues and v > 8.0) or self.caller.muted or not self._due(lap):
            return
        tr = self.track
        for k, (i, side, _d) in enumerate(self.cues):
            if self.done.get(k) == lap:
                continue
            secs = (tr.gap(idx, i) * tr.ds - frac * tr.ds) / v
            if not 1.5 < secs < 4.0:
                if 0 <= secs <= 1.5 and self.done.get(k) != lap:
                    self.done[k] = lap
                    self.events("marshal_skipped", post=k, why="calls and tips kept the channel busy")
                continue
            clip = self.clips.usable(WORDS[side])
            if clip is None:
                return
            # wait for a gap: no call due in the next couple of seconds, nobody talking
            soon = [x for x in (self.caller.next_cue_time(), self.sched.next_time("gas")) if x is not None]
            if any(x - t < clip.duration + 0.8 for x in soon) or self.sched.pending("brake_now") \
                    or t < self.sched.busy_until:
                return
            if self.sched.play_now(clip, priority=0):
                self.done[k] = lap
                self.events("marshal_cue", post=k, side="right" if side > 0 else "left", secs_ahead=round(secs, 1))
            return
