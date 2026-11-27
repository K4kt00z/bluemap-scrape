"""Command line interface: ``python -m bluemap_scrape decode TILE.prbm ...``."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter
from typing import Iterable

from .faces import Face, iter_faces
from .prbm import load
from .tiles import HiresGrid, coords_from_path, load_hires_grid, load_textures, path_from_coords

_FIELDS = [
    "block_x", "block_y", "block_z", "texture", "direction",
    "sunlight", "blocklight", "center_x", "center_y", "center_z",
]


def _row(face: Face, tile: str) -> dict:
    return {
        "tile": tile,
        "block_x": face.block_x,
        "block_y": face.block_y,
        "block_z": face.block_z,
        "texture": face.texture,
        "direction": face.direction,
        "sunlight": face.sunlight,
        "blocklight": face.blocklight,
        "center_x": round(face.center[0], 4),
        "center_y": round(face.center[1], 4),
        "center_z": round(face.center[2], 4),
    }


def _filter(faces: Iterable[Face], args) -> Iterable[Face]:
    texture_re = re.compile(args.texture) if args.texture else None
    exclude_re = re.compile(args.exclude_texture) if args.exclude_texture else None
    for f in faces:
        if args.min_y is not None and f.block_y < args.min_y:
            continue
        if args.max_y is not None and f.block_y > args.max_y:
            continue
        if args.max_sunlight is not None and f.sunlight > args.max_sunlight:
            continue
        if args.min_blocklight is not None and f.blocklight < args.min_blocklight:
            continue
        if texture_re and not texture_re.search(f.texture):
            continue
        if exclude_re and exclude_re.search(f.texture):
            continue
        yield f


def _blocks(faces: Iterable[Face]) -> Iterable[Face]:
    """One entry per (block, texture), keeping the brightest face."""
    best: dict[tuple, Face] = {}
    for f in faces:
        key = (f.block, f.texture)
        cur = best.get(key)
        if cur is None or (f.sunlight, f.blocklight) > (cur.sunlight, cur.blocklight):
            best[key] = f
    return best.values()


def _cmd_decode(args) -> int:
    textures = load_textures(args.textures) if args.textures else None
    grid = load_hires_grid(args.settings) if args.settings else HiresGrid()
    if args.settings is None and not args.local:
        print("note: no --settings given, assuming default hires grid "
              "(tileSize 32x32, translate 2,2)", file=sys.stderr)

    out = sys.stdout
    writer = None
    counts: Counter = Counter()
    total = 0
    if args.format == "csv":
        writer = csv.DictWriter(out, fieldnames=["tile"] + _FIELDS, lineterminator="\n")
        writer.writeheader()

    for path in args.tiles:
        if args.local:
            origin = (0, 0)
        elif args.tile is not None and len(args.tiles) == 1:
            origin = grid.tile_origin(*args.tile)
        else:
            try:
                origin = grid.tile_origin(*coords_from_path(path))
            except ValueError:
                print(f"error: cannot get tile coordinates from {path!r}; "
                      "use --tile X Z or --local", file=sys.stderr)
                return 2
        faces = _filter(iter_faces(load(path), origin, textures), args)
        if args.unique_blocks:
            faces = _blocks(faces)
        for f in faces:
            total += 1
            if args.format == "summary":
                counts[f.texture] += 1
            elif args.format == "csv":
                writer.writerow(_row(f, path))
            else:
                out.write(json.dumps(_row(f, path)) + "\n")

    if args.format == "summary":
        unit = "blocks" if args.unique_blocks else "faces"
        out.write(f"{total} {unit}\n")
        for texture, n in counts.most_common(args.top):
            out.write(f"{n:8d}  {texture}\n")
    return 0


def _cmd_info(args) -> int:
    tile = load(args.tile)
    print(f"version       {tile.version}")
    print(f"vertices      {tile.vertex_count}")
    print(f"triangles     {tile.triangle_count}")
    print(f"indexed       {tile.indices is not None}")
    for a in tile.attributes.values():
        kind = "int" if a.is_integer_type else "float"
        norm = ", normalized" if a.normalized else ""
        print(f"attribute     {a.name}: {a.cardinality} x {a.raw.typecode} ({kind}{norm})")
    print(f"groups        {len(tile.groups)}")
    textures = load_textures(args.textures) if args.textures else None
    for g in tile.groups[: args.groups]:
        name = textures[g.material] if textures and 0 <= g.material < len(textures) else f"#{g.material}"
        print(f"  {g.start:8d} +{g.count:<7d} {name}")
    return 0


def _cmd_path(args) -> int:
    grid = load_hires_grid(args.settings) if args.settings else HiresGrid()
    tx, tz = grid.tile_of_block(args.x, args.z)
    print(f"tiles/0/{path_from_coords(tx, tz)}.prbm  (tile {tx},{tz})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bluemap-scrape", description="Decode BlueMap hires (.prbm) tiles.")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("decode", help="list block faces in one or more tiles")
    d.add_argument("tiles", nargs="+", help=".prbm or .prbm.gz files (path must contain the tile coords)")
    d.add_argument("--textures", help="the map's textures.json (for texture names)")
    d.add_argument("--settings", help="the map's settings.json (for the hires tile grid)")
    d.add_argument("--tile", nargs=2, type=int, metavar=("X", "Z"), help="tile coordinates, if not in the file name")
    d.add_argument("--local", action="store_true", help="output tile-local coordinates")
    d.add_argument("--format", choices=["csv", "jsonl", "summary"], default="csv")
    d.add_argument("--unique-blocks", action="store_true", help="one row per block+texture instead of per face")
    d.add_argument("--texture", help="only textures matching this regex (e.g. '_ore$')")
    d.add_argument("--exclude-texture", help="drop textures matching this regex")
    d.add_argument("--min-y", type=int)
    d.add_argument("--max-y", type=int)
    d.add_argument("--max-sunlight", type=int, help="e.g. 0 for faces with no sky light (enclosed spaces)")
    d.add_argument("--min-blocklight", type=int, help="e.g. 1 for faces lit by torches/lava")
    d.add_argument("--top", type=int, default=50, help="rows in summary output")
    d.set_defaults(func=_cmd_decode)

    i = sub.add_parser("info", help="show the structure of a tile")
    i.add_argument("tile")
    i.add_argument("--textures")
    i.add_argument("--groups", type=int, default=20, help="number of material groups to list")
    i.set_defaults(func=_cmd_info)

    t = sub.add_parser("path", help="tile path for a world block position")
    t.add_argument("x", type=int)
    t.add_argument("z", type=int)
    t.add_argument("--settings")
    t.set_defaults(func=_cmd_path)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
