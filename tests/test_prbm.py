import gzip
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from prbm_writer import TriangleModel, write  # noqa: E402

from bluemap_scrape import (  # noqa: E402
    HiresGrid,
    PRBMError,
    coords_from_path,
    decode,
    iter_faces,
    load_hires_grid,
    load_textures,
    path_from_coords,
)
from bluemap_scrape.cli import main  # noqa: E402

DIRECTIONS = ["up", "down", "north", "south", "west", "east"]


def sample_model():
    m = TriangleModel()
    for d in DIRECTIONS:
        m.add_cube_face(3, 64, 5, d, material=1)
    # an enclosed, torch-lit ore face deep underground
    m.add_cube_face(10, -40, 20, "up", material=2, sunlight=0, blocklight=12)
    # a slab-like face halfway up a block
    m.add_quad((0, 70.5, 0), (0, 70.5, 1), (1, 70.5, 1), (1, 70.5, 0), material=1)
    return m


def test_header_and_attributes():
    m = sample_model()
    tile = decode(write(m))
    assert tile.version == 1
    assert tile.vertex_count == m.size * 3
    assert tile.indices is None
    assert list(tile.attributes) == [
        "position", "normal", "color", "uv", "ao", "blocklight", "sunlight",
    ]
    assert tile.attributes["position"].raw[:9].tolist() == list(m.positions[0])
    assert tile.attributes["sunlight"].raw[-1] == 15


def test_groups_in_vertices():
    tile = decode(write(sample_model()))
    assert [(g.material, g.start, g.count) for g in tile.groups] == [
        (1, 0, 36),
        (2, 36, 6),
        (1, 42, 6),
    ]
    assert tile.material_of_vertex(0) == 1
    assert tile.material_of_vertex(40) == 2


def test_gzip_input():
    data = write(sample_model())
    assert decode(gzip.compress(data)).vertex_count == decode(data).vertex_count


def test_normalized_values():
    tile = decode(write(sample_model()))
    n = tile.attributes["normal"].get(0)  # first face is "up"
    assert n == pytest.approx((0, 1, 0), abs=0.01)
    assert tile.attributes["color"].get(0) == pytest.approx((1, 1, 1))


def test_faces_and_block_positions():
    tile = decode(write(sample_model()))
    faces = list(iter_faces(tile, textures=["bluemap:missing", "minecraft:block/stone", "minecraft:block/diamond_ore"]))
    assert len(faces) == 8
    assert all(f.triangles == 2 for f in faces)
    cube = faces[:6]
    assert [f.direction for f in cube] == DIRECTIONS
    assert {f.block for f in cube} == {(3, 64, 5)}

    ore = faces[6]
    assert ore.block == (10, -40, 20)
    assert ore.texture == "minecraft:block/diamond_ore"
    assert (ore.sunlight, ore.blocklight) == (0, 12)

    slab = faces[7]
    assert slab.block == (0, 70, 0)
    assert slab.center == pytest.approx((0.5, 70.5, 0.5))


def test_world_origin():
    tile = decode(write(sample_model()))
    grid = HiresGrid()
    origin = grid.tile_origin(-26, 12)
    assert origin == (-830, 386)
    face = next(iter_faces(tile, origin))
    assert face.block == (3 - 830, 64, 5 + 386)
    assert face.texture == "#1"


def test_lone_triangle_not_paired():
    m = TriangleModel()
    m.add_triangle((0, 0, 0, 0, 1, 0, 1, 1, 0), material=0)
    m.add_triangle((5, 0, 0, 5, 1, 0, 6, 1, 0), material=0)
    faces = list(iter_faces(decode(write(m))))
    assert [f.triangles for f in faces] == [1, 1]


def test_empty_tile():
    tile = decode(write(TriangleModel()))
    assert tile.vertex_count == 0
    assert tile.groups == []
    assert list(iter_faces(tile)) == []


@pytest.mark.parametrize("data", [b"", b"\x00" * 8, b"\x02\x07" + b"\x00" * 6, write(sample_model())[:100]])
def test_invalid_data(data):
    with pytest.raises(PRBMError):
        decode(data)


@pytest.mark.parametrize(
    "x,z,path",
    [(0, 0, "x0/z0"), (-26, 12, "x-2/6/z1/2"), (105, -7, "x1/0/5/z-7")],
)
def test_tile_paths(x, z, path):
    assert path_from_coords(x, z) == path
    assert coords_from_path(f"maps/world/tiles/0/{path}.prbm") == (x, z)
    assert coords_from_path(f"https://example.org/maps/w/tiles/0/{path}.prbm.gz?x=1") == (x, z)
    assert coords_from_path(path.replace("/", "_") + ".prbm") == (x, z)


def test_tile_of_block():
    grid = HiresGrid()
    assert grid.tile_of_block(-807, 417) == (-26, 12)
    assert grid.tile_of_block(2, 2) == (0, 0)
    assert grid.tile_of_block(1, 1) == (-1, -1)


def test_settings_and_textures(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"hires": {"tileSize": [16, 16], "scale": [1, 1], "translate": [0, 0]}}))
    assert load_hires_grid(str(settings)) == HiresGrid(16, 16, 0, 0)
    textures = tmp_path / "textures.json"
    textures.write_text(json.dumps([{"resourcePath": "bluemap:missing"}, {"resourcePath": "minecraft:block/stone"}]))
    assert load_textures(str(textures)) == ["bluemap:missing", "minecraft:block/stone"]


def test_cli_decode_filters(tmp_path, capsys):
    tile_dir = tmp_path / "tiles" / "0" / "x0"
    tile_dir.mkdir(parents=True)
    tile = tile_dir / "z0.prbm"
    tile.write_bytes(gzip.compress(write(sample_model())))
    textures = tmp_path / "textures.json"
    textures.write_text(json.dumps([{"resourcePath": n} for n in ["bluemap:missing", "minecraft:block/stone", "minecraft:block/diamond_ore"]]))

    assert main(["decode", str(tile), "--textures", str(textures), "--format", "jsonl", "--max-sunlight", "0"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 1
    assert (rows[0]["block_x"], rows[0]["block_y"], rows[0]["block_z"]) == (12, -40, 22)
    assert rows[0]["texture"] == "minecraft:block/diamond_ore"

    assert main(["decode", str(tile), "--format", "summary", "--unique-blocks", "--local"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "3 blocks"
