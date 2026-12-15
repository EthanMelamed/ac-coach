"""Find named objects (like marshal flag stands) in an Assetto Corsa .kn5 model.

Only the node tree is read: names, transforms, and each mesh's bounding
sphere, which is enough to place an object on the track. Textures and
vertex data are skipped over, never decoded.
"""

import re
import struct


class _R:
    def __init__(self, f):
        self.f = f

    def i32(self):
        return struct.unpack("<i", self.f.read(4))[0]

    def u8(self):
        return self.f.read(1)[0]

    def f32(self, n):
        return struct.unpack(f"<{n}f", self.f.read(4 * n))

    def s(self):
        return self.f.read(self.i32()).decode("utf-8", "replace")

    def skip(self, n):
        self.f.seek(n, 1)


def _mul(a, b):
    """4x4 row-major multiply (row vectors, as AC/DirectX: v' = v * M)."""
    return [sum(a[r * 4 + k] * b[k * 4 + c] for k in range(4)) for r in range(4) for c in range(4)]


IDENT = [1.0 if r == c else 0.0 for r in range(4) for c in range(4)]


def find_objects(path, pattern):
    """[(name, (x, y, z))] for every mesh or dummy whose name matches the regex."""
    rx = re.compile(pattern, re.I)
    out = []
    with open(path, "rb") as fh:
        r = _R(fh)
        if fh.read(6) != b"sc6969":
            raise ValueError("not a kn5 file")
        version = r.i32()
        if version > 5:
            r.i32()
        for _ in range(r.i32()):                     # textures
            r.i32()
            r.s()
            r.skip(r.i32())
        for _ in range(r.i32()):                     # materials
            r.s()
            r.s()
            r.u8()
            r.u8()
            r.i32()
            for _ in range(r.i32()):
                r.s()
                r.skip(40)
            for _ in range(r.i32()):
                r.s()
                r.i32()
                r.s()

        def node(parent):
            kind = r.i32()
            name = r.s()
            children = r.i32()
            r.u8()
            world = parent
            if kind == 1:
                m = list(r.f32(16))
                world = _mul(m, parent)
                if rx.search(name):
                    out.append((name, (world[12], world[13], world[14])))
            elif kind == 2:
                r.skip(3)
                r.skip(r.i32() * 44)
                r.skip(r.i32() * 2)
                r.i32()
                r.i32()
                r.f32(2)
                c = r.f32(3)
                r.f32(1)
                r.u8()
                if rx.search(name):
                    x, y, z = c
                    w = parent
                    out.append((name, (x * w[0] + y * w[4] + z * w[8] + w[12],
                                       x * w[1] + y * w[5] + z * w[9] + w[13],
                                       x * w[2] + y * w[6] + z * w[10] + w[14])))
            elif kind == 3:
                r.skip(3)
                for _ in range(r.i32()):
                    r.s()
                    r.skip(64)
                r.skip(r.i32() * 76)
                r.skip(r.i32() * 2)
                r.i32()
                r.i32()
                r.skip(8)
            else:
                raise ValueError(f"unknown node type {kind} at {name!r}")
            for _ in range(children):
                node(world)
        node(IDENT)
    return out
