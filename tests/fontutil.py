"""Minimal font files for tests: an sfnt with just a cmap (format 4 + 12), as TTF, TTC or WOFF."""
import struct
import zlib


def _runs(cps):
    runs = []
    for c in sorted(cps):
        if runs and c == runs[-1][1] + 1:
            runs[-1][1] = c
        else:
            runs.append([c, c])
    return runs


def cmap_table(chars: str) -> bytes:
    cps = {ord(c) for c in chars}
    bmp = [r for r in _runs(c for c in cps if c <= 0xFFFE)] + [[0xFFFF, 0xFFFF]]
    n = len(bmp)
    glyph, deltas = 1, []
    for s, e in bmp[:-1]:
        deltas.append((glyph - s) & 0xFFFF)
        glyph += e - s + 1
    deltas.append(1)
    f4 = struct.pack(">HHHHHHH", 4, 0, 0, 2 * n, 0, 0, 0)
    f4 += struct.pack(f">{n}H", *[e for _, e in bmp]) + b"\0\0"
    f4 += struct.pack(f">{n}H", *[s for s, _ in bmp])
    f4 += struct.pack(f">{n}H", *deltas) + struct.pack(f">{n}H", *([0] * n))
    f4 = f4[:2] + struct.pack(">H", len(f4)) + f4[4:]
    big = _runs(c for c in cps if c > 0xFFFF)
    f12 = struct.pack(">HHIII", 12, 0, 16 + 12 * len(big), 0, len(big))
    for i, (s, e) in enumerate(big):
        f12 += struct.pack(">III", s, e, 1000 + i)
    head = struct.pack(">HH", 0, 2) + struct.pack(">HHI", 3, 1, 20) + struct.pack(">HHI", 3, 10, 20 + len(f4))
    return head + f4 + f12


def ttf(chars: str) -> bytes:
    cmap = cmap_table(chars)
    return struct.pack(">IHHHH", 0x00010000, 1, 16, 0, 0) + struct.pack(">4sIII", b"cmap", 0, 28, len(cmap)) + cmap


def ttc(*fonts_chars: str) -> bytes:
    parts = [ttf(c) for c in fonts_chars]
    head_len = 12 + 4 * len(parts)
    offs, pos, body = [], head_len, b""
    for p in parts:
        # table offsets inside a TTC are from the start of the file
        num = struct.unpack(">H", p[4:6])[0]
        fixed = bytearray(p)
        for i in range(num):
            o = 12 + 16 * i + 8
            fixed[o:o + 4] = struct.pack(">I", struct.unpack(">I", p[o:o + 4])[0] + pos)
        offs.append(pos)
        body += bytes(fixed)
        pos += len(p)
    return b"ttcf" + struct.pack(">HHI", 1, 0, len(parts)) + struct.pack(f">{len(parts)}I", *offs) + body


def woff(chars: str) -> bytes:
    cmap = cmap_table(chars)
    comp = zlib.compress(cmap)
    head = b"wOFF" + struct.pack(">IIHHIHHIIIII", 0x00010000, 0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0)
    assert len(head) == 44
    return head + struct.pack(">4sIIII", b"cmap", 64, len(comp), len(cmap), 0) + comp
