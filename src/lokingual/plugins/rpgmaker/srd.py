"""Helpers for SumRndmDde's SRD_TranslationEngine, plugins.js and the Lokingual JS overlay."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

PLUGIN_NAME = "SRD_TranslationEngine"

_PLUGIN_LINE_RE = re.compile(r"^(\s*)(\{.*\})(\s*,?\s*)$")
_NOTETAG_BLOCK_RE = re.compile(
    r"<([^\r\n<>]+?) [Tt]ranslation>((?:(?!</)[\s\S])*)</([^\r\n<>]+?) [Tt]ranslation>"
)
_NOTETAG_FIELD_RE = re.compile(r"\[([^\[\]\r\n]+)\]:\r?\n*((?:(?!\[[^\[\]\r\n]*\])[\s\S])*)")
_NOTETAG_PROP_NAME_RE = re.compile(r"\[([^\[\]\r\n]+)\]:")
_TRAILING_NL_WS_RE = re.compile(r"\r?\n[ \t]*\Z")


@dataclass
class SrdConfig:
    active: bool = False
    source_language: str = "Original"
    languages: list[str] = field(default_factory=list)
    default_language: str = ""


def _parse_languages_param(raw) -> list[str]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = []
    elif isinstance(raw, list):
        parsed = raw
    else:
        parsed = []
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    for item in parsed:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out


def active_plugins(raw_plugins_js: bytes | None) -> dict[str, dict]:
    """Return ``{plugin_name: plugin_dict}`` for all ``"status": true`` entries in ``plugins.js``."""
    if not raw_plugins_js:
        return {}
    text = raw_plugins_js.decode("utf-8-sig", errors="replace")
    found: dict[str, dict] = {}
    for raw_line in text.splitlines():
        m = _PLUGIN_LINE_RE.match(raw_line)
        if not m:
            continue
        try:
            obj = json.loads(m.group(2))
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("status") is True and isinstance(obj.get("name"), str):
            found[obj["name"]] = obj
    return found


def read_srd_config(raw_plugins_js: bytes | None) -> SrdConfig:
    """Parse ``js/plugins.js`` bytes for an active ``SRD_TranslationEngine`` entry."""
    obj = active_plugins(raw_plugins_js).get(PLUGIN_NAME)
    if obj is None:
        return SrdConfig()
    params = obj.get("parameters")
    if not isinstance(params, dict):
        params = {}
    src_name = str(params.get("Source Language Name") or "").strip() or "Original"
    langs = [x for x in _parse_languages_param(params.get("Languages")) if x != src_name]
    default_lang = str(params.get("Default Language") or "").strip()
    return SrdConfig(active=True, source_language=src_name, languages=langs, default_language=default_lang)


def update_plugins_js(
    raw_plugins_js: bytes,
    target_lang: str,
    *,
    set_default: bool = True,
    overlay_name: str | None = None,
) -> tuple[bytes, int]:
    """Update ``js/plugins.js`` for ``target_lang`` and optionally append ``overlay_name``.

    Preserves all unrelated lines and line endings byte-for-byte.
    Returns ``(updated_bytes, lang_index)`` where ``lang_index`` is the 1-based index of
    ``target_lang`` in SRD's ``Languages`` list.
    """
    lines = raw_plugins_js.split(b"\n")
    srd_updated = False
    lang_index = 1
    last_plugin_idx: int | None = None
    existing_overlay_idx: int | None = None

    for idx, line_bytes in enumerate(lines):
        has_cr = line_bytes.endswith(b"\r")
        core_bytes = line_bytes[:-1] if has_cr else line_bytes
        bom = b"\xef\xbb\xbf" if idx == 0 and core_bytes.startswith(b"\xef\xbb\xbf") else b""
        if bom:
            core_bytes = core_bytes[len(bom):]
        try:
            line_str = core_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        m = _PLUGIN_LINE_RE.match(line_str)
        if not m:
            continue
        try:
            obj = json.loads(m.group(2))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        last_plugin_idx = idx
        if overlay_name and obj.get("name") == overlay_name:
            existing_overlay_idx = idx
        if not srd_updated and obj.get("name") == PLUGIN_NAME and obj.get("status") is True:
            params = obj.get("parameters")
            if not isinstance(params, dict):
                params = {}
                obj["parameters"] = params
            langs = _parse_languages_param(params.get("Languages"))
            if target_lang not in langs:
                langs.append(target_lang)
            lang_index = langs.index(target_lang) + 1
            params["Languages"] = json.dumps(langs, ensure_ascii=False, separators=(",", ":"))
            if set_default:
                params["Default Language"] = target_lang
            new_json = _js_dumps(obj)
            new_line = f"{m.group(1)}{new_json}{m.group(3)}".encode("utf-8")
            lines[idx] = bom + new_line + (b"\r" if has_cr else b"")
            srd_updated = True

    if not srd_updated:
        raise ValueError("Active SRD_TranslationEngine entry not found in plugins.js")

    if overlay_name:
        overlay_obj = {
            "name": overlay_name,
            "status": True,
            "description": f"Lokingual translation ({target_lang})",
            "parameters": {},
        }
        overlay_json = _js_dumps(overlay_obj).encode("utf-8")

        if existing_overlay_idx is not None:
            eb = lines[existing_overlay_idx]
            has_cr = eb.endswith(b"\r")
            core = eb[:-1] if has_cr else eb
            m = _PLUGIN_LINE_RE.match(core.decode("utf-8"))
            assert m is not None
            lines[existing_overlay_idx] = (
                m.group(1).encode("utf-8") + overlay_json + m.group(3).encode("utf-8") + (b"\r" if has_cr else b"")
            )
        else:
            assert last_plugin_idx is not None
            lb = lines[last_plugin_idx]
            has_cr = lb.endswith(b"\r")
            core = lb[:-1] if has_cr else lb
            # Extract leading whitespace of last plugin line
            lead_len = len(core) - len(core.lstrip(b" \t"))
            indent = core[:lead_len]
            # Ensure trailing comma after closing '}' on the previous last plugin entry
            rbrace = core.rfind(b"}")
            if rbrace != -1 and b"," not in core[rbrace + 1 :]:
                core = core[: rbrace + 1] + b"," + core[rbrace + 1 :]
                lines[last_plugin_idx] = core + (b"\r" if has_cr else b"")
            lines.insert(last_plugin_idx + 1, indent + overlay_json + (b"\r" if has_cr else b""))

    return b"\n".join(lines), lang_index


def parse_notetags(note: str) -> dict[str, dict[str, str]]:
    """Parse ``<Language Translation>\\n[field]:value\\n</Language Translation>`` blocks in ``note``."""
    if not note or ("Translation>" not in note and "translation>" not in note.lower()):
        return {}
    result: dict[str, dict[str, str]] = {}
    for m in _NOTETAG_BLOCK_RE.finditer(note):
        lang_open, body, lang_close = m.group(1), m.group(2), m.group(3)
        if lang_open != lang_close:
            continue
        lang_map = result.setdefault(lang_open, {})
        for fm in _NOTETAG_FIELD_RE.finditer(body):
            prop = fm.group(1)
            val = _TRAILING_NL_WS_RE.sub("", fm.group(2))
            if prop and val and val.strip():
                lang_map[prop] = val
    return result


def notetag_fields(note: str) -> set[str]:
    """Return all field names ``[prop]:`` present in ANY ``<… Translation>`` block of ``note``
    (including fields whose value is whitespace-only or contains ``[…]``)."""
    if not note or ("Translation>" not in note and "translation>" not in note.lower()):
        return set()
    fields: set[str] = set()
    for m in _NOTETAG_BLOCK_RE.finditer(note):
        if m.group(1) == m.group(3):
            for pm in _NOTETAG_PROP_NAME_RE.finditer(m.group(2)):
                if pm.group(1):
                    fields.add(pm.group(1))
    return fields


def _js_dumps(obj) -> str:
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        s = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
    return s.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def render_overlay_js(target_lang: str, lang_index: int, data: dict) -> str:
    """Render ``js/plugins/Lokingual_<code>.js`` IIFE for language option, image fallbacks, DB, TextStore and Quests hooks."""
    lang_js = _js_dumps(target_lang)
    data_js = _js_dumps(data)
    return f"""/*:
 * @plugindesc Lokingual translation ({target_lang})
 * @author Lokingual
 */
(function() {{
var LANG = {lang_js};
var LANG_INDEX = {int(lang_index)};
var DATA = {data_js};
var win = typeof window !== "undefined" ? window : globalThis;
var _srd = typeof SRD !== "undefined" && SRD && SRD.TranslationEngine;
var _srdLangs = _srd && Array.isArray(_srd.languages) && _srd.languages.length > 0 ? _srd.languages : null;
var langValue = _srdLangs ? function(v) {{
    if (v === true) return 1;
    if (v === false || v == null) return 0;
    var n = Number(v);
    if (isNaN(n) || n <= 0) return 0;
    n = Math.floor(n);
    return n > _srdLangs.length ? _srdLangs.length : n;
}} : function(v) {{
    return Number(v);
}};

if (_srdLangs && typeof Window_Options !== "undefined") {{
    var langCount = _srdLangs.length + 1;
    var langLabel = function(i) {{
        return i === 0 ? (_srd.sourceName != null ? String(_srd.sourceName) : "Original") : String(_srdLangs[i - 1]);
    }};
    if (typeof ConfigManager !== "undefined") {{
        var _lang_applyData = ConfigManager.applyData;
        ConfigManager.applyData = function(config) {{
            var prevLang = langValue(ConfigManager.language);
            var res = _lang_applyData ? _lang_applyData.apply(this, arguments) : undefined;
            if (config && typeof config === "object" && config.language !== undefined) {{
                ConfigManager.language = langValue(config.language);
            }} else if (typeof ConfigManager.language !== "number") {{
                ConfigManager.language = prevLang;
            }}
            return res;
        }};
        var _lang_makeData = ConfigManager.makeData;
        ConfigManager.makeData = function() {{
            var config = _lang_makeData ? _lang_makeData.apply(this, arguments) : {{}};
            if (config && typeof config === "object") {{
                config.language = langValue(ConfigManager.language);
            }}
            return config;
        }};
    }}
    var _Window_Options_drawItem = Window_Options.prototype.drawItem;
    Window_Options.prototype.drawItem = function(index) {{
        if (this.commandSymbol(index) === "language") {{
            var rect = this.itemRectForText(index);
            var statusWidth = this.statusWidth();
            var titleWidth = rect.width - statusWidth;
            this.resetTextColor();
            this.changePaintOpacity(this.isCommandEnabled(index));
            if (typeof this.drawOptionsName === "function") {{
                this.drawOptionsName(index);
            }} else {{
                this.drawText(this.commandName(index), rect.x, rect.y, titleWidth, "left");
            }}
            var cur = langValue(this.getConfigValue("language"));
            var colWidth = statusWidth / langCount;
            var labels = [];
            var fits = true;
            for (var i = 0; i < langCount; i++) {{
                var lbl = langLabel(i);
                labels.push(lbl);
                if (!(this.textWidth(lbl) <= colWidth)) {{
                    fits = false;
                }}
            }}
            if (fits) {{
                for (var j = 0; j < langCount; j++) {{
                    this.changePaintOpacity(j === cur);
                    this.drawText(labels[j], titleWidth + colWidth * j, rect.y, colWidth, "center");
                }}
            }} else {{
                this.changePaintOpacity(true);
                this.drawText(labels[cur], titleWidth, rect.y, statusWidth, "center");
            }}
            this.changePaintOpacity(true);
            return;
        }}
        return _Window_Options_drawItem ? _Window_Options_drawItem.apply(this, arguments) : undefined;
    }};
    var _Window_Options_processOk = Window_Options.prototype.processOk;
    Window_Options.prototype.processOk = function() {{
        if (this.commandSymbol(this.index()) === "language") {{
            var v = langValue(this.getConfigValue("language"));
            this.changeValue("language", (v + 1) % langCount);
            return;
        }}
        return _Window_Options_processOk ? _Window_Options_processOk.apply(this, arguments) : undefined;
    }};
    var _Window_Options_cursorRight = Window_Options.prototype.cursorRight;
    Window_Options.prototype.cursorRight = function(wrap) {{
        if (this.commandSymbol(this.index()) === "language") {{
            var v = langValue(this.getConfigValue("language"));
            this.changeValue("language", (v + 1) % langCount);
            return;
        }}
        return _Window_Options_cursorRight ? _Window_Options_cursorRight.apply(this, arguments) : undefined;
    }};
    var _Window_Options_cursorLeft = Window_Options.prototype.cursorLeft;
    Window_Options.prototype.cursorLeft = function(wrap) {{
        if (this.commandSymbol(this.index()) === "language") {{
            var v = langValue(this.getConfigValue("language"));
            this.changeValue("language", (v - 1 + langCount) % langCount);
            return;
        }}
        return _Window_Options_cursorLeft ? _Window_Options_cursorLeft.apply(this, arguments) : undefined;
    }};
    var _Window_Options_changeValue = Window_Options.prototype.changeValue;
    Window_Options.prototype.changeValue = function(symbol, value) {{
        if (symbol === "language") {{
            var next = langValue(value);
            var prev = typeof this.getConfigValue === "function" ? this.getConfigValue(symbol) : undefined;
            var res = _Window_Options_changeValue ? _Window_Options_changeValue.call(this, symbol, next) : undefined;
            if (prev !== next && typeof DataManager !== "undefined" && DataManager && typeof DataManager.switchQuestLanguage === "function") {{
                DataManager.switchQuestLanguage();
            }}
            return res;
        }}
        return _Window_Options_changeValue ? _Window_Options_changeValue.apply(this, arguments) : undefined;
    }};
}}

if (DATA.images && typeof ImageManager !== "undefined" && ImageManager && typeof ImageManager.loadBitmap === "function") {{
    var _ImageManager_loadBitmap = ImageManager.loadBitmap;
    ImageManager.loadBitmap = function(folder, filename, hue, smooth) {{
        if (
            typeof ConfigManager !== "undefined" &&
            langValue(ConfigManager.language) === LANG_INDEX &&
            typeof folder === "string" &&
            typeof filename === "string"
        ) {{
            var key = folder + filename;
            if (Object.prototype.hasOwnProperty.call(DATA.images, key)) {{
                var fallback = DATA.images[key];
                if (fallback === "Original") {{
                    var prevLang = ConfigManager._language;
                    ConfigManager._language = 0;
                    try {{
                        return _ImageManager_loadBitmap.apply(this, arguments);
                    }} finally {{
                        ConfigManager._language = prevLang;
                    }}
                }}
                var args = Array.prototype.slice.call(arguments);
                args[1] = filename.slice(0, -11) + "_[" + fallback + "]";
                return _ImageManager_loadBitmap.apply(this, args);
            }}
        }}
        return _ImageManager_loadBitmap.apply(this, arguments);
    }};
}}

if (DATA.db && typeof Scene_Boot !== "undefined") {{
    var _Scene_Boot_start = Scene_Boot.prototype.start;
    Scene_Boot.prototype.start = function() {{
        _Scene_Boot_start.apply(this, arguments);
        var srd = typeof SRD !== "undefined" && SRD.TranslationEngine;
        Object.keys(DATA.db).forEach(function(globalName) {{
            var arr = win[globalName];
            if (!arr) return;
            var entries = DATA.db[globalName];
            Object.keys(entries).forEach(function(idx) {{
                var obj = arr[idx];
                if (!obj) return;
                var fields = entries[idx];
                obj._tt_translations = obj._tt_translations || {{}};
                obj._tt_translations[LANG] = obj._tt_translations[LANG] || {{}};
                Object.keys(fields).forEach(function(f) {{
                    var origVal = obj[f];
                    var desc = Object.getOwnPropertyDescriptor(obj, f);
                    obj._tt_translations[LANG][f] = fields[f];
                    if ((!desc || !desc.get) && srd && typeof srd.defineDataField === "function") {{
                        srd.defineDataField(obj, f, origVal);
                    }}
                }});
            }});
        }});
    }};
}}

if (DATA.textstore && typeof ConfigManager !== "undefined") {{
    var applyTextStore = function() {{
        if (langValue(ConfigManager.language) !== LANG_INDEX) return;
        Object.keys(DATA.textstore).forEach(function(objName) {{
            var t = win[objName];
            if (t && typeof t === "object") {{
                var src = DATA.textstore[objName];
                Object.keys(src).forEach(function(k) {{
                    t[k] = src[k];
                }});
            }}
        }});
    }};
    var _ConfigManager_makeData = ConfigManager.makeData;
    ConfigManager.makeData = function() {{
        var config = _ConfigManager_makeData.apply(this, arguments);
        applyTextStore();
        return config;
    }};
    var _ConfigManager_applyData = ConfigManager.applyData;
    ConfigManager.applyData = function(config) {{
        var res = _ConfigManager_applyData.apply(this, arguments);
        applyTextStore();
        return res;
    }};
    if (typeof win.setTimeout === "function") {{
        win.setTimeout(applyTextStore, 1000);
    }}
}}

if (DATA.quests && typeof DataManager !== "undefined") {{
    var _questData = null;
    var _DataManager_loadDatabase = DataManager.loadDatabase;
    DataManager.loadDatabase = function() {{
        _DataManager_loadDatabase.apply(this, arguments);
        var xhr = new XMLHttpRequest();
        xhr.open("GET", DATA.quests);
        if (typeof xhr.overrideMimeType === "function") {{
            xhr.overrideMimeType("application/json");
        }}
        xhr.onload = function() {{
            if (xhr.status < 400) {{
                try {{
                    _questData = JSON.parse(xhr.responseText);
                }} catch (e) {{
                    console.warn("Lokingual: failed to parse " + DATA.quests, e);
                    return;
                }}
                if (typeof DataManager.switchQuestLanguage === "function") {{
                    DataManager.switchQuestLanguage();
                }}
            }} else {{
                console.warn("Lokingual: failed to load " + DATA.quests + " (" + xhr.status + ")");
            }}
        }};
        xhr.onerror = function() {{
            console.warn("Lokingual: failed to load " + DATA.quests);
        }};
        xhr.send();
    }};
    var _DataManager_switchQuestLanguage = DataManager.switchQuestLanguage;
    DataManager.switchQuestLanguage = function() {{
        if (_DataManager_switchQuestLanguage) {{
            _DataManager_switchQuestLanguage.apply(this, arguments);
        }}
        if (langValue(ConfigManager.language) === LANG_INDEX && _questData) {{
            $dataQuests = _questData;
            win.$dataQuests = _questData;
            if (typeof this.refreshActiveQuests === "function") {{
                this.refreshActiveQuests();
            }}
        }}
    }};
}}
}})();
"""
