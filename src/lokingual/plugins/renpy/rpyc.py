"""Read compiled Ren'Py scripts (``.rpyc``) and ``.rpa`` archives without running any game code.

``.rpyc`` files and ``.rpa`` indexes are Python pickles. They come from the internet, so they are
never loaded with the normal unpickler: :class:`_SafeUnpickler` only creates plain built-in
containers and inert stand-ins (:class:`Node`) for Ren'Py's classes. Nothing from the file can name
a function to call.
"""
from __future__ import annotations

import ast as _pyast
import collections
import io
import pickle
import re
import struct
import zlib
from typing import Iterator

MAX_UNPACKED = 512 * 1024 * 1024       # one script or archive index, after decompression
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_NON_SE_SURROGATE_RE = re.compile(r"[\ud800-\udc7f\udd00-\udfff]")


def clean_surrogates(s: str) -> str:
    """Replace any ``surrogateescape`` bytes or lone UTF-16 surrogates with U+FFFD (``errors='replace'``),
    leaving valid Unicode strings untouched."""
    if not _SURROGATE_RE.search(s):
        return s
    out = _NON_SE_SURROGATE_RE.sub("\ufffd", s)
    return out.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


class RpycError(ValueError):
    """A script or archive could not be read."""


# ----------------------------------------------------------------------------- unpickling
class Node:
    """Stand-in for any Ren'Py class. ``_name`` is the class name, attributes come from the pickle."""
    _mod = ""
    _name = ""

    def __init__(self, *args, **kwargs):
        if args:
            self._args = args

    def __setstate__(self, state):
        if isinstance(state, tuple) and len(state) == 2 and (state[0] is None or isinstance(state[0], dict)) \
                and (state[1] is None or isinstance(state[1], dict)):
            for part in state:
                if part:
                    self.__dict__.update({str(k): v for k, v in part.items() if isinstance(k, str)})
        elif isinstance(state, dict):
            self.__dict__.update({str(k): v for k, v in state.items() if isinstance(k, str)})
        else:
            self._state = state

    def __repr__(self) -> str:
        return f"<{self._name}>"


class StrNode(str):
    """Stand-in for Ren'Py's string subclasses (``PyExpr``)."""
    _mod = ""
    _name = ""

    def __new__(cls, s="", *args):
        return str.__new__(cls, s if isinstance(s, str) else "")

    def __setstate__(self, state):
        pass


def _container(base):
    def setstate(self, state):
        if isinstance(state, dict):
            for k, v in state.items():
                if isinstance(k, str) and not k.startswith("__"):
                    try:
                        object.__setattr__(self, k, v)
                    except (AttributeError, TypeError):
                        pass
    return {"__setstate__": setstate}


class _FrozenType(type):
    """Stub classes: a pickle must not change them (BUILD on the class object)."""
    def __setattr__(cls, name, value):
        raise pickle.UnpicklingError("forbidden class attribute assignment")


_STUBS: dict[tuple[str, str], type] = {}
_CONTAINERS = {"RevertableList": list, "RevertableDict": dict, "RevertableSet": set,
               "RevertableObject": None}


def _stub(mod: str, name: str) -> type:
    key = (mod, name)
    cls = _STUBS.get(key)
    if cls is None:
        base = _CONTAINERS.get(name)
        if base is not None:
            cls = _FrozenType(name, (base,), {"_mod": mod, "_name": name, **_container(base)})
        elif name == "PyExpr":
            cls = _FrozenType(name, (StrNode,), {"_mod": mod, "_name": name})
        else:
            cls = _FrozenType(name, (Node,), {"_mod": mod, "_name": name})
        _STUBS[key] = cls
    return cls


class _Helper:
    """A callable the pickle may name. Instances have no attributes a pickle could change (BUILD fails)."""
    __slots__ = ("_fn",)

    def __init__(self, fn):
        object.__setattr__(self, "_fn", fn)

    def __call__(self, *args, **kwargs):
        return self._fn(*args, **kwargs)

    def __setattr__(self, name, value):
        raise pickle.UnpicklingError("forbidden attribute assignment")


def _newobj_fn(cls, *args):
    if isinstance(cls, type) and issubclass(cls, (Node, StrNode, list, dict, set)):
        return cls.__new__(cls, *args) if issubclass(cls, StrNode) else cls.__new__(cls)
    raise pickle.UnpicklingError("forbidden __newobj__ target")


def _reconstructor_fn(cls, base, state=None):
    if isinstance(cls, type) and issubclass(cls, StrNode):
        return cls.__new__(cls, state if isinstance(state, str) else "")
    if isinstance(cls, type) and issubclass(cls, (Node, list, dict, set)):
        return cls.__new__(cls)
    raise pickle.UnpicklingError("forbidden _reconstructor target")


def _guarded(t, *arg_types):
    """``t()`` or ``t(x)`` with ``x`` of ``arg_types`` only – no ``bytes(2**40)``, no ``str(huge_graph)``."""
    def make(*args):
        if not args:
            return t()
        if len(args) == 1 and isinstance(args[0], arg_types):
            return t(args[0])
        raise pickle.UnpicklingError(f"forbidden call {t.__name__}{tuple(type(a).__name__ for a in args)}")
    return _Helper(make)


def _codecs_encode_fn(text, encoding="utf-8", errors="strict"):
    """``_codecs.encode`` as protocol-2 pickles use it for ``bytes`` – latin-1 only."""
    if not isinstance(text, str) or not isinstance(encoding, str) \
            or encoding.replace("-", "").replace("_", "").lower() != "latin1":
        raise pickle.UnpicklingError("forbidden _codecs.encode call")
    return text.encode("latin-1")


_newobj = _Helper(_newobj_fn)
_reconstructor = _Helper(_reconstructor_fn)
_codecs_encode = _Helper(_codecs_encode_fn)
_SEQ = (list, tuple)
_SAFE: dict[tuple[str, str], object] = {
    ("collections", "OrderedDict"): _guarded(collections.OrderedDict, list, tuple, dict),
    ("collections", "defaultdict"): _Helper(lambda *a: collections.defaultdict()),
    ("copy_reg", "_reconstructor"): _reconstructor,
    ("copyreg", "_reconstructor"): _reconstructor,
    ("_codecs", "encode"): _codecs_encode,
}
for _m in ("builtins", "__builtin__"):
    for _n, _g in (("list", _guarded(list, *_SEQ)), ("tuple", _guarded(tuple, *_SEQ)),
                   ("dict", _guarded(dict, dict)), ("set", _guarded(set, *_SEQ)),
                   ("frozenset", _guarded(frozenset, *_SEQ)), ("bytes", _guarded(bytes, bytes)),
                   ("object", object)):
        _SAFE[(_m, _n)] = _g
_INDEX_SAFE = {k: v for k, v in _SAFE.items() if k[1] in ("bytes", "list", "tuple", "dict", "encode")}


class _SafeUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        safe = _SAFE.get((module, name))
        if safe is not None:
            return safe
        if module == "renpy" or module.startswith(("renpy.", "store")):
            if name == "__newobj__":
                return _newobj
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise pickle.UnpicklingError(f"forbidden class name {name!r}")
            return _stub(module, name)
        raise pickle.UnpicklingError(f"forbidden class {module}.{name}")


class _IndexUnpickler(pickle.Unpickler):
    """For ``.rpa`` indexes: plain data only."""
    def find_class(self, module, name):
        safe = _INDEX_SAFE.get((module, name))
        if safe is not None:
            return safe
        raise pickle.UnpicklingError(f"forbidden class {module}.{name}")


def _inflate(data: bytes, limit: int = MAX_UNPACKED) -> bytes:
    d = zlib.decompressobj()
    try:
        out = d.decompress(data, limit)
    except zlib.error as e:
        raise RpycError(f"broken compressed data: {e}") from e
    if d.unconsumed_tail:
        raise RpycError("compressed data is too large")
    return out


def _unpickle(raw: bytes, cls=_SafeUnpickler):
    try:
        return cls(io.BytesIO(raw), encoding="utf-8", errors="surrogateescape").load()
    except RecursionError as e:
        raise RpycError("script is nested too deeply") from e
    except (pickle.UnpicklingError, EOFError, ValueError, TypeError, AttributeError, KeyError,
            IndexError, struct.error, UnicodeError, MemoryError) as e:
        raise RpycError(f"cannot read pickle: {type(e).__name__}: {e}") from e


def load_rpyc(data: bytes) -> list:
    """Top-level statements of a ``.rpyc`` file (slot 2 – with translate blocks – when present)."""
    if data.startswith(b"RENPY RPC2"):
        pos, slots = 10, {}
        while pos + 12 <= len(data):
            slot, start, length = struct.unpack("<III", data[pos:pos + 12])
            if slot == 0:
                break
            slots[slot] = (start, length)
            pos += 12
        chosen = slots.get(2) or slots.get(1)
        if not chosen or chosen[0] + chosen[1] > len(data):
            raise RpycError("no script data in file")
        raw = _inflate(data[chosen[0]:chosen[0] + chosen[1]])
    else:                                           # very old Ren'Py: one zlib stream
        raw = _inflate(data)
    obj = _unpickle(raw)
    if isinstance(obj, tuple) and len(obj) == 2 and isinstance(obj[1], list):
        return obj[1]
    raise RpycError("unexpected script layout")


# ----------------------------------------------------------------------------- archives
MAX_INDEX = 64 * 1024 * 1024           # compressed .rpa index

Segment = tuple[int, int, bytes]       # (offset, length, prefix)


def read_rpa_index(path: str) -> dict[str, list[Segment]]:
    """``{name: [(offset, length, prefix), …]}`` of an ``.rpa`` archive (RPA-2.0 / RPA-3.0)."""
    try:
        with open(path, "rb") as f:
            parts = f.readline(200).split()
            if not parts or parts[0] not in (b"RPA-2.0", b"RPA-3.0"):
                raise RpycError("unsupported archive format")
            offset = int(parts[1], 16)
            key = int(parts[2], 16) if parts[0] == b"RPA-3.0" else 0
            if not 0 <= offset < 2 ** 62:
                raise RpycError("bad archive index offset")
            f.seek(offset)
            compressed = f.read(MAX_INDEX + 1)
    except (OSError, IndexError, ValueError, OverflowError) as e:
        if isinstance(e, RpycError):
            raise
        raise RpycError(f"cannot read archive: {e}") from e
    if len(compressed) > MAX_INDEX:
        raise RpycError("archive index is too large")
    index = _unpickle(_inflate(compressed), _IndexUnpickler)
    if not isinstance(index, dict):
        raise RpycError("unexpected archive index")
    out: dict[str, list[Segment]] = {}
    for name, entries in index.items():
        if isinstance(name, bytes):
            name = name.decode("utf-8", "replace")
        if not isinstance(name, str) or not isinstance(entries, list) or not entries:
            continue
        segments = []
        for e in entries:
            if not isinstance(e, (tuple, list)) or len(e) < 2:
                segments = []
                break
            try:
                off, length = int(e[0]) ^ key, int(e[1]) ^ key
            except (TypeError, ValueError):
                segments = []
                break
            prefix = e[2] if len(e) > 2 else b""
            if isinstance(prefix, str):
                prefix = prefix.encode("latin-1", "replace")
            segments.append((off, length, prefix if isinstance(prefix, bytes) else b""))
        if segments:
            out[name.replace("\\", "/")] = segments
    return out


_TL_NAME_RE = re.compile(rb"tl[/\\]((?!\d)\w{1,64})[/\\][^\x00-\x1f]{0,1024}?\.rpyc")


def rpa_tl_languages_raw(path: str, limit: int = 32 * 1024 * 1024) -> set[str]:
    """Language folders (``tl/<lang>/….rpyc``) named in an archive index, found by a plain byte
    search in the decompressed index – no unpickling, safe for the main process."""
    try:
        with open(path, "rb") as f:
            parts = f.readline(200).split()
            if not parts or parts[0] not in (b"RPA-2.0", b"RPA-3.0"):
                return set()
            offset = int(parts[1], 16)
            if not 0 <= offset < 2 ** 62:
                return set()
            f.seek(offset)
            compressed = f.read(MAX_INDEX + 1)
        if len(compressed) > MAX_INDEX:
            return set()
        raw = _inflate(compressed, limit)
    except (OSError, IndexError, ValueError, OverflowError):
        return set()
    return {m.group(1).decode("ascii") for m in _TL_NAME_RE.finditer(raw) if m.group(1) != b"None"}


def read_rpa_file(path: str, segments: list[Segment]) -> bytes:
    """One archived file: its segments joined (Ren'Py stores a prefix only for one-segment files)."""
    out, total = [], 0
    try:
        with open(path, "rb") as f:
            for off, length, prefix in segments:
                total += length
                if not 0 <= off < 2 ** 62 or length < len(prefix) or total > MAX_UNPACKED:
                    raise RpycError("bad archive entry")
                f.seek(off)                     # like Ren'Py's SubFile: the prefix counts towards length
                out.append(prefix + f.read(length - len(prefix)))
    except (OSError, ValueError, OverflowError) as e:
        if isinstance(e, RpycError):
            raise
        raise RpycError(f"cannot read archive: {e}") from e
    return b"".join(out)


# ----------------------------------------------------------------------------- walking
_SKIP_ATTRS = frozenset({"next", "name", "filename", "linenumber", "newloc", "loc"})


def iter_nodes(stmts) -> Iterator[Node]:
    """Every statement node below ``stmts`` in script order (depth first)."""
    stack = [iter([stmts])]
    seen: set[int] = set()
    while stack:
        try:
            obj = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if isinstance(obj, (str, bytes, int, float)) or obj is None:
            continue
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if isinstance(obj, Node):
            yield obj
            stack.append(iter([v for k, v in obj.__dict__.items() if k not in _SKIP_ATTRS]))
        elif isinstance(obj, (list, tuple, set, frozenset)):
            stack.append(iter(list(obj)))
        elif isinstance(obj, dict):
            stack.append(iter(list(obj.values())))


def iter_strings(stmts) -> Iterator[str]:
    """Every string stored anywhere below ``stmts`` (python code, screen expressions …)."""
    stack = [iter([stmts])]
    seen: set[int] = set()
    while stack:
        try:
            obj = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if isinstance(obj, str):
            yield obj
            continue
        if obj is None or isinstance(obj, (bytes, int, float)) or id(obj) in seen:
            continue
        seen.add(id(obj))
        if isinstance(obj, Node):
            stack.append(iter([v for k, v in obj.__dict__.items() if k not in _SKIP_ATTRS]))
        elif isinstance(obj, (list, tuple, set, frozenset)):
            stack.append(iter(list(obj)))
        elif isinstance(obj, dict):
            stack.append(iter(list(obj.values())))


_STR_LIT = r"""[rRuU]?(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')"""
_UNDERSCORE_RE = re.compile(r"(?<![\w.])__?\(\s*(" + _STR_LIT + r")\s*\)")
_CHARACTER_RE = re.compile(r"(?<![\w])(?:Character|DynamicCharacter|ADVCharacter|NVLCharacter)\(\s*"
                           r"(?:_\(\s*)?(" + _STR_LIT + r")")


def literal(text: str) -> str | None:
    """Value of a Python string literal (safe: ``ast.literal_eval``), None if it is none."""
    try:
        val = _pyast.literal_eval(clean_surrogates(text).strip())
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None
    return clean_surrogates(val) if isinstance(val, str) else None


def underscore_strings(code: str) -> list[str]:
    """Strings marked for translation with ``_("…")`` / ``__("…")`` in a piece of code."""
    if "_(" not in code:
        return []
    code = clean_surrogates(code)
    out = []
    for m in _UNDERSCORE_RE.finditer(code):
        val = literal(m.group(1))
        if val:
            out.append(val)
    return out


def character_name(code: str) -> str | None:
    """Display name of ``Character("Name", …)`` in a define statement."""
    m = _CHARACTER_RE.search(clean_surrogates(code or ""))
    return literal(m.group(1)) if m else None


def python_source(node) -> str:
    """Source of a ``PyCode`` stand-in (state tuple ``(version, source, location, mode, …)``)."""
    if isinstance(node, str):
        return clean_surrogates(node)
    if isinstance(node, Node):
        src = node.__dict__.get("source")
        if isinstance(src, str):
            return clean_surrogates(src)
        state = node.__dict__.get("_state")
        if isinstance(state, tuple):
            for part in state:
                if isinstance(part, str):
                    return clean_surrogates(part)
    return ""


# ----------------------------------------------------------------------------- code generation
def encode_say_string(s: str) -> str:
    """Ren'Py's quoting for say statements (``renpy.translation.encode_say_string``)."""
    s = clean_surrogates(s)
    s = s.replace("\\", "\\\\")
    s = s.replace("\n", "\\n")
    s = s.replace("\"", "\\\"")
    s = re.sub(r"(?<= ) ", "\\ ", s)
    return "\"" + s + "\""


def arguments_code(args) -> str:
    """``(…)`` of an ``ArgumentInfo`` (``ArgumentInfo.get_code``); ``""`` when a part is not a string."""
    if not isinstance(args, Node):
        return ""
    d = args.__dict__
    items = d.get("arguments") or []
    starred = d.get("starred_indexes") or ()
    dstarred = d.get("doublestarred_indexes") or ()
    if not isinstance(items, list) or not isinstance(starred, (set, list, tuple, frozenset)) \
            or not isinstance(dstarred, (set, list, tuple, frozenset)):
        return ""
    parts = []
    for i, item in enumerate(items):
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            return ""
        keyword, expr = item
        if not isinstance(expr, str) or (keyword is not None and not isinstance(keyword, str)):
            return ""
        expr = clean_surrogates(str(expr))
        if i in starred:
            parts.append("*" + expr)
        elif i in dstarred:
            parts.append("**" + expr)
        elif keyword is not None:
            parts.append(f"{clean_surrogates(str(keyword))}={expr}")
        else:
            parts.append(expr)
    for key, star in (("extrapos", "*"), ("extrakw", "**")):
        v = d.get(key)
        if v:
            if not isinstance(v, str):
                return ""
            parts.append(star + clean_surrogates(str(v)))
    return "(" + ", ".join(parts) + ")"


def _plain_str(value) -> str | None:
    return clean_surrogates(str(value)) if isinstance(value, str) else None


def say_fields(node: Node) -> dict:
    """The parts of a say statement as plain data (JSON-safe): ``who``, ``attributes``,
    ``temporary_attributes``, ``interact``, ``id`` (only when the script wrote ``id …``),
    ``arguments`` (code), ``with``. ``invalid`` is True when a part has an unexpected type."""
    d = node.__dict__
    out: dict = {"invalid": False}

    def text(key):
        v = d.get(key)
        if v is not None and not isinstance(v, str):
            out["invalid"] = True
        return _plain_str(v)

    def words(key):
        v = d.get(key)
        if v is None:
            return None
        if not isinstance(v, (tuple, list)) or not all(isinstance(a, str) for a in v):
            out["invalid"] = True
            return None
        return [clean_surrogates(str(a)) for a in v]

    out["who"] = text("who")
    out["attributes"] = words("attributes")
    out["temporary_attributes"] = words("temporary_attributes")
    out["interact"] = d.get("interact") is not False
    explicit = d.get("explicit_identifier")
    ident = text("identifier")
    out["id"] = ident if ident and (explicit or (explicit is None and node._name == "Say")) else None
    out["with"] = text("with_")
    out["arguments"] = None
    if d.get("arguments") is not None:
        code = arguments_code(d["arguments"])
        if code:
            out["arguments"] = code
        else:
            out["invalid"] = True
    return out


def say_code(fields: dict, what: str) -> str:
    """A say statement with the parts ``fields`` (see :func:`say_fields`) and the text ``what``
    (``Say.get_code``)."""
    rv: list[str] = []
    if fields.get("who"):
        rv.append(fields["who"])
    if fields.get("attributes") is not None:
        rv.extend(fields["attributes"])
    if fields.get("temporary_attributes"):
        rv.append("@")
        rv.extend(fields["temporary_attributes"])
    rv.append(encode_say_string(what))
    if fields.get("interact") is False:
        rv.append("nointeract")
    if fields.get("id"):
        rv += ["id", fields["id"]]
    if fields.get("arguments"):
        rv.append(fields["arguments"])
    if fields.get("with"):
        rv += ["with", fields["with"]]
    return " ".join(rv)
