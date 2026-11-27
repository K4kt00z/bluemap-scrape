import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from prbm_writer import TriangleModel, write  # noqa: E402

from bluemap_scrape.finders import CONTAINERS, BlockFinder, make_finder, texture_finder  # noqa: E402

TEXTURES = [
    "bluemap:missing",                          # 0
    "minecraft:block/barrel_side",              # 1
    "minecraft:block/barrel_top",               # 2
    "minecraft:entity/chest/normal",            # 3
    "minecraft:entity/chest/normal_left",       # 4
    "minecraft:entity/chest/normal_right",      # 5
    "minecraft:entity/shulker/shulker_white",   # 6
    "minecraft:entity/shulker/shulker",         # 7
    "minecraft:block/furnace_side",             # 8
    "minecraft:block/furnace_top",              # 9
    "minecraft:block/dropper_front",            # 10
    "minecraft:entity/decorated_pot/decorated_pot_side",  # 11
    "minecraft:block/stone",                    # 12
    "minecraft:entity/chest/copper_oxidized",   # 13
    "minecraft:entity/chest/trapped",           # 14
]
SIDES = ["up", "down", "north", "south", "west", "east"]


def box(m, x0, y0, z0, x1, y1, z1, material, sides=SIDES, **kw):
    """Outward faces of an arbitrary box (like one model element)."""
    q = {
        "up": ((x0, y1, z0), (x0, y1, z1), (x1, y1, z1), (x1, y1, z0)),
        "down": ((x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1)),
        "north": ((x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0)),
        "south": ((x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)),
        "west": ((x0, y0, z0), (x0, y0, z1), (x0, y1, z1), (x0, y1, z0)),
        "east": ((x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)),
    }
    for s in sides:
        m.add_quad(*q[s], material, **kw)


def chest(m, x, y, z, material=3, width=1):
    p = 1 / 16
    box(m, x + p, y, z + p, x + width - p, y + 14 * p, z + 1 - p, material)


def find(m):
    finder = make_finder("containers", TEXTURES)
    finder.scan(write(m), (0, 0), "t")
    return {(b.x, b.y, b.z): (b.type, b.detail) for b in finder.found.values()}


def test_chest_on_top_of_barrel_keeps_both():
    # The barrel's top face sits on the boundary with the chest block. A chest has many
    # faces, but it must not claim the barrel's face.
    m = TriangleModel()
    box(m, 0, 0, 0, 1, 1, 1, 1, sides=["north", "south", "west", "east"])
    box(m, 0, 0, 0, 1, 1, 1, 2, sides=["up"])
    chest(m, 0, 1, 0)
    chest(m, 0, 1, 0)  # double the faces so the chest clearly outnumbers the barrel
    assert find(m) == {(0, 0, 0): ("barrel", ""), (0, 1, 0): ("chest", "")}


def test_double_chest_is_two_blocks():
    m = TriangleModel()
    chest(m, 5, 64, 5, material=4, width=2)  # one model spanning both halves
    p = 1 / 16
    box(m, 5 + p, 64, 5 + p, 6, 64 + 14 * p, 6 - p, 5)
    assert find(m) == {(5, 64, 5): ("chest", "double"), (6, 64, 5): ("chest", "double")}


def test_trapped_and_copper_chest():
    m = TriangleModel()
    chest(m, 0, 0, 0, material=14)
    chest(m, 3, 0, 0, material=13)
    assert find(m) == {(0, 0, 0): ("trapped_chest", ""), (3, 0, 0): ("oxidized_copper_chest", "")}


def test_shulker_colour_from_tint():
    m = TriangleModel()
    box(m, 0, 0, 0, 1, 1, 1, 6, color=(0x3C / 255, 0x44 / 255, 0xAA / 255))  # blue dye
    box(m, 2, 0, 0, 3, 1, 1, 6, color=(0xF9 / 255, 0xFF / 255, 0xFE / 255))  # white dye
    box(m, 4, 0, 0, 5, 1, 1, 7)  # undyed
    assert find(m) == {
        (0, 0, 0): ("shulker_box", "blue"),
        (2, 0, 0): ("shulker_box", "white"),
        (4, 0, 0): ("shulker_box", "undyed"),
    }


def test_furnace_dropper_ambiguity():
    m = TriangleModel()
    box(m, 0, 0, 0, 1, 1, 1, 8, sides=["west", "east", "north"])
    box(m, 0, 0, 0, 1, 1, 1, 9, sides=["up"])
    box(m, 0, 0, 0, 1, 1, 1, 10, sides=["south"])  # front face visible -> dropper
    box(m, 3, 0, 0, 4, 1, 1, 9, sides=["up"])  # only the shared top visible
    assert find(m) == {(0, 0, 0): ("dropper", ""), (3, 0, 0): ("furnace/dispenser/dropper", "")}


def test_decorated_pot_overhang_and_stacked_pots():
    m = TriangleModel()
    p = 1 / 16
    for y in (10, 11):  # two pots stacked
        box(m, 1 * p, y, 1 * p, 15 * p, y + 1, 15 * p, 11)
        box(m, 5 * p, y + 1, 5 * p, 11 * p, y + 1 + p, 11 * p, 11)  # neck into the block above
        box(m, 4 * p, y + 1 + p, 4 * p, 12 * p, y + 1 + 4 * p, 12 * p, 11)
    # a lone pot whose neck sticks into an empty block
    box(m, 20 + p, 0, p, 21 - p, 1, 1 - p, 11)
    box(m, 20 + 4 * p, 1, 4 * p, 20 + 12 * p, 1 + 4 * p, 12 * p, 11)
    assert find(m) == {
        (0, 10, 0): ("decorated_pot", ""),
        (0, 11, 0): ("decorated_pot", ""),
        (20, 0, 0): ("decorated_pot", ""),
    }


def test_ignores_other_blocks_and_texture_finder():
    m = TriangleModel()
    box(m, 0, 0, 0, 1, 1, 1, 12)
    assert find(m) == {}
    finder = texture_finder(TEXTURES, r"block/stone$")
    finder.scan(write(m), (0, 0), "t")
    assert {(b.x, b.y, b.z, b.type) for b in finder.found.values()} == {(0, 0, 0, "stone")}


def test_container_textures_cover_kinds():
    finder = BlockFinder(TEXTURES, CONTAINERS)
    assert 12 not in finder.materials and 0 not in finder.materials
    assert finder.materials == set(range(1, 12)) | {13, 14}
