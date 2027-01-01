"""Cooked Unreal Engine 5 data tables whose columns are all strings (``.uasset`` + ``.uexp``).

With unversioned properties a row is ``FName, u16 header, FString …``. The header says how many columns
follow (upper 7 bits) and whether a mask of empty ones comes first (bit 7). Everything else is rejected,
so a table that changed its columns gives an error instead of damaged data. Changing texts touches the
strings, the size of the object and the end of the file; row names and all other bytes stay."""
from __future__ import annotations

import struct
from dataclasses import dataclass

from ..conan.binary import read_fstring_at, write_fstring

PACKAGE_TAG = b"\xc1\x83\x2a\x9e"
_TABLE_HEADER = b"\x00\x03"              # one property: the row type
_MAX_TEXT = 100_000


@dataclass
class Row:
    name: str
    head: bytes                          # row name, header and mask as stored
    texts: list[str | None]              # None: an empty column, stored in the mask only


@dataclass
class DataTable:
    what: str
    asset: bytes
    start: bytes                         # everything in front of the rows
    size: int                            # of the .uexp file
    rows: list[Row]


def _names(asset: bytes, what: str) -> list[str]:
    """The package's name table. The summary has: package path, flags, number and offset of the names."""
    at = asset.find(b"/Game/", 0, 4096)
    path = read_fstring_at(asset, at - 4, 1000) if at >= 4 else None
    if asset[:4] != PACKAGE_TAG or path is None:
        raise ValueError(f"{what}: not a cooked Unreal package")
    count, pos = struct.unpack_from("<ii", asset, path[1] + 4)
    if not 0 < count <= 1_000_000 or not 0 < pos < len(asset):
        raise ValueError(f"{what}: unknown package format")
    out = []
    for _ in range(count):
        name = read_fstring_at(asset, pos, 2000)
        if name is None:
            raise ValueError(f"{what}: damaged name table")
        out.append(name[0])
        pos = name[1] + 4                # + hashes
    return out


def parse_table(asset: bytes, data: bytes, what: str = "table") -> DataTable:
    names = _names(asset, what)
    if data[:2] != _TABLE_HEADER or data[-4:] != PACKAGE_TAG or len(data) < 18 or data[6:10] != b"\0" * 4:
        raise ValueError(f"{what}: not a data table of the known format")
    count = struct.unpack_from("<i", data, 10)[0]
    pos, end, rows = 14, len(data) - 4, []
    try:
        for _ in range(count):
            first = pos
            index, number, header = struct.unpack_from("<iiH", data, pos)
            pos += 10
            columns = header >> 9
            if header & 0x17F != 0x100 or not 1 <= columns <= 8 or not 0 <= index < len(names) or number < 0:
                raise ValueError(f"{what}: unknown row format")
            mask = 0
            if header & 0x80:
                mask = data[pos]
                pos += 1
            head = data[first:pos]
            texts: list[str | None] = []
            for c in range(columns):
                if mask >> c & 1:
                    texts.append(None)
                    continue
                text = read_fstring_at(data, pos, _MAX_TEXT)
                if text is None or text[1] > end:
                    raise ValueError(f"{what}: damaged text in row {names[index]}")
                texts.append(text[0])
                pos = text[1]
            rows.append(Row(names[index] + (f"_{number - 1}" if number else ""), head, texts))
    except (struct.error, IndexError) as e:
        raise ValueError(f"{what}: the table ends too early") from e
    if count < 0 or pos != end:
        raise ValueError(f"{what}: unknown data after the rows")
    return DataTable(what, asset, data[:14], len(data), rows)


def write_table(table: DataTable) -> tuple[bytes, bytes]:
    """(.uasset, .uexp) with the texts of ``table.rows``."""
    data = bytearray(table.start)
    for row in table.rows:
        data += row.head
        for text in row.texts:
            if text is not None:
                data += write_fstring(text)
    data += PACKAGE_TAG
    asset = bytearray(table.asset)
    # size of the object, and where its data ends: both must be there exactly once
    for old, new in ((table.size - 4, len(data) - 4),
                     (len(asset) + table.size - 4, len(asset) + len(data) - 4)):
        raw = struct.pack("<q", old)
        at = table.asset.find(raw)
        if at < 0 or table.asset.find(raw, at + 1) >= 0:
            raise ValueError(f"{table.what}: the size fields of the package were not found")
        asset[at:at + 8] = struct.pack("<q", new)
    return bytes(asset), bytes(data)
