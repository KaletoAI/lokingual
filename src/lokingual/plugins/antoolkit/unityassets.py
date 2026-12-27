"""Read English texts from Unity asset files and Addressables bundles (no game writes).

Newer ANToolkit games ship no ``translated_*_translation.json`` template. Their English texts live in
``MonoBehaviour`` assets across ``<Game>_Data/`` and ``<Game>_Data/StreamingAssets/aa/…/*.bundle``.
Release builds omit embedded MonoBehaviour type trees, so ``type_trees`` reconstructs them from
``Managed/*.dll`` with ``TypeTreeGenerator`` (run in its own high-memory reader process), including
all ``Item`` subclasses discovered via ``MonoScript`` objects, and ``read_texts`` walks the raw
object bytes with our own bounded reader (UnityPy's ``read_typetree`` misreads ``List<string>``
nodes emitted by the generator).
"""
from __future__ import annotations

import gc
import json
import os
import struct
from dataclasses import dataclass, field

from ...core.fsutil import long_path

WANTED: dict[str, tuple[str, str]] = {
    "Dialogue": ("Assembly-CSharp.dll", "Asuna.Dialogues.Dialogue"),
    "UILocalization": ("Assembly-CSharp.dll", "ANToolkit.Localization.UILocalization"),
    "Translation": ("Assembly-CSharp.dll", "ANToolkit.Localization.Translation"),
    "Item": ("Assembly-CSharp.dll", "Asuna.Items.Item"),
    "NewMission": ("Assembly-CSharp.dll", "Asuna.NewMissions.NewMission"),
    "NewTask": ("Assembly-CSharp.dll", "Asuna.NewMissions.NewTask"),
    "JournalEntry": ("Assembly-CSharp.dll", "Asuna.Journal.JournalEntry"),
    "SceneList": ("Assembly-CSharp.dll", "ANToolkit.Level.SceneList"),
    "TextMeshProUGUI": ("Unity.TextMeshPro.dll", "TMPro.TextMeshProUGUI"),
    "Text": ("UnityEngine.UI.dll", "UnityEngine.UI.Text"),
    "PlayMakerFSM": ("PlayMaker.dll", "PlayMakerFSM"),
    "BarkCollection": ("Assembly-CSharp.dll", "BarkWithSoundCollection"),
}
_FULL_TO_KEY: dict[str, str] = {full: key for key, (_asm, full) in WANTED.items()}
_ITEM_FIELDS = frozenset({"TranslationGuid", "Name", "Description"})
# PlayMaker actions that show their "Text" parameter as a bark (speech bubble).
BARK_ACTIONS = frozenset({"Asuna.Dialogues.BarkCharacter", "PMA_BarkAtTransform"})
# Actions that put a fixed text into a string variable a bark may show.
FEEDER_ACTIONS = frozenset({"HutongGames.PlayMaker.Actions.SelectRandomString",
                            "HutongGames.PlayMaker.Actions.SetStringValue"})
_FSM_STRING = 18                                  # PlayMaker ParamDataType.FsmString
BARK_KEY = "LokingualBark"                        # marks bark entries in the template's LocalizedStrings
# Barks written into the game's code (Bark.Create / CharacterHandler.Bark with a literal, the bark
# lists of NNAI_BunnyChaserBehaviour); used only when the literal is found in Assembly-CSharp.dll.
CODE_BARKS = (
    "You must be new around here~",
    "Hey there bunny babe~",
    "Look how sexy you are~",
    "Hop on over here~",
    "How much for a good time, lil bunny~?",
    "Come here, babe. Lemme get a feel.",
    "Oh you look so squeezable. Come here.",
    "Come here, darling.",
    "Bounce on over here, baby.",
    "Come over here, babe.",
    "Unable to enter from this side.",
    "Squirrel!",
    "Great googily moogily!",
    "Better luck next time...",
    "They're masturbating!",
    "Money shot!",
    "Hold that pose!",
    "SPEEEEED!",
)
_SKIP_EXTS = (".ress", ".resource", ".json", ".config", ".bin")
_MONOSCRIPT_CLASS_ID = 115

ALIGN_FLAG = 0x4000
MAX_TREE_NODES = 10_000
MAX_DEPTH = 64
MAX_ARRAY = 100_000
MAX_STRING = 16 * 1024 * 1024
MAX_STEPS = 1_000_000
MAX_OBJECTS = 500_000
MAX_ERROR_KINDS = 200

PRIM: dict[str, tuple[str, int]] = {
    "SInt8": ("<b", 1),
    "UInt8": ("<B", 1),
    "char": ("<B", 1),
    "bool": ("<?", 1),
    "short": ("<h", 2),
    "SInt16": ("<h", 2),
    "unsigned short": ("<H", 2),
    "UInt16": ("<H", 2),
    "int": ("<i", 4),
    "SInt32": ("<i", 4),
    "unsigned int": ("<I", 4),
    "UInt32": ("<I", 4),
    "Type*": ("<I", 4),
    "long long": ("<q", 8),
    "SInt64": ("<q", 8),
    "unsigned long long": ("<Q", 8),
    "UInt64": ("<Q", 8),
    "FileSize": ("<Q", 8),
    "float": ("<f", 4),
    "double": ("<d", 8),
}


@dataclass(slots=True)
class Node:
    m_Type: str
    m_Name: str
    m_Level: int
    m_MetaFlag: int = 0
    m_Children: list[Node] = field(default_factory=list)


def _str(v) -> str:
    return v if isinstance(v, str) else ""


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _dicts(v) -> list[dict]:
    return [x for x in _list(v) if isinstance(x, dict)]


def _asset_basename(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _load(path: str):
    """``UnityPy.load`` of one file. On Windows UnityPy joins paths with "/", which extended-length paths
    do not allow (see ``long_path``): it would not find the files this one refers to, such as
    ``globalgamemanagers.assets`` with the class names. So the search for them is ours there."""
    import UnityPy

    full = long_path(path)
    env = UnityPy.load(full)
    if full != path:
        env.find_file = _file_finder(env, os.path.dirname(full))
    return env


def _file_finder(env, folder: str):
    """Replacement for UnityPy's ``Environment.find_file``: files below ``folder``, by name only."""
    paths: dict[str, str] = {}

    def find_file(name: str, is_dependency: bool = True):
        simple = _asset_basename(name)
        cab = env.get_cab(simple)
        if cab:
            return cab
        if not paths:
            for root, _dirs, files in os.walk(folder):
                for f in files:
                    paths.setdefault(f.lower(), os.path.join(root, f))
        if simple not in paths:
            raise FileNotFoundError(f"File {name} not found in {folder}")
        return env.load_file(open(paths[simple], "rb"), name=paths[simple], is_dependency=is_dependency)

    return find_file


def _data_folder_files(data_dir: str) -> list[str]:
    out: list[str] = []
    try:
        names = sorted(os.listdir(long_path(data_dir)))
    except OSError:
        return out
    for n in names:
        if n.lower().endswith(_SKIP_EXTS):
            continue
        p = os.path.join(data_dir, n)
        lp = long_path(p)
        if not os.path.islink(lp) and os.path.isfile(lp):
            out.append(p)
    return out


def asset_files(data_dir: str) -> list[str]:
    """Ordered asset files to scan: regular files directly in ``data_dir`` (except resource/sidecar
    extensions), followed by Addressables ``StreamingAssets/aa/…/*.bundle`` files."""
    out = _data_folder_files(data_dir)
    aa_dir = os.path.join(data_dir, "StreamingAssets", "aa")
    if os.path.isdir(long_path(aa_dir)) and not os.path.islink(long_path(aa_dir)):
        bundles: list[str] = []
        for cur, dirnames, filenames in os.walk(long_path(aa_dir), followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(cur, d)))
            rel_cur = os.path.relpath(cur, long_path(aa_dir))
            norm_cur = aa_dir if rel_cur == "." else os.path.join(aa_dir, rel_cur)
            for fn in sorted(filenames):
                if not fn.lower().endswith(".bundle"):
                    continue
                full_lp = os.path.join(cur, fn)
                if not os.path.islink(full_lp) and os.path.isfile(full_lp):
                    bundles.append(os.path.join(norm_cur, fn))
        out.extend(bundles)
    return out


# ------------------------------------------------------------------ type trees
def build_tree(flat: list[dict]) -> Node:
    """Nested :class:`Node` tree from a flat TypeTreeGenerator node list."""
    if not isinstance(flat, list) or not flat:
        raise ValueError("Type tree must be a non-empty list")
    if len(flat) > MAX_TREE_NODES:
        raise ValueError(f"Type tree exceeds {MAX_TREE_NODES} nodes")
    first = flat[0]
    if not isinstance(first, dict) or "m_Type" not in first or "m_Name" not in first:
        raise ValueError("Invalid root node in type tree")
    if int(first.get("m_Level", -1)) != 0:
        raise ValueError("Root type tree node must have m_Level == 0")
    root = Node(str(first["m_Type"]), str(first["m_Name"]), 0, int(first.get("m_MetaFlag") or 0))
    stack = [root]
    for item in flat[1:]:
        if not isinstance(item, dict) or "m_Type" not in item or "m_Name" not in item or "m_Level" not in item:
            raise ValueError("Invalid node in type tree")
        lvl = int(item["m_Level"])
        if lvl <= 0 or lvl > len(stack) or lvl > MAX_DEPTH:
            raise ValueError(f"Invalid m_Level {lvl} in type tree")
        del stack[lvl:]
        node = Node(str(item["m_Type"]), str(item["m_Name"]), lvl, int(item.get("m_MetaFlag") or 0))
        stack[-1].m_Children.append(node)
        stack.append(node)
    return root


def _is_string_node(node: Node) -> bool:
    ch = node.m_Children
    return node.m_Type == "string" and (
        not ch
        or (ch[0].m_Type == "Array" and len(ch[0].m_Children) >= 2 and ch[0].m_Children[1].m_Type == "char")
    )


def is_item_tree(tree: Node | list[dict]) -> bool:
    """True when ``tree`` has top-level ``TranslationGuid``, ``Name`` and ``Description`` strings."""
    if isinstance(tree, list):
        tree = build_tree(tree)
    top_strings = {c.m_Name for c in tree.m_Children if _is_string_node(c)}
    return _ITEM_FIELDS.issubset(top_strings)


def _fsm_value(fs) -> str | None:
    """The plain text of an FsmString parameter; None when it reads an FSM variable (PlayMaker decides
    by the variable name, Lokingual also by ``useVariable``)."""
    if not isinstance(fs, dict) or fs.get("useVariable") or _str(fs.get("name")):
        return None
    return _str(fs.get("value"))


def fsm_barks(fsm_obj: dict) -> list[str]:
    """Texts of the bark actions in a PlayMakerFSM object. When a bark takes its text from an FSM
    variable, the texts that can end up in it are collected too: the fixed strings of the actions
    that pick or set a string (FEEDER_ACTIONS) and the FSM's string arrays."""
    out: list[str] = []
    feeders: list[str] = []
    variable_fed = False
    fsm = fsm_obj.get("fsm") if isinstance(fsm_obj.get("fsm"), dict) else {}
    for st in _dicts(fsm.get("states")):
        ad = st.get("actionData") if isinstance(st.get("actionData"), dict) else {}
        names = _list(ad.get("actionNames"))
        starts = _list(ad.get("actionStartIndex"))
        p_names = _list(ad.get("paramName"))
        p_types = _list(ad.get("paramDataType"))
        p_pos = _list(ad.get("paramDataPos"))
        strings = _list(ad.get("fsmStringParams"))
        for i, name in enumerate(names):
            action = _str(name).split(",")[0].strip()
            is_bark = action in BARK_ACTIONS
            if not (is_bark or action in FEEDER_ACTIONS) or i >= len(starts):
                continue
            first = starts[i] if isinstance(starts[i], int) else -1
            last = starts[i + 1] if i + 1 < len(starts) and isinstance(starts[i + 1], int) else len(p_names)
            for j in range(max(first, 0), min(last, len(p_names), len(p_types), len(p_pos))):
                if p_types[j] != _FSM_STRING or (is_bark and p_names[j] != "Text"):
                    continue
                k = p_pos[j]
                fs = strings[k] if isinstance(k, int) and 0 <= k < len(strings) else None
                value = _fsm_value(fs)
                if value is None:
                    variable_fed = variable_fed or is_bark
                elif value.strip():
                    (out if is_bark else feeders).append(value)
    if variable_fed:
        out.extend(feeders)
        variables = fsm.get("variables") if isinstance(fsm.get("variables"), dict) else {}
        for arr in _dicts(variables.get("arrayVariables")):
            out.extend(v for v in (_str(x) for x in _list(arr.get("stringValues"))) if v.strip())
    return out


def code_barks(managed_dir: str) -> list[str]:
    """The CODE_BARKS literals present in ``Assembly-CSharp.dll`` (as #US strings)."""
    path = os.path.join(managed_dir, "Assembly-CSharp.dll")
    try:
        with open(long_path(path), "rb") as f:
            data = f.read()
    except OSError:
        return []
    out = []
    for text in CODE_BARKS:
        raw = text.encode("utf-16-le")
        n = len(raw) + 1                          # a #US entry: compressed length, UTF-16 text, flag byte
        head = bytes([n]) if n < 0x80 else bytes([0x80 | n >> 8, n & 0xFF])
        if head + raw in data:
            out.append(text)
    return out


def read_object(tree: Node | list[dict], raw: bytes) -> dict:
    """Deserialize ``raw`` MonoBehaviour bytes according to ``tree`` (requires exact length match)."""
    if isinstance(tree, list):
        tree = build_tree(tree)
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ValueError("raw must be bytes")
    end = len(raw)
    steps = 0

    def rd(node: Node, pos: int, depth: int):
        nonlocal steps
        steps += 1
        if steps > MAX_STEPS:
            raise ValueError("Object exceeds maximum element count")
        if depth > MAX_DEPTH:
            raise ValueError("Object exceeds maximum nesting depth")
        t = node.m_Type
        ch = node.m_Children
        if t in PRIM and not ch:
            fmt, size = PRIM[t]
            if pos + size > end:
                raise ValueError(f"Unexpected end of data reading {t} {node.m_Name}")
            val = struct.unpack_from(fmt, raw, pos)[0]
            pos += size
        elif _is_string_node(node):
            if pos + 4 > end:
                raise ValueError(f"Unexpected end of data reading string {node.m_Name}")
            n = struct.unpack_from("<i", raw, pos)[0]
            if n < 0 or n > MAX_STRING or pos + 4 + n > end:
                raise ValueError(f"Invalid string length {n} for {node.m_Name}")
            val = bytes(raw[pos + 4 : pos + 4 + n]).decode("utf-8", "replace")
            pos += 4 + n
            pos = (pos + 3) & ~3
        elif ch and ch[0].m_Type == "Array":
            arr = ch[0]
            if len(arr.m_Children) < 2:
                raise ValueError(f"Malformed Array node in {node.m_Name}")
            if pos + 4 > end:
                raise ValueError(f"Unexpected end of data reading array {node.m_Name}")
            n = struct.unpack_from("<i", raw, pos)[0]
            pos += 4
            if n < 0 or n > MAX_ARRAY:
                raise ValueError(f"Invalid array length {n} for {node.m_Name}")
            el = arr.m_Children[1]
            val = []
            for _ in range(n):
                item, pos = rd(el, pos, depth + 1)
                val.append(item)
            if (arr.m_MetaFlag & ALIGN_FLAG) or (node.m_MetaFlag & ALIGN_FLAG):
                pos = (pos + 3) & ~3
            return val, pos
        else:
            val = {}
            for c in ch:
                item, pos = rd(c, pos, depth + 1)
                val[c.m_Name] = item
        if node.m_MetaFlag & ALIGN_FLAG:
            pos = (pos + 3) & ~3
        return val, pos

    try:
        result, final_pos = rd(tree, 0, 0)
    except struct.error as e:
        raise ValueError(str(e)) from e
    if final_pos != end:
        raise ValueError(f"Read {final_pos} of {end} bytes")
    if not isinstance(result, dict):
        raise ValueError("Root node did not produce a dict")
    return result


def _fix_monobehaviour_header(nodes: list[dict]) -> list[dict]:
    # Unity's native MonoBehaviour header aligns m_Enabled to 4 bytes before m_Script,
    # whereas TypeTreeGenerator emits m_MetaFlag = 0 on m_Enabled.
    for n in nodes:
        if (isinstance(n, dict) and n.get("m_Level") == 1
                and n.get("m_Name") == "m_Enabled" and n.get("m_Type") == "UInt8"):
            n["m_MetaFlag"] = int(n.get("m_MetaFlag") or 0) | ALIGN_FLAG
    return nodes


def _discover_version_and_scripts(data_dir: str, managed_dir: str) -> tuple[str, set[tuple[str, str]]]:
    """Read Unity version and ``Assembly-CSharp*.dll`` MonoScripts from the data-folder files."""
    files = _data_folder_files(data_dir)
    ggm = os.path.join(data_dir, "globalgamemanagers")
    if os.path.isfile(long_path(ggm)) and ggm not in files:
        files.insert(0, ggm)

    unity_version = ""
    scripts: set[tuple[str, str]] = set()
    for p in files:
        try:
            env = _load(p)
        except MemoryError:
            raise
        except Exception:
            continue
        try:
            for f in env.files.values():
                if not unity_version:
                    ver = getattr(f, "unity_version", "")
                    if isinstance(ver, str) and ver and ver != "0.0.0":
                        unity_version = ver
                objs = getattr(f, "objects", None)
                if not isinstance(objs, dict):
                    continue
                af_types = getattr(f, "types", None)
                if af_types is not None and not any(
                    getattr(t, "class_id", None) == _MONOSCRIPT_CLASS_ID for t in af_types
                ):
                    continue
                for o in objs.values():
                    if o.type.name != "MonoScript":
                        continue
                    try:
                        sc = o.read()
                    except MemoryError:
                        raise
                    except Exception:
                        continue
                    asm = _str(getattr(sc, "m_AssemblyName", ""))
                    if asm and not asm.lower().endswith(".dll"):
                        asm += ".dll"
                    asm = os.path.basename(asm)
                    if not asm.startswith("Assembly-CSharp"):
                        continue
                    if not os.path.isfile(long_path(os.path.join(managed_dir, asm))):
                        continue
                    cls = _str(getattr(sc, "m_ClassName", ""))
                    ns = _str(getattr(sc, "m_Namespace", ""))
                    if not cls or "`" in cls:
                        continue
                    full = f"{ns}.{cls}" if ns else cls
                    scripts.add((asm, full))
        finally:
            del env
            gc.collect()

    if not unity_version:
        raise ValueError(f"Could not determine Unity version in {data_dir}")
    return unity_version, scripts


def type_trees(data_dir: str) -> dict[str, dict]:
    """Generate flat type trees and a ``full name -> kind`` mapping from ``Managed/*.dll``."""
    managed_dir = os.path.join(data_dir, "Managed")
    if not os.path.isdir(long_path(managed_dir)):
        raise ValueError(f"Managed folder not found: {managed_dir}")
    unity_version, scripts = _discover_version_and_scripts(data_dir, managed_dir)
    from UnityPy.helpers.TypeTreeGenerator import TypeTreeGenerator

    gen = TypeTreeGenerator(unity_version)
    gen.load_local_dll_folder(long_path(managed_dir))

    trees: dict[str, list[dict]] = {}
    kinds: dict[str, str] = {}
    for kind, (assembly, fullname) in WANTED.items():
        if not os.path.isfile(long_path(os.path.join(managed_dir, assembly))):
            continue
        try:
            raw_json = gen.get_nodes_as_json(assembly, fullname)
            nodes = json.loads(raw_json) if raw_json else []
        except MemoryError:
            raise
        except Exception:
            continue
        if isinstance(nodes, list) and nodes:
            trees[fullname] = _fix_monobehaviour_header(nodes)
            kinds[fullname] = kind

    for assembly, fullname in sorted(scripts):
        if fullname in kinds:
            continue
        try:
            raw_json = gen.get_nodes_as_json(assembly, fullname)
            nodes = json.loads(raw_json) if raw_json else []
        except MemoryError:
            raise
        except Exception:
            continue
        if not isinstance(nodes, list) or not nodes:
            continue
        try:
            is_item = is_item_tree(nodes)
        except MemoryError:
            raise
        except ValueError:
            continue
        if is_item:
            trees[fullname] = _fix_monobehaviour_header(nodes)
            kinds[fullname] = "Item"

    if not trees:
        raise ValueError(f"No ANToolkit classes found in {managed_dir}")
    return {"trees": trees, "kinds": kinds}


# ------------------------------------------------------------------ asset reading
def _record_error(errors: dict[str, int], cls_name: str, exc: BaseException) -> None:
    msg = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    key = f"{cls_name}: {msg}"[:240]
    if key not in errors and len(errors) >= MAX_ERROR_KINDS:
        key = "other: too many distinct errors"
    errors[key] = errors.get(key, 0) + 1


def _read_single_file(path: str, compiled: dict[str, Node], kinds: dict[str, str], out: dict,
                      errors: dict[str, int], counter: list[int]) -> None:
    try:
        env = _load(path)
    except MemoryError:
        raise
    except Exception as e:
        _record_error(errors, os.path.basename(path), e)
        return

    script_cache: dict[tuple[int, int, int], str] = {}
    wanted_mbs: list[tuple[str, str, object]] = []
    text_mbs: dict[tuple[int, int], tuple[str, str, object]] = {}

    for o in env.objects:
        if o.type.name != "MonoBehaviour":
            continue
        try:
            mb = o.read(check_read=False)
            sp = mb.m_Script
            skey = (id(o.assets_file), int(sp.m_FileID), int(sp.m_PathID))
        except MemoryError:
            raise
        except Exception:
            continue
        full = script_cache.get(skey)
        if full is None:
            try:
                sc = sp.read()
                full = f"{sc.m_Namespace}.{sc.m_ClassName}" if sc.m_Namespace else sc.m_ClassName
            except MemoryError:
                raise
            except FileNotFoundError as e:             # its class is unknown: texts may be missing
                full = ""
                _record_error(errors, "MonoScript", e)
            except Exception:
                full = ""
            script_cache[skey] = full
        if full not in compiled:
            continue
        kind = kinds.get(full, "")
        if kind in ("TextMeshProUGUI", "Text"):
            text_mbs[(id(o.assets_file), o.path_id)] = (full, kind, o)
        elif kind:
            wanted_mbs.append((full, kind, o))

    for full, kind, o in wanted_mbs:
        counter[0] += 1
        if counter[0] > MAX_OBJECTS:
            raise ValueError(f"Asset files contain more than {MAX_OBJECTS} ANToolkit objects")
        err_label = kind if kind in ("Dialogue", "UILocalization") else full.rsplit(".", 1)[-1]
        try:
            obj = read_object(compiled[full], o.get_raw_data())
        except MemoryError:
            raise
        except Exception as e:
            _record_error(errors, err_label, e)
            continue

        if kind == "Dialogue":
            out["dialogues"].append({
                "name": _str(obj.get("m_Name")),
                "Guid": _str(obj.get("Guid")),
                "IgnoreLocalization": bool(obj.get("IgnoreLocalization")),
                "Lines": [
                    {
                        "LineID": _str(ln.get("LineID")),
                        "Text": _str(ln.get("Text")),
                        "IgnoreLocalization": bool(ln.get("IgnoreLocalization")),
                        "persistentChoices": [
                            {
                                "ChoiceID": _str(ch.get("ChoiceID")),
                                "Text": _str(ch.get("Text")),
                                "IgnoreLocalization": bool(ch.get("IgnoreLocalization")),
                            }
                            for ch in _dicts(ln.get("persistentChoices"))
                        ],
                    }
                    for ln in _dicts(obj.get("Lines"))
                ],
            })
        elif kind == "UILocalization":
            guid = _str(obj.get("guid"))
            ignore = bool(obj.get("IgnoreTranslation"))
            placeholder = bool(obj.get("isPlaceholderText"))
            if not guid or ignore or placeholder:
                continue
            go_ptr = obj.get("m_GameObject") if isinstance(obj.get("m_GameObject"), dict) else {}
            if int(go_ptr.get("m_FileID") or 0) != 0:
                continue
            go_pid = int(go_ptr.get("m_PathID") or 0)
            go_reader = o.assets_file.objects.get(go_pid) if go_pid else None
            if go_reader is None:
                continue
            try:
                go = go_reader.read()
                comps = go.m_Components if getattr(go, "m_Component", None) else ()
            except MemoryError:
                raise
            except Exception as e:
                _record_error(errors, "GameObject", e)
                continue
            for cp in comps:
                if getattr(cp, "m_FileID", -1) != 0:
                    continue
                hit = text_mbs.get((id(o.assets_file), getattr(cp, "m_PathID", 0)))
                if hit is None:
                    continue
                c_full, c_kind, c_reader = hit
                try:
                    c_obj = read_object(compiled[c_full], c_reader.get_raw_data())
                except MemoryError:
                    raise
                except Exception as e:
                    _record_error(errors, c_kind, e)
                    break
                is_tmp = c_kind == "TextMeshProUGUI"
                txt = _str(c_obj.get("m_text" if is_tmp else "m_Text"))
                if txt:
                    out["ui"].append({"guid": guid, "text": txt, "tmp": is_tmp})
                break
        elif kind == "Translation":
            for loc in _dicts(obj.get("Localized")):
                out["strings"].append({
                    "Identifier": _str(loc.get("Identifier")),
                    "originalText": _str(loc.get("originalText")),
                })
        elif kind == "NewMission":
            af_name = _asset_basename(o.assets_file.name)
            externals = o.assets_file.externals
            task_keys: list[str] = []
            for ptr in _dicts(obj.get("Tasks")):
                fid = int(ptr.get("m_FileID") or 0)
                pid = int(ptr.get("m_PathID") or 0)
                if pid == 0:
                    continue
                if fid == 0:
                    target = af_name
                elif 1 <= fid <= len(externals):
                    target = _asset_basename(externals[fid - 1].path)
                else:
                    continue
                task_keys.append(f"{target}:{pid}")
            out["missions"].append({
                "Id": _str(obj.get("m_Name")),
                "Name": _str(obj.get("DisplayName")),
                "Description": _str(obj.get("Description")),
                "Tasks": task_keys,
            })
        elif kind == "NewTask":
            af_name = _asset_basename(o.assets_file.name)
            out["tasks"][f"{af_name}:{o.path_id}"] = {
                "Id": _str(obj.get("m_Name")),
                "DisplayName": _str(obj.get("DefaultDisplayName")),
            }
        elif kind == "JournalEntry":
            out["journal"].append({
                "Category": _str(obj.get("Category")),
                "Name": _str(obj.get("Name")),
                "Contents": _str(obj.get("Contents")),
            })
        elif kind == "Item":
            out["items"].append({
                "TranslationGuid": _str(obj.get("TranslationGuid")),
                "Name": _str(obj.get("Name")),
                "Description": _str(obj.get("Description")),
            })
        elif kind == "PlayMakerFSM":
            out["barks"].extend(fsm_barks(obj))
        elif kind == "BarkCollection":
            out["barks"].extend(_str(b.get("Text")) for b in _dicts(obj.get("BarkTypes")))
        elif kind == "SceneList":
            for info in _dicts(obj.get("Infos")):
                out["scenes"].append({
                    "SceneID": _str(info.get("SceneID")),
                    "DisplayName": _str(info.get("DisplayName")),
                })


def read_texts(data_dir: str, types: dict, kinds: dict[str, str] | None = None) -> dict:
    """Walk all asset files and bundles in ``data_dir`` and return plain JSON text records."""
    if isinstance(types, dict) and isinstance(types.get("trees"), dict):
        raw_trees = types["trees"]
        raw_kinds = types.get("kinds") if isinstance(types.get("kinds"), dict) else {}
    else:
        raw_trees = types if isinstance(types, dict) else {}
        raw_kinds = kinds if isinstance(kinds, dict) else {}

    compiled = {full: build_tree(flat) for full, flat in raw_trees.items() if isinstance(flat, list) and flat}
    kind_map: dict[str, str] = {}
    for full, tree in compiled.items():
        if full in raw_kinds and isinstance(raw_kinds[full], str):
            kind_map[full] = raw_kinds[full]
        elif full in _FULL_TO_KEY:
            kind_map[full] = _FULL_TO_KEY[full]
        elif is_item_tree(tree):
            kind_map[full] = "Item"

    errors: dict[str, int] = {}
    out: dict = {
        "dialogues": [],
        "ui": [],
        "strings": [],
        "missions": [],
        "tasks": {},
        "journal": [],
        "items": [],
        "scenes": [],
        "barks": [],
        "errors": errors,
    }
    counter = [0]
    for path in asset_files(data_dir):
        _read_single_file(path, compiled, kind_map, out, errors, counter)
        gc.collect()
    out["barks"].extend(code_barks(os.path.join(data_dir, "Managed")))
    return out


# ------------------------------------------------------------------ pure template builder
def template_from_texts(texts: dict) -> tuple[dict, set[str]]:
    """Build a ``TranslationJson`` template dict and the set of TextMeshPro UI guids from
    :func:`read_texts` output (pure function, no UnityPy)."""
    dialogues: list[dict] = []
    for dlg in _dicts(texts.get("dialogues")):
        if dlg.get("IgnoreLocalization") or dlg.get("ignore"):
            continue
        guid = _str(dlg.get("Guid") if "Guid" in dlg else dlg.get("guid"))
        if not guid:
            continue
        name = _str(dlg.get("name") if "name" in dlg else dlg.get("m_Name"))
        raw_lines = dlg.get("Lines") if "Lines" in dlg else dlg.get("lines")
        lines: list[dict] = []
        for ln in _dicts(raw_lines):
            if ln.get("IgnoreLocalization") or ln.get("ignore"):
                continue
            lid = _str(ln.get("LineID") if "LineID" in ln else (
                ln.get("LineId") if "LineId" in ln else ln.get("lineId")))
            ltext = _str(ln.get("Text") if "Text" in ln else (
                ln.get("originalText") if "originalText" in ln else ln.get("text")))
            raw_choices = ln.get("persistentChoices") if "persistentChoices" in ln else ln.get("Choices")
            choices: list[dict] = []
            for ch in _dicts(raw_choices):
                if ch.get("IgnoreLocalization") or ch.get("ignore"):
                    continue
                cid = _str(ch.get("ChoiceID") if "ChoiceID" in ch else ch.get("choiceId"))
                ctext = _str(ch.get("Text") if "Text" in ch else (
                    ch.get("originalText") if "originalText" in ch else ch.get("text")))
                choices.append({"choiceId": cid, "originalText": ctext, "text": ""})
            lines.append({"LineId": lid, "originalText": ltext, "text": "", "Choices": choices})
        dialogues.append({"name": name, "guid": guid, "Lines": lines})

    ui_entries: list[dict] = []
    tmp_guids: set[str] = set()
    for u in _dicts(texts.get("ui")):
        if u.get("IgnoreTranslation") or u.get("isPlaceholderText") or u.get("ignore") or u.get("placeholder"):
            continue
        guid = _str(u.get("guid") if "guid" in u else u.get("Guid"))
        text = _str(u.get("text") if "text" in u else u.get("originalText"))
        if not guid or not text:
            continue
        ui_entries.append({"guid": guid, "duplicates": [], "originalText": text, "text": ""})
        if u.get("tmp"):
            tmp_guids.add(guid)

    strings: list[dict] = []
    for s in _dicts(texts.get("strings")):
        ident = _str(s.get("Identifier"))
        if not ident:
            continue
        strings.append({"Identifier": ident, "originalText": _str(s.get("originalText")), "text": ""})
    # Barks: looked up by their English text (see barkfix), so the text is the identifier.
    known = {x["Identifier"] for x in strings}
    for b in _list(texts.get("barks")):
        b = _str(b)
        if b.strip() and b not in known:
            known.add(b)
            strings.append({"Identifier": b, "originalText": b, "text": "", BARK_KEY: True})

    raw_tasks = texts.get("tasks") if isinstance(texts.get("tasks"), dict) else {}
    tasks_lower = {str(k).lower(): v for k, v in raw_tasks.items() if isinstance(v, dict)}
    missions: list[dict] = []
    for m in _dicts(texts.get("missions")):
        mid = _str(m.get("Id") if "Id" in m else m.get("m_Name"))
        if not mid:
            continue
        m_name = _str(m.get("Name") if "Name" in m else m.get("DisplayName"))
        m_desc = _str(m.get("Description"))
        m_tasks: list[dict] = []
        for tref in _list(m.get("Tasks")):
            if isinstance(tref, str):
                td = raw_tasks.get(tref) or tasks_lower.get(tref.lower())
            elif isinstance(tref, dict):
                td = tref
            else:
                td = None
            if not isinstance(td, dict):
                continue
            tid = _str(td.get("Id") if "Id" in td else td.get("m_Name"))
            tdisp = _str(td.get("DisplayName") if "DisplayName" in td else td.get("DefaultDisplayName"))
            if tid:
                m_tasks.append({"Id": tid, "DisplayName": tdisp, "TranslatedDisplayName": ""})
        missions.append({
            "Id": mid,
            "Name": m_name,
            "Description": m_desc,
            "Tasks": m_tasks,
            "TranslatedName": "",
            "TranslatedDescription": "",
        })

    journal: list[dict] = []
    for j in _dicts(texts.get("journal")):
        cat = _str(j.get("Category"))
        name = _str(j.get("Name"))
        jid = _str(j.get("Id")) or (
            f"{cat.lower().replace(' ', '_')}:{name.lower().replace(' ', '_')}" if (cat or name) else ""
        )
        if not jid:
            continue
        journal.append({
            "Id": jid,
            "Name": name,
            "Contents": _str(j.get("Contents")),
            "TranslatedName": "",
            "TranslatedContents": "",
        })

    items: list[dict] = []
    for it in _dicts(texts.get("items")):
        iid = _str(it.get("TranslationGuid") if "TranslationGuid" in it else it.get("Id"))
        if not iid:
            continue
        items.append({
            "Id": iid,
            "Name": _str(it.get("Name")),
            "Description": _str(it.get("Description")),
            "TranslatedName": "",
            "TranslatedDescription": "",
        })

    scenes: list[dict] = []
    for sc in _dicts(texts.get("scenes")):
        sid = _str(sc.get("SceneID") if "SceneID" in sc else sc.get("Id"))
        sname = _str(sc.get("DisplayName") if "DisplayName" in sc else sc.get("Name"))
        if not sid or not sname:
            continue
        scenes.append({
            "Id": sid,
            "Name": sname,
            "TranslatedName": "",
        })

    template = {
        "Info": {"Language": 4},
        "Dialogues": dialogues,
        "UILocalizations": ui_entries,
        "LocalizedStrings": strings,
        "Missions": missions,
        "JournalEntries": journal,
        "Items": items,
        "SceneNames": scenes,
    }
    return template, tmp_guids
