"""Little-endian reading helpers and Unreal ``FString`` (de)serialisation.

Every read is bounds-checked: a truncated or manipulated file raises ``ValueError`` instead of
returning garbage or allocating huge buffers."""
from __future__ import annotations

import struct

MAX_STRING = 1 << 20          # characters; nothing we read legitimately comes near this


class Reader:
    """Sequential reader over ``bytes`` (or a ``memoryview``)."""

    def __init__(self, data, pos: int = 0, what: str = "data") -> None:
        self.data = data
        self.pos = pos
        self.what = what

    def need(self, n: int) -> None:
        if n < 0 or self.pos < 0 or self.pos + n > len(self.data):
            raise ValueError(f"{self.what}: unexpected end of data at offset {self.pos} (wanted {n} bytes)")

    def raw(self, n: int) -> bytes:
        self.need(n)
        v = bytes(self.data[self.pos:self.pos + n])
        self.pos += n
        return v

    def _unpack(self, fmt: str, n: int):
        self.need(n)
        v = struct.unpack_from(fmt, self.data, self.pos)[0]
        self.pos += n
        return v

    def u8(self) -> int:
        return self._unpack("<B", 1)

    def i8(self) -> int:
        return self._unpack("<b", 1)

    def u16(self) -> int:
        return self._unpack("<H", 2)

    def u32(self) -> int:
        return self._unpack("<I", 4)

    def i32(self) -> int:
        return self._unpack("<i", 4)

    def u64(self) -> int:
        return self._unpack("<Q", 8)

    def i64(self) -> int:
        return self._unpack("<q", 8)

    def fstring(self) -> str:
        """An ``FString``: ``i32 n``; n > 0: n one-byte characters, n < 0: -n UTF-16 characters, the
        count including a null terminator. Some writers (the directory index of pak v12) leave the
        terminator out, so a missing one is accepted."""
        n = self.i32()
        if n == 0:
            return ""
        if n > 0:
            if n > MAX_STRING:
                raise ValueError(f"{self.what}: string too long ({n})")
            b = self.raw(n)
            if b.endswith(b"\0"):
                b = b[:-1]
            return decode_ansi(b)
        if n < -MAX_STRING:
            raise ValueError(f"{self.what}: string too long ({-n})")
        b = self.raw(-2 * n)
        if b.endswith(b"\0\0"):
            b = b[:-2]
        return b.decode("utf-16-le", errors="replace")


def decode_ansi(b: bytes) -> str:
    """One-byte FString payload: ASCII in practice; UTF-8 for some tools, else Latin-1."""
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("latin-1")


def write_fstring(s: str) -> bytes:
    """``FString`` with null terminator: ASCII as one-byte characters, anything else as UTF-16."""
    if s == "":
        return struct.pack("<i", 0)
    if s.isascii():
        b = s.encode("ascii") + b"\0"
        return struct.pack("<i", len(b)) + b
    b = s.encode("utf-16-le") + b"\0\0"
    return struct.pack("<i", -(len(b) // 2)) + b


def read_fstring_at(data, pos: int, max_chars: int = MAX_STRING) -> tuple[str, int] | None:
    """Try to read a null-terminated ``FString`` at ``pos``; (text, end) or None when the bytes
    there are no plausible FString (used when scanning raw package data)."""
    if pos < 0 or pos + 4 > len(data):
        return None
    n = struct.unpack_from("<i", data, pos)[0]
    if n == 0:
        return "", pos + 4
    if 0 < n <= max_chars:
        end = pos + 4 + n
        if end > len(data) or data[end - 1] != 0:
            return None
        return decode_ansi(bytes(data[pos + 4:end - 1])), end
    if -max_chars <= n < 0:
        end = pos + 4 - 2 * n
        if end > len(data) or data[end - 2] != 0 or data[end - 1] != 0:
            return None
        return bytes(data[pos + 4:end - 2]).decode("utf-16-le", errors="replace"), end
    return None
