"""Unity asset bundles (UnityFS): write one again after a change.

Reading (decompressing) is left to UnityPy in the isolated reader. A changed bundle is written without
compression. Addressables keeps a CRC-32 of every bundle's uncompressed content in its catalog and
refuses a bundle that differs, so four spare bytes are set such that the checksum stays the same
(:func:`keep_crc`) – the catalog needs no change, whatever its format."""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

CHUNK = 0x20000                                   # block size Unity itself uses
_COMBINED, _PAD_AFTER_INFO = 0x40, 0x200          # archive flags
MAX_BUNDLE = 64 * 1024 * 1024


class BundleError(ValueError):
    """Not a bundle Lokingual can change."""


@dataclass
class Bundle:
    version: int
    player: str
    engine: str
    flags: int
    nodes: list[tuple[str, int, int]]             # (name, flags, size) in the order of the data
    data: bytes                                   # uncompressed content of all nodes

    @property
    def asset_node(self) -> int:
        """Index of the only asset file (``CAB-…`` without extension) of the bundle."""
        found = [i for i, (name, _f, _s) in enumerate(self.nodes) if "." not in name]
        if len(found) != 1:
            raise BundleError("unexpected content of the asset bundle")
        return found[0]

    def part(self, index: int) -> bytes:
        start = sum(n[2] for n in self.nodes[:index])
        return self.data[start:start + self.nodes[index][2]]

    def to_bytes(self) -> bytes:
        if self.version not in (6, 7, 8):
            raise BundleError(f"unsupported bundle version {self.version}")
        sizes = [len(self.data[i:i + CHUNK]) for i in range(0, len(self.data), CHUNK)]
        info = b"\0" * 16 + struct.pack(">I", len(sizes)) + b"".join(struct.pack(">IIH", n, n, 0) for n in sizes)
        info += struct.pack(">I", len(self.nodes))
        pos = 0
        for name, flags, size in self.nodes:
            info += struct.pack(">qqI", pos, size, flags) + name.encode("utf-8") + b"\0"
            pos += size
        if pos != len(self.data):
            raise BundleError("the bundle's directory does not match its content")
        flags = _COMBINED | (self.flags & _PAD_AFTER_INFO)
        head = b"UnityFS\0" + struct.pack(">I", self.version) + self.player.encode() + b"\0" + self.engine.encode() + b"\0"
        start = len(head) + 20
        pad = -start % 16 if self.version >= 7 else 0
        end = start + pad + len(info)
        pad2 = -end % 16 if flags & _PAD_AFTER_INFO else 0
        total = end + pad2 + len(self.data)
        return (head + struct.pack(">qIII", total, len(info), len(info), flags) + b"\0" * pad + info
                + b"\0" * pad2 + self.data)


_TABLE = []
for _n in range(256):
    _c = _n
    for _ in range(8):
        _c = _c >> 1 ^ (0xEDB88320 if _c & 1 else 0)
    _TABLE.append(_c)
_BY_TOP = {c >> 24: i for i, c in enumerate(_TABLE)}


def _back(reg: int, byte: int) -> int:
    """The CRC register before ``byte`` was added."""
    i = _BY_TOP[reg >> 24]
    return ((reg ^ _TABLE[i]) << 8 | i ^ byte) & 0xFFFFFFFF


def keep_crc(data: bytes, pos: int, crc: int) -> bytes:
    """``data`` with the 4 bytes at ``pos`` set so that ``zlib.crc32`` of the whole is ``crc``."""
    reg = crc ^ 0xFFFFFFFF
    for b in reversed(data[pos + 4:]):
        reg = _back(reg, b)
    for _ in range(4):
        reg = _back(reg, 0)
    fix = reg ^ zlib.crc32(data[:pos]) ^ 0xFFFFFFFF
    out = data[:pos] + fix.to_bytes(4, "little") + data[pos + 4:]
    if zlib.crc32(out) != crc:
        raise BundleError("the checksum of the bundle could not be kept")
    return out


# ------------------------------------------------------------------ isolated reader
def unpack(path: str) -> dict:
    """Plain data of a bundle (runs in the reader process only: native decompression)."""
    import base64

    import UnityPy

    from ...core.fsutil import long_path

    f = UnityPy.load(long_path(path)).file
    if getattr(f, "signature", "") != "UnityFS":
        raise BundleError("not a UnityFS bundle")
    nodes, parts, total = [], [], 0
    for name, entry in f.files.items():
        reader = getattr(entry, "reader", entry)
        reader.Position = 0
        raw = bytes(reader.read_bytes(reader.Length))
        total += len(raw)
        if total > MAX_BUNDLE:
            raise BundleError("the bundle is too large")
        nodes.append([name, int(getattr(entry, "flags", 0) or 0), len(raw)])
        parts.append(raw)
    return {"version": int(f.version), "player": f.version_player, "engine": f.version_engine,
            "flags": int(f.dataflags), "nodes": nodes, "data": base64.b64encode(b"".join(parts)).decode("ascii")}


def from_json(raw: dict) -> Bundle:
    import base64

    return Bundle(int(raw["version"]), str(raw["player"]), str(raw["engine"]), int(raw["flags"]),
                  [(str(n), int(f), int(s)) for n, f, s in raw["nodes"]], base64.b64decode(raw["data"]))
