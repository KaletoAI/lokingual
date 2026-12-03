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
                    self.__dict__.update({str(k): v for k, v in part.items()})
        elif isinstance(state, dict):
            self.__dict__.update({str(k): v for k, v in state.items()})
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


_STUBS: dict[tuple[str, str], type] = {}
_CONTAINERS = {"RevertableList": list, "RevertableDict": dict, "RevertableSet": set,
               "RevertableObject": None}


def _stub(mod: str, name: str) -> type:
    key = (mod, name)
    cls = _STUBS.get(key)
    if cls is None:
        base = _CONTAINERS.get(name)
        if base is not None:
            cls = type(name, (base,), {"_mod": mod, "_name": name, **_container(base)})
        elif name == "PyExpr":
            cls = type(name, (StrNode,), {"_mod": mod, "_name": name})
        else:
            cls = type(name, (Node,), {"_mod": mod, "_name": name})
        _STUBS[key] = cls
    return cls


def _newobj(cls, *args):
    if isinstance(cls, type) and issubclass(cls, (Node, StrNode, list, dict, set)):
        return cls.__new__(cls, *args) if issubclass(cls, StrNode) else cls.__new__(cls)
    raise pickle.UnpicklingError("forbidden __newobj__ target")


def _reconstructor(cls, base, state=None):
    if isinstance(cls, type) and issubclass(cls, (Node, StrNode)):
        return cls.__new__(cls) if not issubclass(cls, StrNode) else cls.__new__(cls, state or "")
    if isinstance(cls, type) and issubclass(cls, (list, dict, set)):
        return cls.__new__(cls)
    raise pickle.UnpicklingError("forbidden _reconstructor target")


_SAFE: dict[tuple[str, str], object] = {
    ("collections", "OrderedDict"): collections.OrderedDict,
    ("collections", "defaultdict"): collections.defaultdict,
    ("copy_reg", "_reconstructor"): _reconstructor,
    ("copyreg", "_reconstructor"): _reconstructor,
}
for _m in ("builtins", "__builtin__"):
    for _n, _t in (("list", list), ("dict", dict), ("tuple", tuple), ("set", set), ("frozenset", frozenset),
                   ("str", str), ("unicode", str), ("bytes", bytes), ("int", int), ("long", int),
                   ("float", float), ("bool", bool), ("complex", complex), ("object", object)):
        _SAFE[(_m, _n)] = _t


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


def _codecs_encode(text, encoding="utf-8", errors="strict"):
    """``_codecs.encode`` as protocol-2 pickles use it for ``bytes`` – latin-1 only."""
    if not isinstance(text, str) or str(encoding).replace("-", "").replace("_", "").lower() not in ("latin1",):
        raise pickle.UnpicklingError("forbidden _codecs.encode call")
    return text.encode("latin-1")


_SAFE[("_codecs", "encode")] = _codecs_encode
_INDEX_SAFE = {k: v for k, v in _SAFE.items()
               if k[1] in ("bytes", "str", "unicode", "int", "long", "list", "tuple", "dict", "encode")}


class _IndexUnpickler(pickle.Unpickler):
    """For ``.rpa`` indexes: plain data only."""
    def find_class(self, module, name):
        safe = _INDEX_SAFE.get((module, name))
        if safe is not None:
            return safe
        raise pickle.UnpicklingError(f"forbidden class {module}.{name}")


def _inflate(data: bytes) -> bytes:
    d = zlib.decompressobj()
    try:
        out = d.decompress(data, MAX_UNPACKED)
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
def read_rpa_index(path: str) -> dict[str, tuple[int, int, bytes]]:
    """``{name: (offset, length, prefix)}`` of an ``.rpa`` archive (RPA-2.0 / 3.x)."""
    try:
        with open(path, "rb") as f:
            header = f.readline(200)
            parts = header.split()
            if not parts or parts[0] not in (b"RPA-2.0", b"RPA-3.0", b"RPA-3.2"):
                raise RpycError("unsupported archive format")
            offset = int(parts[1], 16)
            key = 0
            for sub in parts[2:]:
                key ^= int(sub, 16)
            f.seek(offset)
            raw = _inflate(f.read())
    except (OSError, IndexError, ValueError) as e:
        if isinstance(e, RpycError):
            raise
        raise RpycError(f"cannot read archive: {e}") from e
    index = _unpickle(raw, _IndexUnpickler)
    if not isinstance(index, dict):
        raise RpycError("unexpected archive index")
    out: dict[str, tuple[int, int, bytes]] = {}
    for name, entries in index.items():
        if isinstance(name, bytes):
            name = name.decode("utf-8", "replace")
        if not isinstance(name, str) or not isinstance(entries, list) or not entries:
            continue
        e = entries[0]
        if not isinstance(e, (tuple, list)) or len(e) < 2:
            continue
        try:
            off, length = int(e[0]) ^ key, int(e[1]) ^ key
        except (TypeError, ValueError):
            continue
        prefix = e[2] if len(e) > 2 else b""
        if isinstance(prefix, str):
            prefix = prefix.encode("latin-1", "replace")
        if not isinstance(prefix, bytes):
            prefix = b""
        out[name.replace("\\", "/")] = (off, length, prefix)
    return out


def read_rpa_file(path: str, entry: tuple[int, int, bytes]) -> bytes:
    off, length, prefix = entry
    if off < 0 or length < len(prefix) or length > MAX_UNPACKED:
        raise RpycError("bad archive entry")
    try:
        with open(path, "rb") as f:
            f.seek(off)
            data = f.read(length - len(prefix))
    except OSError as e:
        raise RpycError(f"cannot read archive: {e}") from e
    return prefix + data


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
        val = _pyast.literal_eval(text.strip())
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None
    return val if isinstance(val, str) else None


def underscore_strings(code: str) -> list[str]:
    """Strings marked for translation with ``_("…")`` / ``__("…")`` in a piece of code."""
    if "_(" not in code:
        return []
    out = []
    for m in _UNDERSCORE_RE.finditer(code):
        val = literal(m.group(1))
        if val:
            out.append(val)
    return out


def character_name(code: str) -> str | None:
    """Display name of ``Character("Name", …)`` in a define statement."""
    m = _CHARACTER_RE.search(code or "")
    return literal(m.group(1)) if m else None


def python_source(node) -> str:
    """Source of a ``PyCode`` stand-in (state tuple ``(version, source, location, mode, …)``)."""
    if isinstance(node, str):
        return node
    if isinstance(node, Node):
        src = node.__dict__.get("source")
        if isinstance(src, str):
            return src
        state = node.__dict__.get("_state")
        if isinstance(state, tuple):
            for part in state:
                if isinstance(part, str):
                    return part
    return ""


# ----------------------------------------------------------------------------- code generation
def encode_say_string(s: str) -> str:
    """Ren'Py's quoting for say statements (``renpy.translation.encode_say_string``)."""
    s = s.replace("\\", "\\\\")
    s = s.replace("\n", "\\n")
    s = s.replace("\"", "\\\"")
    s = re.sub(r"(?<= ) ", "\\ ", s)
    return "\"" + s + "\""


def _arguments_code(args) -> str:
    if not isinstance(args, Node):
        return ""
    d = args.__dict__
    items = d.get("arguments") or []
    starred = set(d.get("starred_indexes") or ())
    dstarred = set(d.get("doublestarred_indexes") or ())
    parts = []
    for i, item in enumerate(items):
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            continue
        keyword, expr = item
        if i in starred:
            parts.append("*" + str(expr))
        elif i in dstarred:
            parts.append("**" + str(expr))
        elif keyword is not None:
            parts.append(f"{keyword}={expr}")
        else:
            parts.append(str(expr))
    if d.get("extrapos"):
        parts.append("*" + str(d["extrapos"]))
    if d.get("extrakw"):
        parts.append("**" + str(d["extrakw"]))
    return "(" + ", ".join(parts) + ")"


def say_code(node: Node, what: str) -> str:
    """A say statement like ``node`` but with the text ``what`` (``Say.get_code``)."""
    d = node.__dict__
    rv: list[str] = []
    if d.get("who"):
        rv.append(str(d["who"]))
    if d.get("attributes") is not None:
        rv.extend(str(a) for a in d["attributes"])
    if d.get("temporary_attributes"):
        rv.append("@")
        rv.extend(str(a) for a in d["temporary_attributes"])
    rv.append(encode_say_string(what))
    if d.get("interact") is False:
        rv.append("nointeract")
    explicit = d.get("explicit_identifier")
    if d.get("identifier") and (explicit or (explicit is None and node._name == "Say")):
        rv.append("id")
        rv.append(str(d["identifier"]))
    if d.get("arguments"):
        code = _arguments_code(d["arguments"])
        if code:
            rv.append(code)
    if d.get("with_"):
        rv.append("with")
        rv.append(str(d["with_"]))
    return " ".join(rv)
