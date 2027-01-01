"""RimWorld: reads Defs and Keyed strings of local and Workshop mods and writes a
separate translation mod (Languages/<Language>/Keyed + DefInjected)."""
from __future__ import annotations

import collections
import copy
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from xml.parsers import expat
from xml.sax.saxutils import escape

from ...core import masking
from ...core.config import backup_path
from ...core.fsutil import long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit, is_translatable
from ..base import (AUTHOR_FOLDER, EXPORT_FORMATS, LOKINGUAL_FILE, STANDALONE_MOD, BuildResult, GameInstall,
                    GamePlugin, check_dest, export_base_name, free_path, inside, license_files,
                    permission_lines, safe_name)

APP_ID = "294100"
TEXT_TAGS = {
    "label", "description", "labelNoun", "labelShort", "labelFemale", "labelMale", "labelPlural", "reportString",
    "gerund", "verb", "jobString", "labelNounPretty", "baseInspectLine", "letterLabel", "letterText", "beginLetter",
    "beginLetterLabel", "recoveryMessage", "customLabel", "labelSocial", "pawnLabel", "labelTendedWell",
    "labelTended", "labelTendedWellInner", "labelTendedInner", "labelSolidTendedWell", "discoverLetterLabel",
    "discoverLetterText", "outcomeMessage", "fixedName", "helpText", "skillLabel", "stuffAdjective",
    "overrideLabel", "labelMechanoids", "labelAnimals", "labelFemalePlural", "labelMalePlural",
    "successfullyRemovedHediffMessage", "fixedLabel", "inspectString", "message", "messageText", "tooltip",
    "adjective", "ingestCommandString", "ingestReportString", "deathMessage", "flavorText", "extraTooltip",
    "summary", "title", "subtitle", "activeLabel", "inactiveLabel", "chargeNoun", "onRemoveMessage",
    "letterTitle", "approachOrderString", "approachingReportString", "confirmationDialogText", "useLabel",
    "beginReportString"}
RULE_LISTS = ("rulesStrings", "rulesRaw")
# Sentence lists: a list of plain <li> strings that are shown to the player one at a time (e.g. Nudity
# Matters More <opinionTexts>, <texts>, loading <tips>). Only these known tags are taken: a guess from
# the items ("mostly text with spaces") also takes texture paths, sound/def references and pawn names,
# and translating those breaks the mod in the game.
TEXT_LISTS = {"opinionTexts", "texts", "tips", "extraPredictedOutcomeDescriptions", "customEffectDescriptions"}
# Grammar rule: keyword, optional conditions "(INITIATOR_opinion<0)" / "(p=0.5)" (several allowed), "->", text.
RULE = re.compile(r"^(\s*[\w.]+\s*(?:\([^()]*\)\s*)*->\s*)(.*)$", re.S)
LANGUAGES = {
    "de": "German (Deutsch)", "fr": "French (Français)", "es": "Spanish (Español(Castellano))",
    "it": "Italian (Italiano)", "pl": "Polish (Polski)", "ru": "Russian (Русский)", "pt-br": "PortugueseBrazilian (Português Brasileiro)",
    "ja": "Japanese (日本語)", "ko": "Korean (한국어)", "zh": "ChineseSimplified (简体中文)", "nl": "Dutch (Nederlands)",
    "cs": "Czech (Čeština)", "tr": "Turkish (Türkçe)", "uk": "Ukrainian (Українська)", "sv": "Swedish (Svenska)",
}
_DEF_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_XML_KEY_RE = re.compile(r"^[A-Za-z_][\w.\-]*$")
_BAD_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_MAX_ZIP_ENTRIES = 10_000
_MAX_EXPORT_MEMBER_BYTES = 2_000_000
_GUARD_SLICE = 4096


PATCH_NOTE = ("Sentence lists (e.g. opinion or tip texts) are XML patches in Patches/: they replace the whole "
              "list in the original def, so they apply in every game language and also replace list items "
              "that other mods add by patch.")


class _SafeXMLParser:
    """Streaming XML parser for ElementTree that rejects DTDs and entity declarations."""

    def __init__(self) -> None:
        self._guard = expat.ParserCreate()
        self._guard.StartDoctypeDeclHandler = self._forbid_dtd
        self._guard.EntityDeclHandler = self._forbid_dtd
        self._guard.StartElementHandler = self._on_root
        self.done = False
        self.guard_feeds = 0
        self._inner = ET.XMLParser()

    @staticmethod
    def _forbid_dtd(*_args) -> None:
        raise ET.ParseError("DTDs are not allowed in mod XML")

    def _on_root(self, *_args) -> None:
        self.done = True
        self._guard.StartElementHandler = None

    def feed(self, data: bytes | str) -> None:
        if not self.done:
            try:
                for off in range(0, len(data), _GUARD_SLICE):
                    if self.done:
                        break
                    self.guard_feeds += 1
                    self._guard.Parse(data[off:off + _GUARD_SLICE], False)
            except expat.ExpatError as e:
                raise ET.ParseError(str(e)) from None
        self._inner.feed(data)

    def close(self) -> ET.Element:
        if not self.done:
            try:
                self._guard.Parse(b"", True)
            except expat.ExpatError as e:
                raise ET.ParseError(str(e)) from None
        return self._inner.close()


LITERAL_DLL_MAX = 32 * 1024 * 1024     # larger assemblies are not searched for literal tokens


def _safe_parse(path: str) -> ET.ElementTree:
    """Parse an XML file while rejecting DTDs and entity declarations."""
    return ET.parse(path, parser=_SafeXMLParser())


def _safe_fromstring(data: bytes) -> ET.Element:
    """Parse XML bytes while rejecting DTDs and entity declarations."""
    return ET.fromstring(data, parser=_SafeXMLParser())


def _ver_key(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in s.lstrip("vV").split("."))


def _xml_escape(text: str) -> str:
    return escape(_BAD_XML_CHARS.sub("", text))


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def split_rule(text: str) -> tuple[str, str]:
    """``"r_logentry(INITIATOR_opinion<0)->[bad_opinion]"`` -> ``("r_logentry(INITIATOR_opinion<0)->",
    "[bad_opinion]")``. Without a recognisable rule key the prefix is empty and the
    whole text is returned (such an item is kept verbatim, never translated)."""
    m = RULE.match(text)
    return (m.group(1), m.group(2)) if m else ("", text)


def _overlay(child, cur) -> None:
    """Merges ``child`` into ``cur`` (a copy of the parent) like RimWorld's XmlInheritance:
    ``Inherit="False"`` replaces the node, a text node replaces the parent's content,
    ``<li>`` items are appended to the parent's list, other elements are merged by name,
    elements present only on one side are kept."""
    kids = [c for c in child if isinstance(c.tag, str)]
    if (child.get("Inherit") or "").lower() == "false" or (not kids and (child.text or "").strip()):
        for c in list(cur):
            cur.remove(c)
        cur.text = child.text
        cur.extend(copy.deepcopy(c) for c in kids)
        cur.attrib = {k: v for k, v in child.attrib.items() if k != "Inherit"}
        return
    cur.attrib = dict(child.attrib)
    for c in kids:
        ex = None if c.tag == "li" else cur.find(c.tag)
        if ex is None:
            new = copy.deepcopy(c)
            new.attrib.pop("Inherit", None)
            cur.append(new)
        else:
            _overlay(c, ex)


def resolve_inheritance(d, named, memo: dict | None = None, _stack: tuple = ()):
    """Returns ``d`` with its ``ParentName`` chain (abstract or named defs) merged in,
    resolving multi-level parents. ``named`` is a ``{Name: node}`` dict or a callable
    ``(name, asking_node) -> node | None`` (the parent may depend on the asking node's
    package). Unknown parents and cycles end the chain."""
    memo = {} if memo is None else memo
    if id(d) in memo:
        return memo[id(d)]
    pn = d.get("ParentName") or ""
    parent = (named(pn, d) if callable(named) else named.get(pn)) if pn else None
    if parent is None or parent is d or id(parent) in _stack or len(_stack) > 50:
        res = d
    else:
        res = copy.deepcopy(resolve_inheritance(parent, named, memo, _stack + (id(d),)))
        _overlay(d, res)
    memo[id(d)] = res
    return res


def def_class(d, named) -> str:
    """The ``Class`` attribute of a def node or, if it has none, of its ``ParentName`` chain
    (RimWorld's XML inheritance passes attributes on). ``named`` as in resolve_inheritance.
    Empty when no node of the chain sets one."""
    node, seen = d, set()
    while node is not None and id(node) not in seen and len(seen) <= 50:
        cls = (node.get("Class") or "").strip()
        if cls:
            return cls
        seen.add(id(node))
        pn = node.get("ParentName") or ""
        node = (named(pn, node) if callable(named) else named.get(pn)) if pn else None
    return ""


def _steam_roots() -> list[str]:
    h = os.path.expanduser
    if sys.platform == "win32":
        pf = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        return [os.path.join(pf, "Steam")]
    return [h("~/.local/share/Steam"), h("~/.steam/steam"), h("~/snap/steam/common/.local/share/Steam"),
            h("~/.var/app/com.valvesoftware.Steam/.local/share/Steam")]


def _libraries(root: str) -> list[str]:
    libs = [root]
    vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
    if os.path.exists(vdf):
        try:
            with open(vdf, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return libs
        for m in re.finditer(r'"path"\s+"([^"]+)"', text):
            libs.append(m.group(1).replace("\\\\", "\\"))
    return libs


def _config_dirs() -> list[str]:
    h = os.path.expanduser
    tail = os.path.join("Ludeon Studios", "RimWorld by Ludeon Studios")
    if sys.platform == "win32":
        return [os.path.join(h("~"), "AppData", "LocalLow", tail)]
    return [os.path.join(h(p), tail) for p in ("~/.config/unity3d", "~/snap/steam/common/.config/unity3d",
                                               "~/.var/app/com.valvesoftware.Steam/config/unity3d")]


@dataclass(frozen=True)
class Package:
    """One content pack in RimWorld's load order (Core, a DLC or a mod)."""
    key: str                # realpath of the folder
    path: str
    package_id: str
    active: bool


@dataclass
class NamePool:
    """All ``Name="..."`` nodes of every package, for ``ParentName`` lookups.
    ``own[pkg][name]``: the package's own node (first definition in its load order);
    ``order[pkg]``: load position (active packages 0..n, inactive ones None);
    ``origin[id(node)]``: the package a pooled node comes from."""
    own: dict
    order: dict
    origin: dict

    def best(self, name: str, asking_pkg: str | None):
        """RimWorld's ``XmlInheritance.GetBestParentFor``: the asking package's own node
        wins; otherwise the node of the LATEST loaded active package that loads no later
        than the asking package; if there is none, the earliest active one after it.
        Inactive packages are only used when no active package defines the name."""
        own = self.own.get(asking_pkg, {}).get(name) if asking_pkg else None
        if own is not None:
            return own
        limit = self.order.get(asking_pkg)
        limit = float("inf") if limit is None else limit
        before, after, inactive = None, None, None
        for pkg, names in self.own.items():
            node = names.get(name)
            if node is None:
                continue
            pos = self.order.get(pkg)
            if pos is None:
                inactive = inactive if inactive is not None else node
            elif pos <= limit:
                if before is None or pos > before[0]:
                    before = (pos, node)
            elif after is None or pos < after[0]:
                after = (pos, node)
        hit = before or after
        return hit[1] if hit else inactive

    def lookup(self, mine: dict, mine_pkg: str | None = None):
        """Resolver for :func:`resolve_inheritance` while extracting one mod whose own
        (freshly parsed) named nodes are ``mine``. Parents of pooled nodes are resolved
        from that node's own package position (as the game does)."""
        def find(name, node):
            pkg = self.origin.get(id(node))
            if pkg is None:                          # a node of the mod being extracted
                hit = mine.get(name)
                return hit if hit is not None else self.best(name, mine_pkg)
            return self.best(name, pkg)
        return find


def _mtime(p: str) -> float:
    try:
        return os.stat(p).st_mtime
    except OSError:
        return 0.0


class RimWorldPlugin(GamePlugin):
    id = "rimworld"
    name = "RimWorld"
    languages = LANGUAGES

    def __init__(self) -> None:
        self._pool_cache: tuple | None = None       # (signature, NamePool)
        self._about_cache: dict[str, tuple[int, int, tuple[str, str, str, str] | None]] = {}
        self._active_cache: dict[str, tuple[int, int, list[str] | None]] = {}

    def source_language(self, install: GameInstall, settings: dict | None = None) -> str:
        return "English"

    # ---------------------------------------------------------------- detect
    def detect(self, settings: dict) -> list[GameInstall]:
        found, seen = [], set()
        candidates = [settings["game_path"]] if settings.get("game_path") else []
        for root in _steam_roots():
            for lib in _libraries(root):
                candidates.append(os.path.join(lib, "steamapps", "common", "RimWorld"))
        for p in candidates:
            p = os.path.realpath(os.path.expanduser(p))
            if p in seen or not os.path.isfile(os.path.join(p, "Version.txt")):
                continue
            try:
                with open(os.path.join(p, "Version.txt"), encoding="utf-8", errors="replace") as f:
                    ver = f.read().strip()
            except OSError:
                continue
            seen.add(p)
            workshop = os.path.normpath(os.path.join(p, "..", "..", "workshop", "content", APP_ID))
            cfg = settings.get("config_path") or next((c for c in _config_dirs() if os.path.isdir(c)), "")
            found.append(GameInstall(self.id, p, ver, {"workshop": workshop, "config": cfg}))
        return found

    def probe(self, path: str) -> GameInstall | None:
        """The game in exactly ``path``. Other games have a Version.txt, too: the version must look like RimWorld's."""
        if not isinstance(path, str) or not path.strip():
            return None
        want = os.path.realpath(os.path.expanduser(path.strip()))
        inst = next((i for i in self.detect({"game_path": path}) if i.path == want), None)
        return inst if inst is not None and re.match(r"\d+\.\d+\.\d+ rev\d+", inst.version) else None

    # ------------------------------------------------------------- mod list
    @staticmethod
    def _mods_config(install: GameInstall) -> str:
        return os.path.join(install.extra.get("config", ""), "Config", "ModsConfig.xml")

    def _active_list(self, install: GameInstall) -> list[str] | None:
        """packageIds of ModsConfig.xml ``activeMods`` in their listed (= load) order,
        lower case; None without a readable ModsConfig.xml."""
        cfg = self._mods_config(install)
        try:
            st = os.stat(cfg)
        except OSError:
            self._active_cache.pop(cfg, None)
            return None
        sig = (st.st_mtime_ns, st.st_size)
        cached = self._active_cache.get(cfg)
        if cached is not None and cached[:2] == sig:
            return list(cached[2]) if cached[2] is not None else None
        try:
            node = _safe_parse(cfg).getroot().find("activeMods")
        except Exception:
            val = None
        else:
            val = None if node is None else [(li.text or "").strip().lower() for li in node if (li.text or "").strip()]
        self._active_cache[cfg] = (*sig, val)
        return list(val) if val is not None else None

    def _active(self, install: GameInstall) -> set[str]:
        return set(self._active_list(install) or [])

    def _read_about(self, mod_dir: str) -> tuple[str, str, str, str] | None:
        """Cached (package_id, name, author, url) of <mod_dir>/About/About.xml, or None."""
        about = os.path.join(mod_dir, "About", "About.xml")
        if not inside(about, mod_dir) or not os.path.isfile(about):
            return None
        try:
            st = os.stat(about)
        except OSError:
            self._about_cache.pop(about, None)
            return None
        sig = (st.st_mtime_ns, st.st_size)
        cached = self._about_cache.get(about)
        if cached is not None and cached[:2] == sig:
            return cached[2]
        try:
            r = _safe_parse(about).getroot()
        except (ET.ParseError, OSError, RecursionError):
            self._about_cache[about] = (*sig, None)
            return None
        meta = (
            (r.findtext("packageId") or "").strip().lower(),
            (r.findtext("name") or "").strip(),
            (r.findtext("author") or "").strip(),
            (r.findtext("url") or "").strip(),
        )
        self._about_cache[about] = (*sig, meta)
        return meta

    def _packages(self, install: GameInstall) -> list[Package]:
        """Every content pack in RimWorld's load order: Core first, then the DLCs from
        <game>/Data, then the active mods as listed in ModsConfig.xml, then inactive mods
        in folder order (Mods/, then Workshop). Without ModsConfig.xml every DLC counts
        as active and every mod as inactive."""
        listed = self._active_list(install)
        pos: dict[str, int] = {}
        for i, pid in enumerate(listed or []):
            pos.setdefault(pid, i)
            if pid.endswith("_steam"):                # Workshop copy of a mod that also exists locally
                pos.setdefault(pid[:-6], i)
        found: dict[str, list] = {"data": [], "mods": []}
        for group, base in (("data", os.path.join(install.path, "Data")), ("mods", os.path.join(install.path, "Mods")),
                            ("mods", install.extra.get("workshop", ""))):
            if not base or not os.path.isdir(base):
                continue
            try:
                entries = sorted(os.listdir(base))
            except OSError:
                continue
            for d in entries:
                p = os.path.join(base, d)
                about = os.path.join(p, "About", "About.xml")
                if not os.path.isfile(about):
                    if group == "data" and d == "Core" and os.path.isdir(os.path.join(p, "Defs")):
                        found[group].append((p, "ludeon.rimworld"))
                    continue
                meta = self._read_about(p)
                if meta is None:
                    continue
                found[group].append((p, meta[0]))
        # One load order for everything (DLCs can be listed between mods). Core loads
        # first if ModsConfig does not list it; without ModsConfig all DLCs count as active.
        taken, active, inactive = set(), [], []
        for group in ("data", "mods"):
            for i, (p, pid) in enumerate(found[group]):
                if pid and pid not in taken and (pid in pos or pid == "ludeon.rimworld"
                                                 or (listed is None and group == "data")):
                    taken.add(pid)
                    default = -1 if pid == "ludeon.rimworld" else 10_000 + i
                    active.append((pos.get(pid, default), p, pid))
                else:
                    inactive.append((p, pid))
        out = [Package(os.path.realpath(p), p, pid, True) for _, p, pid in sorted(active, key=lambda e: e[0])]
        out += [Package(os.path.realpath(p), p, pid, False) for p, pid in inactive]
        return out

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        target = self.target_dir_name(settings)
        exclude = set(settings.get("exclude", [])) | {target, "2009463077"}      # Harmony has no text
        active = self._active(install) if settings.get("only_active") else None
        mods = []
        for base in (os.path.join(install.path, "Mods"), install.extra.get("workshop", "")):
            if not base or not os.path.isdir(base):
                continue
            try:
                entries = sorted(os.listdir(base))
            except OSError:
                continue
            for d in entries:
                if d in exclude:
                    continue
                p = os.path.join(base, d)
                meta = self._read_about(p)
                if meta is None:
                    continue
                pid, name, author, url = meta
                if active is not None and pid not in active:
                    continue
                mods.append(ModInfo(d, name or d, p, pid, author, url))
        return mods

    # --------------------------------------------------------------- extract
    def _version(self, install: GameInstall) -> str:
        m = re.match(r"(\d+\.\d+)", install.version)
        return m.group(1) if m else "1.6"

    def _load_folders(self, mod_path: str, ver: str, active: set[str]) -> list[str]:
        try:
            entries = sorted(os.listdir(mod_path))
        except OSError:
            return ["", "Common"]
        vkey = _ver_key(ver)
        lf = next((os.path.join(mod_path, f) for f in entries
                   if f.lower() == "loadfolders.xml"), "")       # RimWorld matches the name case-insensitively
        if lf and inside(lf, mod_path) and os.path.isfile(lf):
            try:
                r = _safe_parse(lf).getroot()
            except (ET.ParseError, OSError, RecursionError):
                r = None
            if r is not None:
                node = r.find("v" + ver)
                if node is None:
                    vs = sorted(
                        (c.tag for c in r if isinstance(c.tag, str)
                         and re.fullmatch(r"v\d+\.\d+", c.tag) and _ver_key(c.tag) <= vkey),
                        key=_ver_key,
                    )
                    node = r.find(vs[-1]) if vs else None
                out = []
                for li in (node if node is not None else []):
                    ok = True
                    for attr in ("IfModActive", "IfModNotActive", "IfModActiveAll"):
                        v = li.get(attr)
                        if not v:
                            continue
                        ids = [x.strip().lower() for x in v.split(",")]
                        if attr == "IfModActiveAll":
                            ok &= all(i in active for i in ids)
                        elif attr == "IfModNotActive":
                            ok &= not any(i in active for i in ids)
                        else:
                            ok &= any(i in active for i in ids)
                    if not ok or not li.text:
                        continue
                    s = li.text.strip().replace("\\", "/")
                    if not s:
                        continue
                    if s in ("/", "."):
                        raw = ""
                    else:
                        if os.path.isabs(s) or s.startswith("/") or re.match(r"^[A-Za-z]:", s):
                            continue
                        raw = s.strip("/")
                        if not raw or ".." in raw.split("/") or re.match(r"^[A-Za-z]:", raw):
                            continue
                    cand = os.path.join(mod_path, raw) if raw else mod_path
                    if not inside(cand, mod_path):
                        continue
                    out.append(raw)
                return out
        vs = sorted((d for d in entries if re.fullmatch(r"v?\d+\.\d+", d) and _ver_key(d) <= vkey),
                    key=_ver_key)
        return ["", "Common"] + ([vs[-1]] if vs else [])

    def _literal_tokens(self, mod_path: str, ver: str, active: set[str]) -> set[str]:
        """``{PAWN_x}`` tokens the mod's own assemblies replace with plain string replacement
        (e.g. Nudity Matters More - Opinions): gender switches do not work in its texts."""
        found: set[str] = set()
        for folder in self._load_folders(mod_path, ver, active):
            base = os.path.join(mod_path, folder) if folder else mod_path
            try:
                asm = next((os.path.join(base, d) for d in os.listdir(base) if d.lower() == "assemblies"), "")
                names = sorted(os.listdir(asm)) if asm and os.path.isdir(asm) else []
            except OSError:
                continue
            for name in names:
                path = os.path.join(asm, name)
                if not name.lower().endswith(".dll") or not inside(path, mod_path):
                    continue
                try:
                    if not os.path.isfile(path) or os.path.getsize(path) > LITERAL_DLL_MAX:
                        continue                 # FIFOs/devices would block, huge files are skipped
                    with open(long_path(path), "rb") as f:
                        found |= masking.literal_tokens(f.read(LITERAL_DLL_MAX))
                except OSError:
                    continue
        return found

    @staticmethod
    def _sentence_list(el) -> bool:
        """``el`` is a known list of plain text items (see TEXT_LISTS) with only leaf ``<li>``
        children."""
        if el.tag not in TEXT_LISTS:
            return False
        kids = [c for c in el if isinstance(c.tag, str)]
        return bool(kids) and not any(c.tag != "li" or any(isinstance(g.tag, str) for g in c) for c in kids)

    @staticmethod
    def _walk(el, path, out, meta):
        i = 0
        for ch in el:
            if not isinstance(ch.tag, str):
                continue
            if ch.tag == "li":
                p = path + [str(i)]
                i += 1
            else:
                p = path + [ch.tag]
            if len(ch):
                if RimWorldPlugin._sentence_list(ch):
                    # every item is kept: the injected list replaces the whole original list
                    lis = [c for c in ch if isinstance(c.tag, str)]
                    out.extend((".".join(p + [str(j)]), (li.text or "").strip(), "list") for j, li in enumerate(lis))
                else:
                    RimWorldPlugin._walk(ch, p, out, meta)
                continue
            t = (ch.text or "").strip()
            is_rule = ch.tag == "li" and bool(path) and path[-1] in RULE_LISTS
            if not t and not is_rule:
                continue
            if is_rule or (ch.tag in TEXT_TAGS and is_translatable(t)):
                # every rule list item is kept: the injected list replaces the whole original list
                out.append((".".join(p), t, "rule" if is_rule else ch.tag))

    def _xml_files(self, mod_path: str, ver: str, active: set[str], keyed: bool = True) -> list[tuple[str, str]]:
        """(kind, path) in RimWorld's load order (ModContentPack.foldersToLoadDescendingOrder +
        DirectXmlLoader.XmlAssetsInModFolder): the most specific load folder first (the last
        one listed in LoadFolders.xml, by default the version folder, then Common, then the
        root), files sorted by relative path inside each folder. Of several files with the
        same relative path only the one from the most specific folder is loaded."""
        by_rel: dict = {}
        subs = [("Defs", "def")] + ([(os.path.join("Languages", "English", "Keyed"), "keyed")] if keyed else [])
        for f in reversed(self._load_folders(mod_path, ver, active)):
            b = os.path.join(mod_path, f) if f else mod_path
            for sub, kind in subs:
                root = os.path.join(b, sub)
                if not inside(root, mod_path):
                    continue
                rels = []
                for dp, _dirs, fn in os.walk(root, followlinks=False):
                    for x in fn:
                        if not x.endswith(".xml"):
                            continue
                        full = os.path.join(dp, x)
                        if inside(full, mod_path):
                            rels.append(os.path.relpath(full, root))
                for rel in sorted(rels):
                    by_rel.setdefault((kind, rel), os.path.join(root, rel))
        return [(kind, path) for (kind, _), path in by_rel.items()]

    @staticmethod
    def _parse(path: str):
        """Root element of an XML file, None if it is broken."""
        try:
            return _safe_parse(path).getroot()
        except (ET.ParseError, OSError, RecursionError):
            return None

    # ------------------------------------------------------- name pool
    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._pool_cache = None                      # files may have changed since the last scan
        self._about_cache.clear()
        self._active_cache.clear()

    def _pool(self, install: GameInstall) -> NamePool:
        """The global pool of named nodes (Core, DLCs and all mods), computed once and
        reused while the packages, their folders and ModsConfig.xml stay unchanged."""
        pkgs = self._packages(install)
        cfg = self._mods_config(install)
        try:
            st = os.stat(cfg)
            cfg_sig: tuple | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            cfg_sig = None
        sig = (os.path.realpath(install.path), install.version, cfg_sig,
               tuple((p.key, p.active, _mtime(p.path)) for p in pkgs))
        if self._pool_cache is not None and self._pool_cache[0] == sig:
            return self._pool_cache[1]
        ver, active = self._version(install), self._active(install)
        own, origin = {}, {}
        for pkg in pkgs:
            names: dict = {}
            try:
                files = self._xml_files(pkg.path, ver, active, keyed=False)
            except (OSError, ET.ParseError):
                files = []
            for _, f in files:
                r = self._parse(f)
                for d in (r if r is not None else []):
                    n = d.get("Name") if isinstance(d.tag, str) and _DEF_TYPE_RE.fullmatch(d.tag) else None
                    if n and n not in names:         # RimWorld rejects a second use of a Name inside one mod
                        names[n] = d
                        origin[id(d)] = pkg.key
            own[pkg.key] = names
        order, n = {}, 0
        for pkg in pkgs:
            order[pkg.key] = n if pkg.active else None
            n += pkg.active
        pool = NamePool(own, order, origin)
        self._pool_cache = (sig, pool)
        return pool

    def extract(self, install: GameInstall, mod: ModInfo) -> list[TextUnit]:
        ver, active = self._version(install), self._active(install)
        pool = self._pool(install)
        named, defs, units = {}, {}, []
        for kind, f in self._xml_files(mod.path, ver, active):
            r = self._parse(f)
            if r is None:
                continue
            if kind == "keyed":
                for e in r:
                    if not isinstance(e.tag, str) or not _XML_KEY_RE.fullmatch(e.tag):
                        continue
                    t = (e.text or "").strip()
                    if is_translatable(t):
                        units.append(TextUnit(mod.mod_id, "keyed", e.tag, t, context="ui",
                                              extra={"context": f"UI text, key {e.tag}"}))
                continue
            for d in r:
                if not isinstance(d.tag, str) or not _DEF_TYPE_RE.fullmatch(d.tag):
                    continue
                if d.get("Name"):
                    named.setdefault(d.get("Name"), d)
                dn = (d.findtext("defName") or "").strip()
                if dn and d.get("Abstract", "").lower() != "true":
                    # Inside ONE mod RimWorld keeps the first definition in load order
                    # (DefDatabase.AddAllInMods: "Mod X has multiple ...s named Y. Skipping.");
                    # across mods the later loaded one wins (handled in build).
                    defs.setdefault((d.tag, dn), d)
        memo: dict = {}
        find = pool.lookup(named, os.path.realpath(mod.path))
        for (typ, dn), d in defs.items():
            found: list = []
            try:
                if typ == "Def":
                    # <Def Class="Ns.SomeDef">: RimWorld registers the def under its class, and only a
                    # DefInjected folder named after that class reaches it (there is no DefDatabase<Def>)
                    typ = def_class(d, find) or typ
                self._walk(resolve_inheritance(d, find, memo), [], found, None)
                sizes = collections.Counter(k.rpartition(".")[0] for k, _, c in found if c == "list")
                patch_info = {base: self._raw_list_info(d, dn, base, n) for base, n in sizes.items()}
            except RecursionError:
                continue
            extra = {"type": typ, "defName": dn}
            def_label = next((t[:60] for k, t, _ in found if k == "label" and t), "")
            base_head = f"{typ} {dn}"
            labeled_head = f"{base_head}: {def_label}" if def_label else base_head
            for key, text, ctx in found:
                head = base_head if key == "label" else labeled_head
                u_extra = dict(extra, context=f"{head}, field {key}")
                if ctx == "rule":
                    prefix, src = split_rule(text)
                    units.append(TextUnit(mod.mod_id, "def", f"{dn}.{key}", src, prefix, ctx, u_extra,
                                          translatable=bool(prefix) and is_translatable(src, rule=True)))
                elif ctx == "list":
                    u_extra["list"] = True
                    u_extra["list_len"] = sizes[key.rpartition(".")[0]]
                    if patch_info.get(key.rpartition(".")[0]):
                        u_extra["patch"] = patch_info[key.rpartition(".")[0]]
                    units.append(TextUnit(mod.mod_id, "def", f"{dn}.{key}", text, "", ctx, u_extra,
                                          translatable=is_translatable(text)))
                elif is_translatable(text):
                    units.append(TextUnit(mod.mod_id, "def", f"{dn}.{key}", text, "", ctx, u_extra))
        tokens = self._literal_tokens(mod.path, ver, active)
        if tokens:
            for u in units:
                spec = masking.literal_spec(tokens, u.source)
                if spec is not None:
                    u.extra["literal"] = spec
        return units

    @staticmethod
    def _raw_list_info(d, dn: str, base: str, resolved_len: int) -> dict | None:
        """How a sentence list can be replaced by an XML patch, from the def's OWN (raw) XML –
        patches run before inheritance. None = not safely patchable (the build then injects the
        items one by one). RimWorld 1.7 resolves simple paths /Defs/<tag>[defName="X"]/<field>
        quickly; unions or attribute predicates make every operation scan all defs."""
        name = d.find("defName")
        if name is None or (name.text or "") != dn:   # whitespace around defName: no exact match
            return None
        path = base.split(".")
        if not path or path[0].isdigit() or path[-1].isdigit():
            return None
        if any(seg.isdigit() for seg in path) and d.get("ParentName"):
            return None                              # li index in the raw XML may differ from the resolved one
        node = d
        for seg in path:
            if seg.isdigit():
                lis = [c for c in node if c.tag == "li"]
                node = lis[int(seg)] if int(seg) < len(lis) else None
            else:
                node = node.find(seg)
            if node is None:
                break
        if node is None:
            # only a whole top-level list that the def inherits can be added to the def itself
            return {"tag": d.tag, "mode": "add"} if len(path) == 1 else None
        if any(c.attrib for c in node if c.tag == "li"):
            return None                              # MayRequire & co. would be lost
        return {"tag": d.tag, "mode": "replace"}

    # ----------------------------------------------------------------- build
    @staticmethod
    def target_dir_name(settings: dict) -> str:
        lang = str(settings.get("_lang") or "de")
        template = settings.get("target_mod")
        if not isinstance(template, str):
            template = "Lokingual-{lang}"
        cleaned = template.replace("{lang}", lang).strip()
        name = safe_name(cleaned) if cleaned and cleaned.strip(". ") else ""
        if name in ("", ".", ".."):
            name = safe_name(f"Lokingual-{lang}")
        return name

    def build(self, install, units, mods, memory: TranslationMemory, lang, settings, backup_dir) -> BuildResult:
        settings = dict(settings, _lang=lang)
        folder = self.languages.get(lang)
        if not folder:
            raise ValueError(f"RimWorld has no language folder for '{lang}'")
        mods_dir = os.path.join(install.path, "Mods")
        target = os.path.join(mods_dir, self.target_dir_name(settings))
        if not inside(target, mods_dir) or os.path.realpath(target) == os.path.realpath(mods_dir):
            raise ValueError(f"Target mod folder must be inside {mods_dir}: {target}")
        final_dir = os.path.join(target, "Languages", folder)
        lang_dir = final_dir + ".building"          # written here first, swapped in at the end
        if not inside(final_dir, target) or not inside(lang_dir, target):
            raise ValueError(f"Language folder escapes target mod folder: {final_dir}")
        # File operations go through long_path(): on Windows the paths below Languages/ often pass
        # 260 characters. Checks, messages and results keep the normal paths.
        shutil.rmtree(long_path(lang_dir), ignore_errors=True)
        os.makedirs(long_path(lang_dir))
        render_warnings: list[str] = []
        written_ids: list[str] = []
        patches: dict[str, str] = {}
        files, summary, total = self._render(install, units, mods, memory,
                                             warnings=render_warnings, written_mods=written_ids,
                                             patches=patches)
        final_patches = os.path.join(target, "Patches")       # sentence lists (see _render)
        patch_dir = final_patches + ".building"
        if not inside(final_patches, target) or not inside(patch_dir, target):
            raise ValueError(f"Patches folder escapes target mod folder: {final_patches}")
        shutil.rmtree(long_path(patch_dir), ignore_errors=True)
        for name, text in patches.items():
            out_file = os.path.join(patch_dir, name)
            if not inside(out_file, patch_dir):
                raise ValueError(f"Refusing to write outside build folder: {out_file}")
            os.makedirs(long_path(patch_dir), exist_ok=True)
            with open(long_path(out_file), "w", encoding="utf-8") as f:
                f.write(text)
        for rel, text in files.items():
            out_file = os.path.join(lang_dir, rel)
            if not inside(out_file, lang_dir):
                raise ValueError(f"Refusing to write outside build folder: {out_file}")
            os.makedirs(long_path(os.path.dirname(out_file)), exist_ok=True)
            with open(long_path(out_file), "w", encoding="utf-8") as f:
                f.write(text)
        errors = []
        for built, final in ((lang_dir, final_dir), (patch_dir, final_patches)):
            io_dir = long_path(built)
            for dp, _, fn in os.walk(io_dir):
                for f in fn:
                    try:
                        _safe_parse(os.path.join(dp, f))
                    except ET.ParseError as e:
                        errors.append(f"{os.path.join(dp, f).replace(io_dir, final)}: {e}")
        if errors:                                   # keep the working translation, leave the broken build aside
            return BuildResult(target, total, summary, "",
                               errors + [f"Build kept in {lang_dir}; old version untouched."],
                               render_warnings)
        backup = ""
        if os.path.isdir(final_dir):
            os.makedirs(backup_dir, exist_ok=True)
            backup = backup_path(os.path.join(backup_dir, time.strftime("%Y%m%d-%H%M%S")))
            if not inside(backup, backup_dir):
                raise ValueError(f"Refusing to write backup outside backup folder: {backup}")
            shutil.move(long_path(final_dir), long_path(backup))
        if os.path.isdir(final_patches):             # old patches go with the backup (or away)
            if backup:
                shutil.move(long_path(final_patches), long_path(os.path.join(backup, "_Patches")))
            else:
                shutil.rmtree(long_path(final_patches))
        os.replace(long_path(lang_dir), long_path(final_dir))
        if os.path.isdir(patch_dir):
            os.replace(long_path(patch_dir), long_path(final_patches))
        written = [mods[m] for m in written_ids]
        self._write_about(target, lang, folder, written, summary, bool(patches))
        return BuildResult(target, total, summary, backup, errors,
                           render_warnings + self._activation_warnings(install, lang, folder, written))

    def _activation_warnings(self, install, lang: str, folder: str, translated) -> list[str]:
        """The game only uses the translation if the mod is active and loads after the mods it
        translates (ModsConfig.xml). Never edits the game's mod list – only tells the user."""
        active = self._active_list(install)
        if active is None:
            return []
        positions: dict[str, int] = {}
        for i, p in enumerate(active):
            positions.setdefault(p, i)
        pid = f"lokingual.{re.sub(r'[^a-z]', '', lang.lower())}"
        name = f"Lokingual: {folder}"
        if pid not in positions:
            return [f'The translation mod "{name}" is not active in RimWorld, so the game does not use it. '
                    f"Enable it in RimWorld's mod list (put it at the end) and restart the game."]
        pos = positions[pid]
        later = [m.name for m in translated if m.package_id and positions.get(m.package_id, -1) > pos]
        if later:
            shown = ", ".join(later[:5]) + (f" and {len(later) - 5} more" if len(later) > 5 else "")
            return [f'"{name}" loads before mods it translates ({shown}). Move it to the end of the mod list '
                    f"in RimWorld (or press Sort mods) and restart the game."]
        return []

    def _render(self, install, units, mods, memory: TranslationMemory, keyed_name=None,
                warnings: list[str] | None = None,
                written_mods: list[str] | None = None,
                patches: dict | None = None) -> tuple[dict, list, int]:
        """The language folder content for ``units`` as ``{relative path: XML text}`` (paths below
        Languages/<Language>/), plus the (mod name, entries) summary and the total.
        ``keyed_name(mod_id, key)`` may give the Keyed file (relative to Keyed/) of a key;
        default: one <ModName>.xml per package.

        ``patches``: if given (a dict), sentence lists (<opinionTexts>, <texts>, <tips> …) are not
        injected item by item but written as XML patches ``{file name: XML}`` for the mod's
        Patches/ folder. RimWorld 1.7 needs minutes for ~100,000 indexed injections
        (<Def.opinionTexts.N>) and refuses whole-list injections for such fields; a patch per
        list loads in well under a second. Patches apply in every game language."""
        files: dict[str, str] = {}
        warned: set[str] = set()

        def warn(msg: str) -> None:
            if warnings is not None and msg not in warned:
                warned.add(msg)
                warnings.append(msg)

        # Rule lists and sentence lists are written as complete lists in their resolved order.
        # A def defined by several packages: RimWorld keeps the LAST loaded one, so only that
        # package's entries are written (lists as a whole, never spliced from several mods;
        # its untranslated items keep their source). Keyed: the first key wins.
        owner = self._def_owners(install, units, mods)
        injected_lists = 0                           # sentence lists that could not become patches
        keyed_seen, def_seen, list_seen, summary, total = set(), set(), set(), [], 0
        for mod_id, mod_units in units.items():
            mod = mods[mod_id]
            prefix = re.sub(r"[^A-Za-z0-9]", "", mod.name)[:24] or re.sub(r"[^A-Za-z0-9]", "", mod_id)
            keyed, defs, lists, n = [], collections.defaultdict(list), collections.OrderedDict(), 0
            patch_lists: dict = collections.OrderedDict()
            for u in mod_units:
                dst = memory.translation(u.source) if u.translatable else None
                if u.kind == "keyed":
                    if dst is None or u.key in keyed_seen:
                        continue
                    if not isinstance(u.key, str) or not _XML_KEY_RE.fullmatch(u.key):
                        warn(f"{mod.name}: skipped invalid XML tag '{u.key}'")
                        continue
                    keyed_seen.add(u.key)
                    keyed.append((u.key, f"\t<{u.key}>{_xml_escape(dst)}</{u.key}>\n"))
                    n += 1
                    continue
                typ = u.extra.get("type") or ""
                if typ == "Def":
                    warn(f"{mod.name}: some defs are written as <Def> without a Class attribute – "
                         f"RimWorld cannot load their translation (rescan if the mod sets one)")
                if owner.get((typ, u.extra.get("defName")), mod_id) != mod_id:
                    continue                         # a later loaded mod replaces this def
                # Sentence lists (<opinionTexts>, <texts>, <tips> …): RimWorld refuses whole-list
                # injection for fields without [TranslationCanChangeCount] (most mod fields), and
                # item-by-item injection (<Def.opinionTexts.3>) takes minutes for ~100k items in
                # RimWorld 1.7 – so the build writes them as XML patches (see _list_patch) and only
                # injects item by item what cannot be patched safely. Rule lists (rulesStrings)
                # carry the attribute and keep the whole-list injection.
                if patches is not None and u.extra.get("list"):
                    pm = re.match(r"(.*)\.(\d+)$", u.key)
                    if pm:
                        patch_lists.setdefault((typ, pm.group(1)), []).append((int(pm.group(2)), u, dst))
                        continue
                lm = None if u.extra.get("list") else re.match(
                    r"(.*\.(?:%s))\.(\d+)$" % "|".join(RULE_LISTS), u.key)
                if lm:
                    lists.setdefault((typ, lm.group(1)), []).append((int(lm.group(2)), u, dst))
                    continue
                sig = (typ, u.key)
                if sig in def_seen:
                    continue
                if dst is not None:                  # non-text outside rule lists is never injected
                    if (not isinstance(typ, str) or not _DEF_TYPE_RE.fullmatch(typ)
                            or not isinstance(u.key, str) or not _XML_KEY_RE.fullmatch(u.key)):
                        warn(f"{mod.name}: skipped invalid XML tag '{typ}/{u.key}'")
                        continue
                    def_seen.add(sig)
                    defs[typ].append(f"\t<{u.key}>{_xml_escape(dst)}</{u.key}>\n")
                    n += 1
            for (typ, base), items in lists.items():
                if (typ, base) in list_seen or all(dst is None for *_, dst in items):
                    continue
                if (sorted(i for i, *_ in items) != list(range(len(items)))
                        or items[0][1].extra.get("list_len", len(items)) != len(items)):
                    continue                         # incomplete (scan from an older version): would drop items
                if (not isinstance(typ, str) or not _DEF_TYPE_RE.fullmatch(typ)
                        or not isinstance(base, str) or not _XML_KEY_RE.fullmatch(base)):
                    warn(f"{mod.name}: skipped invalid XML tag '{typ}/{base}'")
                    continue
                list_seen.add((typ, base))
                s = f"\t<{base}>\n"
                for _, u, dst in sorted(items, key=lambda x: x[0]):
                    s += f"\t\t<li>{_xml_escape(u.prefix + (dst if dst is not None else u.source))}</li>\n"
                    n += dst is not None
                defs[typ].append(s + f"\t</{base}>\n")
            ops: list[str] = []
            for (typ, base), items in patch_lists.items():
                if (typ, base) in list_seen or all(dst is None for *_, dst in items):
                    continue
                if (sorted(i for i, *_ in items) != list(range(len(items)))
                        or items[0][1].extra.get("list_len", len(items)) != len(items)):
                    # incomplete (scan from an older version): a patch would drop items, so fall
                    # back to item-by-item injection for this list
                    for i, u, dst in items:
                        if dst is not None and (typ, u.key) not in def_seen and _DEF_TYPE_RE.fullmatch(typ) \
                                and _XML_KEY_RE.fullmatch(u.key):
                            def_seen.add((typ, u.key))
                            defs[typ].append(f"\t<{u.key}>{_xml_escape(dst)}</{u.key}>\n")
                            n += 1
                    continue
                op = self._list_patch(items[0][1].extra.get("patch"), items[0][1].extra.get("defName") or "", base,
                                      [u.source if dst is None else dst
                                       for _, u, dst in sorted(items, key=lambda x: x[0])])
                if op is None:
                    # not safely patchable (or a scan from before patches): inject item by item
                    for i, u, dst in items:
                        if dst is not None and (typ, u.key) not in def_seen and _DEF_TYPE_RE.fullmatch(typ) \
                                and _XML_KEY_RE.fullmatch(u.key):
                            def_seen.add((typ, u.key))
                            defs[typ].append(f"\t<{u.key}>{_xml_escape(dst)}</{u.key}>\n")
                            n += 1
                    injected_lists += 1
                    continue
                list_seen.add((typ, base))
                ops.append(op)
                n += sum(dst is not None for *_, dst in items)
            if ops:                                  # two mods may share a prefix: merge, never overwrite
                name = f"Lokingual_{prefix}.xml"
                old = patches.get(name, '<?xml version="1.0" encoding="utf-8"?>\n<Patch>\n</Patch>\n')
                patches[name] = old.removesuffix("</Patch>\n") + "".join(ops) + "</Patch>\n"
            by_file: dict[str, list[str]] = collections.OrderedDict()
            for key, line in keyed:
                name = (keyed_name(mod_id, key) if keyed_name else None) or prefix + ".xml"
                by_file.setdefault(os.path.join("Keyed", name), []).append(line)
            for typ, lines in defs.items():
                by_file[os.path.join("DefInjected", typ, f"{prefix}_{typ}.xml")] = lines
            for rel, lines in by_file.items():
                head = files.pop(rel, '<?xml version="1.0" encoding="utf-8"?>\n<LanguageData>\n')
                files[rel] = head.removesuffix("</LanguageData>\n") + "".join(lines) + "</LanguageData>\n"
            if n:
                summary.append((mod.name, n))
                if written_mods is not None:
                    written_mods.append(mod_id)
                total += n
        if patches is not None and injected_lists > 200:
            warn(f"{injected_lists} sentence lists are injected item by item, which makes RimWorld 1.7 load "
                 f"slowly – run Scan again, then Deploy, so they can be written as fast patches")
        return files, summary, total

    @staticmethod
    def _list_patch(info: dict | None, def_name: str, key: str, items: list[str]) -> str | None:
        """One patch operation that puts the translated list ``items`` (the RESOLVED list, parent
        items first) into def ``def_name``. ``info`` comes from the scan (_raw_list_info): the
        def's raw tag (<Type> or <Def Class=...>) and whether the list is in its own XML
        ("replace") or entirely inherited ("add"). The list always carries Inherit="False" –
        otherwise RimWorld would append it to the parent's items again."""
        if not info or info.get("mode") not in ("replace", "add") or not def_name \
                or not key.startswith(def_name + "."):
            return None
        tag, path = info.get("tag") or "", key[len(def_name) + 1:].split(".")
        if (not _DEF_TYPE_RE.fullmatch(tag) or '"' in def_name or "'" in def_name
                or not all(seg.isdigit() or _XML_KEY_RE.fullmatch(seg) for seg in path)
                or path[-1].isdigit() or path[0].isdigit()):
            return None
        def_path = f'/Defs/{tag}[defName="{def_name}"]'
        field = path[-1]
        lis = "".join(f"<li>{_xml_escape(t)}</li>" for t in items)
        value = f'<value><{field} Inherit="False">{lis}</{field}></value>'
        if info["mode"] == "add":
            if len(path) != 1:
                return None
            return (f'\t<Operation Class="PatchOperationAdd"><success>Always</success>'
                    f"<xpath>{_xml_escape(def_path)}</xpath>{value}</Operation>\n")
        rel = "/".join(f"li[{int(seg) + 1}]" if seg.isdigit() else seg for seg in path)
        return (f'\t<Operation Class="PatchOperationReplace"><success>Always</success>'
                f"<xpath>{_xml_escape(def_path + '/' + rel)}</xpath>{value}</Operation>\n")

    def _def_owners(self, install, units, mods) -> dict:
        """(type, defName) -> mod_id of the last loaded package that defines it."""
        if len(units) <= 1:
            return {}
        try:
            order = {p.key: (p.active, i) for i, p in enumerate(self._packages(install))}
        except OSError:
            order = {}
        def rank(item):                              # inactive mods are never loaded: they lose to any active one
            n, mid = item
            m = mods.get(mid)
            return (order.get(os.path.realpath(m.path), (False, -1)) if m else (False, -1)), n
        owner: dict = {}
        for _, mid in sorted(enumerate(units), key=rank):
            for u in units[mid]:
                if u.kind == "def" and u.extra.get("defName"):
                    owner[(u.extra.get("type"), u.extra["defName"])] = mid
        return owner

    @staticmethod
    def _write_about(target, lang, folder, mods, summary, has_patches=False) -> None:
        about_file = os.path.join(target, "About", "About.xml")
        if not inside(about_file, target):
            raise ValueError(f"Refusing to write About.xml outside target folder: {about_file}")
        os.makedirs(os.path.dirname(about_file), exist_ok=True)
        listing = "\n".join(f"- {name} ({n})" for name, n in sorted(summary))
        after = "\n".join(f"\t\t<li>{_xml_escape(m.package_id)}</li>" for m in mods if m.package_id)
        with open(about_file, "w", encoding="utf-8") as f:
            f.write(f"""<?xml version="1.0" encoding="utf-8"?>
<ModMetaData>
\t<name>Lokingual: {_xml_escape(folder)}</name>
\t<author>Lokingual</author>
\t<packageId>lokingual.{re.sub(r'[^a-z]', '', lang.lower())}</packageId>
\t<supportedVersions>
\t\t<li>1.5</li>
\t\t<li>1.6</li>
\t\t<li>1.7</li>
\t</supportedVersions>
\t<description>Machine translations ({_xml_escape(folder)}) generated with Lokingual. Load at the end of the mod list.{(chr(10) + chr(10) + _xml_escape(PATCH_NOTE)) if has_patches else ''}

{_xml_escape(listing)}</description>
\t<loadAfter>
{after}
\t</loadAfter>
</ModMetaData>
""")

    # ---------------------------------------------------------------- export
    # Formats:
    #  author_folder  <dest>/<ModName>/Languages/<Language>/{Keyed,DefInjected}/... + CREDITS.txt, ready to be
    #                 copied into the original mod. The files go into the mod's ROOT Languages folder, which
    #                 RimWorld loads for every game version, so one export serves all version folders. Only if
    #                 the mod's LoadFolders.xml does not load the root folder for the current version, they go
    #                 into its "Common" folder (or the last listed load folder). Keyed files keep the names
    #                 of the mod's English Keyed files.
    #  standalone_mod <dest>/<ModName> <Language> translation/ : About/About.xml (packageId
    #                 lokingual.<lang>.<package id>, loadAfter + dependency on the package, the package's
    #                 supportedVersions), Languages/<Language>/..., CREDITS.txt.
    #  lokingual_file <dest>/<ModName>.<lang>.lokingual.json (see core.exchange; base class).
    # Every package is exported on its own (independent of the user's load order). A folder or ZIP of
    # the same name is only replaced if it is an earlier Lokingual export; otherwise " (2)" … is added.
    export_formats = EXPORT_FORMATS

    def export_hints(self, mod: ModInfo) -> dict:
        hints = super().export_hints(mod)
        about = os.path.join(mod.path, "About", "About.xml")
        r = self._parse(about) if inside(about, mod.path) else None
        if r is not None:
            authors = [(li.text or "").strip() for li in r.findall("authors/li") if (li.text or "").strip()]
            hints["author"] = (r.findtext("author") or "").strip() or ", ".join(authors) or hints["author"]
            hints["url"] = (r.findtext("url") or "").strip() or hints["url"]
            hints["license_lines"] = permission_lines(r.findtext("description") or "")
        about_dir = os.path.join(mod.path, "About")
        if inside(about_dir, mod.path):
            hints["license_files"] = sorted(set(hints["license_files"]) |
                                            {"About/" + f for f in license_files(about_dir)})
        return hints

    def export(self, install, units, mods, memory: TranslationMemory, lang, packages, fmt, dest_dir,
               zip: bool = False, log=None) -> list[str]:
        if fmt == LOKINGUAL_FILE:
            return super().export(install, units, mods, memory, lang, packages, fmt, dest_dir, zip, log)
        if fmt not in (AUTHOR_FOLDER, STANDALONE_MOD):
            raise ValueError(f"Unknown export format '{fmt}'")
        folder = self.languages.get(lang)
        if not folder:
            raise ValueError(f"RimWorld has no language folder for '{lang}'")
        from ...core.exchange import credits_text, done_entries
        log = log or (lambda _m: None)
        for mid in packages:
            if mid not in mods or mid not in units:
                raise ValueError(f"Unknown package '{mid}'")
        dest_dir = os.path.abspath(dest_dir)
        check_dest(dest_dir, install, mods)
        os.makedirs(dest_dir, exist_ok=True)
        lang_name = folder.split(" (")[0]
        out: list[str] = []
        for mid in packages:
            mod = mods[mid]
            entries = done_entries(units[mid], memory)
            keyed_map = self._keyed_files(install, mod) if fmt == AUTHOR_FOLDER else {}
            render_warnings: list[str] = []
            # a standalone mod ships sentence lists as patches (fast in RimWorld 1.7); the author
            # folder goes into the mod's own Languages/ folder, where patches cannot live
            patches: dict[str, str] | None = {} if fmt == STANDALONE_MOD else None
            files, _summary, total = self._render(install, {mid: units[mid]}, {mid: mod}, memory,
                                                  keyed_name=lambda _m, key: keyed_map.get(key),
                                                  warnings=render_warnings, patches=patches)
            for w in render_warnings:
                log(w)
            if not entries or not total:
                log(f"{mod.name}: nothing translated – skipped")
                continue
            bad = []
            for rel, text in list(files.items()) + [(f"Patches/{k}", v) for k, v in (patches or {}).items()]:
                try:
                    _safe_fromstring(text.encode("utf-8"))
                except ET.ParseError as e:
                    bad.append(f"{rel}: {e}")
            if bad:
                log(f"{mod.name}: invalid XML, skipped – " + "; ".join(bad))
                continue
            if fmt == AUTHOR_FOLDER:
                base = export_base_name(mod, mods)
                lang_rel = os.path.join(self._languages_root(install, mod), "Languages", folder)
            else:
                base = export_base_name(mod, mods, f"{mod.name} {lang_name} translation")
                lang_rel = os.path.join("Languages", folder)
            staging = tempfile.mkdtemp(prefix=".lokingual-export-", dir=dest_dir)
            try:
                root = os.path.join(staging, base)
                if not inside(root, staging) or os.path.realpath(root) == os.path.realpath(staging):
                    raise ValueError(f"Export folder escapes staging directory: {root}")
                lang_root = os.path.join(root, lang_rel)
                if not inside(lang_root, root):
                    raise ValueError(f"Language folder escapes export folder: {lang_root}")
                for rel, text in files.items():
                    path = os.path.join(lang_root, rel)
                    if not inside(path, lang_root):
                        raise ValueError(f"Refusing to write outside export folder: {path}")
                    os.makedirs(long_path(os.path.dirname(path)), exist_ok=True)   # may pass 260 chars
                    with open(long_path(path), "w", encoding="utf-8") as f:
                        f.write(text)
                for name, text in (patches or {}).items():
                    path = os.path.join(root, "Patches", name)
                    if not inside(path, root):
                        raise ValueError(f"Refusing to write outside export folder: {path}")
                    os.makedirs(long_path(os.path.dirname(path)), exist_ok=True)
                    with open(long_path(path), "w", encoding="utf-8") as f:
                        f.write(text)
                credits = credits_text(mod, lang_name, entries)
                if patches:
                    credits = credits.rstrip("\n") + "\n\n" + PATCH_NOTE + "\n"
                credits_path = os.path.join(root, "CREDITS.txt")
                if not inside(credits_path, root):
                    raise ValueError(f"Refusing to write outside export folder: {credits_path}")
                os.makedirs(os.path.dirname(credits_path), exist_ok=True)
                with open(credits_path, "w", encoding="utf-8") as f:
                    f.write(credits)
                if fmt == STANDALONE_MOD:
                    self._write_export_about(root, install, mod, lang, lang_name, credits)
                if zip:
                    target = self._free_path(os.path.join(dest_dir, base + ".zip"), base)
                    if not inside(target, dest_dir) or os.path.realpath(target) == os.path.realpath(dest_dir):
                        raise ValueError(f"Refusing to write outside destination folder: {target}")
                    tmp_zip = os.path.join(staging, "out.zip")
                    io_staging = long_path(staging)
                    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
                        for dp, _dirs, fn in os.walk(long_path(root)):
                            for name in sorted(fn):
                                full = os.path.join(dp, name)
                                z.write(full, os.path.relpath(full, io_staging))
                    os.replace(tmp_zip, target)
                else:
                    target = self._free_path(os.path.join(dest_dir, base), base)
                    if not inside(target, dest_dir) or os.path.realpath(target) == os.path.realpath(dest_dir):
                        raise ValueError(f"Refusing to write outside destination folder: {target}")
                    if os.path.isdir(target):
                        shutil.rmtree(long_path(target))   # an earlier Lokingual export of this package
                    os.replace(long_path(root), long_path(target))
            finally:
                shutil.rmtree(long_path(staging), ignore_errors=True)
            out.append(target)
            log(f"{mod.name}: {total} entries -> {target}")
        return out

    def _keyed_files(self, install, mod: ModInfo) -> dict[str, str]:
        """Keyed key -> its file relative to the mod's English Keyed folder (first one in load order)."""
        out: dict[str, str] = {}
        try:
            files = self._xml_files(mod.path, self._version(install), self._active(install))
        except (OSError, ET.ParseError):
            return out
        marker = os.path.join("English", "Keyed") + os.sep
        for kind, f in files:
            if kind != "keyed" or marker not in f:
                continue
            rel = f.rpartition(marker)[2]
            r = self._parse(f)
            for e in (r if r is not None else []):
                if isinstance(e.tag, str) and _XML_KEY_RE.fullmatch(e.tag):
                    out.setdefault(e.tag, rel)
        return out

    def _languages_root(self, install, mod: ModInfo) -> str:
        """Folder (relative to the mod) whose Languages folder receives an author export: the root,
        unless the mod's LoadFolders.xml does not load the root for the current version."""
        try:
            has_lf = any(f.lower() == "loadfolders.xml" for f in os.listdir(mod.path)) if os.path.isdir(mod.path) else False
        except OSError:
            return ""
        if not has_lf:
            return ""
        try:
            folders = self._load_folders(mod.path, self._version(install), self._active(install))
        except (OSError, ET.ParseError):
            return ""
        if not folders or "" in folders:
            return ""
        common = next((f for f in folders if f.lower() == "common"), None)
        return common or folders[-1]

    EXPORT_AUTHOR = "Lokingual (machine translation)"

    @classmethod
    def _export_entry_ok(cls, rel: str, read) -> bool:
        """``rel`` (relative to an export folder, "/" separated) is something an export writes."""
        parts = [p for p in rel.split("/") if p]
        if parts == ["CREDITS.txt"]:
            return True
        if "Languages" in parts[:-1] and parts.index("Languages") <= 2:
            return True                              # Languages/… or <load folder>/Languages/…
        if parts == ["About", "About.xml"]:
            return f"<author>{cls.EXPORT_AUTHOR}</author>" in read()
        if len(parts) == 2 and parts[0] == "Patches" and re.fullmatch(r"Lokingual_[\w.-]+\.xml", parts[1]):
            return True                              # sentence-list patches of a standalone export
        return False

    @classmethod
    def _is_lokingual_export(cls, path: str, base: str) -> bool:
        """An earlier export: CREDITS.txt with the Lokingual line and NOTHING else than what an
        export writes. A real mod (own About.xml, Defs, Assemblies …) is never one, even when an
        author-folder export was copied into it."""
        if os.path.islink(path):
            return False
        marker = "Machine translated with Lokingual"
        try:
            if os.path.isdir(path):
                credits_file = os.path.join(path, "CREDITS.txt")
                if os.path.islink(credits_file) or os.stat(credits_file).st_size > _MAX_EXPORT_MEMBER_BYTES:
                    return False
                if marker not in _read_text(credits_file):
                    return False
                for dp, dirs, fn in os.walk(path):
                    if any(os.path.islink(os.path.join(dp, x)) for x in dirs + fn):
                        return False
                    for name in fn:
                        full = os.path.join(dp, name)
                        rel = os.path.relpath(full, path).replace(os.sep, "/")

                        def read_fs(p: str = full) -> str:
                            if os.stat(p).st_size > _MAX_EXPORT_MEMBER_BYTES:
                                return ""
                            return _read_text(p)

                        if not cls._export_entry_ok(rel, read_fs):
                            return False
                return True
            if os.path.isfile(path) and path.endswith(".zip"):
                with zipfile.ZipFile(path) as z:
                    infos = z.infolist()
                    if len(infos) > _MAX_ZIP_ENTRIES:
                        return False
                    by_name: dict[str, zipfile.ZipInfo] = {}
                    for info in infos:
                        if stat.S_ISLNK(info.external_attr >> 16):
                            return False
                        by_name[info.filename] = info

                    def read_member(info: zipfile.ZipInfo) -> str | None:
                        if info.file_size > _MAX_EXPORT_MEMBER_BYTES:
                            return None
                        with z.open(info) as f:
                            data = f.read(_MAX_EXPORT_MEMBER_BYTES + 1)
                        if len(data) > _MAX_EXPORT_MEMBER_BYTES:
                            return None
                        return data.decode("utf-8", "replace")

                    cinfo = by_name.get(f"{base}/CREDITS.txt")
                    if cinfo is None:
                        return False
                    ctext = read_member(cinfo)
                    if ctext is None or marker not in ctext:
                        return False
                    for info in infos:
                        name = info.filename
                        if name.endswith("/"):
                            continue
                        head, _, rel = name.partition("/")
                        if head != base or not cls._export_entry_ok(
                                rel, lambda i=info: read_member(i) or ""):
                            return False
                    return True
        except (OSError, KeyError, zipfile.BadZipFile, UnicodeDecodeError):
            return False
        return False

    def _free_path(self, path: str, base: str) -> str:
        """``path`` if it is free or an earlier Lokingual export, else ``name (2)`` …"""
        return free_path(path, lambda p: self._is_lokingual_export(p, base),
                         folder=not path.lower().endswith(".zip"))

    @staticmethod
    def export_package_id(lang: str, package_id: str, mod_id: str = "") -> str:
        """``lokingual.<lang>.<package id>`` reduced to what RimWorld accepts (letters, digits,
        single dots, at most 60 characters)."""
        lang_s = re.sub(r"[^a-z0-9]", "", lang.lower()) or "lang"
        pid = re.sub(r"\.+", ".", re.sub(r"[^a-z0-9.]", "", (package_id or mod_id).lower())).strip(".") or "package"
        full = f"lokingual.{lang_s}.{pid}"
        if len(full) > 60:
            digest = hashlib.sha1(full.encode()).hexdigest()[:8]
            full = full[:51].rstrip(".") + "." + digest
        return full

    def _write_export_about(self, root, install, mod: ModInfo, lang, lang_name, credits) -> None:
        about_src = os.path.join(mod.path, "About", "About.xml")
        orig = self._parse(about_src) if inside(about_src, mod.path) else None
        versions = [(li.text or "").strip() for li in (orig.findall("supportedVersions/li") if orig is not None else [])]
        versions = [_BAD_XML_CHARS.sub("", v) for v in versions if v] or [self._version(install)]
        clean = lambda s: _BAD_XML_CHARS.sub("", s or "")
        meta = ET.Element("ModMetaData")
        ET.SubElement(meta, "name").text = clean(f"{mod.name} – {lang_name} translation")
        ET.SubElement(meta, "author").text = self.EXPORT_AUTHOR
        ET.SubElement(meta, "packageId").text = self.export_package_id(lang, mod.package_id, mod.mod_id)
        sv = ET.SubElement(meta, "supportedVersions")
        for v in versions:
            ET.SubElement(sv, "li").text = v
        ET.SubElement(meta, "description").text = clean(
            f"{lang_name} translation of {mod.name}. Requires the original mod; load it after the original.\n\n"
            + credits)
        if mod.package_id:
            deps = ET.SubElement(ET.SubElement(meta, "modDependencies"), "li")
            ET.SubElement(deps, "packageId").text = clean(mod.package_id)
            ET.SubElement(deps, "displayName").text = clean(mod.name)
            if "steamcommunity.com" in (mod.url or ""):
                ET.SubElement(deps, "steamWorkshopUrl").text = clean(mod.url)
            elif mod.url:
                ET.SubElement(deps, "downloadUrl").text = clean(mod.url)
            ET.SubElement(ET.SubElement(meta, "loadAfter"), "li").text = clean(mod.package_id)
        ET.indent(meta, "\t")
        about_out = os.path.join(root, "About", "About.xml")
        if not inside(about_out, root):
            raise ValueError(f"Refusing to write outside export folder: {about_out}")
        os.makedirs(os.path.dirname(about_out), exist_ok=True)
        with open(about_out, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(meta, encoding="unicode") + "\n")
