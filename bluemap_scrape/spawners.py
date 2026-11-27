"""Find spawners (and other blocks, by texture) in hires tiles.

Spawners are recognised by their textures: ``minecraft:block/spawner`` for monster spawners,
``minecraft:block/trial_spawner_*`` for trial spawners. Both models also have inward-facing
faces with no cull face, so a spawner shows up even when it is completely buried, unless
BlueMap's cave removal dropped it (no light, below ``remove-caves-below-y``).

The mob type is stored in the spawner's block entity data, which BlueMap doesn't put into tiles,
so it can't be recovered.
"""

from __future__ import annotations

import csv
import math
import os
import re
import threading
from dataclasses import dataclass
from typing import Iterable, Sequence

from .faces import Face, iter_faces
from .prbm import PRBMError, decode, peek_materials
from .tiles import HiresGrid, coords_from_path

__all__ = ["SPAWNER_TEXTURES", "FoundBlock", "BlockFinder", "spawner_finder", "scan_directory"]

SPAWNER_TEXTURES = r"^minecraft:block/(spawner|trial_spawner_.*)$"

FIELDS = ["x", "y", "z", "type", "sunlight", "blocklight", "tile"]


def _block_type(texture: str) -> str:
    name = texture.rsplit("/", 1)[-1]
    if name.startswith("trial_spawner"):
        return "trial_spawner_ominous" if "ominous" in name else "trial_spawner"
    return name


@dataclass
class FoundBlock:
    x: int
    y: int
    z: int
    type: str
    sunlight: int  # brightest face
    blocklight: int
    tile: str

    def row(self) -> dict:
        return {f: getattr(self, f) for f in FIELDS}


class BlockFinder:
    """Collects blocks whose textures match a pattern, one entry per block position. Thread-safe."""

    def __init__(self, textures: Sequence[str], pattern: str = SPAWNER_TEXTURES):
        regex = re.compile(pattern)
        self.textures = list(textures)
        self.materials = {i for i, t in enumerate(self.textures) if regex.search(t)}
        self.found: dict[tuple[int, int, int], FoundBlock] = {}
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
        blocks: dict[tuple[int, int, int], FoundBlock] = {}
        for face, pos in zip(faces, assign_blocks(faces)):
            cur = blocks.get(pos)
            if cur is None:
                blocks[pos] = FoundBlock(*pos, _block_type(face.texture), face.sunlight, face.blocklight, tile_name)
            else:
                cur.sunlight = max(cur.sunlight, face.sunlight)
                cur.blocklight = max(cur.blocklight, face.blocklight)
        with self._lock:
            self.tiles_scanned += 1
            for pos, block in blocks.items():
                self.found.setdefault(pos, block)
        return list(blocks.values())

    def sorted(self) -> list[FoundBlock]:
        return [self.found[k] for k in sorted(self.found, key=lambda p: (p[0], p[2], p[1]))]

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
                        block = FoundBlock(int(row["x"]), int(row["y"]), int(row["z"]), row["type"],
                                           int(row["sunlight"]), int(row["blocklight"]), row["tile"])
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


def _other_side(face: Face) -> tuple[int, int, int]:
    """The block on the side the face's normal points to."""
    return tuple(
        math.floor(c + n * 1e-3) for c, n in zip(face.center, face.normal)
    )  # type: ignore[return-value]


def assign_blocks(faces: Sequence[Face]) -> list[tuple[int, int, int]]:
    """Decide which block each face belongs to.

    A face on a block boundary could belong to the block on either side of it. Normally the
    normal points away from the owner (``face.block``), but double-sided models such as
    spawners also have inward-facing copies of their faces. So each face goes to whichever of
    its two candidate blocks more faces point at. A tie keeps ``face.block``.
    """
    sides = [(f.block, _other_side(f)) for f in faces]
    score: dict[tuple[int, int, int], int] = {}
    for inner, outer in sides:
        score[inner] = score.get(inner, 0) + 1
        if outer != inner:
            score[outer] = score.get(outer, 0) + 1
    return [outer if score[outer] > score[inner] else inner for inner, outer in sides]


def _tile_key(name: str) -> str:
    return name[:-3] if name.endswith(".gz") else name


def spawner_finder(textures: Sequence[str]) -> BlockFinder:
    return BlockFinder(textures, SPAWNER_TEXTURES)


def _hires_files(map_dir: str) -> Iterable[str]:
    root = os.path.join(map_dir, "tiles", "0")
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            if name.endswith((".prbm", ".prbm.gz")):
                yield os.path.join(dirpath, name)


def scan_directory(map_dir: str, finder: BlockFinder, grid: HiresGrid, workers: int = 4) -> BlockFinder:
    """Scan every hires tile of a downloaded map (``<out>/maps/<map>``)."""
    from concurrent.futures import ThreadPoolExecutor

    root = os.path.join(map_dir, "tiles", "0")

    def work(path: str) -> None:
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        with open(path, "rb") as f:
            data = f.read()
        finder.scan(data, grid.tile_origin(*coords_from_path(rel)), "tiles/0/" + rel)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for _ in pool.map(work, _hires_files(map_dir)):
            pass
    return finder
