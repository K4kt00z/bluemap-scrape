"""Test helper: a Python port of BlueMap's PRBMWriter.java, used to build fixture tiles."""

from __future__ import annotations

import io
import math
import struct


def _cross(p):
    ax, ay, az = (p[3] - p[0], p[4] - p[1], p[5] - p[2])
    bx, by, bz = (p[6] - p[0], p[7] - p[1], p[8] - p[2])
    n = (ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx)
    length = math.sqrt(sum(c * c for c in n))
    return tuple(c / length for c in n)


class TriangleModel:
    """Minimal stand-in for ArrayTileModel: per-triangle data."""

    def __init__(self):
        self.positions = []  # 9 floats per triangle
        self.colors = []  # 3 floats per triangle
        self.uvs = []  # 6 floats per triangle
        self.ao = []  # 3 floats per triangle
        self.blocklight = []  # 1 int per triangle
        self.sunlight = []  # 1 int per triangle
        self.materials = []  # 1 int per triangle

    def add_triangle(self, p, material, sunlight=15, blocklight=0, color=(1, 1, 1)):
        self.positions.append(tuple(float(v) for v in p))
        self.colors.append(color)
        self.uvs.append((0, 0, 1, 0, 1, 1))
        self.ao.append((1, 1, 1))
        self.blocklight.append(blocklight)
        self.sunlight.append(sunlight)
        self.materials.append(material)

    def add_quad(self, c0, c1, c2, c3, material, **kw):
        """Same split as BlueMap's ResourceModelRenderer: (c0,c1,c2) + (c0,c2,c3)."""
        self.add_triangle((*c0, *c1, *c2), material, **kw)
        self.add_triangle((*c0, *c2, *c3), material, **kw)

    def add_cube_face(self, x, y, z, direction, material, inward=False, **kw):
        """A full block face of block (x, y, z), wound so its normal points outward
        (or inward, like the inner faces of double-sided models such as spawners)."""
        x0, y0, z0, x1, y1, z1 = x, y, z, x + 1, y + 1, z + 1
        quads = {
            "up": ((x0, y1, z0), (x0, y1, z1), (x1, y1, z1), (x1, y1, z0)),
            "down": ((x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1)),
            "north": ((x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0)),
            "south": ((x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)),
            "west": ((x0, y0, z0), (x0, y0, z1), (x0, y1, z1), (x0, y1, z0)),
            "east": ((x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)),
        }
        c0, c1, c2, c3 = quads[direction]
        if inward:
            c1, c3 = c3, c1
        self.add_quad(c0, c1, c2, c3, material, **kw)

    @property
    def size(self):
        return len(self.positions)


def write(model: TriangleModel) -> bytes:
    out = io.BytesIO()

    def pad():
        out.write(b"\x00" * (-out.tell() & 3))

    def name(s, flags):
        out.write(s.encode("ascii") + b"\x00")
        out.write(bytes([flags]))
        pad()

    out.write(bytes([1, 0b00000111]))
    out.write((model.size * 3).to_bytes(3, "little"))
    out.write((0).to_bytes(3, "little"))

    name("position", 0 | 0 | (2 << 4) | 1)
    for p in model.positions:
        out.write(struct.pack("<9f", *p))

    name("normal", 0 | (1 << 6) | (2 << 4) | 3)
    for p in model.positions:
        n = _cross(p)
        out.write(bytes((int(c * 0x80 - 0.5) & 0xFF) for c in n) * 3)

    name("color", 0 | (1 << 6) | (2 << 4) | 7)
    for c in model.colors:
        out.write(bytes(int(v * 0xFF) & 0xFF for v in c) * 3)

    name("uv", 0 | 0 | (1 << 4) | 1)
    for uv in model.uvs:
        out.write(struct.pack("<6f", *uv))

    name("ao", 0 | (1 << 6) | 0 | 7)
    for ao in model.ao:
        out.write(bytes(int(v * 0xFF) & 0xFF for v in ao))

    name("blocklight", 0 | 0 | 0 | 3)
    for bl in model.blocklight:
        out.write(bytes([bl & 0xFF]) * 3)

    name("sunlight", 0 | 0 | 0 | 3)
    for sl in model.sunlight:
        out.write(bytes([sl & 0xFF]) * 3)

    pad()
    if model.size:
        mats = model.materials
        group_start = 0
        out.write(struct.pack("<ii", mats[0], 0))
        for i in range(1, len(mats)):
            if mats[i] != mats[i - 1]:
                out.write(struct.pack("<i", (i - group_start) * 3))
                group_start = i
                out.write(struct.pack("<ii", mats[i], group_start * 3))
        out.write(struct.pack("<i", (len(mats) - group_start) * 3))
    out.write(struct.pack("<i", -1))
    return out.getvalue()
