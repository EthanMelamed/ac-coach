"""Official corner names for tracks.

The coach finds corners itself, from the curvature of the AI line, and
numbers them from the start line. Bends of the same direction that run
together become one corner (one braking zone), and kinks taken flat aren't
corners at all, so its count rarely matches the official map. A file here
(or in data/trackinfo/, which wins) maps the coach's corners to the official
turn numbers and names by position: each entry covers a stretch of the lap,
in metres from the start line, and a corner whose slowest point falls in it
gets that entry's label. The file is only used when the lap length matches,
so a different AI line falls back to the coach's own numbers.

File name: <track folder>__<layout or "default">.json. The coach prints its
corners with their positions at the start of each session, to help make one.
"""

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))


def find(track_id, layout, data_dir=None):
    name = f"{track_id}__{layout or 'default'}.json"
    for folder in ([os.path.join(data_dir, "trackinfo")] if data_dir else []) + [HERE]:
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            try:
                with open(path) as f:
                    return json.load(f), path
            except (OSError, ValueError):
                return None, path
    return None, None


def apply(track, info, tolerance=0.02):
    """Label the track's corners from the info file. Returns how many were named."""
    if not info:
        return 0
    want = info.get("length_m")
    if want and abs(track.length - want) > tolerance * want:
        return 0
    named = 0
    for c in track.corners:
        s = track.s_of(c.min_idx)
        for e in info.get("corners", []):
            a, b = e["s"]
            if a <= s < b:
                c.label, c.nickname = e.get("label"), e.get("nickname")
                named += 1
                break
    return named
