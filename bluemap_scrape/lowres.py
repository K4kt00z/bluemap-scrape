"""BlueMap lowres tiles (``tiles/<lod>/x…/z….png``).

A lowres tile for a grid of ``tileSize`` (default 500x500) is a PNG of
``(w+1) x 2(h+1)`` pixels. The extra column and row duplicate the neighbouring
tile's edge so the webapp can render seamlessly; they belong to the next tile.

* Top half, pixel ``(x, z)``: the ARGB colour of block column ``(x, z)``.
* Bottom half, pixel ``(x, h+1+z)``: metadata, RGB = ``blockLight << 16 | height``
  (height is 16-bit signed), alpha 255 wherever the column was written.

At LOD 1 one pixel is one block. LOD n+1 tiles average ``lodFactor``² pixels
of LOD n. Every pixel group of a tile that was saved is written to the next LOD,
even empty groups, so a set metadata alpha always means "the tile below exists".

From BlueMap's ``LowresTile.java`` and ``LowresLayer.java``.
"""

from __future__ import annotations

import io
import struct
import zlib
from dataclasses import dataclass

__all__ = ["LowresImage", "decode_png"]

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass
class LowresImage:
    width: int
    height: int
    rgba: bytes  # width * height * 4 bytes, row-major

    @property
    def tile_width(self) -> int:
        return self.width - 1

    @property
    def tile_height(self) -> int:
        return self.height // 2 - 1

    def _pixel(self, x: int, y: int) -> tuple[int, int, int, int]:
        i = (y * self.width + x) * 4
        r, g, b, a = self.rgba[i : i + 4]
        return r, g, b, a

    def color(self, x: int, z: int) -> tuple[int, int, int, int]:
        """RGBA colour (0-255) of column (x, z)."""
        return self._pixel(x, z)

    def has_color(self, x: int, z: int) -> bool:
        """True if column (x, z) has anything visible (colour alpha is set)."""
        return self._pixel(x, z)[3] != 0

    def has_data(self, x: int, z: int) -> bool:
        """True if column (x, z) was written (metadata alpha is set)."""
        return self._pixel(x, self.height // 2 + z)[3] != 0

    def height_at(self, x: int, z: int) -> int:
        r, g, b, _ = self._pixel(x, self.height // 2 + z)
        h = g << 8 | b
        return h - 0x10000 if h >= 0x8000 else h

    def blocklight_at(self, x: int, z: int) -> int:
        return self._pixel(x, self.height // 2 + z)[0]


def decode_png(data: bytes) -> LowresImage:
    """Decode a PNG to RGBA. Uses Pillow when installed, else a pure-Python decoder."""
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return _decode_png_pure(data)
    with Image.open(io.BytesIO(data)) as img:
        img = img.convert("RGBA")
        return LowresImage(img.width, img.height, img.tobytes())


def _decode_png_pure(data: bytes) -> LowresImage:
    """Minimal PNG decoder: 8-bit greyscale/RGB/RGBA/grey+alpha, no interlacing."""
    if not data.startswith(_PNG_SIGNATURE):
        raise ValueError("not a PNG file")
    pos = len(_PNG_SIGNATURE)
    idat = bytearray()
    width = height = color_type = None
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos : pos + 8])
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
            if depth != 8 or interlace != 0 or color_type not in (0, 2, 4, 6):
                raise ValueError(
                    f"unsupported PNG (depth {depth}, colour type {color_type}, interlace {interlace}); "
                    "install Pillow to read it"
                )
        elif ctype == b"IDAT":
            idat += chunk
        elif ctype == b"IEND":
            break
    if width is None:
        raise ValueError("PNG has no IHDR chunk")

    channels = {0: 1, 2: 3, 4: 2, 6: 4}[color_type]
    stride = width * channels
    raw = zlib.decompress(bytes(idat))
    out = bytearray(height * stride)
    prev = bytearray(stride)
    bpp = channels
    for y in range(height):
        start = y * (stride + 1)
        ftype = raw[start]
        line = bytearray(raw[start + 1 : start + 1 + stride])
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            line = bytearray((a + b) & 0xFF for a, b in zip(line, prev))
        elif ftype == 3:  # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 0xFF
        elif ftype != 0:
            raise ValueError(f"bad PNG filter type {ftype}")
        out[y * stride : (y + 1) * stride] = line
        prev = line

    if channels != 4:
        rgba = bytearray(width * height * 4)
        n = width * height
        for i in range(n):
            px = out[i * channels : (i + 1) * channels]
            if channels == 1:
                rgba[i * 4 : i * 4 + 4] = bytes((px[0], px[0], px[0], 255))
            elif channels == 2:
                rgba[i * 4 : i * 4 + 4] = bytes((px[0], px[0], px[0], px[1]))
            else:
                rgba[i * 4 : i * 4 + 4] = bytes((px[0], px[1], px[2], 255))
        out = rgba
    return LowresImage(width, height, bytes(out))
