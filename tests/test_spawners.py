import csv
import gzip
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from prbm_writer import TriangleModel, write  # noqa: E402
from test_scraper import FakeBlueMap, build_map, no_proxy  # noqa: E402,F401

from bluemap_scrape import HiresGrid, decode, iter_faces, path_from_coords  # noqa: E402
from bluemap_scrape.cli import main  # noqa: E402
from bluemap_scrape.prbm import peek_materials  # noqa: E402
from bluemap_scrape.scraper import BBox, Fetcher, MapScraper, fetch_webapp  # noqa: E402
from bluemap_scrape.finders import SPAWNERS, BlockFinder, assign_blocks, make_finder  # noqa: E402

TEXTURES = [
    "bluemap:missing",
    "minecraft:block/stone",
    "minecraft:block/spawner",
    "minecraft:block/trial_spawner_side_active_ominous",
]
SIDES = ["up", "down", "north", "south", "west", "east"]


def spawner(m, x, y, z, outer=SIDES, material=2):
    """A double-sided spawner: outer faces (minus culled ones) plus all inner faces."""
    for d in outer:
        m.add_cube_face(x, y, z, d, material)
    for d in SIDES:
        m.add_cube_face(x, y, z, d, material, inward=True)


def found(model, origin=(0, 0)):
    finder = make_finder("spawners", TEXTURES)
    finder.scan(write(model), origin, "t")
    return {(b.x, b.y, b.z): b.type for b in finder.found.values()}


def test_double_sided_spawner_is_one_block():
    m = TriangleModel()
    m.add_cube_face(0, 0, 0, "up", material=1)
    spawner(m, 5, 64, 5, outer=["up", "north", "south", "west", "east"])  # bottom culled
    assert found(m) == {(5, 64, 5): "spawner"}


def test_buried_spawner_with_only_inner_faces():
    m = TriangleModel()
    spawner(m, -3, 12, 7, outer=[])
    assert found(m, origin=(100, 200)) == {(97, 12, 207): "spawner"}


def test_adjacent_spawners_and_trial_spawner():
    m = TriangleModel()
    spawner(m, 1, 30, 1, outer=["up", "west", "north", "south", "down"])
    spawner(m, 2, 30, 1, outer=["up", "east", "north", "south", "down"])
    spawner(m, 10, -20, 10, material=3)
    assert found(m) == {
        (1, 30, 1): "spawner",
        (2, 30, 1): "spawner",
        (10, -20, 10): "trial_spawner_ominous",
    }


def test_single_sided_face_keeps_its_block():
    m = TriangleModel()
    m.add_cube_face(4, 4, 4, "up", material=2)
    faces = list(iter_faces(decode(write(m))))
    assert assign_blocks(faces) == [(4, 4, 4)]


def test_peek_materials_and_skip():
    m = TriangleModel()
    m.add_cube_face(0, 0, 0, "up", material=1)
    m.add_cube_face(0, 1, 0, "up", material=3)
    data = gzip.compress(write(m))
    assert peek_materials(data) == {1, 3}
    assert peek_materials(write(TriangleModel())) == set()
    stone_only = TriangleModel()
    stone_only.add_cube_face(0, 0, 0, "up", material=1)
    finder = BlockFinder(TEXTURES, SPAWNERS)
    assert finder.scan(write(stone_only), (0, 0), "t") == []
    assert finder.tiles_scanned == 1


def test_material_filter_matches_full_scan():
    m = TriangleModel()
    m.add_cube_face(0, 0, 0, "up", material=1)
    spawner(m, 3, 3, 3)
    m.add_cube_face(9, 9, 9, "up", material=1)
    tile = decode(write(m))
    full = [f for f in iter_faces(tile, textures=TEXTURES) if f.material == 2]
    filtered = list(iter_faces(tile, textures=TEXTURES, materials={2}))
    assert [f.center for f in filtered] == [f.center for f in full]


def _map_with_spawners():
    files, hires = build_map({(0, 0), (5, 7), (13, 2)})
    grid = HiresGrid(4, 4, 1, 1)
    spawners = {}
    for i, (hx, hz) in enumerate(sorted(hires)):
        if i % 2:
            continue
        ox, oz = grid.tile_origin(hx, hz)
        m = TriangleModel()
        m.add_cube_face(0, 60, 0, "up", material=1)
        spawner(m, 1, 40 + i, 2)
        files[f"tiles/0/{path_from_coords(hx, hz)}.prbm"] = gzip.compress(write(m))
        spawners[(ox + 1, 40 + i, oz + 2)] = (hx, hz)
    files["textures.json"] = ("[" + ",".join(f'{{"resourcePath": "{t}"}}' for t in TEXTURES) + "]").encode()
    return files, spawners, grid


def _read(path):
    with open(path, newline="") as f:
        return {(int(r["x"]), int(r["y"]), int(r["z"])) for r in csv.DictReader(f)}


def test_download_writes_spawners_csv_and_merges_runs(tmp_path, no_proxy):  # noqa: F811
    files, spawners, grid = _map_with_spawners()
    assert len(spawners) >= 2
    server = FakeBlueMap(files)
    try:
        fetcher = Fetcher(retries=0)
        webapp = fetch_webapp(server.url, fetcher)
        out = tmp_path / "maps" / "world" / "spawners.csv"

        # first run: only the area around one spawner
        (sx, sy, sz), _ = next(iter(spawners.items()))
        stats = MapScraper(webapp, "world", str(tmp_path), fetcher, find=["spawners"],
                           bbox=BBox(sx, sz, sx, sz), log=lambda m: None).run()
        assert _read(out) == {(sx, sy, sz)}
        assert stats.found["spawners"] == 1

        # second run: whole map, partly from disk; earlier rows aren't duplicated
        stats = MapScraper(webapp, "world", str(tmp_path), fetcher, find=["spawners"],
                           log=lambda m: None).run()
        assert _read(out) == set(spawners)
        assert stats.found["spawners"] == len(spawners)
    finally:
        server.close()

    # the standalone command finds the same from the files on disk
    other = tmp_path / "again.csv"
    assert main(["spawners", str(tmp_path / "maps" / "world"), "-o", str(other)]) == 0
    assert _read(other) == set(spawners)


def test_download_cli_no_spawners(tmp_path, no_proxy, capsys):  # noqa: F811
    files, spawners, _ = _map_with_spawners()
    server = FakeBlueMap(files)
    try:
        assert main(["download", server.url, "--map", "world", "-o", str(tmp_path / "a")]) == 0
        assert f"{len(spawners)} spawners" in capsys.readouterr().out
        assert (tmp_path / "a" / "maps" / "world" / "spawners.csv").exists()
        assert main(["download", server.url, "--map", "world", "-o", str(tmp_path / "b"),
                     "--no-spawners"]) == 0
        assert not (tmp_path / "b" / "maps" / "world" / "spawners.csv").exists()
    finally:
        server.close()
