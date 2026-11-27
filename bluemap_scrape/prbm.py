"""Decoder for BlueMap's ``.prbm`` hires tile format.

PRBM is BlueMap's variant of PRWM (https://github.com/kchapelier/PRWM).
This decoder follows BlueMap's writer (``core/.../map/hires/PRBMWriter.java``)
and its web loader (``common/webapp/src/js/map/hires/PRBMLoader.js``).

Layout (all multi-byte values in the file's endianness, BlueMap writes little-endian):

    u8   version              (always 1)
    u8   flags                bit7 indexed, bit6 index type (0=u16, 1=u32),
                              bit5 big-endian, bits0-4 attribute count
    u24  value count          number of vertices
    u24  index count          0 for non-indexed geometry (BlueMap never indexes)
    repeated <attribute count> times:
        cstring name          NUL-terminated ASCII
        u8   attribute flags  bit7 type (0=float, 1=int), bit6 normalized,
                              bits4-5 cardinality-1, bits0-3 encoding
        pad to 4 bytes
        values                cardinality * value count elements
    [pad to 4, indices]       only if indexed
    pad to 4
    groups                    (i32 material, i32 start, i32 count)* then i32 -1

BlueMap writes these attributes, one value per vertex, three vertices per triangle:
position (f32 xyz), normal (i8 xyz, normalized), color (u8 rgb, normalized),
uv (f32 xy), ao (u8, normalized), blocklight (i8, raw 0-15), sunlight (i8, raw 0-15).
Group ``start``/``count`` are in vertices; ``material`` indexes ``textures.json``.
"""

from __future__ import annotations

import gzip
import sys
from array import array
from dataclasses import dataclass, field

__all__ = ["Attribute", "Group", "PRBMError", "PRBMTile", "decode", "load", "peek_materials"]

# encoding id -> (array typecode, byte size, max value for normalization)
_ENCODINGS = {
    1: ("f", 4, None),  # float32
    3: ("b", 1, 127),  # int8
    4: ("h", 2, 32767),  # int16
    6: ("i", 4, 2147483647),  # int32
    7: ("B", 1, 255),  # uint8
    8: ("H", 2, 65535),  # uint16
    10: ("I", 4, 4294967295),  # uint32
}

_GZIP_MAGIC = b"\x1f\x8b"


class PRBMError(ValueError):
    """Raised when data is not a valid PRBM tile."""


@dataclass
class Attribute:
    name: str
    cardinality: int
    normalized: bool
    is_integer_type: bool
    raw: array  # flat values, len == cardinality * vertex_count

    def get(self, vertex: int) -> tuple:
        """Values for one vertex, normalized to floats if the attribute is normalized."""
        start = vertex * self.cardinality
        values = self.raw[start : start + self.cardinality]
        if self.normalized:
            max_value = _ENCODINGS[_typecode_to_encoding(self.raw.typecode)][2]
            return tuple(max(v / max_value, -1.0) for v in values)
        return tuple(values)


@dataclass
class Group:
    material: int  # index into textures.json
    start: int  # first vertex
    count: int  # number of vertices


@dataclass
class PRBMTile:
    version: int
    vertex_count: int
    attributes: dict[str, Attribute]
    groups: list[Group]
    indices: array | None = None
    _materials: array | None = field(default=None, repr=False)

    @property
    def triangle_count(self) -> int:
        if self.indices is not None:
            return len(self.indices) // 3
        return self.vertex_count // 3

    def material_of_vertex(self, vertex: int) -> int:
        """Material (texture) index of a vertex, -1 if no group covers it."""
        if self._materials is None:
            materials = array("i", [-1]) * self.vertex_count
            for g in self.groups:
                end = min(g.start + g.count, self.vertex_count)
                for v in range(max(g.start, 0), end):
                    materials[v] = g.material
            self._materials = materials
        return self._materials[vertex]


def _typecode_to_encoding(typecode: str) -> int:
    for enc, (tc, _, _) in _ENCODINGS.items():
        if tc == typecode:
            return enc
    raise KeyError(typecode)


def _align4(pos: int) -> int:
    return (pos + 3) & ~3


def _read_array(data: bytes, pos: int, typecode: str, count: int, big_endian: bool) -> array:
    size = array(typecode).itemsize
    end = pos + size * count
    if end > len(data):
        raise PRBMError(f"unexpected end of data at byte {pos} (need {end - pos} bytes)")
    arr = array(typecode)
    arr.frombytes(data[pos:end])
    if size > 1 and big_endian != (sys.byteorder == "big"):
        arr.byteswap()
    return arr


def decode(data: bytes) -> PRBMTile:
    """Decode a PRBM tile. Gzip-compressed input (``.prbm.gz``) is detected and inflated."""
    if data[:2] == _GZIP_MAGIC:
        data = gzip.decompress(data)
    if len(data) < 8:
        raise PRBMError("data too short for a PRBM header")

    version = data[0]
    flags = data[1]
    if version != 1:
        raise PRBMError(f"unsupported PRBM version {version}")

    indexed = bool(flags >> 7 & 1)
    index_u32 = bool(flags >> 6 & 1)
    big_endian = bool(flags >> 5 & 1)
    attribute_count = flags & 0x1F

    order = "big" if big_endian else "little"
    vertex_count = int.from_bytes(data[2:5], order)
    index_count = int.from_bytes(data[5:8], order)
    if not indexed and index_count:
        raise PRBMError("non-indexed geometry must have an index count of 0")

    pos = 8
    attributes: dict[str, Attribute] = {}
    for _ in range(attribute_count):
        end = data.find(b"\x00", pos)
        if end < 0:
            raise PRBMError("unterminated attribute name")
        name = data[pos:end].decode("ascii")
        pos = end + 1
        if pos >= len(data):
            raise PRBMError(f"missing flags for attribute {name!r}")
        aflags = data[pos]
        pos = _align4(pos + 1)

        encoding = aflags & 0x0F
        if encoding not in _ENCODINGS:
            raise PRBMError(f"attribute {name!r} has unknown encoding {encoding}")
        cardinality = (aflags >> 4 & 0x03) + 1
        typecode = _ENCODINGS[encoding][0]
        raw = _read_array(data, pos, typecode, cardinality * vertex_count, big_endian)
        pos += raw.itemsize * len(raw)
        attributes[name] = Attribute(
            name=name,
            cardinality=cardinality,
            normalized=bool(aflags >> 6 & 1),
            is_integer_type=bool(aflags >> 7 & 1),
            raw=raw,
        )

    indices = None
    if indexed:
        pos = _align4(pos)
        indices = _read_array(data, pos, "I" if index_u32 else "H", index_count, big_endian)
        pos += indices.itemsize * len(indices)

    groups: list[Group] = []
    pos = _align4(pos)
    while pos + 4 <= len(data):
        material = int.from_bytes(data[pos : pos + 4], order, signed=True)
        if material == -1:
            break
        if pos + 12 > len(data):
            raise PRBMError("truncated material group")
        start = int.from_bytes(data[pos + 4 : pos + 8], order, signed=True)
        count = int.from_bytes(data[pos + 8 : pos + 12], order, signed=True)
        groups.append(Group(material, start, count))
        pos += 12

    return PRBMTile(
        version=version,
        vertex_count=vertex_count,
        attributes=attributes,
        groups=groups,
        indices=indices,
    )


def load(path: str) -> PRBMTile:
    """Read and decode a ``.prbm`` or ``.prbm.gz`` file."""
    with open(path, "rb") as f:
        return decode(f.read())


def peek_materials(data: bytes) -> set[int]:
    """Material indices used by a tile, read without decoding the vertex data."""
    if data[:2] == _GZIP_MAGIC:
        data = gzip.decompress(data)
    if len(data) < 8 or data[0] != 1:
        raise PRBMError("not a PRBM version 1 tile")
    flags = data[1]
    indexed = bool(flags >> 7 & 1)
    order = "big" if flags >> 5 & 1 else "little"
    vertex_count = int.from_bytes(data[2:5], order)
    index_count = int.from_bytes(data[5:8], order)
    pos = 8
    for _ in range(flags & 0x1F):
        end = data.find(b"\x00", pos)
        if end < 0 or end + 1 >= len(data):
            raise PRBMError("truncated attribute header")
        aflags = data[end + 1]
        encoding = aflags & 0x0F
        if encoding not in _ENCODINGS:
            raise PRBMError(f"unknown attribute encoding {encoding}")
        pos = _align4(end + 2) + _ENCODINGS[encoding][1] * ((aflags >> 4 & 3) + 1) * vertex_count
    if indexed:
        pos = _align4(pos) + (4 if flags >> 6 & 1 else 2) * index_count
    pos = _align4(pos)
    materials = set()
    while pos + 4 <= len(data):
        material = int.from_bytes(data[pos : pos + 4], order, signed=True)
        if material == -1:
            return materials
        materials.add(material)
        pos += 12
    raise PRBMError("material groups are not terminated")
