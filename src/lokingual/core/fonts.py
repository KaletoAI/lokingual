"""Which characters a font has (its cmap), without third-party libraries: TrueType/OpenType
(.ttf/.otf), collections (.ttc: the first font, the one games load) and WOFF 1 (.woff). WOFF2 needs Brotli and is
reported as unreadable.

Used to check whether the fonts of a game can show the characters of the translations, and to
find installed fonts that can (replacement font)."""
from __future__ import annotations

import io
import os
import struct
import sys
import zlib
from collections import Counter
from dataclasses import dataclass, field
from typing import BinaryIO, Callable, Iterable

FONT_EXTS = (".ttf", ".otf", ".ttc", ".otc", ".woff", ".woff2")
CMAP_MAX = 16 << 20            # a cmap larger than this is not real
SCAN_MAX_FILES = 4000          # installed fonts looked at when suggesting a replacement
_SKIP_CHARS = set("\n\r\t\u00a0\u200b\u200c\u200d\u2060\ufeff")
PREFERRED = ("notosans-regular", "dejavusans", "liberationsans-regular", "arial", "segoeui", "opensans-regular",
             "roboto-regular", "notosanscjk", "notosansjp-regular", "ubuntu-r", "cantarell-regular", "freesans",
             "helvetica", "verdana", "tahoma")


class FontError(ValueError):
    pass


def _read(f: BinaryIO, offset: int, n: int) -> bytes:
    f.seek(offset)
    data = f.read(n)
    if len(data) != n:
        raise FontError("file ends early")
    return data


def _sfnt_tables(f: BinaryIO, base: int) -> dict[bytes, tuple[int, int]]:
    num = struct.unpack(">H", _read(f, base + 4, 2))[0]
    if num > 200:
        raise FontError("too many tables")
    out = {}
    raw = _read(f, base + 12, 16 * num)
    for i in range(num):
        tag, _chk, off, length = struct.unpack(">4sIII", raw[16 * i:16 * i + 16])
        out[tag] = (off, length)
    return out


MAX_SUBTABLES = 16             # Unicode subtables looked at per font
MAX_GROUPS = 200_000           # ranges read per subtable (real fonts: a few thousand)
MAX_INDEXED = 0x10000          # codes looked up one by one per format-4 subtable (BMP size)


def _set_of(ranges: list[tuple[int, int]]) -> set[int]:
    """Code points of possibly overlapping ``(first, last)`` ranges: merged first, so a font
    repeating huge ranges costs no more than one."""
    out: set[int] = set()
    last = -1
    for s, e in sorted(ranges):
        s = max(s, last + 1)
        if s <= e:
            out.update(range(s, e + 1))
            last = e
    return out


def _parse_cmap(data: bytes) -> set[int]:
    if len(data) < 4:
        raise FontError("cmap too short")
    _ver, num = struct.unpack(">HH", data[:4])
    ranges: list[tuple[int, int]] = []
    singles: set[int] = set()
    seen = set()
    found = symbol = False
    for i in range(num):
        if 4 + 8 * i + 8 > len(data) or len(seen) >= MAX_SUBTABLES:
            break
        pid, eid, off = struct.unpack(">HHI", data[4 + 8 * i:12 + 8 * i])
        unicode_table = pid == 0 or (pid == 3 and eid in (0, 1, 10))
        if not unicode_table or off in seen or off + 2 > len(data):
            continue
        seen.add(off)
        fmt = struct.unpack(">H", data[off:off + 2])[0]
        try:
            if fmt == 4:
                _fmt4(data, off, ranges, singles)
            elif fmt in (12, 13):
                _fmt12(data, off, ranges)
            elif fmt == 6:
                singles |= _fmt6(data, off)
            elif fmt == 0:
                singles |= {c for c in range(256) if data[off + 6 + c]}
            else:
                continue
            found = True
            symbol = symbol or (pid == 3 and eid == 0)
        except (struct.error, IndexError):
            continue
    if not found:
        raise FontError("no Unicode character map")
    cps = _set_of(ranges) | singles
    if symbol:                                 # symbol font: codes live at U+F000–F0FF
        cps |= {c - 0xF000 for c in cps if 0xF020 <= c <= 0xF0FF}
    return cps


def _fmt4(d: bytes, off: int, ranges: list, singles: set) -> None:
    seg2 = struct.unpack(">H", d[off + 6:off + 8])[0]
    n = seg2 // 2
    ends = struct.unpack(f">{n}H", d[off + 14:off + 14 + seg2])
    starts_off = off + 16 + seg2
    starts = struct.unpack(f">{n}H", d[starts_off:starts_off + seg2])
    deltas = struct.unpack(f">{n}h", d[starts_off + seg2:starts_off + 2 * seg2])
    ro_off = starts_off + 2 * seg2
    offsets = struct.unpack(f">{n}H", d[ro_off:ro_off + seg2])
    budget = MAX_INDEXED
    for i in range(n):
        s, e = starts[i], ends[i]
        if s == 0xFFFF or s > e:
            continue
        if offsets[i] == 0:                    # glyph = code + delta: one code may map to glyph 0
            zero = (-deltas[i]) & 0xFFFF
            if s <= zero <= e:
                ranges += [(s, zero - 1), (zero + 1, e)]
            else:
                ranges.append((s, e))
            continue
        budget -= e - s + 1
        if budget < 0:
            raise FontError("damaged character map")
        for c in range(s, e + 1):
            p = ro_off + 2 * i + offsets[i] + 2 * (c - s)
            if p + 2 > len(d):
                break
            glyph = struct.unpack(">H", d[p:p + 2])[0]
            if glyph and (glyph + deltas[i]) & 0xFFFF:
                singles.add(c)


def _fmt12(d: bytes, off: int, ranges: list) -> None:
    fmt = struct.unpack(">H", d[off:off + 2])[0]
    n = struct.unpack(">I", d[off + 12:off + 16])[0]
    n = min(n, (len(d) - off - 16) // 12)
    if n > MAX_GROUPS:
        raise FontError("damaged character map")
    for i in range(n):
        s, e, g = struct.unpack(">III", d[off + 16 + 12 * i:off + 28 + 12 * i])
        if s > e or s > 0x10FFFF or (fmt == 13 and g == 0):
            continue
        ranges.append((s, min(e, 0x10FFFF)))


def _fmt6(d: bytes, off: int) -> set[int]:
    first, count = struct.unpack(">HH", d[off + 6:off + 10])
    glyphs = struct.unpack(f">{count}H", d[off + 10:off + 10 + 2 * count])
    return {first + i for i, g in enumerate(glyphs) if g}


def _sfnt_cmap(f: BinaryIO, base: int) -> set[int]:
    tables = _sfnt_tables(f, base)
    if b"cmap" not in tables:
        raise FontError("no character map")
    off, length = tables[b"cmap"]
    if length > CMAP_MAX:
        raise FontError("character map too large")
    return _parse_cmap(_read(f, off, length))


def _woff_cmap(f: BinaryIO) -> set[int]:
    head = _read(f, 0, 44)
    num = struct.unpack(">H", head[12:14])[0]
    if num > 200:
        raise FontError("too many tables")
    raw = _read(f, 44, 20 * num)
    for i in range(num):
        tag, off, comp, orig, _chk = struct.unpack(">4sIIII", raw[20 * i:20 * i + 20])
        if tag != b"cmap":
            continue
        if orig > CMAP_MAX or comp > CMAP_MAX:
            raise FontError("character map too large")
        data = _read(f, off, comp)
        if comp < orig:
            try:
                data = zlib.decompressobj().decompress(data, orig)
            except zlib.error as e:
                raise FontError(f"damaged WOFF: {e}") from None
        return _parse_cmap(data)
    raise FontError("no character map")


def read_cmap(f: BinaryIO) -> set[int]:
    """Code points of a font file (open in binary mode, seekable)."""
    magic = _read(f, 0, 4)
    if magic in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"):
        return _sfnt_cmap(f, 0)
    if magic == b"ttcf":
        n = struct.unpack(">I", _read(f, 8, 4))[0]
        if not 0 < n <= 64:
            raise FontError("bad font collection")
        # games and Ren'Py load the first font of a collection
        return _sfnt_cmap(f, struct.unpack(">I", _read(f, 12, 4))[0])
    if magic == b"wOFF":
        return _woff_cmap(f)
    if magic == b"wOF2":
        raise FontError("WOFF2 fonts cannot be checked")
    raise FontError("not a font file")


def cmap_of_file(path: str) -> set[int]:
    try:
        with open(path, "rb") as f:
            return read_cmap(f)
    except OSError as e:
        raise FontError(str(e)) from None
    except struct.error:
        raise FontError("damaged font file") from None


def cmap_of_bytes(data: bytes) -> set[int]:
    try:
        return read_cmap(io.BytesIO(data))
    except struct.error:
        raise FontError("damaged font file") from None


# ------------------------------------------------------------------ checks
def used_chars(texts: Iterable[str]) -> Counter:
    """character -> number of texts that use it (whitespace and invisible marks left out)."""
    c: Counter = Counter()
    for t in texts:
        c.update(ch for ch in set(t) if ch not in _SKIP_CHARS and not ch.isspace() and ord(ch) >= 0x20)
    return c


@dataclass
class FontReport:
    label: str                         # path relative to the game, or "<archive>: path"
    missing: dict[str, int] = field(default_factory=dict)   # char -> texts using it
    error: str = ""                    # the font could not be read

    @property
    def ok(self) -> bool:
        return not self.error and not self.missing

    def summary(self, limit: int = 20) -> str:
        if self.error:
            return f"not checked: {self.error}"
        if not self.missing:
            return "all characters present"
        chars = sorted(self.missing, key=lambda ch: -self.missing[ch])
        shown = " ".join(chars[:limit]) + (" …" if len(chars) > limit else "")
        texts = max(self.missing.values())
        return f"{len(chars)} character(s) missing: {shown} (used in up to {texts:,} translations)"


def check(fonts: Iterable[tuple[str, Callable[[], set[int]]]], needed: Counter) -> list[FontReport]:
    """One report per ``(label, cmap loader)``."""
    out = []
    for label, load in fonts:
        try:
            cps = load()
        except FontError as e:
            out.append(FontReport(label, error=str(e)))
            continue
        out.append(FontReport(label, {ch: n for ch, n in needed.items() if ord(ch) not in cps}))
    return out


def find_font_files(root: str, max_depth: int = 4, limit: int = 200) -> list[str]:
    """Font files under ``root`` (relative paths, sorted), not following links."""
    out = []
    root = os.path.abspath(root)
    base_depth = root.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if dirpath.count(os.sep) - base_depth >= max_depth:
            dirnames[:] = []
        dirnames.sort()
        for fn in sorted(filenames):
            if fn.lower().endswith(FONT_EXTS):
                full = os.path.join(dirpath, fn)
                if os.path.isfile(full) and not os.path.islink(full):
                    out.append(os.path.relpath(full, root))
                    if len(out) >= limit:
                        return out
    return out


# ------------------------------------------------------------------ installed fonts
def system_font_dirs() -> list[str]:
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        win = os.environ.get("WINDIR", r"C:\Windows")
        local = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        dirs = [os.path.join(win, "Fonts"), os.path.join(local, "Microsoft", "Windows", "Fonts")]
    elif sys.platform == "darwin":
        dirs = ["/System/Library/Fonts", "/Library/Fonts", os.path.join(home, "Library", "Fonts")]
    else:
        data = os.environ.get("XDG_DATA_HOME", os.path.join(home, ".local", "share"))
        dirs = ["/usr/share/fonts", "/usr/local/share/fonts", os.path.join(data, "fonts"),
                os.path.join(home, ".fonts")]
    return [d for d in dirs if os.path.isdir(d)]


def _rank(path: str) -> tuple:
    name = os.path.splitext(os.path.basename(path))[0].lower().replace(" ", "")
    pref = next((i for i, p in enumerate(PREFERRED) if name.startswith(p)), len(PREFERRED))
    styled = any(w in name for w in ("bold", "italic", "oblique", "light", "thin", "black", "condensed", "mono",
                                     "narrow", "semi", "extra", "medium", "heavy"))
    return (styled, pref, path.lower().endswith((".ttc", ".otc")), len(name), name)


def suggest_fonts(needed: Iterable[str], dirs: list[str] | None = None, limit: int = 12,
                  should_stop: Callable[[], bool] = lambda: False) -> list[str]:
    """Installed font files (TTF/OTF; Ren'Py cannot use WOFF) that have every character of
    ``needed``, best first: regular sans fonts that are common on all systems."""
    want = {ord(ch) for ch in needed}
    found = []
    seen = 0
    for d in dirs if dirs is not None else system_font_dirs():
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames.sort()
            for fn in sorted(filenames):
                if not fn.lower().endswith((".ttf", ".otf", ".ttc")):
                    continue
                seen += 1
                if seen > SCAN_MAX_FILES or should_stop():
                    return sorted(found, key=_rank)[:limit]
                path = os.path.join(dirpath, fn)
                try:
                    if want <= cmap_of_file(path):
                        found.append(path)
                except FontError:
                    continue
    return sorted(found, key=_rank)[:limit]
