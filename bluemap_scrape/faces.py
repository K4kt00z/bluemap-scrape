"""Turn decoded PRBM geometry into block faces with world positions and textures.

BlueMap emits every block-model face as a quad of two triangles,
``(c0, c1, c2)`` and ``(c0, c2, c3)``, all with the same texture, light and normal.
This module pairs them back into faces and works out which block each face belongs
to: a face's normal points away from the block that owns it, so stepping a tiny bit
from the face centre against the normal lands inside that block.

Positions in a tile are relative to its origin (see ``HiresGrid.tile_origin``);
Y is absolute.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Collection, Iterator, Sequence

from .prbm import PRBMTile

__all__ = ["Face", "DIRECTIONS", "iter_faces"]

_EPSILON = 1e-3

# Axis-aligned direction names for normals.
DIRECTIONS = {
    (0, 1, 0): "up",
    (0, -1, 0): "down",
    (0, 0, -1): "north",
    (0, 0, 1): "south",
    (-1, 0, 0): "west",
    (1, 0, 0): "east",
}


@dataclass
class Face:
    block_x: int
    block_y: int
    block_z: int
    texture: str  # e.g. "minecraft:block/diamond_ore"
    material: int  # index into textures.json
    direction: str  # up/down/north/south/east/west, or "other" for angled faces
    normal: tuple[float, float, float]
    center: tuple[float, float, float]  # world coordinates
    sunlight: int  # 0-15
    blocklight: int  # 0-15
    color: tuple[float, float, float]  # biome/tint colour, 0-1
    triangles: int  # 2 for a normal quad, 1 for a lone triangle

    @property
    def block(self) -> tuple[int, int, int]:
        return self.block_x, self.block_y, self.block_z


def _direction(normal: tuple[float, float, float]) -> str:
    rounded = tuple(round(c) for c in normal)
    if abs(sum(abs(c) for c in normal) - 1.0) < 0.05:
        return DIRECTIONS.get(rounded, "other")
    return "other"


def _cross_normal(p0, p1, p2) -> tuple[float, float, float]:
    ax, ay, az = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
    bx, by, bz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
    nx, ny, nz = ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx
    length = math.sqrt(nx * nx + ny * ny + nz * nz)
    if length == 0:
        return (0.0, 0.0, 0.0)
    return (nx / length, ny / length, nz / length)


def iter_faces(
    tile: PRBMTile,
    origin: tuple[int, int] = (0, 0),
    textures: Sequence[str] | None = None,
    materials: Collection[int] | None = None,
) -> Iterator[Face]:
    """Yield the faces of a decoded tile.

    ``origin`` is the world (x, z) of the tile (``HiresGrid.tile_origin``); with the
    default ``(0, 0)`` block coordinates are tile-local. ``textures`` maps material
    indices to names (``load_textures``); without it textures are named ``"#<index>"``.
    ``materials`` limits the output to these material indices, skipping all other
    geometry (much faster when looking for specific blocks).
    """
    if tile.indices is not None:
        raise NotImplementedError("indexed PRBM geometry is not produced by BlueMap")

    attrs = tile.attributes
    pos = attrs["position"].raw
    sun = attrs["sunlight"].raw if "sunlight" in attrs else None
    blk = attrs["blocklight"].raw if "blocklight" in attrs else None
    col = attrs["color"].raw if "color" in attrs else None
    ox, oz = origin

    def point(v: int) -> tuple[float, float, float]:
        i = v * 3
        return (pos[i] + ox, pos[i + 1], pos[i + 2] + oz)

    total = tile.vertex_count // 3
    if materials is None:
        ranges = [(0, total)]
    else:
        ranges = [
            (g.start // 3, min((g.start + g.count) // 3, total))
            for g in tile.groups
            if g.material in materials
        ]
    for first, tri_count in ranges:
        yield from _faces_in_range(tile, first, tri_count, point, textures, sun, blk, col)


def _faces_in_range(tile, first, tri_count, point, textures, sun, blk, col) -> Iterator[Face]:
    t = first
    while t < tri_count:
        v0 = t * 3
        a, b, c = point(v0), point(v0 + 1), point(v0 + 2)
        corners = [a, b, c]
        triangles = 1
        material = tile.material_of_vertex(v0)

        # Pair (c0, c1, c2) with (c0, c2, c3) into one quad.
        if t + 1 < tri_count:
            v1 = v0 + 3
            if (
                point(v1) == a
                and point(v1 + 1) == c
                and tile.material_of_vertex(v1) == material
            ):
                corners.append(point(v1 + 2))
                triangles = 2

        normal = _cross_normal(a, b, c)
        n = len(corners)
        center = (
            sum(p[0] for p in corners) / n,
            sum(p[1] for p in corners) / n,
            sum(p[2] for p in corners) / n,
        )
        inside = (
            center[0] - normal[0] * _EPSILON,
            center[1] - normal[1] * _EPSILON,
            center[2] - normal[2] * _EPSILON,
        )

        if textures is not None and 0 <= material < len(textures):
            texture = textures[material]
        else:
            texture = f"#{material}"

        yield Face(
            block_x=math.floor(inside[0]),
            block_y=math.floor(inside[1]),
            block_z=math.floor(inside[2]),
            texture=texture,
            material=material,
            direction=_direction(normal),
            normal=normal,
            center=center,
            sunlight=sun[v0] if sun is not None else -1,
            blocklight=blk[v0] if blk is not None else -1,
            color=(col[v0 * 3] / 255, col[v0 * 3 + 1] / 255, col[v0 * 3 + 2] / 255)
            if col is not None
            else (1.0, 1.0, 1.0),
            triangles=triangles,
        )
        t += triangles
