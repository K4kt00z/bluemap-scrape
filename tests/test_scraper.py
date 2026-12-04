import gzip
import http.server
import json
import os
import struct
import sys
import threading
import zlib

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from prbm_writer import TriangleModel, write  # noqa: E402

from bluemap_scrape import coords_from_path, path_from_coords  # noqa: E402
from bluemap_scrape.cli import main  # noqa: E402
from bluemap_scrape.lowres import _decode_png_pure, decode_png  # noqa: E402
from bluemap_scrape.scraper import BBox, Fetcher, MapScraper, fetch_webapp  # noqa: E402

# Small grid so tiles stay tiny: lowres 10x10 blocks, lodFactor 2, 2 LODs, hires 4x4 offset 1.
LOWRES = 10
LOD_FACTOR = 2
HIRES = 4
TRANSLATE = 1


def encode_png(width, height, rgba, filter_type=0):
    raw = bytearray()
    stride = width * 4
    prev = bytes(stride)
    for y in range(height):
        line = rgba[y * stride : (y + 1) * stride]
        raw.append(filter_type)
        if filter_type == 2:
            raw += bytes((a - b) & 0xFF for a, b in zip(line, prev))
        elif filter_type == 1:
            raw += bytes((line[i] - (line[i - 4] if i >= 4 else 0)) & 0xFF for i in range(stride))
        else:
            raw += line
        prev = line

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))


def lowres_png(columns, colorless=()):
    """columns: set of (x, z) pixel positions with data, in a LOWRES x LOWRES tile.

    ``colorless`` positions get metadata but a transparent colour (empty rendered columns).
    """
    w, h = LOWRES + 1, (LOWRES + 1) * 2
    rgba = bytearray(w * h * 4)
    for x, z in columns:
        i = (z * w + x) * 4
        if (x, z) not in colorless:
            rgba[i : i + 4] = bytes((100, 150, 50, 255))
        i = ((LOWRES + 1 + z) * w + x) * 4
        rgba[i : i + 4] = bytes((0, 0, 64, 255))  # height 64, alpha set
    return encode_png(w, h, bytes(rgba))


def build_map(rendered_blocks, empty_blocks=()):
    """Build the files of a fake map where the given (x, z) block columns were rendered.

    Returns {relative path: bytes} and the set of hires tiles that exist.
    """
    files = {}
    def tile_of(x, z):
        return (x - TRANSLATE) // HIRES, (z - TRANSLATE) // HIRES

    hires = {tile_of(x, z) for x, z in rendered_blocks}
    # Rendered over ungenerated chunks: LOD 1 metadata but no colour, and no hires file.
    empty = {tile_of(x, z) for x, z in empty_blocks} - hires
    # BlueMap marks every column of a rendered hires tile in LOD 1.
    columns = set()
    colorless = set()
    for hx, hz in hires | empty:
        for dx in range(HIRES):
            for dz in range(HIRES):
                column = (hx * HIRES + TRANSLATE + dx, hz * HIRES + TRANSLATE + dz)
                columns.add(column)
                if (hx, hz) in empty:
                    colorless.add(column)
    lod1 = {}
    lod1_colorless = {}
    for x, z in columns:
        key, px = (x // LOWRES, z // LOWRES), (x % LOWRES, z % LOWRES)
        lod1.setdefault(key, set()).add(px)
        if (x, z) in colorless:
            lod1_colorless.setdefault(key, set()).add(px)
    lod2 = {}
    group = LOWRES // LOD_FACTOR
    for (tx, tz) in lod1:
        # a saved LOD 1 tile writes all its pixel groups to LOD 2
        px0, pz0 = (tx % LOD_FACTOR) * group, (tz % LOD_FACTOR) * group
        pixels = {(px0 + i, pz0 + j) for i in range(group) for j in range(group)}
        lod2.setdefault((tx // LOD_FACTOR, tz // LOD_FACTOR), set()).update(pixels)
    for (tx, tz), cols in lod1.items():
        files[f"tiles/1/{path_from_coords(tx, tz)}.png"] = lowres_png(cols, lod1_colorless.get((tx, tz), ()))
    for (tx, tz), cols in lod2.items():
        files[f"tiles/2/{path_from_coords(tx, tz)}.png"] = lowres_png(cols)
    m = TriangleModel()
    m.add_cube_face(0, 64, 0, "up", material=0)
    tile = gzip.compress(write(m))
    for hx, hz in hires:
        files[f"tiles/0/{path_from_coords(hx, hz)}.prbm"] = tile
    files["settings.json"] = json.dumps({
        "name": "Test",
        "hires": {"tileSize": [HIRES, HIRES], "scale": [1, 1], "translate": [TRANSLATE, TRANSLATE]},
        "lowres": {"tileSize": [LOWRES, LOWRES], "lodFactor": LOD_FACTOR, "lodCount": 2},
        "startPos": [0, 0],
    }).encode()
    files["textures.json"] = json.dumps([{"resourcePath": "minecraft:block/stone"}]).encode()
    files["live/markers.json"] = b"{}"
    return files, hires


class FakeBlueMap:
    def __init__(self, files, missing_status=204):
        self.files = files
        self.requests = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append(self.path)
                path = self.path.lstrip("/")
                if path == "settings.json":
                    body = json.dumps({"maps": ["world"], "mapDataRoot": "maps", "liveDataRoot": "maps"}).encode()
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                prefix = "maps/world/"
                rel = path[len(prefix):] if path.startswith(prefix) else None
                body = outer.files.get(rel) if rel else None
                if body is None:
                    self.send_response(missing_status)
                    self.end_headers()
                    return
                self.send_response(200)
                if rel.endswith(".prbm"):
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def no_proxy(monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


# Two separate patches plus one far away (still reachable through LOD 2 flood-fill).
RENDERED = {(0, 0), (5, 7), (-3, -1), (13, 2), (-25, 30)}


@pytest.mark.parametrize("missing_status", [204, 404])
def test_downloads_exactly_the_existing_tiles(tmp_path, no_proxy, missing_status):
    files, hires = build_map(RENDERED)
    server = FakeBlueMap(files, missing_status)
    try:
        fetcher = Fetcher(retries=0)
        webapp = fetch_webapp(server.url, fetcher)
        stats = MapScraper(webapp, "world", str(tmp_path), fetcher, log=lambda m: None).run()
    finally:
        server.close()

    root = tmp_path / "maps" / "world"
    got = {coords_from_path(str(p)) for p in (root / "tiles" / "0").rglob("*.prbm.gz")}
    assert got == hires
    assert stats.hires_found == len(hires)
    assert stats.hires_missing == 0  # never probed a tile that doesn't exist
    assert not stats.failed
    for name in ("settings.json", "textures.json", "live/markers.json"):
        assert (root / name).exists()
    lowres = {str(p.relative_to(root)).replace(os.sep, "/") for p in root.rglob("*.png")}
    assert lowres == {k for k in files if k.endswith(".png")}


def test_rerun_skips_existing_and_bbox(tmp_path, no_proxy):
    files, hires = build_map(RENDERED)
    server = FakeBlueMap(files)
    try:
        fetcher = Fetcher(retries=0)
        webapp = fetch_webapp(server.url, fetcher)
        bbox = BBox(-5, -5, 8, 8)
        MapScraper(webapp, "world", str(tmp_path), fetcher, bbox=bbox, log=lambda m: None).run()
        expected = {
            (hx, hz) for hx, hz in hires
            if bbox.intersects(hx * HIRES + TRANSLATE, hz * HIRES + TRANSLATE,
                               (hx + 1) * HIRES + TRANSLATE, (hz + 1) * HIRES + TRANSLATE)
        }
        root = tmp_path / "maps" / "world" / "tiles" / "0"
        assert {coords_from_path(str(p)) for p in root.rglob("*.prbm.gz")} == expected
        assert expected and expected != hires

        before = len(server.requests)
        stats = MapScraper(webapp, "world", str(tmp_path), fetcher, bbox=bbox, log=lambda m: None).run()
        tile_requests = [r for r in server.requests[before:] if "/tiles/" in r]
        assert tile_requests == []
        assert stats.skipped_existing > 0
    finally:
        server.close()


def test_cli_lists_maps_and_downloads(tmp_path, no_proxy, capsys):
    files, hires = build_map({(0, 0)})
    server = FakeBlueMap(files)
    try:
        assert main(["download", server.url]) == 0
        assert "world" in capsys.readouterr().out
        assert main(["download", server.url, "--map", "world", "-o", str(tmp_path), "--workers", "2"]) == 0
    finally:
        server.close()
    out = capsys.readouterr().out
    assert f"hires {len(hires)} tiles" in out
    tile = next((tmp_path / "maps" / "world" / "tiles" / "0").rglob("*.prbm.gz"))
    assert main(["decode", str(tile), "--settings", str(tmp_path / "maps" / "world" / "settings.json"),
                 "--format", "summary"]) == 0


@pytest.mark.parametrize("filter_type", [0, 1, 2])
def test_png_decoders_agree(filter_type):
    w, h = 7, 5
    rgba = bytes((i * 37 + 11) & 0xFF for i in range(w * h * 4))
    png = encode_png(w, h, rgba, filter_type)
    assert _decode_png_pure(png).rgba == rgba
    assert decode_png(png).rgba == rgba


def test_lowres_metadata():
    img = decode_png(lowres_png({(3, 4)}))
    assert img.tile_width == LOWRES and img.tile_height == LOWRES
    assert img.has_data(3, 4) and not img.has_data(4, 3)
    assert img.height_at(3, 4) == 64
    assert img.color(3, 4) == (100, 150, 50, 255)


def test_pure_png_decoder_matches_pillow_adaptive_filters():
    Image = pytest.importorskip("PIL.Image")
    import io
    import random

    rng = random.Random(1)
    w, h = 33, 21
    # smooth gradient + noise so Pillow picks a mix of Sub/Up/Average/Paeth filters
    rgba = bytes(
        (x * 7 + y * 3 + rng.randrange(8)) & 0xFF if c < 3 else (255 if (x + y) % 5 else rng.randrange(256))
        for y in range(h) for x in range(w) for c in range(4)
    )
    buf = io.BytesIO()
    Image.frombytes("RGBA", (w, h), rgba).save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    raw = zlib.decompress(b"".join(_idat_chunks(data)))
    filters = {raw[y * (w * 4 + 1)] for y in range(h)}
    assert _decode_png_pure(data).rgba == rgba
    assert filters - {0}, "expected Pillow to use non-trivial filters"


def _idat_chunks(data):
    pos = 8
    while pos < len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        if ctype == b"IDAT":
            yield data[pos + 8:pos + 8 + length]
        pos += 12 + length


def test_empty_rendered_tiles_are_not_probed(tmp_path, no_proxy):
    files, hires = build_map({(0, 0)}, empty_blocks={(30, 30), (31, 25)})
    server = FakeBlueMap(files)
    try:
        fetcher = Fetcher(retries=0)
        webapp = fetch_webapp(server.url, fetcher)
        stats = MapScraper(webapp, "world", str(tmp_path / "a"), fetcher, log=lambda m: None).run()
        assert (stats.hires_found, stats.hires_missing) == (len(hires), 0)
        stats = MapScraper(webapp, "world", str(tmp_path / "b"), fetcher, probe_empty=True,
                           log=lambda m: None).run()
        assert (stats.hires_found, stats.hires_missing) == (len(hires), 2)
    finally:
        server.close()
