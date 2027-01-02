"""Texts in the game's own classes that have one field per language (``enSentence``, ``jpSentence``, …).

Many games with the Localization package use it for menus only and keep the dialogue in such classes.
They are found by their field names: at least three text fields side by side that differ only in a
language name or code. Runs in the isolated reader (UnityPy, TypeTreeGenerator); the answer names file,
object and offset of every text."""
from __future__ import annotations

import base64
import json
import os
import re
import struct

from ...core.fsutil import long_path
from ..antoolkit import unityassets as ua
from .names import OWN_NAMES, language_code

MIN_LANGUAGES = 3
UI_CLASSES = {
    "TMPro.TMP_Dropdown": "Unity.TextMeshPro.dll", "TMPro.TextMeshProUGUI": "Unity.TextMeshPro.dll",
    "UnityEngine.UI.Dropdown": "UnityEngine.UI.dll", "UnityEngine.UI.Text": "UnityEngine.UI.dll",
}
REGIONS = frozenset("us gb uk kr jp cn tw hk hans hant de fr es mx it ru pl tr ua cz nl se th pt br".split())
MULTI_ATLAS = "m_IsMultiAtlasTexturesEnabled"
MAX_ATLAS = 32 * 1024 * 1024
FONT_CLASS = "TMPro.TMP_FontAsset"
_LABEL_FIELDS = frozenset({"m_text", "m_Text"})
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def split_field(name: str) -> tuple[str, str] | None:
    """``enSentence`` -> ("sentence", "en"), ``Text_zh_CN`` -> ("text", "zh-hans"); None without a language."""
    words = [w.lower() for w in _WORD_RE.findall(name.removeprefix("m_"))]
    for n in (2, 1):                               # "simplified chinese", "pt br" before "chinese", "pt"
        if len(words) < n:
            continue
        for part, rest in ((words[:n], words[n:]), (words[-n:], words[:-n])):
            code = language_code("".join(part)) or (language_code("-".join(part)) if n > 1 and part[1] in REGIONS else "")
            if code:
                return " ".join(rest), code
    return None


def group(strings: list[tuple[tuple, object]]) -> list[tuple[tuple, str, dict[str, object]]]:
    """(path of the object, name without language, code -> value) from (path, value) pairs."""
    found: dict[tuple, dict[str, object]] = {}
    for path, value in strings:
        hit = split_field(str(path[-1])) if path and isinstance(path[-1], str) else None
        if hit:
            found.setdefault((path[:-1], hit[0]), {}).setdefault(hit[1], value)
    return [(p, stem, langs) for (p, stem), langs in found.items() if len(langs) >= MIN_LANGUAGES]


def tree_strings(tree: ua.Node) -> list[tuple[tuple, object]]:
    """Paths of all text fields of a class; list elements count as "0"."""
    out: list[tuple[tuple, object]] = []

    def walk(node: ua.Node, path: tuple) -> None:
        if ua._is_string_node(node):
            out.append((path, None))
        elif node.m_Children and node.m_Children[0].m_Type == "Array":
            if len(node.m_Children[0].m_Children) > 1:
                walk(node.m_Children[0].m_Children[1], (*path, 0))
        else:
            for c in node.m_Children:
                walk(c, (*path, c.m_Name))
    walk(tree, ())
    return out


def object_strings(tree: ua.Node, raw: bytes, flag: str = "") -> list[tuple[tuple, tuple[int, str]]]:
    """(path, (offset, text)) of every text in an object – and of the yes/no field ``flag``, text "";
    ValueError unless the class fits exactly."""
    out: list[tuple[tuple, tuple[int, str]]] = []
    end, steps = len(raw), 0

    def need(pos: int, n: int) -> None:
        if n < 0 or pos + n > end:
            raise ValueError("unexpected end of the object")

    def rd(node: ua.Node, pos: int, path: tuple) -> int:
        nonlocal steps
        steps += 1
        if steps > ua.MAX_STEPS:
            raise ValueError("object too large")
        ch = node.m_Children
        if node.m_Type in ua.PRIM and not ch:
            need(pos, ua.PRIM[node.m_Type][1])
            if flag and path == (flag,) and ua.PRIM[node.m_Type][1] == 1:
                out.append((path, (pos, "")))
            pos += ua.PRIM[node.m_Type][1]
        elif ua._is_string_node(node):
            need(pos, 4)
            n = struct.unpack_from("<i", raw, pos)[0]
            need(pos + 4, n)
            out.append((path, (pos, raw[pos + 4:pos + 4 + n].decode("utf-8", "replace"))))
            pos = pos + 4 + n + 3 & ~3
        elif ch and ch[0].m_Type == "Array":
            if len(ch[0].m_Children) < 2:
                raise ValueError("malformed list")
            need(pos, 4)
            n = struct.unpack_from("<i", raw, pos)[0]
            pos += 4
            if not 0 <= n <= ua.MAX_ARRAY:
                raise ValueError("implausible list length")
            for i in range(n):
                pos = rd(ch[0].m_Children[1], pos, (*path, i))
            if (ch[0].m_MetaFlag | node.m_MetaFlag) & ua.ALIGN_FLAG:
                pos = pos + 3 & ~3
            return pos
        else:
            for c in ch:
                pos = rd(c, pos, (*path, c.m_Name))
        return pos + 3 & ~3 if node.m_MetaFlag & ua.ALIGN_FLAG else pos

    if rd(tree, 0, ()) != end:
        raise ValueError("the class does not fit the object")
    return out


def type_trees(data_dir: str) -> dict:
    """Class name -> flat type tree of the classes with texts per language, and of the menu classes."""
    managed = os.path.join(data_dir, "Managed")
    version, scripts = ua._discover_version_and_scripts(data_dir, managed)
    from UnityPy.helpers.TypeTreeGenerator import TypeTreeGenerator

    gen = TypeTreeGenerator(version)
    gen.load_local_dll_folder(long_path(managed))
    wanted = {full: (asm, True) for full, asm in UI_CLASSES.items() if os.path.isfile(long_path(os.path.join(managed, asm)))}
    wanted[FONT_CLASS] = ("Unity.TextMeshPro.dll", True)
    wanted |= {full: (asm, False) for asm, full in sorted(scripts) if full not in wanted}
    out = {}
    for full, (asm, menu) in wanted.items():
        try:
            nodes = json.loads(gen.get_nodes_as_json(asm, full) or "[]")
            if nodes and (menu or group(tree_strings(ua.build_tree(nodes)))):
                out[full] = ua._fix_monobehaviour_header(nodes)
        except MemoryError:
            raise
        except Exception:                          # noqa: BLE001 – a class the generator cannot describe
            continue
    return out


def unlocked_atlases(obj, tree: ua.Node, raw: bytes, folder: str) -> list[tuple[int, bytes]]:
    """(object, new content) for the atlas textures of a dynamic TextMeshPro font that its code may not
    change. Such a font adds missing characters (umlauts, say) at run time, but only to a readable
    texture; otherwise they come from another font and look different. The picture moves from the stream
    file into the object: Unity keeps no copy of streamed pictures in memory and would crash."""
    font = ua.read_object(tree, raw)
    if font.get("m_AtlasPopulationMode") != 1:
        return []
    out = []
    for ptr in ua._dicts(font.get("m_AtlasTextures")):
        tex = obj.assets_file.objects.get(ptr.get("m_PathID")) if ptr.get("m_FileID") == 0 else None
        if tex is None or tex.type.name != "Texture2D":
            continue
        values = tex.read_typetree()
        if values.get("m_IsReadable"):
            continue
        stream = values.get("m_StreamData") or {}
        name, size = os.path.basename(str(stream.get("path") or "").replace("\\", "/")), int(stream.get("size") or 0)
        if name:
            if not 0 < size <= MAX_ATLAS:
                continue
            with open(long_path(os.path.join(folder, name)), "rb") as f:
                f.seek(int(stream["offset"]))
                values["image data"] = f.read(size)
            if len(values["image data"]) != size:
                raise ValueError("the font's texture is cut off")
            values["m_StreamData"] = {**stream, "offset": 0, "size": 0, "path": ""}
        elif not values.get("image data"):
            continue
        values["m_IsReadable"] = True
        tex.save_typetree(values)
        out.append((tex.path_id, bytes(tex.data)))         # save_typetree keeps the new bytes there
    if out:                                                # a full texture: go on with a second one
        for _path, (off, _t) in (x for x in object_strings(tree, raw, MULTI_ATLAS) if x[0] == (MULTI_ATLAS,)):
            out.append((obj.path_id, raw[:off] + b"\1" + raw[off + 1:]))
    return out


def read(paths: list[str], trees: dict) -> dict:
    """Texts per language, labels with a language's own name and locked font textures in the asset files."""
    compiled = {full: ua.build_tree(nodes) for full, nodes in trees.items()}
    out: dict = {"texts": [], "labels": [], "fonts": [], "errors": {}}
    for path in paths:
        try:
            env = ua._load(path)
        except MemoryError:
            raise
        except Exception as e:                     # noqa: BLE001
            ua._record_error(out["errors"], os.path.basename(path), e)
            continue
        scripts: dict[tuple, str] = {}
        for o in env.objects:
            if o.type.name != "MonoBehaviour":
                continue
            raw = o.get_raw_data()
            if len(raw) < 32:
                continue
            key = struct.unpack_from("<iq", raw, 16)
            if key not in scripts:
                try:
                    sc = o.parse_monobehaviour_head().m_Script.read()
                    scripts[key] = f"{sc.m_Namespace}.{sc.m_ClassName}" if sc.m_Namespace else sc.m_ClassName
                except MemoryError:
                    raise
                except Exception:                  # noqa: BLE001 – no script or one in a missing file
                    scripts[key] = ""
            full = scripts[key]
            if full not in compiled:
                continue
            if full == FONT_CLASS:
                try:
                    out["fonts"] += [[path, pid, base64.b64encode(new).decode("ascii")] for pid, new in
                                     unlocked_atlases(o, compiled[full], raw, os.path.dirname(path))]
                except MemoryError:
                    raise
                except Exception as e:             # noqa: BLE001 – only the look of some letters
                    ua._record_error(out["errors"], full, e)
                continue
            try:
                strings = object_strings(compiled[full], raw)
            except ValueError as e:
                ua._record_error(out["errors"], full, e)
                continue
            if full in UI_CLASSES:
                out["labels"] += [[path, o.path_id, off, text] for p, (off, text) in strings
                                  if p[-1] in _LABEL_FIELDS and text.strip().casefold() in OWN_NAMES]
                continue
            name = next((t for p, (_o, t) in strings if p == ("m_Name",)), "")
            out["texts"] += [[path, o.path_id, full, name, [*map(str, p)], stem, {c: list(v) for c, v in langs.items()}]
                             for p, stem, langs in group(strings)]
    return out
