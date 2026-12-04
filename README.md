# bluemap-scrape

Downloads [BlueMap](https://github.com/BlueMap-Minecraft/BlueMap) maps and decodes their hires
tiles (`.prbm`) into a list of block faces: world position, texture, direction, sky light and
block light.

Pure Python 3.9+, no dependencies. Pillow speeds up PNG decoding when installed.

```bash
pip install -e .
```

## Downloading a map

List the maps on a BlueMap site:

```bash
bluemap-scrape download https://example.org/bluemap/
```

Download one map:

```bash
bluemap-scrape download https://example.org/bluemap/ --map overworld -o bluemap-data
```

Only an area (block coordinates MIN_X MIN_Z MAX_X MAX_Z):

```bash
bluemap-scrape download https://example.org/bluemap/ --map overworld --bbox -1000 -1000 1000 1000
```

Files are saved in BlueMap's own layout (`bluemap-data/maps/<map>/tiles/…`, plus `settings.json`,
`textures.json` and a snapshot of `live/markers.json` and `live/players.json`). Reruns skip what is
already on disk, so an interrupted download can be resumed by running the same command again.

**Only tiles that exist are requested.** The scraper walks down the lowres pyramid. A BlueMap
lowres tile marks exactly which tiles one level down were rendered, and LOD 1 marks single
blocks. So it can predict every hires tile without probing the grid. On the official demo map
this was exact: 0 tiles missed, 0 requests wasted.

**Big maps are big.** The demo overworld has about 1,970 lowres tiles (330 MB) and about 440,000
hires tiles. Use `--bbox`, `--no-hires` (lowres only) or `--max-hires N` (closest to the start
position first) to keep it manageable. Use `--workers` and `--delay` to stay polite to the server.

### Spawners and containers

While downloading, every hires tile is checked for spawners and containers. They're written to
`bluemap-data/maps/<map>/spawners.csv` and `containers.csv`, one row per block:

```
x,y,z,type,detail,sunlight,blocklight,tile
-806,64,408,chest,double,15,12,tiles/0/x-2/6/z1/2.prbm.gz
51,82,-282,spawner,,0,0,tiles/0/x1/z-9.prbm.gz
```

| File | Types |
|---|---|
| `spawners.csv` | `spawner`, `trial_spawner`, `trial_spawner_ominous` |
| `containers.csv` | `chest`, `trapped_chest`, `ender_chest`, `copper_chest` (and `exposed_`/`weathered_`/`oxidized_`), `barrel`, `shulker_box`, `hopper`, `dispenser`, `dropper`, `furnace`, `blast_furnace`, `smoker`, `brewing_stand`, `crafter`, `decorated_pot`, `chiseled_bookshelf` |

`detail` is `double` for each half of a double chest and the dye colour for shulker boxes
(`blue`, `undyed`, …). Furnaces, dispensers and droppers share side and top textures, so if
only those are visible the type is `furnace/dispenser/dropper`.

Separate runs add up: rows for tiles that weren't part of a run are kept. `--no-spawners` and
`--no-containers` turn them off. To rebuild the lists from tiles already on disk:

```bash
bluemap-scrape find bluemap-data/maps/overworld
```

`bluemap-scrape spawners …` and `bluemap-scrape containers …` do one of the two. The same
commands find other blocks by texture, e.g. `--texture 'diamond_ore$' -o diamonds.csv`.

What you can and can't get:

- **Contents aren't available**: no chest items and no spawner mob type. These are block-entity
  data, which BlueMap doesn't put into tiles. Waxed copper chests look like unwaxed ones.
- Minecarts with chests and other entities aren't found; BlueMap doesn't render entities by default.
- A container is found if at least one of its faces is in the tile. Chests are smaller than a
  block, so they're never culled by their neighbours. Full blocks like barrels disappear when
  completely surrounded by solid blocks. Spawners are found even when buried, because their
  inner faces are never culled.
- **BlueMap's cave removal still applies.** With the default overworld settings, unlit faces
  below y=55 are dropped, so most dungeon chests, trial-chamber spawners and so on aren't in the
  tiles at all. The Nether and End keep everything by default; on the demo Nether a 1000×1000 area
  gave 6 fortress blaze spawners.

Other options: `--all` (every map), `--refresh` (re-download), `--probe-empty` (also request hires
positions where lowres shows nothing visible), `--timeout`, `--retries`.

Limits: the top LOD is found by flood-filling from the map's start position and (0, 0), so
parts of the world that are completely separate at the top LOD (12,500 blocks per tile by
default) are only found with `--bbox`. Servers that need authentication aren't supported.

## Decoding tiles

### What you need from a map

All files live under `<webroot>/maps/<map-id>/`:

| File | Used for |
|---|---|
| `tiles/0/x…/z….prbm` | the hires tile (gzipped or not, both work) |
| `textures.json` | turns material indices into names like `minecraft:block/diamond_ore` |
| `settings.json` | the hires grid (`tileSize`, `translate`) for world coordinates; defaults to 32×32 / 2,2 |

Tile coordinates come from the tile's path (`x-2/6/z1/2.prbm` → tile −26, 12). The flattened
form `x-2_6_z1_2.prbm` also works, as does `--tile X Z`.

### Usage

Find the tile that contains a block:

```bash
bluemap-scrape path -807 417 --settings settings.json
```

List every face as CSV:

```bash
bluemap-scrape decode tiles/0/x-2/6/z1/2.prbm --textures textures.json --settings settings.json
```

Faces with no sky light (enclosed spaces) that are lit by torches or lava:

```bash
bluemap-scrape decode tiles/0/**/*.prbm --textures textures.json --settings settings.json --max-sunlight 0 --min-blocklight 1
```

Count exposed ores by type:

```bash
bluemap-scrape decode tiles/0/**/*.prbm --textures textures.json --texture '_ore$' --unique-blocks --format summary
```

Other options: `--format jsonl`, `--min-y`/`--max-y`, `--exclude-texture REGEX`, `--local`
(tile-local coordinates). `bluemap-scrape info TILE` prints the raw structure of a tile.

#### As a library

```python
from bluemap_scrape import load, iter_faces, load_textures, load_hires_grid, coords_from_path

grid = load_hires_grid("settings.json")
textures = load_textures("textures.json")
path = "tiles/0/x-2/6/z1/2.prbm"
for face in iter_faces(load(path), grid.tile_origin(*coords_from_path(path)), textures):
    print(face.block, face.texture, face.direction, face.sunlight, face.blocklight)
```

## What a tile does and doesn't contain

A tile holds every block face BlueMap rendered, not only the surface:

- Faces that touch a solid opaque block are culled. **Blocks fully buried in rock never appear.**
- Below `remove-caves-below-y` (overworld default 55), faces with sky light 0 are removed
  ("cave detection"). Above that level, enclosed caves and rooms are kept. In the Nether and End
  the default is −10000, so every exposed cave face is kept.
- Faces come back as textures, not block states. Several blocks can share a texture, and partial
  models (slabs, stairs, plants) produce several faces per block.

## How block positions are worked out

BlueMap writes each face as two triangles, `(c0,c1,c2)` and `(c0,c2,c3)`. The decoder pairs them
back into quads. A face's normal points away from the block that owns it, so the owning block is
`floor(centre − normal·0.001)`. This is exact for full cubes. For angled faces (plants, rotated
model elements) it gives the block the face sits in, and `direction` is `other`.

## Format reference

See the docstring in [`bluemap_scrape/prbm.py`](bluemap_scrape/prbm.py). The decoder follows
BlueMap's `PRBMWriter.java` and the webapp's `PRBMLoader.js`.
