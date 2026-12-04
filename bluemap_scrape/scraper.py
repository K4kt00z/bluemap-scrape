"""Download every tile of a BlueMap map.

Discovery works top-down through the lowres pyramid, so only tiles that exist are requested:

1. Top LOD: starting from the tiles that contain the map's start position and (0, 0),
   flood-fill over neighbours of tiles that exist.
2. Each LOD n tile is decoded. A ``lodFactor`` x ``lodFactor`` grid of child tiles sits
   under it. A child exists exactly where the parent's metadata pixels are set, because
   BlueMap writes all pixel groups of a saved tile to the next LOD.
3. LOD 1 pixels are single blocks. A hires tile is fetched if any column under it has a
   visible colour. (Metadata is also set for empty tiles rendered over ungenerated chunks,
   which BlueMap never saves; ``probe_empty=True`` fetches those positions too.)

Missing tiles answer 204 (BlueMap's webserver) or 404 (static hosting).
Files are saved under ``<out>/maps/<map>/`` in BlueMap's own layout, so the output can be
served again or decoded with ``bluemap-scrape decode``. Gzipped responses are kept as
``.prbm.gz``. Reruns skip files that are already on disk.
"""

from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from .lowres import LowresImage, decode_png
from .tiles import HiresGrid, path_from_coords

__all__ = ["Fetcher", "MapScraper", "ScrapeStats", "WebApp", "fetch_webapp"]

USER_AGENT = "bluemap-scrape/0.1"
_MISSING_STATUSES = {204, 404, 410}
_CACHE_FILE = ".scrape-missing.json"


class FetchError(Exception):
    pass


@dataclass
class Response:
    status: int
    body: bytes
    gzipped: bool

    @property
    def missing(self) -> bool:
        return self.status in _MISSING_STATUSES or (self.status == 200 and not self.body)


class Fetcher:
    """Thread-safe HTTP GET with retries and an optional minimum delay between requests."""

    def __init__(self, timeout: float = 30, retries: int = 3, delay: float = 0.0,
                 opener: Callable | None = None):
        self.timeout = timeout
        self.retries = retries
        self.delay = delay
        self._open = opener or urllib.request.urlopen
        self._lock = threading.Lock()
        self._next_time = 0.0
        self.requests = 0
        self.bytes = 0

    def _throttle(self) -> None:
        if self.delay <= 0:
            return
        with self._lock:
            now = time.monotonic()
            wait = self._next_time - now
            self._next_time = max(now, self._next_time) + self.delay
        if wait > 0:
            time.sleep(wait)

    def get(self, url: str) -> Response:
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            if attempt:
                time.sleep(min(2 ** attempt, 30))
            self._throttle()
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept-Encoding": "gzip",
            })
            try:
                with self._open(req, timeout=self.timeout) as resp:
                    body = resp.read()
                    status = resp.status
                    encoding = (resp.headers.get("Content-Encoding") or "").lower()
            except urllib.error.HTTPError as e:
                if e.code in _MISSING_STATUSES:
                    return Response(e.code, b"", False)
                if e.code in (429, 500, 502, 503, 504):
                    last_error = e
                    continue
                raise FetchError(f"{url}: HTTP {e.code}") from e
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last_error = e
                continue
            with self._lock:
                self.requests += 1
                self.bytes += len(body)
            return Response(status, body, encoding == "gzip" or body[:2] == b"\x1f\x8b")
        raise FetchError(f"{url}: {last_error}")

    def get_json(self, url: str):
        resp = self.get(url)
        if resp.missing:
            raise FetchError(f"{url}: not found (HTTP {resp.status})")
        body = resp.body
        if resp.gzipped:
            import gzip
            body = gzip.decompress(body)
        return json.loads(body)


@dataclass
class WebApp:
    base_url: str  # ends with "/"
    settings: dict

    @property
    def maps(self) -> list[str]:
        return list(self.settings.get("maps", []))

    def _root(self, key: str) -> str:
        return urllib.parse.urljoin(self.base_url, self.settings.get(key, "maps").rstrip("/") + "/")

    def map_url(self, map_id: str) -> str:
        return self._root("mapDataRoot") + urllib.parse.quote(map_id) + "/"

    def live_url(self, map_id: str) -> str:
        return self._root("liveDataRoot") + urllib.parse.quote(map_id) + "/"

    @property
    def client_decompression(self) -> bool:
        return bool(self.settings.get("clientDecompression", False))


def fetch_webapp(url: str, fetcher: Fetcher) -> WebApp:
    """Read the webapp's ``settings.json`` (the list of maps and where their data lives)."""
    if url.endswith(".html"):
        url = url.rsplit("/", 1)[0]
    base = url if url.endswith("/") else url + "/"
    settings = fetcher.get_json(base + "settings.json")
    return WebApp(base, settings)


@dataclass
class ScrapeStats:
    lowres_found: int = 0
    lowres_missing: int = 0
    hires_found: int = 0
    hires_missing: int = 0
    skipped_existing: int = 0
    found: dict[str, int] = field(default_factory=dict)  # finder name -> blocks found
    failed: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BBox:
    min_x: int
    min_z: int
    max_x: int
    max_z: int

    def intersects(self, x0: int, z0: int, x1: int, z1: int) -> bool:
        """True if the block range [x0, x1) x [z0, z1) overlaps this (inclusive) box."""
        return x0 <= self.max_x and x1 > self.min_x and z0 <= self.max_z and z1 > self.min_z


def _vec2(value, default=(0, 0)) -> tuple[int, int]:
    if value is None:
        return default
    if isinstance(value, dict):
        return int(value["x"]), int(value.get("y", value.get("z", 0)))
    return int(value[0]), int(value[1])


class MapScraper:
    def __init__(
        self,
        webapp: WebApp,
        map_id: str,
        out_dir: str,
        fetcher: Fetcher,
        workers: int = 8,
        hires: bool = True,
        bbox: BBox | None = None,
        max_hires: int | None = None,
        probe_empty: bool = False,
        find: Sequence[str] = (),
        refresh: bool = False,
        log: Callable[[str], None] | None = None,
    ):
        self.webapp = webapp
        self.map_id = map_id
        self.fetcher = fetcher
        self.workers = workers
        self.want_hires = hires
        self.bbox = bbox
        self.max_hires = max_hires
        self.probe_empty = probe_empty
        self.find = list(find)  # names from finders.FINDERS, e.g. ["spawners", "containers"]
        self.finders: dict = {}  # name -> finders.BlockFinder, set up once textures.json is known
        self.found_paths = {name: os.path.join(out_dir, "maps", map_id, f"{name}.csv") for name in self.find}
        self._grid: HiresGrid | None = None
        self.refresh = refresh
        self.log = log or (lambda msg: print(msg, file=sys.stderr))
        self.map_url = webapp.map_url(map_id)
        self.live_url = webapp.live_url(map_id)
        self.out = os.path.join(out_dir, "maps", map_id)
        self.stats = ScrapeStats()
        self._missing_cache: set[str] = set()
        self._cache_lock = threading.Lock()

    # ------------------------------------------------------------------ files

    def _local(self, rel: str) -> str:
        return os.path.join(self.out, *rel.split("/"))

    def _save(self, rel: str, body: bytes) -> str:
        path = self._local(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, path)
        return path

    def _load_cache(self) -> None:
        path = self._local(_CACHE_FILE)
        if not self.refresh and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self._missing_cache = set(json.load(f))

    def _write_cache(self) -> None:
        os.makedirs(self.out, exist_ok=True)
        with open(self._local(_CACHE_FILE), "w", encoding="utf-8") as f:
            json.dump(sorted(self._missing_cache), f)

    # --------------------------------------------------------------- metadata

    def fetch_metadata(self) -> dict:
        settings = None
        for name, base, required in [
            ("settings.json", self.map_url, True),
            ("textures.json", self.map_url, False),
            ("live/markers.json", self.live_url, False),
            ("live/players.json", self.live_url, False),
        ]:
            try:
                resp = self.fetcher.get(base + name)
            except FetchError as e:
                if required:
                    raise
                self.log(f"warning: {e}")
                continue
            if resp.missing:
                if required:
                    raise FetchError(f"{base}{name}: not found")
                continue
            body = resp.body
            if resp.gzipped:
                import gzip
                body = gzip.decompress(body)
            self._save(name, body)
            if name == "settings.json":
                settings = json.loads(body)
        return settings

    # ------------------------------------------------------------------ tiles

    def _tile_rel(self, lod: int, x: int, z: int) -> str:
        ext = ".prbm" if lod == 0 else ".png"
        return f"tiles/{lod}/{path_from_coords(x, z)}{ext}"

    def _existing(self, rel: str) -> str | None:
        for candidate in (rel, rel + ".gz"):
            if os.path.exists(self._local(candidate)):
                return candidate
        return None

    def _fetch_tile(self, lod: int, x: int, z: int) -> tuple[bool, bytes | None]:
        """Returns (exists, body). Body is None for hires tiles (not needed for discovery)."""
        rel = self._tile_rel(lod, x, z)
        if not self.refresh:
            existing = self._existing(rel)
            if existing:
                with self._cache_lock:
                    self.stats.skipped_existing += 1
                if lod == 0:
                    if self.finders:
                        with open(self._local(existing), "rb") as f:
                            self._scan(f.read(), x, z, existing)
                    return True, None
                with open(self._local(existing), "rb") as f:
                    return True, f.read()
            if rel in self._missing_cache:
                return False, None

        url_rel = rel + (".gz" if lod == 0 and self.webapp.client_decompression else "")
        try:
            resp = self.fetcher.get(self.map_url + url_rel)
        except FetchError as e:
            self.stats.failed.append(str(e))
            return False, None
        if resp.missing:
            with self._cache_lock:
                self._missing_cache.add(rel)
            return False, None
        save_rel = rel + ".gz" if (resp.gzipped and lod == 0) else rel
        body = resp.body
        if lod != 0 and resp.gzipped:
            import gzip
            body = gzip.decompress(body)
        self._save(save_rel, body)
        if lod == 0 and self.finders:
            self._scan(body, x, z, save_rel)
        return True, (body if lod else None)

    def _scan(self, data: bytes, x: int, z: int, rel: str) -> None:
        origin = self._grid.tile_origin(x, z)
        for name, finder in self.finders.items():
            for block in finder.scan(data, origin, rel):
                if name == "spawners":  # rare enough to report each one
                    self.log(f"[{self.map_id}] {block.type} at {block.x} {block.y} {block.z}")

    def _fetch_many(self, lod: int, coords: Iterable[tuple[int, int]]) -> dict[tuple[int, int], bytes | None]:
        """Fetch tiles concurrently; returns the ones that exist."""
        coords = list(coords)
        found: dict[tuple[int, int], bytes | None] = {}
        done = 0
        last_log = time.monotonic()
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for xz, (exists, body) in zip(coords, pool.map(lambda c: self._fetch_tile(lod, *c), coords)):
                done += 1
                if exists:
                    found[xz] = body
                if time.monotonic() - last_log > 5:
                    last_log = time.monotonic()
                    self.log(f"  lod {lod}: {done}/{len(coords)} checked, {len(found)} found")
        if lod == 0:
            self.stats.hires_found += len(found)
            self.stats.hires_missing += len(coords) - len(found)
        else:
            self.stats.lowres_found += len(found)
            self.stats.lowres_missing += len(coords) - len(found)
        return found

    # -------------------------------------------------------------- discovery

    def run(self) -> ScrapeStats:
        os.makedirs(self.out, exist_ok=True)
        self._load_cache()
        try:
            self._run()
        finally:
            self._write_cache()
            for name, finder in self.finders.items():
                finder.write_csv(self.found_paths[name], keep_from_existing=True)
                self.stats.found[name] = len(finder.found)
        return self.stats

    def _run(self) -> None:
        settings = self.fetch_metadata()
        hires_cfg = settings.get("hires", {})
        lowres_cfg = settings.get("lowres", {})
        hsize = _vec2(hires_cfg.get("tileSize"), (32, 32))
        htrans = _vec2(hires_cfg.get("translate"), (2, 2))
        grid = HiresGrid(hsize[0], hsize[1], htrans[0], htrans[1])
        lsize = _vec2(lowres_cfg.get("tileSize"), (500, 500))
        lod_factor = int(lowres_cfg.get("lodFactor", 5))
        lod_count = int(lowres_cfg.get("lodCount", 3))
        start = _vec2(settings.get("startPos"), (0, 0))
        self._grid = grid
        if self.find and self.want_hires:
            self._setup_finders()

        def lod_span(lod: int) -> tuple[int, int]:
            scale = lod_factor ** (lod - 1)
            return lsize[0] * scale, lsize[1] * scale

        def in_bbox(lod: int, x: int, z: int) -> bool:
            if self.bbox is None:
                return True
            if lod == 0:
                x0, z0 = grid.tile_origin(x, z)
                return self.bbox.intersects(x0, z0, x0 + grid.tile_size_x, z0 + grid.tile_size_z)
            sx, sz = lod_span(lod)
            return self.bbox.intersects(x * sx, z * sz, (x + 1) * sx, (z + 1) * sz)

        # 1. top LOD
        top = lod_count
        sx, sz = lod_span(top)
        if self.bbox:
            seeds = {
                (x, z)
                for x in range(math.floor(self.bbox.min_x / sx), math.floor(self.bbox.max_x / sx) + 1)
                for z in range(math.floor(self.bbox.min_z / sz), math.floor(self.bbox.max_z / sz) + 1)
            }
            self.log(f"[{self.map_id}] lod {top}: checking {len(seeds)} tiles in bbox")
            level = self._fetch_many(top, sorted(seeds))
        else:
            seeds = {(math.floor(start[0] / sx), math.floor(start[1] / sz)), (0, 0)}
            level = self._flood(top, seeds)
        self.log(f"[{self.map_id}] lod {top}: {len(level)} tiles")

        # 2. walk down the pyramid
        for lod in range(top, 1, -1):
            children: set[tuple[int, int]] = set()
            for (tx, tz), body in level.items():
                children |= set(self._children_from_lowres(body, tx, tz, lod_factor))
            children = {c for c in children if in_bbox(lod - 1, *c)}
            self.log(f"[{self.map_id}] lod {lod - 1}: fetching {len(children)} tiles")
            level = self._fetch_many(lod - 1, sorted(children))

        # 3. hires tiles under LOD 1 pixels
        if not self.want_hires:
            return
        hires: set[tuple[int, int]] = set()
        for (tx, tz), body in level.items():
            hires |= self._hires_from_lowres(body, tx, tz, lsize, grid)
        hires = {c for c in hires if in_bbox(0, *c)}
        ordered = sorted(hires, key=lambda c: (abs(grid.tile_origin(*c)[0] - start[0]) + abs(grid.tile_origin(*c)[1] - start[1]), c))
        if self.max_hires is not None:
            ordered = ordered[: self.max_hires]
        self.log(f"[{self.map_id}] lod 0 (hires): fetching {len(ordered)} tiles")
        self._fetch_many(0, ordered)

    def _setup_finders(self) -> None:
        from .finders import make_finder
        from .tiles import load_textures

        path = self._local("textures.json")
        if not os.path.exists(path):
            self.log(f"warning: [{self.map_id}] no textures.json, cannot look for {', '.join(self.find)}")
            return
        textures = load_textures(path)
        for name in self.find:
            self.finders[name] = make_finder(name, textures)
            if not self.finders[name].materials:
                self.log(f"warning: [{self.map_id}] this map has no textures for {name}")

    def _flood(self, lod: int, seeds: set[tuple[int, int]]) -> dict[tuple[int, int], bytes | None]:
        found: dict[tuple[int, int], bytes | None] = {}
        seen = set(seeds)
        frontier = sorted(seeds)
        while frontier:
            new = self._fetch_many(lod, frontier)
            found.update(new)
            nxt = set()
            for x, z in new:
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    n = (x + dx, z + dz)
                    if n not in seen:
                        seen.add(n)
                        nxt.add(n)
            frontier = sorted(nxt)
        return found

    def _decode(self, body: bytes | None, what: str) -> LowresImage | None:
        if not body:
            return None
        try:
            return decode_png(body)
        except Exception as e:  # corrupt or unsupported image: fall back to "everything"
            self.log(f"warning: cannot decode {what}: {e}")
            return None

    def _children_from_lowres(self, body, tx, tz, f) -> Iterable[tuple[int, int]]:
        img = self._decode(body, f"lowres tile {tx},{tz}")
        for i in range(f):
            for j in range(f):
                if img is None or _region_has_data(img, i, j, f):
                    yield tx * f + i, tz * f + j

    def _hires_from_lowres(self, body, tx, tz, lsize, grid: HiresGrid) -> set[tuple[int, int]]:
        bx0, bz0 = tx * lsize[0], tz * lsize[1]
        bx1, bz1 = bx0 + lsize[0], bz0 + lsize[1]
        ax0, az0 = grid.tile_of_block(bx0, bz0)
        ax1, az1 = grid.tile_of_block(bx1 - 1, bz1 - 1)
        img = self._decode(body, f"lod 1 tile {tx},{tz}")
        result = set()
        for hx in range(ax0, ax1 + 1):
            for hz in range(az0, az1 + 1):
                ox, oz = grid.tile_origin(hx, hz)
                x0, z0 = max(ox, bx0) - bx0, max(oz, bz0) - bz0
                x1 = min(ox + grid.tile_size_x, bx1) - bx0
                z1 = min(oz + grid.tile_size_z, bz1) - bz0
                if img is None or _any_pixel(img, x0, z0, x1, z1, not self.probe_empty):
                    result.add((hx, hz))
        return result


def _any_pixel(img: LowresImage, x0: int, z0: int, x1: int, z1: int, color: bool = False) -> bool:
    test = img.has_color if color else img.has_data
    x1 = min(x1, img.tile_width)
    z1 = min(z1, img.tile_height)
    for z in range(z0, z1):
        for x in range(x0, x1):
            if test(x, z):
                return True
    return False


def _region_has_data(img: LowresImage, i: int, j: int, f: int) -> bool:
    gw, gh = img.tile_width // f, img.tile_height // f
    return _any_pixel(img, i * gw, j * gh, (i + 1) * gw, (j + 1) * gh)
