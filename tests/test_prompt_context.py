"""Tests for prompt source language, per-text context lines, and opt-in reference hints."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import lokingual.cli as cli_mod
import lokingual.core.secrets as secrets
import lokingual.core.workspace as ws_mod
from lokingual.core.config import Config
from lokingual.core.length import count_chars
from lokingual.core.llm import ContentBlocked, OpenAICompatible, Usage
from lokingual.core.memory import FAILED, TRANSLATED, Selection, TranslationMemory
from lokingual.core.translator import (
    CONTEXT_LINE_MAX,
    CONTEXT_MAX_SOURCE,
    PROMPT,
    PROMPT_LIMITS,
    REFERENCE_LINE_MAX,
    apply_response,
    count_batches,
    make_batches,
    plan_batches,
    text_cost,
    translate,
    unit_contexts,
    unit_references,
)
from lokingual.core.units import ModInfo, TextUnit
from lokingual.core.workspace import Workspace, WorkspaceError
from lokingual.plugins.base import BuildResult, GameInstall, GamePlugin


class RecordingProvider:
    def __init__(self, reply_fn=None):
        self.calls: list[tuple[str, str, str]] = []
        self._reply_fn = reply_fn

    def chat(self, model: str, system: str, user: str):
        self.calls.append((model, system, user))
        if self._reply_fn is not None:
            return self._reply_fn(user), Usage(12, 8)
        out = []
        for line in user.splitlines():
            if line.startswith("#"):
                continue
            parts = line.split("\t")
            out.append(f"{parts[0]}\tDE {parts[-1]}")
        return "\n".join(out), Usage(12, 8)


# ------------------------------------------------------------------ 1. Prompt & source language
def test_prompt_templates_and_source_language_variants(tmp_path):
    expected_prefix = "Translate texts from games and game mods ({audience}) from {source} into {language}."
    assert PROMPT.startswith(expected_prefix)
    assert PROMPT_LIMITS.startswith(expected_prefix)
    for tmpl in (PROMPT, PROMPT_LIMITS):
        assert "Lines starting with # are context only (" in tmpl
        assert ", the situation a text appears in): use them " in tmpl
        assert "never output them." in tmpl

    # Default source_language="English"
    mem1 = TranslationMemory(str(tmp_path / "m1.sqlite"), "de")
    prov1 = RecordingProvider()
    logs1: list[str] = []
    translate([TextUnit("m", "dlg", "k1", "Go!")], mem1, prov1, ["m1"], language="German", log=logs1.append)
    assert prov1.calls[0][1].startswith(
        "Translate texts from games and game mods (adult game) from English into German."
    )
    assert "English" in logs1[0]

    # Explicit source_language="Russian"
    mem2 = TranslationMemory(str(tmp_path / "m2.sqlite"), "de")
    prov2 = RecordingProvider()
    logs2: list[str] = []
    translate(
        [TextUnit("m", "dlg", "k1", "Прямо!")],
        mem2,
        prov2,
        ["m1"],
        language="German",
        source_language="Russian",
        log=logs2.append,
    )
    assert prov2.calls[0][1].startswith(
        "Translate texts from games and game mods (adult game) from Russian into German."
    )
    assert "Russian" in logs2[0]

    # Unknown source_language="" -> "from the original language into {language}" (both prompts)
    mem3 = TranslationMemory(str(tmp_path / "m3.sqlite"), "de")
    prov3 = RecordingProvider()
    logs3: list[str] = []
    translate(
        [TextUnit("m", "dlg", "k1", "Bonjour")],
        mem3,
        prov3,
        ["m1"],
        language="German",
        source_language="",
        max_chars=lambda _s: 20,
        log=logs3.append,
    )
    assert prov3.calls[0][1].startswith(
        "Translate texts from games and game mods (adult game) from the original language into German."
    )
    assert logs3[0].startswith("[m1]")


# ------------------------------------------------ 2. Fake plugins for Workspace / Settings / CLI
class _BaseFakePlugin(GamePlugin):
    def detect(self, settings):
        p = settings.get("game_path") or ""
        return [GameInstall(self.id, os.path.realpath(p), "1.0", {"title": os.path.basename(p) or self.name})] if p and os.path.isdir(p) else []

    def list_mods(self, install, settings):
        return [ModInfo("main", "Main", install.path)]

    def build(self, install, units, mods, memory, lang, settings, backup_dir):
        return BuildResult("", 0, [])


class NoHookPlugin(_BaseFakePlugin):
    """Single-instance plugin without source_language hook."""
    id = "nohook"
    name = "No Hook Game"
    languages = {"de": "German"}

    def __init__(self, units: list[TextUnit]):
        self._units = units

    def extract(self, install, mod):
        return list(self._units)


class HookMultiPlugin(_BaseFakePlugin):
    """Multi-instance plugin with configurable source_language and units per folder."""
    id = "hookmulti"
    name = "Hook Multi"
    multi_instance = True
    languages = {"de": "German"}

    def __init__(self, by_folder: dict[str, tuple[str | Exception, list[TextUnit]]]):
        self._by_folder = {os.path.realpath(k): v for k, v in by_folder.items()}

    def probe(self, path):
        if not path:
            return None
        rp = os.path.realpath(path)
        if rp not in self._by_folder or not os.path.isdir(rp):
            return None
        return GameInstall(self.id, rp, "1.0", {"title": os.path.basename(rp)})

    def detect(self, settings):
        inst = self.probe(settings.get("game_path") or "")
        return [inst] if inst else []

    def source_language(self, install, settings):
        if settings and settings.get("source_language") == "Klingon":
            raise ValueError("Unknown source_language 'Klingon'. Valid values: Original, English")
        lang_or_exc, _ = self._by_folder[os.path.realpath(install.path)]
        if isinstance(lang_or_exc, Exception):
            raise lang_or_exc
        return lang_or_exc

    def extract(self, install, mod):
        return list(self._by_folder[os.path.realpath(install.path)][1])


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk-test")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "sk-test")
    monkeypatch.setattr(secrets, "set_key", lambda _p, _k: None)
    monkeypatch.setattr(secrets, "delete_key", lambda _p: None)
    return tmp_path


def test_workspace_source_language_default_hook_unknown_and_value_error(isolated_env, monkeypatch):
    g_nohook = isolated_env / "NoHook"
    g_ru = isolated_env / "RuGame"
    g_unk = isolated_env / "UnkGame"
    for d in (g_nohook, g_ru, g_unk):
        d.mkdir()

    plugins = {
        "nohook": NoHookPlugin([TextUnit("main", "dlg", "k0", "Yes")]),
        "hookmulti": HookMultiPlugin({
            str(g_ru): ("Russian", [TextUnit("main", "dlg", "k0", "Прямо!")]),
            str(g_unk): ("", [TextUnit("main", "dlg", "k0", "Salut")]),
        }),
    }
    monkeypatch.setattr(ws_mod, "load_plugins", lambda: plugins)

    cfg = Config()
    cfg.game("nohook")["added"] = True
    cfg.game("nohook")["game_path"] = str(g_nohook)
    gid_ru = cfg.add_game_instance(plugins["hookmulti"], plugins["hookmulti"].probe(str(g_ru)))
    gid_unk = cfg.add_game_instance(plugins["hookmulti"], plugins["hookmulti"].probe(str(g_unk)))
    cfg.set_provider("hub", "http://fake.invalid/v1", "fake-model")
    cfg.save()

    sent: list[tuple[str, str]] = []

    def fake_chat(self, model, system, user):
        sent.append((system, user))
        items = [ln.split("\t") for ln in user.splitlines() if not ln.startswith("#")]
        return "\n".join(f"{i}\tDE {t}" for i, *_, t in items), Usage(10, 5)

    monkeypatch.setattr(OpenAICompatible, "chat", fake_chat)

    # 1) Plugin without source_language hook defaults to "English"
    ws_nh = Workspace(cfg, "nohook")
    ws_nh.scan()
    logs_nh: list[str] = []
    ws_nh.translate("hub", log=logs_nh.append)
    assert "from English into German." in sent[-1][0]
    assert any("English" in ln for ln in logs_nh)
    ws_nh.close()

    # 2) Plugin hook returning "Russian"
    ws_ru = Workspace(cfg, gid_ru)
    ws_ru.scan()
    logs_ru: list[str] = []
    ws_ru.translate("hub", log=logs_ru.append)
    assert "from Russian into German." in sent[-1][0]
    assert any("Russian" in ln for ln in logs_ru)

    # 3) ValueError from source_language hook becomes WorkspaceError with its message (never silent)
    #    (a settings change reopens the workspace, as the GUI does after the Settings dialog)
    ws_ru.close()
    cfg.game(gid_ru)["source_language"] = "Klingon"
    ws_ru = Workspace(cfg, gid_ru)
    with pytest.raises(WorkspaceError, match="Unknown source_language 'Klingon'"):
        ws_ru.translate("hub", log=lambda *_: None)
    ws_ru.close()

    # 4) Plugin hook returning "" -> "from the original language into German."
    ws_unk = Workspace(cfg, gid_unk)
    ws_unk.scan()
    ws_unk.translate("hub", log=lambda *_: None)
    assert "from the original language into German." in sent[-1][0]
    ws_unk.close()


# ---------------------------------------------- 3. Context lines per text & batching / parsing
def test_context_lines_short_only_max2_cut_placement_and_non_strings(isolated_env, monkeypatch):
    assert CONTEXT_MAX_SOURCE == 40
    exact_40 = "a\r\n" + "b" * 38                               # count_chars == 40 -> included
    over_41 = "c" * 41                                          # count_chars == 41 -> excluded
    assert count_chars(exact_40) == 40 and count_chars(over_41) == 41

    long_ctx = "  " + ("X" * 200) + "  "
    units = [
        # Non-strings & blank strings ignored; duplicates collapsed; max 2 distinct kept
        TextUnit("main", "choice", "c0", "Прямо!", extra={"context": 123}),
        TextUnit("main", "choice", "c1", "Прямо!", extra={"context": ["not", "a", "str"]}),
        TextUnit("main", "choice", "c2", "Прямо!", extra={"context": "   "}),
        TextUnit("main", "choice", "c3", "Прямо!", extra={"context": "  Куда же идти дальше?  "}),
        TextUnit("main", "choice", "c4", "Прямо!", extra={"context": "Куда же идти дальше?"}),
        TextUnit("main", "choice", "c5", "Прямо!", extra={"context": long_ctx}),
        TextUnit("main", "choice", "c6", "Прямо!", extra={"context": "Третий контекст лишний"}),
        # Boundary 40 vs 41 chars
        TextUnit("main", "dlg", "d40", exact_40, extra={"context": "Fits at 40"}),
        TextUnit("main", "dlg", "d41", over_41, extra={"context": "Excluded at 41"}),
        TextUnit("main", "dlg", "d80", "Long dialogue sentence " * 4, extra={"context": "Excluded long"}),
    ]

    ctxs = unit_contexts(units)
    assert set(ctxs) == {"Прямо!", exact_40}
    assert ctxs["Прямо!"] == ["Куда же идти дальше?", "X" * CONTEXT_LINE_MAX]
    assert len(ctxs["Прямо!"][1]) == 160
    assert ctxs[exact_40] == ["Fits at 40"]

    # End-to-end through Workspace: placement directly before the item's line (with MAX column too)
    g_dir = isolated_env / "CtxGame"
    g_dir.mkdir()
    plugins = {"hookmulti": HookMultiPlugin({str(g_dir): ("Russian", units)})}
    monkeypatch.setattr(ws_mod, "load_plugins", lambda: plugins)

    cfg = Config()
    gid = cfg.add_game_instance(plugins["hookmulti"], plugins["hookmulti"].probe(str(g_dir)))
    cfg.set_provider("hub", "http://fake.invalid/v1", "fake-model")
    cfg.save()

    sent: list[tuple[str, str]] = []

    def fake_chat(self, model, system, user):
        sent.append((system, user))
        items = [ln.split("\t") for ln in user.splitlines() if not ln.startswith("#")]
        return "\n".join(f"{i}\tDE {t}" for i, *_, t in items), Usage(15, 10)

    monkeypatch.setattr(OpenAICompatible, "chat", fake_chat)

    ws = Workspace(cfg, gid)
    ws.scan()
    st = ws.translate("hub", log=lambda *_: None)
    assert st.ok == 4
    lines = sent[0][1].splitlines()

    # Find "Прямо!" item line and verify the two # Context lines sit directly before it
    idx_choice = next(idx for idx, ln in enumerate(lines) if ln.endswith("\tПрямо!"))
    choice_id = lines[idx_choice].split("\t")[0]
    assert lines[idx_choice - 2] == f"# Before ID {choice_id} (context only, do not translate): «Куда же идти дальше?»"
    assert lines[idx_choice - 1] == f"# Before ID {choice_id} (context only, do not translate): «{'X' * 160}»"

    # 40-char text has its context directly before it; 41-char and 80-char texts have none
    idx_40 = next(idx for idx, ln in enumerate(lines) if not ln.startswith("#") and "bbbb" in ln)
    id_40 = lines[idx_40].split("\t")[0]
    assert lines[idx_40 - 1] == f"# Before ID {id_40} (context only, do not translate): «Fits at 40»"
    assert all("Excluded" not in ln for ln in lines)
    ws.close()


def test_context_and_reference_counted_in_batch_budget_and_preserve_system_prompt(tmp_path):
    texts = ["Yes", "No", "Stop"]
    ctxs = {
        "Yes": ["A" * 150, "B" * 150],
        "No": ["C" * 150, "D" * 150],
        "Stop": ["E" * 150, "F" * 150],
    }
    # Without contexts: 3 tiny words easily fit into 1 batch of 40 tokens
    plain_batches = make_batches(texts, token_budget=40)
    assert len(plain_batches) == 1
    assert count_batches(texts, token_budget=40) == 1

    # With contexts: text_cost grows and batching splits so batches stay within token_budget=120
    for t in texts:
        assert text_cost(t, contexts=ctxs) > text_cost(t) + 80
    ctx_batches = plan_batches(texts, token_budget=120, contexts=ctxs)
    assert len(ctx_batches) == 3
    assert count_batches(texts, token_budget=120, contexts=ctxs) == len(ctx_batches)

    # System prompt stays identical across batches (prompt caching)
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    prov = RecordingProvider()
    units = [TextUnit("m", "choice", f"c{i}", s) for i, s in enumerate(texts)]
    st = translate(units, mem, prov, ["m1"], language="German", token_budget=120,
                   source_language="Russian", contexts=ctxs, log=lambda *_: None)
    assert st.batches == 3 and st.ok == 3
    assert len({sys_p for _, sys_p, _ in prov.calls}) == 1
    # Each single-item batch puts # Before ID <id> directly before <id>\t<text>
    for (_, _, user), src in zip(prov.calls, texts):
        item_id = make_batches([src], token_budget=120, contexts=ctxs)[0].items[0][0]
        u_lines = user.splitlines()
        assert u_lines[0] == f"# Before ID {item_id} (context only, do not translate): «{ctxs[src][0]}»"
        assert u_lines[1] == f"# Before ID {item_id} (context only, do not translate): «{ctxs[src][1]}»"
        assert u_lines[2] == f"{item_id}\t{src}"


def test_hash_lines_in_model_reply_never_parsed_as_translations(tmp_path):
    batch = make_batches(["Go!", "Wait!"], token_budget=200, contexts={"Go!": ["At the crossroads"]})[0]
    i0, i1 = batch.items[0][0], batch.items[1][0]
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")

    # Model echoes # Context and even emits "# <id>\tWrong" before the real lines -> ignored
    reply = (
        f"# Before ID {i0} (context only, do not translate): «At the crossroads»\n"
        f"# {i0}\tWrong echoed hash translation\n"
        f"{i0}\tGeh!\n"
        "# Another comment\n"
        f"{i1}\tWarte!"
    )
    ok, ref, bad = apply_response(batch, reply, mem, "m1")
    assert (ok, ref, bad) == (2, 0, 0)
    assert mem.translation("Go!") == "Geh!"
    assert mem.translation("Wait!") == "Warte!"

    # Reply containing ONLY a '#' line is never accepted as a translation
    single = make_batches(["Go!"], token_budget=200, contexts={"Go!": ["At the crossroads"]})[0]
    mem_only_hash = TranslationMemory(str(tmp_path / "m2.sqlite"), "de")
    ok2, ref2, bad2 = apply_response(single, f"# {single.items[0][0]}\tGeh!", mem_only_hash, "m1")
    assert (ok2, ref2, bad2) == (0, 0, 1)
    assert mem_only_hash.status("Go!") == FAILED
    assert mem_only_hash.translation("Go!") is None


def test_split_blocked_preserves_context_and_reference_lines(tmp_path):
    seen_payloads: list[str] = []

    class SplitProvider:
        def chat(self, model, system, user):
            seen_payloads.append(user)
            item_lines = [ln for ln in user.splitlines() if not ln.startswith("#")]
            if any("BLOCKME" in ln for ln in item_lines):
                raise ContentBlocked("blocked")
            return "\n".join(f"{ln.split(chr(9))[0]}\tOK" for ln in item_lines), Usage(5, 5)

    units = [TextUnit("m", "dlg", f"k{i}", s) for i, s in enumerate(["BLOCKME", "Safe choice"])]
    mem = TranslationMemory(str(tmp_path / "sp.sqlite"), "de")
    st = translate(
        units,
        mem,
        SplitProvider(),
        ["m1"],
        language="German",
        contexts={"Safe choice": ["Guard: Halt!"]},
        references={"Safe choice": {"English": "Safe option"}},
        log=lambda *_: None,
    )
    assert st.ok == 1 and st.refused == 1
    full_batch = make_batches(
        ["BLOCKME", "Safe choice"],
        token_budget=2000,
        contexts={"Safe choice": ["Guard: Halt!"]},
        references={"Safe choice": {"English": "Safe option"}},
    )[0]
    safe_id = full_batch.items[1][0]
    safe_sub = next(p for p in seen_payloads[1:] if "Safe choice" in p)
    assert safe_sub.splitlines() == [
        f"# Before ID {safe_id} (context only, do not translate): «Guard: Halt!»",
        f"# Reference (English, may be inaccurate) for ID {safe_id}: Safe option",
        f"{safe_id}\tSafe choice",
    ]


# --------------------------------------- 4. Reference hint, Settings checkbox & CLI set-option
def test_reference_hint_opt_in_no_length_limit_and_cut_to_200(isolated_env, monkeypatch):
    long_src = "Это очень длинное предложение, которое явно длиннее сорока символов в источнике."
    assert count_chars(long_src) > CONTEXT_MAX_SOURCE
    long_ref = "R" * 260

    units = [
        TextUnit(
            "main",
            "choice",
            "c0",
            "Прямо!",
            extra={"context": "Куда идём?", "reference": {"English": "Straight ahead!"}},
        ),
        TextUnit(
            "main",
            "dlg",
            "d0",
            long_src,
            extra={"context": "Should not appear (long)", "reference": {"English": long_ref}},
        ),
    ]
    refs = unit_references(units)
    assert refs["Прямо!"] == [("English", "Straight ahead!")]
    assert refs[long_src] == [("English", "R" * REFERENCE_LINE_MAX)]
    assert len(refs[long_src][0][1]) == 200
    assert text_cost(long_src, references=refs) > text_cost(long_src)

    g_dir = isolated_env / "RefGame"
    g_dir.mkdir()
    plugins = {"hookmulti": HookMultiPlugin({str(g_dir): ("Russian", units)})}
    monkeypatch.setattr(ws_mod, "load_plugins", lambda: plugins)
    monkeypatch.setattr(cli_mod, "load_plugins", lambda: plugins)

    cfg = Config()
    gid = cfg.add_game_instance(plugins["hookmulti"], plugins["hookmulti"].probe(str(g_dir)))
    cfg.set_provider("hub", "http://fake.invalid/v1", "fake-model")
    cfg.save()

    sent: list[str] = []

    def fake_chat(self, model, system, user):
        sent.append(user)
        items = [ln.split("\t") for ln in user.splitlines() if not ln.startswith("#")]
        return "\n".join(f"{i}\tDE {t}" for i, *_, t in items), Usage(10, 8)

    monkeypatch.setattr(OpenAICompatible, "chat", fake_chat)

    exp_batch = make_batches(["Прямо!", long_src], token_budget=2000)[0]
    i0, i1 = exp_batch.items[0][0], exp_batch.items[1][0]

    # Default (use_reference off): context sent for short text, NO # Reference sent at all
    ws = Workspace(cfg, gid)
    ws.scan()
    ws.translate("hub", log=lambda *_: None, length_rule=None)
    assert f"# Before ID {i0} (context only, do not translate): «Куда идём?»" in sent[-1]
    assert "# Reference" not in sent[-1]
    ws.close()

    # CLI turns use_reference on
    cli_mod.main(["set-option", gid, "use_reference", "on"])
    reloaded = Config()
    assert reloaded.game(gid)["use_reference"] is True

    sent.clear()
    ws_on = Workspace(reloaded, gid)
    ws_on.translate("hub", Selection({TRANSLATED}), log=lambda *_: None, length_rule=None)
    lines = sent[-1].splitlines()
    assert lines == [
        f"# Before ID {i0} (context only, do not translate): «Куда идём?»",
        f"# Reference (English, may be inaccurate) for ID {i0}: Straight ahead!",
        f"{i0}\tПрямо!",
        f"# Reference (English, may be inaccurate) for ID {i1}: {'R' * 200}",
        f"{i1}\t{long_src}",
    ]
    ws_on.close()

    # CLI turns use_reference off again, and rejects invalid arguments
    cli_mod.main(["set-option", gid, "use_reference", "off"])
    reloaded_off = Config()
    assert reloaded_off.game(gid)["use_reference"] is False

    sent.clear()
    ws_off = Workspace(reloaded_off, gid)
    ws_off.translate("hub", Selection({TRANSLATED}), log=lambda *_: None, length_rule=None)
    assert "# Reference" not in sent[-1]
    ws_off.close()

    for bad_argv in (
        ["set-option", "unknown_game", "use_reference", "on"],
        ["set-option", gid, "unknown_option", "on"],
        ["set-option", gid, "use_reference", "maybe"],
    ):
        with pytest.raises(SystemExit):
            cli_mod.main(bad_argv)


def test_settings_dialog_use_reference_checkbox_visibility_and_round_trip(qtbot, isolated_env, monkeypatch):
    import lokingual.gui.settings_dialog as sd

    g_nohook = isolated_env / "NoHook"
    g_unscanned = isolated_env / "UnscannedMulti"
    g_with_ref = isolated_env / "WithRefMulti"
    g_no_ref = isolated_env / "NoRefMulti"
    for d in (g_nohook, g_unscanned, g_with_ref, g_no_ref):
        d.mkdir()

    plugins = {
        "nohook": NoHookPlugin([TextUnit("main", "dlg", "k0", "Hello")]),
        "hookmulti": HookMultiPlugin({
            str(g_unscanned): ("Russian", [TextUnit("main", "dlg", "k0", "Привет")]),
            str(g_with_ref): ("Russian", [TextUnit("main", "dlg", "k0", "Да", extra={"reference": {"English": "Yes"}})]),
            str(g_no_ref): ("Russian", [TextUnit("main", "dlg", "k0", "Нет")]),
        }),
    }
    monkeypatch.setattr(ws_mod, "load_plugins", lambda: plugins)
    monkeypatch.setattr(sd, "load_plugins", lambda: plugins)

    cfg = Config()
    cfg.game("nohook")["added"] = True
    cfg.game("nohook")["game_path"] = str(g_nohook)
    gid_unscanned = cfg.add_game_instance(plugins["hookmulti"], plugins["hookmulti"].probe(str(g_unscanned)))
    gid_with_ref = cfg.add_game_instance(plugins["hookmulti"], plugins["hookmulti"].probe(str(g_with_ref)))
    gid_no_ref = cfg.add_game_instance(plugins["hookmulti"], plugins["hookmulti"].probe(str(g_no_ref)))
    cfg.save()

    # Scan with_ref, no_ref, and nohook; leave gid_unscanned without a scan
    for g in ("nohook", gid_with_ref, gid_no_ref):
        w = Workspace(cfg, g)
        w.scan()
        w.close()

    dlg = sd.SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    checks = dlg.games_tab.reference_checks
    # Shown for every game of a multi-instance plugin (RPG Maker: SRD translations), never for a
    # single-instance one; no scan.json is read for it (RimWorld's is ~80 MB)
    assert set(checks) == {gid_unscanned, gid_with_ref, gid_no_ref}

    chk = checks[gid_with_ref]
    assert chk.text() == "Send the game's own translation as a hint"
    assert chk.toolTip() == (
        "The model gets the existing translation (e.g. English) of each text as context. "
        "It can help with ambiguous texts, but such translations are sometimes poor – "
        "the model is told to translate from the original."
    )
    assert chk.isChecked() is False

    # Turn on and accept -> saved to config
    chk.setChecked(True)
    assert dlg.accept()
    saved_on = Config()
    assert saved_on.game(gid_with_ref)["use_reference"] is True
    assert "use_reference" not in saved_on.game(gid_unscanned)

    # Reopen -> pre-checked; Cancel discards unchecking
    dlg_cancel = sd.SettingsDialog(saved_on)
    qtbot.addWidget(dlg_cancel)
    assert dlg_cancel.games_tab.reference_checks[gid_with_ref].isChecked() is True
    dlg_cancel.games_tab.reference_checks[gid_with_ref].setChecked(False)
    dlg_cancel.reject()
    assert Config().game(gid_with_ref)["use_reference"] is True

    # Reopen -> uncheck and accept -> persisted False
    dlg_off = sd.SettingsDialog(Config())
    qtbot.addWidget(dlg_off)
    dlg_off.games_tab.reference_checks[gid_with_ref].setChecked(False)
    assert dlg_off.accept()
    assert Config().game(gid_with_ref)["use_reference"] is False

    dlg_verify = sd.SettingsDialog(Config())
    qtbot.addWidget(dlg_verify)
    assert dlg_verify.games_tab.reference_checks[gid_with_ref].isChecked() is False


def test_context_lines_without_letters_are_dropped():
    from types import SimpleNamespace as N
    from lokingual.core.translator import unit_contexts
    units = [N(source="Прямо!", extra={"context": "..."}, translatable=True),
             N(source="Прямо!", extra={"context": "Ноэми: «Надо вспомнить путь куда идти...»"}, translatable=True)]
    assert unit_contexts(units) == {"Прямо!": ["Ноэми: «Надо вспомнить путь куда идти...»"]}


def test_short_text_answered_with_its_context_is_failed(tmp_path):
    """Dilmur: "Никаких." came back as the translation of its context (the long line before it)."""
    from lokingual.core.memory import FAILED, TranslationMemory
    from lokingual.core.translator import apply_response, make_batches
    m = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    ctx = {"Никаких.": ["Фал: Поддельные ID — редкая вещь, ведь требуют меток из реестра."]}
    (b,) = make_batches(["Никаких.", "Да."], 2000, contexts=ctx)
    i0, i1 = b.items[0][0], b.items[1][0]
    payload = b.payload()
    assert f"# Before ID {i0} (context only, do not translate): «Фал:" in payload
    ok, ref, bad = apply_response(
        b,
        f"{i0}\tGefälschte IDs sind selten, denn sie brauchen Marker aus dem Register.\n{i1}\tJa.",
        m,
        "m",
    )
    assert (ok, bad) == (1, 1) and m.get("Никаких.")["status"] == FAILED
    assert "context line was translated" in m.get("Никаких.")["fail_reason"]


def test_shifted_answer_lines_fail_the_whole_batch(tmp_path):
    """Dilmur: translations stood one ID off ("Никаких." got the {fi} line's translation)."""
    from lokingual.core.memory import FAILED, TranslationMemory
    from lokingual.core.translator import REASON_SHIFTED, apply_response, make_batches
    m = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    srcs = ["Да.", "{fi}«Поддельные ID — редкая вещь.»", "Никаких.", "Пока."]
    (b,) = make_batches(srcs, 2000)
    ids = [i for i, *_ in b.items]
    ans = ["Ja.", "Sicher nicht.", "{fi}«Gefälschte IDs sind selten.»", "Tschüss."]
    ok, ref, bad = apply_response(b, "\n".join(f"{i}\t{a}" for i, a in zip(ids, ans)), m, "m")
    assert (ok, bad) == (0, 4)
    assert all(m.get(s)["fail_reason"] == REASON_SHIFTED for s in srcs)


def test_aligned_answer_with_one_bad_line_is_not_shifted(tmp_path):
    from lokingual.core.memory import TranslationMemory
    from lokingual.core.translator import apply_response, make_batches
    m = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    srcs = ["Да.", "«{fi}Нет.»", "Пока."]
    (b,) = make_batches(srcs, 2000)
    ids = [i for i, *_ in b.items]
    ok, ref, bad = apply_response(b, "\n".join(f"{i}\t{a}" for i, a in zip(ids, ["Ja.", "«Nein.»", "Tschüss."])), m, "m")
    assert (ok, bad) == (2, 1)


def test_one_dropped_code_next_to_a_similar_line_is_not_a_shift(tmp_path):
    from lokingual.core.memory import TranslationMemory
    from lokingual.core.translator import apply_response, make_batches
    m = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    srcs = ["{fi}«Старик кончает.»", "{fi}«Игрушка — бомба.»", "Ах…"]
    (b,) = make_batches(srcs, 2000)
    ids = [i for i, *_ in b.items]
    ans = ["«Der Alte kommt.»", "{fi}«Das Spielzeug ist der Hammer.»", "Ah…"]
    assert apply_response(b, "\n".join(f"{i}\t{a}" for i, a in zip(ids, ans)), m, "m") == (3, 0, 0)
    assert m.translation("{fi}«Старик кончает.»") == "{fi}«Der Alte kommt.»"

    m2 = TranslationMemory(str(tmp_path / "m2.sqlite"), "de")
    srcs_mid = ["«Старик {fi}кончает.»", "«Игрушка — {fi}бомба.»", "Ах…"]
    (b2,) = make_batches(srcs_mid, 2000)
    ids2 = [i for i, *_ in b2.items]
    ans2 = ["«Der Alte kommt.»", "«Das Spielzeug ist der {fi}Hammer.»", "Ah…"]
    assert apply_response(b2, "\n".join(f"{i}\t{a}" for i, a in zip(ids2, ans2)), m2, "m") == (2, 0, 1)
