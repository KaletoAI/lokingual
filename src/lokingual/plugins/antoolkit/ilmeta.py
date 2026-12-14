"""Just enough of ECMA-335 (the .NET assembly format) to patch a game's ``Assembly-CSharp.dll`` in place.

Reads the PE sections, the CLI header, the ``#~``, ``#Strings`` and ``#Blob`` streams and the metadata
tables up to StandAloneSig (0x11): enough to name types, fields and methods, find method bodies and
read local variable signatures. Anything unexpected raises :class:`Bad`; callers turn that into
"leave the bytes alone".
"""
from __future__ import annotations

import struct


class Bad(Exception):
    """The bytes are not an assembly this reader understands."""


def u16(d: bytes, o: int) -> int:
    if o < 0 or o + 2 > len(d):
        raise Bad
    return struct.unpack_from("<H", d, o)[0]


def u32(d: bytes, o: int) -> int:
    if o < 0 or o + 4 > len(d):
        raise Bad
    return struct.unpack_from("<I", d, o)[0]


# Coded index groups: (tables, tag bits). ECMA-335 II.24.2.6.
_TYPE_DEF_OR_REF = ((0x02, 0x01, 0x1B), 2)
_RESOLUTION_SCOPE = ((0x00, 0x1A, 0x23, 0x01), 2)
_MEMBER_REF_PARENT = ((0x02, 0x01, 0x1A, 0x06, 0x1B), 3)
_HAS_CONSTANT = ((0x04, 0x08, 0x17), 2)
_HAS_CUSTOM_ATTRIBUTE = ((0x06, 0x04, 0x01, 0x02, 0x08, 0x09, 0x0A, 0x00, 0x0E, 0x17, 0x14, 0x11, 0x1A,
                          0x1B, 0x20, 0x23, 0x26, 0x27, 0x28, 0x2A, 0x2C, 0x2B), 5)
_CUSTOM_ATTRIBUTE_TYPE = ((0x06, 0x0A), 3)
_HAS_FIELD_MARSHAL = ((0x04, 0x08), 1)
_HAS_DECL_SECURITY = ((0x02, 0x06, 0x20), 2)

# Tables before StandAloneSig that are not read but must be skipped exactly.
_UNSUPPORTED = (0x03, 0x05, 0x07)                 # FieldPtr, MethodPtr, ParamPtr ("#-" style)


class Assembly:
    def __init__(self, d: bytes) -> None:
        self.d = d
        pe = u32(d, 0x3C)
        if d[pe:pe + 4] != b"PE\0\0":
            raise Bad
        coff = pe + 4
        n_sections = u16(d, coff + 2)
        opt_size = u16(d, coff + 16)
        opt = coff + 20
        magic = u16(d, opt)
        if magic not in (0x10B, 0x20B):
            raise Bad
        dirs = opt + (96 if magic == 0x10B else 112)
        cli_rva = u32(d, dirs + 14 * 8)
        self.sections = []
        sec = opt + opt_size
        for i in range(n_sections):
            s = sec + 40 * i
            self.sections.append((u32(d, s + 12), max(u32(d, s + 8), u32(d, s + 16)), u32(d, s + 20)))
        cli = self.offset(cli_rva)
        root = self.offset(u32(d, cli + 8))
        if u32(d, root) != 0x424A5342:
            raise Bad
        vlen = u32(d, root + 12)
        p = root + 16 + vlen
        n_streams = u16(d, p + 2)
        p += 4
        streams = {}
        for _ in range(n_streams):
            off, size = u32(d, p), u32(d, p + 4)
            end = d.find(b"\0", p + 8, p + 8 + 32)
            if end < 0:
                raise Bad
            name = d[p + 8:end].decode("ascii", "replace")
            streams[name] = (root + off, size)
            p = p + 8 + ((end - (p + 8)) // 4 + 1) * 4
        if "#~" not in streams or "#Strings" not in streams:
            raise Bad                             # "#-" (uncompressed tables) is not supported
        self.strings_at = streams["#Strings"][0]
        self.blob_at, self.blob_size = streams.get("#Blob", (0, 0))
        self._tables(streams["#~"][0])

    # -------------------------------------------------------------- heaps
    def offset(self, rva: int) -> int:
        for va, size, raw in self.sections:
            if va <= rva < va + size:
                off = raw + rva - va
                if off >= len(self.d):
                    raise Bad
                return off
        raise Bad

    def string(self, index: int) -> str:
        start = self.strings_at + index
        end = self.d.find(b"\0", start)
        if index < 0 or end < 0:
            raise Bad
        return self.d[start:end].decode("utf-8", "replace")

    def blob(self, index: int) -> bytes:
        if not 0 <= index < self.blob_size:
            raise Bad
        p = self.blob_at + index
        b = self.d[p] if p < len(self.d) else None
        if b is None:
            raise Bad
        if b & 0x80 == 0:
            n, head = b, 1
        elif b & 0xC0 == 0x80:
            n, head = ((b & 0x3F) << 8) | self.d[p + 1], 2
        elif b & 0xE0 == 0xC0:
            n, head = ((b & 0x1F) << 24) | (self.d[p + 1] << 16) | (self.d[p + 2] << 8) | self.d[p + 3], 4
        else:
            raise Bad
        if index + head + n > self.blob_size:
            raise Bad
        return bytes(self.d[p + head:p + head + n])

    # -------------------------------------------------------------- tables
    def _tables(self, t: int) -> None:
        d = self.d
        if t + 24 > len(d):
            raise Bad
        heaps = d[t + 6]
        valid = struct.unpack_from("<Q", d, t + 8)[0]
        rows = [0] * 64
        p = t + 24
        for i in range(64):
            if valid >> i & 1:
                rows[i] = u32(d, p)
                p += 4
        if heaps & 0x40:
            p += 4                                 # extra data after the row counts
        if any(rows[i] for i in _UNSUPPORTED):
            raise Bad
        s = 4 if heaps & 1 else 2
        g = 4 if heaps & 2 else 2
        b = 4 if heaps & 4 else 2

        def idx(table: int) -> int:
            return 2 if rows[table] < 0x10000 else 4

        def coded(group: tuple[tuple[int, ...], int]) -> int:
            tables, bits = group
            return 2 if max(rows[x] for x in tables) < (1 << (16 - bits)) else 4

        sizes = {
            0x00: 2 + s + 3 * g,                                        # Module
            0x01: coded(_RESOLUTION_SCOPE) + 2 * s,                     # TypeRef
            0x02: 4 + 2 * s + coded(_TYPE_DEF_OR_REF) + idx(0x04) + idx(0x06),  # TypeDef
            0x04: 2 + s + b,                                            # Field
            0x06: 8 + s + b + idx(0x08),                                # MethodDef
            0x08: 4 + s,                                                # Param
            0x09: idx(0x02) + coded(_TYPE_DEF_OR_REF),                  # InterfaceImpl
            0x0A: coded(_MEMBER_REF_PARENT) + s + b,                    # MemberRef
            0x0B: 2 + coded(_HAS_CONSTANT) + b,                         # Constant
            0x0C: coded(_HAS_CUSTOM_ATTRIBUTE) + coded(_CUSTOM_ATTRIBUTE_TYPE) + b,  # CustomAttribute
            0x0D: coded(_HAS_FIELD_MARSHAL) + b,                        # FieldMarshal
            0x0E: 2 + coded(_HAS_DECL_SECURITY) + b,                    # DeclSecurity
            0x0F: 6 + idx(0x02),                                        # ClassLayout
            0x10: 4 + idx(0x04),                                        # FieldLayout
            0x11: b,                                                    # StandAloneSig
        }
        start = {}
        for i in sorted(sizes):
            start[i] = p
            p += rows[i] * sizes[i]
        if p > len(d):
            raise Bad
        self._b = b

        def read(o: int, n: int) -> int:
            return u16(d, o) if n == 2 else u32(d, o)

        self.fields = []                           # 1-based row -> name
        for r in range(rows[0x04]):
            self.fields.append(self.string(read(start[0x04] + r * sizes[0x04] + 2, s)))
        self.methods = []                          # (name, rva)
        for r in range(rows[0x06]):
            o = start[0x06] + r * sizes[0x06]
            self.methods.append((self.string(read(o + 8, s)), u32(d, o)))
        self.sigs = [read(start[0x11] + r * sizes[0x11], b) for r in range(rows[0x11])]   # blob indices
        self.types = {}                            # (namespace, name) -> (field rows, method rows)
        self.duplicates = set()
        f_i, m_i = idx(0x04), idx(0x06)
        tdor = coded(_TYPE_DEF_OR_REF)
        raw = []
        for r in range(rows[0x02]):
            o = start[0x02] + r * sizes[0x02] + 4
            name = self.string(read(o, s))
            ns = self.string(read(o + s, s))
            o += 2 * s + tdor
            raw.append((ns, name, read(o, f_i), read(o + f_i, m_i)))
        for i, (ns, name, f, m) in enumerate(raw):
            f_end = raw[i + 1][2] if i + 1 < len(raw) else rows[0x04] + 1
            m_end = raw[i + 1][3] if i + 1 < len(raw) else rows[0x06] + 1
            if (ns, name) in self.types:
                self.duplicates.add((ns, name))
            self.types[(ns, name)] = (range(f, f_end), range(m, m_end))

    # -------------------------------------------------------------- lookups
    def field_token(self, type_key: tuple[str, str], name: str) -> int | None:
        hits = [r for r in self.types.get(type_key, (range(0), range(0)))[0]
                if 0 < r <= len(self.fields) and self.fields[r - 1] == name]
        return 0x04000000 | hits[0] if len(hits) == 1 else None

    def method_rows(self, type_key: tuple[str, str], name: str) -> list[int]:
        return [r for r in self.types.get(type_key, (range(0), range(0)))[1]
                if 0 < r <= len(self.methods) and self.methods[r - 1][0] == name]

    def method(self, type_key: tuple[str, str], name: str) -> "MethodBody | None":
        """The body of the single method ``name`` of the type; None when absent. Raises Bad when it
        is not unique, the type name is ambiguous or the body cannot be read."""
        if type_key in self.duplicates:
            raise Bad
        rows = self.method_rows(type_key, name)
        if not rows:
            return None
        if len(rows) != 1:
            raise Bad
        rva = self.methods[rows[0] - 1][1]
        if not rva:
            raise Bad
        body = method_body(self.d, self.offset(rva))
        if body is None:
            raise Bad
        return body

    def local_sig(self, token: int) -> bytes:
        """The LocalVarSig blob of a StandAloneSig token (0x11xxxxxx)."""
        if token >> 24 != 0x11 or not 0 < (token & 0xFFFFFF) <= len(self.sigs):
            raise Bad
        return self.blob(self.sigs[(token & 0xFFFFFF) - 1])


class MethodBody:
    """A method body: ``header`` is its file offset, ``code`` the IL range [start, end). Fat bodies
    have ``locals_token`` (0 = none) and the offset of that token in the file."""

    def __init__(self, header: int, start: int, end: int, fat: bool, locals_token: int = 0) -> None:
        self.header, self.start, self.end, self.fat, self.locals_token = header, start, end, fat, locals_token

    @property
    def locals_at(self) -> int:
        return self.header + 8


def method_body(d: bytes, off: int) -> MethodBody | None:
    """The method body at file offset ``off`` (tiny or fat header), or None."""
    if not 0 <= off < len(d):
        return None
    first = d[off]
    if first & 3 == 2:                             # tiny
        start, size = off + 1, first >> 2
        fat, tok = False, 0
    elif first & 3 == 3 and off + 12 <= len(d):    # fat
        start, size = off + (d[off + 1] >> 4) * 4, u32(d, off + 4)
        fat, tok = True, u32(d, off + 8)
    else:
        return None
    if start <= off or start + size > len(d):
        return None
    return MethodBody(off, start, start + size, fat, tok)


def method_code_range(d: bytes, off: int) -> tuple[int, int] | None:
    """(start, end) of the IL code of the method body at file offset ``off``."""
    body = method_body(d, off)
    return None if body is None else (body.start, body.end)
