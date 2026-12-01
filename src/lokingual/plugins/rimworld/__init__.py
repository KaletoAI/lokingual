"""RimWorld: reads Defs and Keyed strings of local and Workshop mods and writes a
separate translation mod (Languages/<Language>/Keyed + DefInjected)."""
from __future__ import annotations

import collections
import os
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit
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
NOT_TEXT = re.compile(r"[\w.]+Def[\w.]*|[A-Za-z]+_\w+|-?[\d.,%]+|true|false|[\W\d_]*")
RULE = re.compile(r"^([\w()=.,\s]+->)(.*)$", re.S)
LANGUAGES = {
    "de": "German (Deutsch)", "fr": "French (Français)", "es": "Spanish (Español(Castellano))",
    "it": "Italian (Italiano)", "pl": "Polish (Polski)", "ru": "Russian (Русский)", "pt-br": "PortugueseBrazilian (Português Brasileiro)",
    "ja": "Japanese (日本語)", "ko": "Korean (한국어)", "zh": "ChineseSimplified (简体中文)", "nl": "Dutch (Nederlands)",
    "cs": "Czech (Čeština)", "tr": "Turkish (Türkçe)", "uk": "Ukrainian (Українська)", "sv": "Swedish (Svenska)",
}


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


class RimWorldPlugin(GamePlugin):
    id = "rimworld"
    name = "RimWorld"
    languages = LANGUAGES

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
    def _active(self, install: GameInstall) -> set[str]:
        p = os.path.join(install.extra.get("config", ""), "Config", "ModsConfig.xml")
        try:
            return {li.text.strip().lower() for li in ET.parse(p).getroot().find("activeMods")}
        except Exception:
            return set()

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
        lf = os.path.join(mod_path, "LoadFolders.xml")
        if os.path.exists(lf):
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
            if not t:
                continue
            is_rule = ch.tag == "li" and path and path[-1] in RULE_LISTS and "->" in t
            if is_rule or (ch.tag in TEXT_TAGS and not NOT_TEXT.fullmatch(t)):
                out.append((".".join(p), t, "rule" if is_rule else ch.tag))

    def extract(self, install: GameInstall, mod: ModInfo) -> list[TextUnit]:
        ver, active = self._version(install), self._active(install)
        files, abstract, defs, units = [], {}, [], []
        for f in self._load_folders(mod.path, ver, active):
            b = os.path.join(mod.path, f) if f else mod.path
            for sub, kind in (("Defs", "def"), (os.path.join("Languages", "English", "Keyed"), "keyed")):
                for dp, _, fn in os.walk(os.path.join(b, sub)):
                    files += [(kind, os.path.join(dp, x)) for x in sorted(fn) if x.endswith(".xml")]
        seen = set()
        for kind, f in files:
            if f in seen:
                continue
            seen.add(f)
            try:
                r = ET.parse(f).getroot()
            except ET.ParseError:
                continue
            if kind == "keyed":
                for e in r:
                    t = (e.text or "").strip() if isinstance(e.tag, str) else ""
                    if t and not NOT_TEXT.fullmatch(t):
                        units.append(TextUnit(mod.mod_id, "keyed", e.tag, t, context="ui"))
                continue
            for d in r:
                if isinstance(d.tag, str):
                    if d.get("Name"):
                        abstract[d.get("Name")] = d
                    defs.append(d)
        for d in defs:
            dn = (d.findtext("defName") or "").strip()
            if not dn or d.get("Abstract", "").lower() == "true":
                continue
            found: list = []
            self._walk(d, [], found, None)
            have = {k for k, _, _ in found}
            parent, depth = d.get("ParentName"), 0
            while parent and parent in abstract and depth < 10:
                par = abstract[parent]
                pf: list = []
                self._walk(par, [], pf, None)
                for k, t, c in pf:
                    if k not in have and d.find(k.split(".")[0]) is None:
                        found.append((k, t, c))
                        have.add(k)
                parent, depth = par.get("ParentName"), depth + 1
            for key, text, ctx in found:
                prefix, src = "", text
                if ctx == "rule":
                    m = RULE.match(text)
                    if m:
                        prefix, src = m.group(1), m.group(2)
                if src.strip() and not NOT_TEXT.fullmatch(src.strip()):
                    units.append(TextUnit(mod.mod_id, "def", f"{dn}.{key}", src, prefix, ctx,
                                          {"type": d.tag, "defName": dn}))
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
        keyed_seen, def_seen, summary, total = set(), set(), [], 0
        for mod_id, mod_units in units.items():
            mod = mods[mod_id]
            prefix = re.sub(r"[^A-Za-z0-9]", "", mod.name)[:24] or re.sub(r"[^A-Za-z0-9]", "", mod_id)
            keyed, defs, lists, n = [], collections.defaultdict(list), collections.OrderedDict(), 0
            for u in mod_units:
                dst = memory.translation(u.source)
                if u.kind == "keyed":
                    if dst is None or u.key in keyed_seen:
                        continue
                    keyed_seen.add(u.key)
                    keyed.append(f"\t<{u.key}>{escape(dst)}</{u.key}>\n")
                    n += 1
                    continue
                sig = (u.extra["type"], u.key)
                if sig in def_seen:
                    continue
                def_seen.add(sig)
                lm = re.match(r"(.*\.(?:%s))\.(\d+)$" % "|".join(RULE_LISTS), u.key)
                if lm:
                    lists.setdefault((u.extra["type"], lm.group(1)), []).append((int(lm.group(2)), u, dst))
                    continue
                if dst is not None:
                    defs[u.extra["type"]].append(f"\t<{u.key}>{escape(dst)}</{u.key}>\n")
                    n += 1
            for (typ, base), items in lists.items():
                if all(dst is None for *_, dst in items):
                    continue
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
