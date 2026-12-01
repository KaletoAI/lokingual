"""RimWorld: reads Defs and Keyed strings of local and Workshop mods and writes a
separate translation mod (Languages/<Language>/Keyed + DefInjected)."""
from __future__ import annotations

import collections
import copy
import os
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from xml.sax.saxutils import escape

from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit, is_translatable
from ..base import BuildResult, GameInstall, GamePlugin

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
# Grammar rule: keyword, optional conditions "(INITIATOR_opinion<0)" / "(p=0.5)" (several allowed), "->", text.
RULE = re.compile(r"^(\s*[\w.]+\s*(?:\([^()]*\)\s*)*->\s*)(.*)$", re.S)
LANGUAGES = {
    "de": "German (Deutsch)", "fr": "French (Français)", "es": "Spanish (Español(Castellano))",
    "it": "Italian (Italiano)", "pl": "Polish (Polski)", "ru": "Russian (Русский)", "pt-br": "PortugueseBrazilian (Português Brasileiro)",
    "ja": "Japanese (日本語)", "ko": "Korean (한국어)", "zh": "ChineseSimplified (简体中文)", "nl": "Dutch (Nederlands)",
    "cs": "Czech (Čeština)", "tr": "Turkish (Türkçe)", "uk": "Ukrainian (Українська)", "sv": "Swedish (Svenska)",
}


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
        for m in re.finditer(r'"path"\s+"([^"]+)"', open(vdf, encoding="utf-8", errors="replace").read()):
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
            seen.add(p)
            ver = open(os.path.join(p, "Version.txt"), encoding="utf-8").read().strip()
            workshop = os.path.normpath(os.path.join(p, "..", "..", "workshop", "content", APP_ID))
            cfg = settings.get("config_path") or next((c for c in _config_dirs() if os.path.isdir(c)), "")
            found.append(GameInstall(self.id, p, ver, {"workshop": workshop, "config": cfg}))
        return found

    # ------------------------------------------------------------- mod list
    @staticmethod
    def _mods_config(install: GameInstall) -> str:
        return os.path.join(install.extra.get("config", ""), "Config", "ModsConfig.xml")

    def _active_list(self, install: GameInstall) -> list[str] | None:
        """packageIds of ModsConfig.xml ``activeMods`` in their listed (= load) order,
        lower case; None without a readable ModsConfig.xml."""
        try:
            node = ET.parse(self._mods_config(install)).getroot().find("activeMods")
        except Exception:
            return None
        if node is None:
            return None
        return [(li.text or "").strip().lower() for li in node if (li.text or "").strip()]

    def _active(self, install: GameInstall) -> set[str]:
        return set(self._active_list(install) or [])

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
            for d in sorted(os.listdir(base)):
                p = os.path.join(base, d)
                about = os.path.join(p, "About", "About.xml")
                if not os.path.isfile(about):
                    if group == "data" and d == "Core" and os.path.isdir(os.path.join(p, "Defs")):
                        found[group].append((p, "ludeon.rimworld"))
                    continue
                try:
                    pid = (ET.parse(about).getroot().findtext("packageId") or "").strip().lower()
                except ET.ParseError:
                    continue
                found[group].append((p, pid))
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
        mods = []
        for base in (os.path.join(install.path, "Mods"), install.extra.get("workshop", "")):
            if not base or not os.path.isdir(base):
                continue
            for d in sorted(os.listdir(base)):
                p = os.path.join(base, d)
                about = os.path.join(p, "About", "About.xml")
                if d in exclude or not os.path.isfile(about):
                    continue
                try:
                    r = ET.parse(about).getroot()
                except ET.ParseError:
                    continue
                pid = (r.findtext("packageId") or "").strip().lower()
                if settings.get("only_active") and pid not in self._active(install):
                    continue
                mods.append(ModInfo(d, (r.findtext("name") or d).strip(), p, pid,
                                    (r.findtext("author") or "").strip(), (r.findtext("url") or "").strip()))
        return mods

    # --------------------------------------------------------------- extract
    def _version(self, install: GameInstall) -> str:
        m = re.match(r"(\d+\.\d+)", install.version)
        return m.group(1) if m else "1.6"

    def _load_folders(self, mod_path: str, ver: str, active: set[str]) -> list[str]:
        lf = next((os.path.join(mod_path, f) for f in sorted(os.listdir(mod_path))
                   if f.lower() == "loadfolders.xml"), "")       # RimWorld matches the name case-insensitively
        if lf and os.path.isfile(lf):
            r = ET.parse(lf).getroot()
            node = r.find("v" + ver)
            if node is None:
                vs = sorted(c.tag for c in r if re.fullmatch(r"v\d+\.\d+", c.tag) and c.tag <= "v" + ver)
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
                if ok and li.text:
                    out.append(li.text.strip().strip("/"))
            return out
        vs = sorted((d for d in os.listdir(mod_path) if re.fullmatch(r"v?\d+\.\d+", d) and d.lstrip("v") <= ver),
                    key=lambda d: [int(x) for x in d.lstrip("v").split(".")])
        return ["", "Common"] + ([vs[-1]] if vs else [])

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
                rels = sorted(os.path.relpath(os.path.join(dp, x), root)
                              for dp, _, fn in os.walk(root) for x in fn if x.endswith(".xml"))
                for rel in rels:
                    by_rel.setdefault((kind, rel), os.path.join(root, rel))
        return [(kind, path) for (kind, _), path in by_rel.items()]

    @staticmethod
    def _parse(path: str):
        """Root element of an XML file, None if it is broken."""
        try:
            return ET.parse(path).getroot()
        except (ET.ParseError, OSError):
            return None

    # ------------------------------------------------------- name pool
    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._pool_cache = None                      # files may have changed since the last scan

    def _pool(self, install: GameInstall) -> NamePool:
        """The global pool of named nodes (Core, DLCs and all mods), computed once and
        reused while the packages, their folders and ModsConfig.xml stay unchanged."""
        pkgs = self._packages(install)
        sig = (os.path.realpath(install.path), install.version, _mtime(self._mods_config(install)),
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
                    n = d.get("Name") if isinstance(d.tag, str) else None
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
                    t = (e.text or "").strip() if isinstance(e.tag, str) else ""
                    if is_translatable(t):
                        units.append(TextUnit(mod.mod_id, "keyed", e.tag, t, context="ui"))
                continue
            for d in r:
                if not isinstance(d.tag, str):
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
            self._walk(resolve_inheritance(d, find, memo), [], found, None)
            extra = {"type": typ, "defName": dn}
            for key, text, ctx in found:
                if ctx == "rule":
                    prefix, src = split_rule(text)
                    units.append(TextUnit(mod.mod_id, "def", f"{dn}.{key}", src, prefix, ctx, dict(extra),
                                          translatable=bool(prefix) and is_translatable(src, rule=True)))
                elif is_translatable(text):
                    units.append(TextUnit(mod.mod_id, "def", f"{dn}.{key}", text, "", ctx, dict(extra)))
        return units

    # ----------------------------------------------------------------- build
    @staticmethod
    def target_dir_name(settings: dict) -> str:
        return settings.get("target_mod", "Lokingual-{lang}").format(lang=settings.get("_lang", "de"))

    def build(self, install, units, mods, memory: TranslationMemory, lang, settings, backup_dir) -> BuildResult:
        settings = dict(settings, _lang=lang)
        folder = self.languages.get(lang)
        if not folder:
            raise ValueError(f"RimWorld has no language folder for '{lang}'")
        target = os.path.join(install.path, "Mods", self.target_dir_name(settings))
        final_dir = os.path.join(target, "Languages", folder)
        lang_dir = final_dir + ".building"          # written here first, swapped in at the end
        shutil.rmtree(lang_dir, ignore_errors=True)
        os.makedirs(lang_dir)
        # A def defined by several packages: RimWorld keeps the LAST loaded one, so only that
        # package's entries are written (lists as a whole, never spliced from several mods;
        # its untranslated items keep their source). Keyed: the first key wins.
        owner = self._def_owners(install, units, mods)
        keyed_seen, def_seen, list_seen, summary, total = set(), set(), set(), [], 0
        for mod_id, mod_units in units.items():
            mod = mods[mod_id]
            prefix = re.sub(r"[^A-Za-z0-9]", "", mod.name)[:24] or re.sub(r"[^A-Za-z0-9]", "", mod_id)
            keyed, defs, lists, n = [], collections.defaultdict(list), collections.OrderedDict(), 0
            for u in mod_units:
                dst = memory.translation(u.source) if u.translatable else None
                if u.kind == "keyed":
                    if dst is None or u.key in keyed_seen:
                        continue
                    keyed_seen.add(u.key)
                    keyed.append(f"\t<{u.key}>{escape(dst)}</{u.key}>\n")
                    n += 1
                    continue
                if owner.get((u.extra.get("type"), u.extra.get("defName")), mod_id) != mod_id:
                    continue                         # a later loaded mod replaces this def
                lm = re.match(r"(.*\.(?:%s))\.(\d+)$" % "|".join(RULE_LISTS), u.key)
                if lm:
                    lists.setdefault((u.extra["type"], lm.group(1)), []).append((int(lm.group(2)), u, dst))
                    continue
                sig = (u.extra["type"], u.key)
                if sig in def_seen:
                    continue
                if dst is not None:                  # non-text outside rule lists is never injected
                    def_seen.add(sig)
                    defs[u.extra["type"]].append(f"\t<{u.key}>{escape(dst)}</{u.key}>\n")
                    n += 1
            for (typ, base), items in lists.items():
                if (typ, base) in list_seen or all(dst is None for *_, dst in items):
                    continue
                if sorted(i for i, *_ in items) != list(range(len(items))):
                    continue                         # incomplete (scan from an older version): would drop rules
                list_seen.add((typ, base))
                s = f"\t<{base}>\n"
                for _, u, dst in sorted(items, key=lambda x: x[0]):
                    s += f"\t\t<li>{escape(u.prefix + (dst if dst is not None else u.source))}</li>\n"
                    n += dst is not None
                defs[typ].append(s + f"\t</{base}>\n")
            if keyed:
                os.makedirs(os.path.join(lang_dir, "Keyed"), exist_ok=True)
                with open(os.path.join(lang_dir, "Keyed", prefix + ".xml"), "w", encoding="utf-8") as f:
                    f.write('<?xml version="1.0" encoding="utf-8"?>\n<LanguageData>\n' + "".join(keyed) + "</LanguageData>\n")
            for typ, lines in defs.items():
                d = os.path.join(lang_dir, "DefInjected", typ)
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, f"{prefix}_{typ}.xml"), "w", encoding="utf-8") as f:
                    f.write('<?xml version="1.0" encoding="utf-8"?>\n<LanguageData>\n' + "".join(lines) + "</LanguageData>\n")
            if n:
                summary.append((mod.name, n))
                total += n
        errors = []
        for dp, _, fn in os.walk(lang_dir):
            for f in fn:
                try:
                    ET.parse(os.path.join(dp, f))
                except ET.ParseError as e:
                    errors.append(f"{os.path.join(dp, f).replace(lang_dir, final_dir)}: {e}")
        if errors:                                   # keep the working translation, leave the broken build aside
            return BuildResult(target, total, summary, "", errors + [f"Build kept in {lang_dir}; old version untouched."])
        backup = ""
        if os.path.isdir(final_dir):
            backup = os.path.join(backup_dir, time.strftime("%Y%m%d-%H%M%S"))
            os.makedirs(backup_dir, exist_ok=True)
            shutil.move(final_dir, backup)
        os.replace(lang_dir, final_dir)
        self._write_about(target, lang, folder, [mods[m] for m in units if any(s == mods[m].name for s, _ in summary)], summary)
        return BuildResult(target, total, summary, backup, errors)

    def _def_owners(self, install, units, mods) -> dict:
        """(type, defName) -> mod_id of the last loaded package that defines it."""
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
    def _write_about(target, lang, folder, mods, summary) -> None:
        os.makedirs(os.path.join(target, "About"), exist_ok=True)
        listing = "\n".join(f"- {name} ({n})" for name, n in sorted(summary))
        after = "\n".join(f"\t\t<li>{escape(m.package_id)}</li>" for m in mods if m.package_id)
        with open(os.path.join(target, "About", "About.xml"), "w", encoding="utf-8") as f:
            f.write(f"""<?xml version="1.0" encoding="utf-8"?>
<ModMetaData>
\t<name>Lokingual: {escape(folder)}</name>
\t<author>Lokingual</author>
\t<packageId>lokingual.{re.sub(r'[^a-z]', '', lang.lower())}</packageId>
\t<supportedVersions>
\t\t<li>1.5</li>
\t\t<li>1.6</li>
\t\t<li>1.7</li>
\t</supportedVersions>
\t<description>Machine translations ({escape(folder)}) generated with Lokingual. Load at the end of the mod list.

{escape(listing)}</description>
\t<loadAfter>
{after}
\t</loadAfter>
</ModMetaData>
""")
