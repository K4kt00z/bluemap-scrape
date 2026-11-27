"""Tile addressing for BlueMap maps (paths, grids and world coordinates)."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

__all__ = [
    "HiresGrid",
    "coords_from_path",
    "load_hires_grid",
    "load_textures",
    "path_from_coords",
]


def _split_number(num: int) -> str:
    # Mirrors splitNumberToPath() in the webapp: -123 -> "-1/2/3/"
    prefix = "-" if num < 0 else ""
    return prefix + "".join(c + "/" for c in str(abs(num)))


def path_from_coords(x: int, z: int) -> str:
    """Tile path without extension, e.g. ``(-26, 12) -> "x-2/6/z1/2"``."""
    return ("x" + _split_number(x) + "z" + _split_number(z))[:-1]


_PATH_RE = re.compile(r"(?:^|/)x(-?(?:\d/)*\d)/z(-?(?:\d/)*\d)(?:\.prbm|\.png)?(?:\.gz)?$")


def coords_from_path(path: str) -> tuple[int, int]:
    """Parse tile coordinates from a tile path or URL, e.g. ``".../x-2/6/z1/2.prbm" -> (-26, 12)``.

    Also accepts flattened file names where ``/`` became ``_``, such as ``x-2_6_z1_2.prbm``.
    """
    normalized = path.split("?", 1)[0].replace("\\", "/").replace("_", "/")
    m = _PATH_RE.search(normalized)
    if not m:
        raise ValueError(f"cannot parse tile coordinates from {path!r}")
    return int(m.group(1).replace("/", "")), int(m.group(2).replace("/", ""))


@dataclass(frozen=True)
class HiresGrid:
    """The hires tile grid from a map's ``settings.json`` (``hires`` section)."""

    tile_size_x: int = 32
    tile_size_z: int = 32
    translate_x: int = 2
    translate_z: int = 2

    def tile_origin(self, tile_x: int, tile_z: int) -> tuple[int, int]:
        """World block coordinates (x, z) that a tile's local positions are relative to."""
        return (
            tile_x * self.tile_size_x + self.translate_x,
            tile_z * self.tile_size_z + self.translate_z,
        )

    def tile_of_block(self, x: float, z: float) -> tuple[int, int]:
        """Tile coordinates that contain world block (x, z)."""
        return (
            math.floor((x - self.translate_x) / self.tile_size_x),
            math.floor((z - self.translate_z) / self.tile_size_z),
        )


def _vec2(value) -> tuple[int, int]:
    if isinstance(value, dict):
        return int(value["x"]), int(value.get("y", value.get("z")))
    return int(value[0]), int(value[1])


def load_hires_grid(settings_path: str) -> HiresGrid:
    """Read the hires grid from a map's ``settings.json``."""
    with open(settings_path, encoding="utf-8") as f:
        hires = json.load(f)["hires"]
    size = _vec2(hires["tileSize"])
    translate = _vec2(hires.get("translate", (0, 0)))
    return HiresGrid(size[0], size[1], translate[0], translate[1])


def load_textures(textures_path: str) -> list[str]:
    """Read a map's ``textures.json`` and return resource paths by material index."""
    with open(textures_path, encoding="utf-8") as f:
        textures = json.load(f)
    return [(t or {}).get("resourcePath", "bluemap:missing") for t in textures]
