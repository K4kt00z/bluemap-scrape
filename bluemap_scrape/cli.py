"""Command line interface: ``python -m bluemap_scrape decode TILE.prbm ...``."""

from __future__ import annotations

import argparse
import csv
import json
import os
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


def _cmd_find(args) -> int:
    from .finders import make_finder, scan_directory, texture_finder

    map_dir = args.map_dir
    textures_path = args.textures or os.path.join(map_dir, "textures.json")
    settings = args.settings or os.path.join(map_dir, "settings.json")
    if not os.path.isdir(os.path.join(map_dir, "tiles", "0")):
        print(f"error: {map_dir} has no tiles/0 directory (expected a downloaded map, "
              "e.g. bluemap-data/maps/overworld)", file=sys.stderr)
        return 2
    if not os.path.exists(textures_path):
        print(f"error: {textures_path} not found (use --textures)", file=sys.stderr)
        return 2
    textures = load_textures(textures_path)
    if args.texture:
        finders = {"blocks": texture_finder(textures, args.texture)}
    else:
        finders = {name: make_finder(name, textures) for name in args.what}
    if args.out and len(finders) > 1:
        print("error: --out needs a single kind (e.g. --what containers)", file=sys.stderr)
        return 2
    grid = load_hires_grid(settings) if os.path.exists(settings) else HiresGrid()
    scan_directory(map_dir, list(finders.values()), grid, workers=args.workers)

    errors = 0
    for name, finder in finders.items():
        out = args.out or os.path.join(map_dir, f"{name}.csv")
        finder.write_csv(out)
        print(f"{name}: {len(finder.found)} found in {finder.tiles_scanned} tiles -> {out}")
        for kind, n in finder.counts().items():
            print(f"  {n:7d}  {kind}")
        for err in finder.errors[:10]:
            print(f"  error: {err}", file=sys.stderr)
        errors += len(finder.errors)
    return 1 if errors else 0


def _cmd_path(args) -> int:
    grid = load_hires_grid(args.settings) if args.settings else HiresGrid()
    tx, tz = grid.tile_of_block(args.x, args.z)
    print(f"tiles/0/{path_from_coords(tx, tz)}.prbm  (tile {tx},{tz})")
    return 0


def _cmd_download(args) -> int:
    from .scraper import BBox, FetchError, Fetcher, MapScraper, fetch_webapp

    fetcher = Fetcher(timeout=args.timeout, retries=args.retries, delay=args.delay)
    try:
        webapp = fetch_webapp(args.url, fetcher)
    except FetchError as e:
        print(f"error: cannot read the webapp settings: {e}", file=sys.stderr)
        return 2

    if args.all:
        maps = webapp.maps
    elif args.map:
        maps = args.map
    else:
        print("Maps on this BlueMap (pick with --map ID, or --all):")
        for m in webapp.maps:
            print(f"  {m}")
        return 0

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "settings.json"), "w", encoding="utf-8") as f:
        json.dump(webapp.settings, f, indent=2)

    bbox = BBox(*args.bbox) if args.bbox else None
    if bbox and (bbox.min_x > bbox.max_x or bbox.min_z > bbox.max_z):
        print("error: --bbox wants MIN_X MIN_Z MAX_X MAX_Z", file=sys.stderr)
        return 2

    failed = 0
    for map_id in maps:
        if map_id not in webapp.maps:
            print(f"warning: {map_id!r} is not in the webapp's map list, trying anyway", file=sys.stderr)
        scraper = MapScraper(
            webapp, map_id, args.out, fetcher,
            workers=args.workers, hires=not args.no_hires, bbox=bbox,
            max_hires=args.max_hires, probe_empty=args.probe_empty, refresh=args.refresh,
            find=[n for n, off in (("spawners", args.no_spawners), ("containers", args.no_containers)) if not off],
        )
        try:
            stats = scraper.run()
        except FetchError as e:
            print(f"error: [{map_id}] {e}", file=sys.stderr)
            failed += 1
            continue
        print(
            f"[{map_id}] lowres {stats.lowres_found} tiles, hires {stats.hires_found} tiles "
            f"({stats.hires_missing} empty), {stats.skipped_existing} already on disk, "
            f"{len(stats.failed)} failed -> {scraper.out}"
        )
        for name, count in stats.found.items():
            print(f"[{map_id}] {count} {name} -> {scraper.found_paths[name]}")
        for msg in stats.failed[:10]:
            print(f"  failed: {msg}", file=sys.stderr)
        if stats.failed:
            failed += 1
    print(f"{fetcher.requests} requests, {fetcher.bytes / 1e6:.1f} MB downloaded")
    return 1 if failed else 0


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

    dl = sub.add_parser("download", help="download all tiles of a map from a BlueMap website")
    dl.add_argument("url", help="the BlueMap web page, e.g. https://example.org/bluemap/")
    dl.add_argument("--map", action="append", help="map id to download (repeatable); omit to list maps")
    dl.add_argument("--all", action="store_true", help="download every map")
    dl.add_argument("-o", "--out", default="bluemap-data", help="output directory (default: bluemap-data)")
    dl.add_argument("--workers", type=int, default=8, help="parallel requests (default: 8)")
    dl.add_argument("--delay", type=float, default=0.0, help="minimum seconds between requests")
    dl.add_argument("--timeout", type=float, default=30)
    dl.add_argument("--retries", type=int, default=3)
    dl.add_argument("--bbox", nargs=4, type=int, metavar=("MIN_X", "MIN_Z", "MAX_X", "MAX_Z"),
                    help="only tiles overlapping this block area")
    dl.add_argument("--no-hires", action="store_true", help="only download lowres tiles")
    dl.add_argument("--max-hires", type=int, help="stop after this many hires tiles (closest to start first)")
    dl.add_argument("--probe-empty", action="store_true",
                    help="also request hires tiles where lowres shows nothing visible")
    dl.add_argument("--refresh", action="store_true", help="re-download tiles already on disk")
    dl.add_argument("--no-spawners", action="store_true",
                    help="don't write maps/<map>/spawners.csv")
    dl.add_argument("--no-containers", action="store_true",
                    help="don't write maps/<map>/containers.csv")
    dl.set_defaults(func=_cmd_download)

    from .finders import FINDERS

    def add_find(name, help, what):
        f = sub.add_parser(name, help=help)
        f.add_argument("map_dir", help="a downloaded map, e.g. bluemap-data/maps/overworld")
        if what is None:
            f.add_argument("--what", nargs="+", choices=sorted(FINDERS), default=sorted(FINDERS),
                           help="what to look for (default: all)")
        f.add_argument("-o", "--out", help="CSV file to write (default: <map_dir>/<what>.csv)")
        f.add_argument("--textures", help="textures.json (default: <map_dir>/textures.json)")
        f.add_argument("--settings", help="settings.json (default: <map_dir>/settings.json)")
        f.add_argument("--texture", help="find other blocks instead: texture regex, e.g. 'diamond_ore$'")
        f.add_argument("--workers", type=int, default=4)
        f.set_defaults(func=_cmd_find, **({"what": what} if what else {}))

    add_find("find", "list spawners and containers in a downloaded map", None)
    add_find("spawners", "list spawners in a downloaded map (same as find --what spawners)", ["spawners"])
    add_find("containers", "list chests and other containers (same as find --what containers)",
             ["containers"])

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
