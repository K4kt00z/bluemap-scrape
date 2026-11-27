# bluemap-scrape

Decodes [BlueMap](https://github.com/BlueMap-Minecraft/BlueMap) hires tiles (`.prbm`) into a list of
block faces: world position, texture, direction, sky light and block light.

Pure Python 3.9+, no dependencies.

```bash
pip install -e .
```

## What you need from a map

All files live under `<webroot>/maps/<map-id>/`:

| File | Used for |
|---|---|
| `tiles/0/x…/z….prbm` | the hires tile (gzipped or not, both work) |
| `textures.json` | turns material indices into names like `minecraft:block/diamond_ore` |
| `settings.json` | the hires grid (`tileSize`, `translate`) for world coordinates; defaults to 32×32 / 2,2 |

Tile coordinates come from the tile's path (`x-2/6/z1/2.prbm` → tile −26, 12). The flattened
form `x-2_6_z1_2.prbm` also works, as does `--tile X Z`.

## Usage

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

### As a library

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
