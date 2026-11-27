"""Find specific blocks (spawners, containers, or anything by texture) in hires tiles.

Blocks are recognised by the textures of their faces. Each found block gets one row with its
position, a type, and sometimes a detail (e.g. a shulker box's colour). The tiles hold geometry
only: block-entity data such as a chest's contents or a spawner's mob is never available.

Not every block makes it into the tiles. Faces touching opaque blocks are culled, and BlueMap's
cave removal drops unlit faces below ``remove-caves-below-y`` (overworld default 55). Spawners
survive culling (their inner faces have no cull face) but not cave removal.
"""

from __future__ import annotations

import csv
import math
import os
import re
import threading
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

from .faces import Face, iter_faces
from .prbm import PRBMError, decode, peek_materials
from .tiles import HiresGrid, coords_from_path

__all__ = [
    "BlockFinder", "BlockKind", "CONTAINERS", "FINDERS", "FoundBlock", "SPAWNERS",
    "assign_blocks", "make_finder", "scan_directory", "texture_finder",
]

FIELDS = ["x", "y", "z", "type", "detail", "sunlight", "blocklight", "tile"]

Pos = tuple[int, int, int]


@dataclass(frozen=True)
class BlockKind:
    """A kind of block, recognised by a texture regex.

    ``type`` is the reported type, or a function of the matching texture path. When a block's
    faces match several kinds, the highest ``priority`` wins (used where blocks share textures,
    e.g. furnace/dispenser/dropper sides). ``detail`` derives extra info from the block's faces.
    ``overhang`` is how far the model reaches into the block above (decorated pots), so those
    faces are merged back into the block below.
    """

    pattern: str
    type: str | Callable[[str], str]
    priority: int = 1
    detail: Callable[[Sequence[Face]], str] | None = None
    overhang: float = 0.0

    def type_of(self, texture: str) -> str:
        return self.type(texture) if callable(self.type) else self.type


# --------------------------------------------------------------------- kinds


def _name(texture: str) -> str:
    return texture.rsplit("/", 1)[-1]


def _trial_spawner(texture: str) -> str:
    return "trial_spawner_ominous" if "ominous" in texture else "trial_spawner"


SPAWNERS = [
    BlockKind(r"^minecraft:block/spawner$", "spawner"),
    BlockKind(r"^minecraft:block/trial_spawner_", _trial_spawner),
]

# Dye colours of shulker boxes, from BlueMap's blockColors.json. Dyed shulker boxes are all drawn
# with the white texture and tinted with these colours.
SHULKER_COLORS = {
    "white": (0xF9, 0xFF, 0xFE), "light_gray": (0x9D, 0x9D, 0x97), "gray": (0x47, 0x4F, 0x52),
    "black": (0x1D, 0x1D, 0x21), "brown": (0x83, 0x54, 0x32), "red": (0xB0, 0x2E, 0x26),
    "orange": (0xF9, 0x80, 0x1D), "yellow": (0xFE, 0xD8, 0x3D), "lime": (0x80, 0xC7, 0x1F),
    "green": (0x5E, 0x7C, 0x16), "cyan": (0x16, 0x9C, 0x9C), "light_blue": (0x3A, 0xB3, 0xDA),
    "blue": (0x3C, 0x44, 0xAA), "purple": (0x89, 0x32, 0xB8), "magenta": (0xC7, 0x4E, 0xBD),
    "pink": (0xF3, 0x8B, 0xAA),
}


def _shulker_color(faces: Sequence[Face]) -> str:
    textures = {_name(f.texture) for f in faces}
    if textures & {"shulker", "shulker_box"}:
        return "undyed"
    for t in textures:  # resource packs with per-colour textures
        m = re.fullmatch(r"(?:shulker_)?(\w+?)(?:_shulker_box)?", t)
        if m and m.group(1) in SHULKER_COLORS and m.group(1) != "white":
            return m.group(1)
    r, g, b = (sum(f.color[i] for f in faces) / len(faces) * 255 for i in range(3))
    return min(SHULKER_COLORS, key=lambda c: sum((a - b) ** 2 for a, b in zip(SHULKER_COLORS[c], (r, g, b))))


def _chest_detail(faces: Sequence[Face]) -> str:
    if any(re.search(r"_(left|right|double)$", f.texture) for f in faces):
        return "double"
    if any("christmas" in f.texture for f in faces):
        return "christmas"
    return ""


def _copper_chest(texture: str) -> str:
    m = re.search(r"entity/chest/copper(?:_(exposed|weathered|oxidized))?", texture)
    return f"{m.group(1)}_copper_chest" if m and m.group(1) else "copper_chest"


CONTAINERS = [
    BlockKind(r"^minecraft:entity/chest/trapped", "trapped_chest", detail=_chest_detail),
    BlockKind(r"^minecraft:entity/chest/ender", "ender_chest"),
    BlockKind(r"^minecraft:entity/chest/copper", _copper_chest, detail=_chest_detail),
    BlockKind(r"^minecraft:entity/chest/(normal|christmas)", "chest", detail=_chest_detail),
    BlockKind(r"^minecraft:block/barrel_", "barrel"),
    BlockKind(r"^minecraft:entity/shulker/shulker(_\w+)?$", "shulker_box", detail=_shulker_color),
    BlockKind(r"^minecraft:block/(\w+_)?shulker_box$", "shulker_box", detail=_shulker_color),
    BlockKind(r"^minecraft:block/hopper_", "hopper"),
    BlockKind(r"^minecraft:block/dispenser_front", "dispenser", priority=2),
    BlockKind(r"^minecraft:block/dropper_front", "dropper", priority=2),
    BlockKind(r"^minecraft:block/furnace_front", "furnace", priority=2),
    # Shared by furnaces, dispensers and droppers; only used when no front face is visible.
    BlockKind(r"^minecraft:block/furnace_(side|top)$", "furnace/dispenser/dropper"),
    BlockKind(r"^minecraft:block/blast_furnace_", "blast_furnace"),
    BlockKind(r"^minecraft:block/smoker_", "smoker"),
    BlockKind(r"^minecraft:block/brewing_stand", "brewing_stand"),
    BlockKind(r"^minecraft:block/crafter_", "crafter"),
    BlockKind(r"^minecraft:entity/decorated_pot/", "decorated_pot", overhang=0.25),
    BlockKind(r"^minecraft:block/chiseled_bookshelf_", "chiseled_bookshelf"),
]

FINDERS = {"spawners": SPAWNERS, "containers": CONTAINERS}


# ------------------------------------------------------------------- finding


@dataclass
class FoundBlock:
    x: int
    y: int
    z: int
    type: str
    detail: str
    sunlight: int  # brightest face
    blocklight: int
    tile: str

    def row(self) -> dict:
        return {f: getattr(self, f) for f in FIELDS}


def _other_side(face: Face) -> Pos:
    """The block on the side the face's normal points to."""
    return tuple(math.floor(c + n * 1e-3) for c, n in zip(face.center, face.normal))  # type: ignore


def assign_blocks(faces: Sequence[Face], group: Callable[[Face], object] | None = None) -> list[Pos]:
    """Decide which block each face belongs to.

    A face on a block boundary could belong to the block on either side of it. Normally the
    normal points away from the owner (``face.block``), but double-sided models such as
    spawners also have inward-facing copies of their faces. So each face goes to whichever of
    its two candidate blocks more faces of the same ``group`` (e.g. block kind) point at; a
    block of another kind next to it can't claim it. A tie keeps ``face.block``.
    """
    keys = [group(f) if group else None for f in faces]
    sides = [(f.block, _other_side(f)) for f in faces]
    score: dict[tuple, int] = {}
    for key, (inner, outer) in zip(keys, sides):
        score[(inner, key)] = score.get((inner, key), 0) + 1
        if outer != inner:
            score[(outer, key)] = score.get((outer, key), 0) + 1
    return [
        outer if score[(outer, key)] > score[(inner, key)] else inner
        for key, (inner, outer) in zip(keys, sides)
    ]


class BlockFinder:
    """Collects blocks of the given kinds, one entry per block position. Thread-safe."""

    def __init__(self, textures: Sequence[str], kinds: Sequence[BlockKind]):
        self.textures = list(textures)
        self.kinds = list(kinds)
        self.kind_of_material: dict[int, BlockKind] = {}
        compiled = [(k, re.compile(k.pattern)) for k in self.kinds]
        for i, texture in enumerate(self.textures):
            for kind, regex in compiled:
                if regex.search(texture):
                    self.kind_of_material[i] = kind
                    break
        self.materials = set(self.kind_of_material)
        self.found: dict[Pos, FoundBlock] = {}
        self.tiles_scanned = 0
        self.errors: list[str] = []
        self.tiles_seen: set[str] = set()
        self._lock = threading.Lock()

    def scan(self, data: bytes, origin: tuple[int, int], tile_name: str = "") -> list[FoundBlock]:
        """Scan one tile (raw or gzipped bytes). Returns the blocks found in it."""
        with self._lock:
            self.tiles_seen.add(_tile_key(tile_name))
        try:
            if not self.materials or not (peek_materials(data) & self.materials):
                with self._lock:
                    self.tiles_scanned += 1
                return []
            tile = decode(data)
        except (PRBMError, OSError, EOFError) as e:
            with self._lock:
                self.errors.append(f"{tile_name}: {e}")
            return []

        faces = list(iter_faces(tile, origin, self.textures, materials=self.materials))
        blocks = self._classify(faces, tile_name)
        with self._lock:
            self.tiles_scanned += 1
            for block in blocks:
                self.found.setdefault((block.x, block.y, block.z), block)
        return blocks

    def _classify(self, faces: list[Face], tile_name: str) -> list[FoundBlock]:
        by_block: dict[Pos, list[Face]] = {}
        kind_of = self.kind_of_material
        for face, pos in zip(faces, assign_blocks(faces, lambda f: id(kind_of[f.material]))):
            by_block.setdefault(pos, []).append(face)

        def best_kind(fs: Sequence[Face]) -> BlockKind:
            return max((self.kind_of_material[f.material] for f in fs), key=lambda k: k.priority)

        # Models that reach into the block above (decorated pots): merge the overhanging faces.
        for pos in sorted(by_block, key=lambda p: -p[1]):
            fs = by_block.get(pos)
            below = (pos[0], pos[1] - 1, pos[2])
            if not fs or below not in by_block:
                continue
            kind = best_kind(fs)
            if kind.overhang and best_kind(by_block[below]) is kind and all(
                f.center[1] - pos[1] <= kind.overhang + 1e-6 for f in fs
            ):
                by_block[below].extend(by_block.pop(pos))

        result = []
        for pos, fs in by_block.items():
            kind = best_kind(fs)
            own = [f for f in fs if self.kind_of_material[f.material] is kind]
            result.append(FoundBlock(
                *pos,
                type=kind.type_of(own[0].texture),
                detail=kind.detail(own) if kind.detail else "",
                sunlight=max(f.sunlight for f in fs),
                blocklight=max(f.blocklight for f in fs),
                tile=tile_name,
            ))
        return result

    def sorted(self) -> list[FoundBlock]:
        return [self.found[k] for k in sorted(self.found, key=lambda p: (p[0], p[2], p[1]))]

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for block in self.found.values():
            counts[block.type] = counts.get(block.type, 0) + 1
        return dict(sorted(counts.items()))

    def write_csv(self, path: str, keep_from_existing: bool = False) -> None:
        """Write the found blocks as CSV.

        With ``keep_from_existing``, rows of an existing file at ``path`` are kept for tiles
        this finder didn't scan, so separate runs (e.g. different ``--bbox`` areas) add up.
        """
        if keep_from_existing and os.path.exists(path):
            with open(path, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    try:
                        if _tile_key(row["tile"]) in self.tiles_seen:
                            continue
                        block = FoundBlock(
                            int(row["x"]), int(row["y"]), int(row["z"]), row["type"],
                            row.get("detail") or "", int(row["sunlight"]), int(row["blocklight"]),
                            row["tile"],
                        )
                    except (KeyError, ValueError):
                        continue
                    self.found.setdefault((block.x, block.y, block.z), block)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".part"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
            writer.writeheader()
            for block in self.sorted():
                writer.writerow(block.row())
        os.replace(tmp, path)


def _tile_key(name: str) -> str:
    return name[:-3] if name.endswith(".gz") else name


def make_finder(name: str, textures: Sequence[str]) -> BlockFinder:
    """A finder for one of ``FINDERS`` ("spawners", "containers")."""
    return BlockFinder(textures, FINDERS[name])


def texture_finder(textures: Sequence[str], pattern: str) -> BlockFinder:
    """A finder for any texture regex; the type is the texture's file name."""
    return BlockFinder(textures, [BlockKind(pattern, _name)])


def _hires_files(map_dir: str) -> Iterable[str]:
    root = os.path.join(map_dir, "tiles", "0")
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            if name.endswith((".prbm", ".prbm.gz")):
                yield os.path.join(dirpath, name)


def scan_directory(
    map_dir: str, finders: Sequence[BlockFinder], grid: HiresGrid, workers: int = 4
) -> None:
    """Scan every hires tile of a downloaded map (``<out>/maps/<map>``) with each finder."""
    from concurrent.futures import ThreadPoolExecutor

    root = os.path.join(map_dir, "tiles", "0")

    def work(path: str) -> None:
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        with open(path, "rb") as f:
            data = f.read()
        origin = grid.tile_origin(*coords_from_path(rel))
        for finder in finders:
            finder.scan(data, origin, "tiles/0/" + rel)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for _ in pool.map(work, _hires_files(map_dir)):
            pass
