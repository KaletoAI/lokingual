"""Model tracking, generic (re)translation selection, backfill and the CLI on top of it."""
import os

import pytest

from lokingual.core.llm import OpenAICompatible, Usage
from lokingual.core.memory import (FAILED, OPEN, REFUSED, REVIEWED, STALE, TODO, TRANSLATED, Selection,
                                   TranslationMemory)
from lokingual.core.translator import translate
from lokingual.core.units import TextUnit


def _units(*texts):
    return [TextUnit("mod", "keyed", f"K{i}", t) for i, t in enumerate(texts)]


@pytest.fixture
def mem(tmp_path):
    return TranslationMemory(str(tmp_path / "m.json"), "de")


# ------------------------------------------------------------------ memory
def test_set_records_model_and_provider(mem):
    mem.set("Hi", "Hallo", TRANSLATED, "m1", "hub")
    e = mem.get("Hi")
    assert (e["model"], e["provider"], e["status"]) == ("m1", "hub", TRANSLATED)
    mem.review("Hi", "Servus")
    e = mem.get("Hi")
    assert (e["model"], e["provider"]) == ("human", "")
    assert e["previous"] == {"dst": "Hallo", "status": TRANSLATED, "model": "m1", "provider": "hub"}


def test_retranslation_keeps_old_on_refusal_and_failure(mem):
    mem.set("Hi", "Hallo", TRANSLATED, "m1", "p1")
    mem.set("Hi", "I'm sorry", REFUSED, "m2", "p2")
    e = mem.get("Hi")
    assert e["status"] == TRANSLATED and e["dst"] == "Hallo" and e["model"] == "m1" and e["provider"] == "p1"
    assert e["refused_by"] == ["m2"] and e["last_output"] == "I'm sorry"
    mem.set("Hi", "junk", FAILED, "m3", "p3")
    assert mem.get("Hi")["status"] == TRANSLATED and mem.translation("Hi") == "Hallo"
    mem.set("Hi", "Guten Tag", TRANSLATED, "m3", "p3")
    e = mem.get("Hi")
    assert e["dst"] == "Guten Tag" and e["model"] == "m3"
    assert e["previous"] == {"dst": "Hallo", "status": TRANSLATED, "model": "m1", "provider": "p1"}


def test_reviewed_only_replaced_with_opt_in(mem):
    mem.review("Hi", "Servus")
    mem.set("Hi", "Hallo", TRANSLATED, "m1")
    assert mem.translation("Hi") == "Servus"
    mem.set("Hi", "I'm sorry", REFUSED, "m1", overwrite_reviewed=True)
    assert mem.status("Hi") == REVIEWED and mem.translation("Hi") == "Servus"
    assert mem.get("Hi")["refused_by"] == ["m1"]
    mem.set("Hi", "Hallo", TRANSLATED, "m2", "p", overwrite_reviewed=True)
    e = mem.get("Hi")
    assert e["status"] == TRANSLATED and e["dst"] == "Hallo" and e["previous"]["status"] == REVIEWED


def test_first_refusal_without_translation_is_refused(mem):
    mem.set("Hi", "I'm sorry", REFUSED, "m1", "p1")
    e = mem.get("Hi")
    assert e["status"] == REFUSED and "dst" not in e and "model" not in e
    assert (e["attempt_model"], e["attempt_provider"]) == ("m1", "p1")


def _populated(mem):
    units = _units("open one", "failed one", "stale one", "refused by a", "by a", "by b", "legacy one",
                   "reviewed one", "refused by b")
    mem.set("failed one", None, FAILED, "a")
    mem.entries["x"] = {"src": "stale one", "status": STALE, "suggestion": "alt"}
    from lokingual.core.units import text_hash
    mem.entries[text_hash("stale one")] = mem.entries.pop("x")
    mem.set("refused by a", "no", REFUSED, "a")
    mem.set("refused by b", "no", REFUSED, "b")
    mem.set("by a", "A", TRANSLATED, "a")
    mem.set("by b", "B", TRANSLATED, "b")
    mem.import_pairs({"legacy one": "L"})
    mem.review("reviewed one", "R")
    return units


def test_default_selection_is_todo(mem):
    units = _populated(mem)
    assert Selection().statuses == set(TODO)
    assert mem.select(units, None, "a") == ["open one", "failed one", "stale one", "refused by b"]
    assert mem.select(units, Selection(), "c") == ["open one", "failed one", "stale one", "refused by a",
                                                   "refused by b"]
    assert mem.pending(units, "a") == mem.select(units, None, "a")


def test_select_by_model(mem):
    units = _populated(mem)
    sel = Selection({TRANSLATED}, {"a"})
    assert mem.select(units, sel, "c") == ["by a"]
    assert mem.select(units, Selection({TRANSLATED}, {"legacy"}), "c") == ["legacy one"]
    assert mem.select(units, Selection({TRANSLATED}, {""}), "c") == ["legacy one"]
    assert mem.select(units, Selection({TRANSLATED}), "c") == ["by a", "by b", "legacy one"]
    # model filter does not touch open entries
    assert mem.select(units, Selection({OPEN, TRANSLATED}, {"b"}), "c") == ["open one", "by b"]


def test_select_reviewed_needs_opt_in(mem):
    units = _populated(mem)
    assert mem.select(units, Selection({REVIEWED}), "c") == []
    assert mem.select(units, Selection({REVIEWED}, include_reviewed=True), "c") == ["reviewed one"]
    assert mem.select(units, Selection({REVIEWED}, {"a"}, include_reviewed=True), "c") == []
    assert mem.select(units, Selection({REVIEWED}, {"human"}, include_reviewed=True), "c") == ["reviewed one"]


def test_select_never_resends_to_refusing_model(mem):
    units = _populated(mem)
    mem.set("by a", "no", REFUSED, "b")                      # kept old, refused_by b
    assert mem.select(units, Selection({TRANSLATED}, {"a"}), "b") == []
    assert mem.select(units, Selection({TRANSLATED}, {"a"}), "c") == ["by a"]


def test_select_texts_and_retry(mem):
    units = _populated(mem)
    sel = Selection.retry(["by a", "refused by a", "reviewed one"])
    assert mem.select(units, sel, "c") == ["refused by a", "by a"]
    sel = Selection.retry(["reviewed one"], include_reviewed=True)
    assert mem.select(units, sel, "c") == ["reviewed one"]


def test_untranslatable_never_selected(mem):
    units = [TextUnit("mod", "keyed", "K", "x", translatable=False)]
    assert mem.select(units, Selection(set(TODO) | {TRANSLATED}), "m") == []


def test_models_counter_and_backfill(mem):
    units = _populated(mem)
    mem.set("old", "Alt", TRANSLATED)                                  # no model at all
    c = mem.models()
    assert c == {"a": 1, "b": 1, "legacy": 1, "": 1, "human": 1}
    assert mem.models(units[:5]) == {"a": 1}
    assert mem.backfill_candidates() == 2
    with pytest.raises(ValueError):
        mem.backfill_model("")
    assert mem.backfill_model("m-now", "hub") == 2
    e = mem.get("legacy one")
    assert (e["model"], e["provider"], e["backfilled"]) == ("m-now", "hub", True)
    assert mem.get("reviewed one")["model"] == "human" and "backfilled" not in mem.get("reviewed one")
    assert mem.backfill_model("m-now", "hub") == 0
    mem.set("legacy one", "Neu", TRANSLATED, "z")
    assert "backfilled" not in mem.get("legacy one")


def test_model_survives_save_and_reload(mem):
    mem.set("Hi", "Hallo", TRANSLATED, "m1", "p1")
    mem.save()
    again = TranslationMemory(mem.path, "de")
    assert again.get("Hi")["model"] == "m1" and again.get("Hi")["provider"] == "p1"


# ------------------------------------------------- two processes, one file
def _two(mem):
    """Two TranslationMemory objects (e.g. CLI and GUI) on the same file, both loaded now."""
    mem.save()
    return TranslationMemory(mem.path, "de"), TranslationMemory(mem.path, "de")


def _later():
    import time
    time.sleep(0.002)


def test_review_on_disk_survives_later_refusal_bookkeeping(mem):
    mem.set("Hi", "Hallo", TRANSLATED, "m1", "p1")
    a, b = _two(mem)
    b.review("Hi", "Servus")
    b.save()
    _later()
    a.set("Hi", "I'm sorry", REFUSED, "m2", "p2")         # old in-memory view: entry is "translated"
    a.save()
    e = TranslationMemory(mem.path, "de").get("Hi")
    assert e["status"] == REVIEWED and e["dst"] == "Servus"


def test_review_on_disk_survives_backfill_of_outdated_view(mem):
    mem.set("Hi", "Hallo", TRANSLATED)                       # no model recorded
    a, b = _two(mem)
    b.review("Hi", "Servus")
    b.save()
    _later()
    assert a.backfill_model("mX", "hub") == 1
    a.save()
    e = TranslationMemory(mem.path, "de").get("Hi")
    assert e["status"] == REVIEWED and e["dst"] == "Servus" and "backfilled" not in e


def test_review_on_disk_survives_retranslation_of_outdated_view(mem):
    mem.set("Hi", "Hallo", TRANSLATED, "m1")
    a, b = _two(mem)
    b.review("Hi", "Servus")
    b.save()
    _later()
    a.set("Hi", "Guten Tag", TRANSLATED, "m2", "p2")          # requirement E: re-translating "translated"
    a.save()
    e = TranslationMemory(mem.path, "de").get("Hi")
    assert e["status"] == REVIEWED and e["dst"] == "Servus" and e["previous"]["dst"] == "Hallo"


def test_backfill_never_beats_a_newer_translation_on_disk(mem):
    mem.set("Hi", "Hallo", TRANSLATED)
    a, b = _two(mem)
    b.set("Hi", "Guten Tag", TRANSLATED, "m2", "p2")
    b.save()
    _later()
    a.backfill_model("mX")
    a.save()
    e = TranslationMemory(mem.path, "de").get("Hi")
    assert (e["dst"], e["model"]) == ("Guten Tag", "m2") and "backfilled" not in e


def test_backfill_persists_when_other_process_saves_old_view(mem):
    mem.set("Hi", "Hallo", TRANSLATED)
    mem.set("Other", "Anders", TRANSLATED, "m1")
    a, b = _two(mem)
    _later()
    a.backfill_model("mX")
    a.save()
    _later()
    b.set("Other", "Noch anders", TRANSLATED, "m2")
    b.save()
    e = TranslationMemory(mem.path, "de").get("Hi")
    assert e["model"] == "mX" and e["backfilled"]


def test_deliberate_overwrite_of_review_wins_merge(mem):
    mem.review("Hi", "Servus")
    a, b = _two(mem)
    b.set("Other", "x", TRANSLATED, "m")                     # b saves something unrelated
    b.save()
    _later()
    a.set("Hi", "Hallo", TRANSLATED, "m2", overwrite_reviewed=True)
    a.save()
    assert TranslationMemory(mem.path, "de").get("Hi")["dst"] == "Hallo"
    # ... but a review made later elsewhere is not lost to it
    mem2 = TranslationMemory(mem.path, "de")
    mem2.review("Hi", "Servus2")
    mem2.save()
    _later()
    a.set("Hi", "Hallo3", TRANSLATED, "m3", overwrite_reviewed=True)   # a's view: translated (Hallo)
    a.save()
    assert TranslationMemory(mem.path, "de").get("Hi")["dst"] == "Servus2"


def test_reset_of_review_wins_merge(mem):
    mem.review("Hi", "Servus")
    a, b = _two(mem)
    b.set("Other", "x", TRANSLATED, "m")
    b.save()
    _later()
    a.reset("Hi")
    a.save()
    e = TranslationMemory(mem.path, "de").get("Hi")
    assert e["status"] == OPEN and e["suggestion"] == "Servus" and "model" not in e


def test_identical_retranslation_of_review_keeps_previous(mem):
    mem.review("Hi", "Servus")
    mem.set("Hi", "Servus", TRANSLATED, "m2", "p2", overwrite_reviewed=True)
    e = mem.get("Hi")
    assert e["status"] == TRANSLATED and e["previous"]["status"] == REVIEWED and e["previous"]["model"] == "human"


def test_refusal_of_untranslated_entry_does_not_claim_model(mem):
    mem.set("Hi", "I'm sorry", REFUSED, "m1", "p1")
    mem.set("Yo", None, FAILED, "m1", "p1")
    assert "model" not in mem.get("Hi") and "model" not in mem.get("Yo")
    assert mem.get("Yo")["attempt_model"] == "m1"
    assert mem.models() == {}


def test_selection_refused_by(mem):
    units = _units("A", "B", "C")
    mem.set("A", "no", REFUSED, "m1")
    mem.set("B", "Bee", TRANSLATED, "m0")
    mem.set("B", "no", REFUSED, "m1")                       # translated, refused by m1 on re-translation
    sel = Selection(set(TODO) | {TRANSLATED}, refused_by={"m1"})
    assert mem.select(units, sel, "m2") == ["A", "B"]
    assert mem.select(units, sel, "m1") == []
    assert mem.select(units, Selection(refused_by={"m9"}), "m2") == []


# -------------------------------------------------------------- translator
class Fake:
    def __init__(self, refuse=()):
        self.refuse, self.calls = set(refuse), []

    def chat(self, model, system, user):
        self.calls.append((model, user))
        out = []
        for line in user.splitlines():
            i, t = line.split("\t", 1)
            out.append(f"{i}\t" + ("I'm sorry, I can't translate this." if t in self.refuse else f"{model}:{t}"))
        return "\n".join(out), Usage(10, 10)


def test_translate_records_provider_and_refused_texts(mem):
    units = _units("Good morning", "Bad words here")
    st = translate(units, mem, Fake({"Bad words here"}), ["m1"], language="German", log=lambda *_: None,
                   provider_name="hub")
    assert st.ok == 1 and st.refused_texts == ["Bad words here"] and st.provider == "hub"
    assert mem.get("Good morning")["provider"] == "hub" and mem.get("Good morning")["model"] == "m1"
    # another provider translates exactly the refused strings
    fake = Fake()
    st2 = translate(units, mem, fake, ["m2"], language="German", log=lambda *_: None,
                    selection=Selection.retry(st.refused_texts), provider_name="other")
    assert st2.ok == 1 and len(fake.calls) == 1 and "Good morning" not in fake.calls[0][1]
    assert mem.get("Bad words here")["model"] == "m2" and mem.get("Bad words here")["refused_by"] == ["m1"]


def test_retranslate_model_keeps_old_on_refusal(mem):
    units = _units("Good morning", "Bad words here")
    translate(units, mem, Fake(), ["old"], language="German", log=lambda *_: None)
    st = translate(units, mem, Fake({"Bad words here"}), ["new"], language="German", log=lambda *_: None,
                   selection=Selection({TRANSLATED}, {"old"}))
    assert st.ok == 1 and st.refused == 1
    assert mem.translation("Good morning") == "new:Good morning"
    assert mem.get("Good morning")["previous"]["dst"] == "old:Good morning"
    e = mem.get("Bad words here")
    assert e["status"] == TRANSLATED and e["dst"] == "old:Bad words here" and e["refused_by"] == ["new"]


def test_retranslate_reviewed_requires_flag(mem):
    units = _units("Good morning")
    mem.review("Good morning", "Moin")
    fake = Fake()
    translate(units, mem, fake, ["m"], language="German", log=lambda *_: None, selection=Selection({REVIEWED}))
    assert fake.calls == [] and mem.translation("Good morning") == "Moin"
    translate(units, mem, fake, ["m"], language="German", log=lambda *_: None,
              selection=Selection({REVIEWED}, include_reviewed=True))
    assert mem.translation("Good morning") == "m:Good morning" and mem.status("Good morning") == TRANSLATED


# --------------------------------------------------------------- workspace
@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated config/data/keyring and a fake RimWorld install."""
    from gui.conftest import _make_game
    import lokingual.core.secrets as sec
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    store = {"hub": "sk"}
    monkeypatch.setattr(sec, "set_key", lambda p, k: store.__setitem__(p, k))
    monkeypatch.setattr(sec, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(sec, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(sec, "delete_key", lambda p: store.pop(p, None))
    from lokingual.core.config import Config
    c = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    c.game("rimworld")["added"] = True
    c.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    c.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    c.set_provider("hub", "http://fake.invalid/v1", "fake-model", {"in": 1, "out": 2})
    c.set_provider("strict", "http://fake.invalid/v1", "refuser")
    c.set_provider("empty", "http://fake.invalid/v1", "")
    c.save()
    calls = []

    def chat(self, model, system, user):
        calls.append((model, self.api_key))
        if model == "refuser":
            return "I'm sorry, I can't help with that.", Usage(5, 5)
        return "\n".join(
            f"{i}\tDE {t}" for i, *_, t in (l.split("\t") for l in user.splitlines() if not l.startswith("#"))
        ), Usage(10, 12)
    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    return c, calls, store


@pytest.fixture
def ws(env):
    from lokingual.core.workspace import Workspace
    w = Workspace(env[0], "rimworld")
    w.scan()
    return w


def test_workspace_translate_one_provider(ws, env):
    _, calls, _ = env
    n, tokens = ws.total_todo()
    assert n > 0 and tokens > 0
    st = ws.translate("strict", log=lambda *_: None)
    assert st.refused == n and len(st.refused_texts) == n and {m for m, _ in calls} == {"refuser"}
    assert ws.estimate(None, "strict") == (0, 0)                      # never resent to the refuser
    assert ws.estimate(None, "hub")[0] == n
    assert ws.estimate(Selection.retry(st.refused_texts), "hub")[0] == n
    calls.clear()
    st = ws.translate("hub", Selection.retry(st.refused_texts), log=lambda *_: None)
    assert st.ok == n and calls[0] == ("fake-model", "sk")
    assert ws.models() == {"fake-model": n}
    rows = ws.strings()
    assert rows[0]["model"] == "fake-model" and rows[0]["provider"] == "hub" and rows[0]["refused_by"] == ["refuser"]


def test_workspace_retranslate_selection_and_packages(ws, env):
    ws.translate(None, log=lambda *_: None)                          # default provider = hub
    assert ws.total_todo() == (0, 0)
    sel = Selection({TRANSLATED}, {"fake-model"}, ["Alpha Mod"])
    n, _ = ws.estimate(sel)
    assert 0 < n < sum(ws.models().values())
    assert ws.total_todo(sel)[0] == n and ws.total_todo(selection=sel)[0] == n
    st = ws.translate("strict", sel, log=lambda *_: None)
    assert st.refused == n
    assert all(r["status"] == TRANSLATED and r["translation"].startswith("DE ") for r in ws.strings())


def test_workspace_translate_reviewed_dropped_without_opt_in(ws, env):
    ws.translate("hub", log=lambda *_: None)
    src = ws.strings()[0]["source"]
    ws.memory.review(src, "Mine")
    _, calls, _ = env
    calls.clear()
    ws.translate("hub", Selection({REVIEWED}), log=lambda *_: None)
    assert calls == [] and ws.memory.translation(src) == "Mine"


def test_workspace_provider_errors(ws):
    from lokingual.core.workspace import WorkspaceError
    with pytest.raises(WorkspaceError, match="no model"):
        ws.translate("empty", log=lambda *_: None)
    with pytest.raises(WorkspaceError, match="Unknown provider"):
        ws.translate("nope", log=lambda *_: None)
    with pytest.raises(TypeError):
        ws.translate("hub", ["fake-model"])
    st = ws.translate(["other-model"], packages=["Alpha Mod"], log=lambda *_: None)   # deprecated form
    assert st.ok and set(ws.models(["Alpha Mod"])) == {"other-model"}
    info = ws.provider_info("hub")
    assert (info.model, info.price_in, info.price_out) == ("fake-model", 1.0, 2.0)
    assert info.cost(1_000_000, 500_000) == 2.0 and ws.provider_info("strict").cost(1, 1) is None


def test_workspace_backfill(ws):
    srcs = [r["source"] for r in ws.strings()]
    ws.memory.import_pairs({srcs[0]: "Alt", srcs[1]: "Alt2"})
    ws.memory.review(srcs[2], "R")
    assert ws.backfill_count() == 2
    assert ws.backfill_model("hub") == 2
    from lokingual.core.workspace import Workspace
    again = Workspace(ws.cfg, "rimworld")
    assert again.memory.get(srcs[0])["model"] == "fake-model" and again.backfill_count() == 0
    assert again.memory.get(srcs[2])["model"] == "human"


# --------------------------------------------------------------------- CLI
def _cli(args, monkeypatch, answer=None):
    from lokingual import cli
    if answer is not None:
        monkeypatch.setattr("builtins.input", lambda *_: answer)
    cli.main(args)


def test_cli_translate_and_retranslate(ws, env, monkeypatch, capsys):
    _cli(["translate", "rimworld", "--provider", "strict"], monkeypatch)
    out = capsys.readouterr().out
    assert "strings were refused by strict" in out and "--provider OTHER --refused-by strict" in out
    _cli(["translate", "rimworld", "--model", "fake-model"], monkeypatch)
    assert "0 refused" in capsys.readouterr().out
    _cli(["translate", "rimworld", "--provider", "hub", "--status", "translated",
          "--model-filter", "fake-model", "--mods", "Alpha Mod", "--max", "1"], monkeypatch)
    assert "translated, 0 refused" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="include-reviewed"):
        _cli(["translate", "rimworld", "--status", "reviewed"], monkeypatch)
    with pytest.raises(SystemExit, match="Unknown status"):
        _cli(["translate", "rimworld", "--status", "bogus"], monkeypatch)
    with pytest.raises(SystemExit, match="no longer supported"):
        _cli(["translate", "rimworld", "--fallback", "x"], monkeypatch)
    with pytest.raises(SystemExit, match="No provider uses"):
        _cli(["translate", "rimworld", "--model", "nope"], monkeypatch)


def test_cli_backfill_asks(ws, monkeypatch, capsys):
    src = ws.strings()[0]["source"]
    ws.memory.import_pairs({src: "Alt"})
    ws.memory.save()
    _cli(["backfill-model", "rimworld", "--provider", "hub"], monkeypatch, answer="n")
    out = capsys.readouterr().out
    assert "1 translated strings" in out and "Nothing changed" in out
    _cli(["backfill-model", "rimworld", "--provider", "hub"], monkeypatch, answer="y")
    assert "Updated 1 strings" in capsys.readouterr().out
    _cli(["backfill-model", "rimworld"], monkeypatch)
    assert "No translated strings" in capsys.readouterr().out


def test_cli_provider_commands(env, monkeypatch, capsys):
    cfg, _, store = env
    from lokingual.core.config import Config
    _cli(["provider", "add", "new", "https://n.invalid/v1", "--model", "a/b", "--price-in", "1",
          "--price-out", "3"], monkeypatch)
    _cli(["provider", "duplicate", "hub", "--model", "openai/gpt-4o"], monkeypatch)
    c = Config(cfg.path)
    assert c.provider("new") == {"url": "https://n.invalid/v1", "model": "a/b", "price": {"in": 1.0, "out": 3.0}}
    assert c.provider("hub · gpt-4o")["model"] == "openai/gpt-4o" and store["hub · gpt-4o"] == "sk"
    _cli(["provider", "duplicate", "hub", "mine", "--model", "x"], monkeypatch)
    _cli(["provider", "list"], monkeypatch)
    out = capsys.readouterr().out
    assert "mine" in out and "openai/gpt-4o" in out and "$1/$3 per 1M" in out
    with pytest.raises(SystemExit, match="already exists"):
        _cli(["provider", "add", "new", "u", "--model", "m"], monkeypatch)


def test_cli_deploy_alias(ws, env, monkeypatch, capsys):
    _cli(["translate", "rimworld", "--deploy"], monkeypatch)
    out = capsys.readouterr().out
    assert "Wrote" in out
    _cli(["deploy", "rimworld"], monkeypatch)
    assert "Wrote" in capsys.readouterr().out
    assert os.path.isdir(env[0].game("rimworld")["game_path"])


def test_cli_model_filter_empty_means_unknown_model(ws, env, monkeypatch, capsys):
    _, calls, _ = env
    srcs = [r["source"] for r in ws.strings()]
    ws.memory.import_pairs({srcs[0]: "Alt"})                    # model "legacy"
    ws.memory.set(srcs[1], "Neu", TRANSLATED, "goodm")
    ws.memory.set(srcs[2], "Ohne", TRANSLATED)                  # model ""
    ws.memory.save()
    calls.clear()
    _cli(["translate", "rimworld", "--provider", "hub", "--status", "translated", "--model-filter", ""],
         monkeypatch)
    assert "2 translated" in capsys.readouterr().out and len(calls) == 1
    from lokingual.core.workspace import Workspace
    again = Workspace(ws.cfg, "rimworld").memory
    assert again.translation(srcs[1]) == "Neu" and again.translation(srcs[0]).startswith("DE ")


def test_cli_model_filter_without_status_means_translated(ws, env, monkeypatch, capsys):
    ws.translate("hub", log=lambda *_: None)
    _, calls, _ = env
    calls.clear()
    _cli(["translate", "rimworld", "--provider", "hub", "--model-filter", "fake-model", "--max", "1"],
         monkeypatch)
    captured = capsys.readouterr()
    assert "--status translated" in captured.err and calls
    _cli(["translate", "rimworld", "--provider", "hub", "--status", "open", "--model-filter", "x"], monkeypatch)
    assert "only applies to translated" in capsys.readouterr().err


def test_cli_retry_hint_retranslates_exactly_the_refused(ws, env, monkeypatch, capsys):
    import shlex
    ws.translate("hub", log=lambda *_: None)
    total = sum(ws.models().values())
    _cli(["translate", "rimworld", "--provider", "strict", "--status", "translated", "--mods", "Alpha Mod"],
         monkeypatch)
    out = capsys.readouterr().out
    hint = next(l for l in out.splitlines() if "refused by strict" in l).split(": ", 1)[1]
    args = shlex.split(hint.replace("OTHER", "hub"))[1:]
    assert args[:6] == ["translate", "rimworld", "--provider", "hub", "--refused-by", "strict"]
    assert "--status" in args and "Alpha Mod" in args
    _, calls, _ = env
    calls.clear()
    _cli(args, monkeypatch)
    n_alpha = sum(Workspace_models(ws, ["Alpha Mod"]).values())
    assert f"Done: {n_alpha} translated" in capsys.readouterr().out and n_alpha < total


def Workspace_models(ws, packages):
    from lokingual.core.workspace import Workspace
    return Workspace(ws.cfg, "rimworld").models(packages)


def test_selection_from_args_refused_by_beats_model_filter_and_requires_model(env, capsys):
    from lokingual import cli
    from lokingual.core.workspace import WorkspaceError
    cfg, _, _ = env
    p = cli.build_parser()

    # --model-filter + --refused-by without --status: refused_by wins, no misleading note
    args = p.parse_args(["translate", "rimworld", "--model-filter", "fake-model", "--refused-by", "strict"])
    sel = cli.selection_from_args(args, cfg)
    assert sel.statuses == (set(TODO) | {TRANSLATED})
    assert sel.models == {"fake-model"} and sel.refused_by == {"refuser"}
    assert capsys.readouterr().err == ""

    # --refused-by naming a provider without a model raises WorkspaceError
    bad_args = p.parse_args(["translate", "rimworld", "--refused-by", "empty"])
    with pytest.raises(WorkspaceError, match="has no model"):
        cli.selection_from_args(bad_args, cfg)

    # _retry_hint carries --model-filter (including empty string)
    hint = cli._retry_hint(args, "strict")
    assert "--model-filter fake-model" in hint
    empty_mf = p.parse_args(["translate", "rimworld", "--model-filter", ""])
    assert "--model-filter ''" in cli._retry_hint(empty_mf, "strict")


def test_cli_key_provider_list_import_legacy_and_corrupt_config(ws, env, tmp_path, monkeypatch, capsys):
    import getpass
    import json
    from lokingual.core.errors import LokingualError
    from lokingual.core.workspace import WorkspaceError
    assert issubclass(WorkspaceError, LokingualError)

    cfg, _, store = env
    monkeypatch.setattr(getpass, "getpass", lambda *_: "sk-new-secret")

    # key set rejects unknown provider before prompting
    with pytest.raises(SystemExit, match="Unknown provider 'ghost'"):
        _cli(["key", "set", "ghost"], monkeypatch)

    # key set warns on stderr when LOKINGUAL_KEY_<NAME> overrides the keyring
    monkeypatch.setenv("LOKINGUAL_KEY_STRICT", "sk-env-strict")
    _cli(["key", "set", "strict"], monkeypatch)
    captured = capsys.readouterr()
    assert "LOKINGUAL_KEY_STRICT" in captured.err and "overrides" in captured.err
    assert store["strict"] == "sk-new-secret"

    # provider list shows env / keyring / no
    _cli(["provider", "list"], monkeypatch)
    lines = {line.split()[0 if not line.startswith("*") else 1]: line
             for line in capsys.readouterr().out.splitlines()}
    assert "key: keyring" in lines["hub"]
    assert "key: env" in lines["strict"]
    assert "key: no" in lines["empty"]

    # cmd_import_legacy wraps missing file, bad JSON, non-object JSON, and exchange files into WorkspaceError
    with pytest.raises(SystemExit, match="Cannot read"):
        _cli(["import-legacy", "rimworld", str(tmp_path / "missing.json")], monkeypatch)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    with pytest.raises(SystemExit, match="not valid JSON"):
        _cli(["import-legacy", "rimworld", str(bad_json)], monkeypatch)

    arr_json = tmp_path / "arr.json"
    arr_json.write_text('["not", "an", "object"]', encoding="utf-8")
    with pytest.raises(SystemExit, match="expected a JSON object"):
        _cli(["import-legacy", "rimworld", str(arr_json)], monkeypatch)

    exch_json = tmp_path / "mod.de.lokingual.json"
    exch_json.write_text(json.dumps({"format": "lokingual-translations", "version": 1, "entries": []}),
                         encoding="utf-8")
    with pytest.raises(SystemExit, match="exchange"):
        _cli(["import-legacy", "rimworld", str(exch_json)], monkeypatch)

    # cli.main catches LokingualError from corrupt config.json cleanly
    corrupt_cfg = tmp_path / "badcfg" / "lokingual" / "config.json"
    corrupt_cfg.parent.mkdir(parents=True)
    corrupt_cfg.write_text("not json", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "badcfg"))
    with pytest.raises(SystemExit, match="not valid JSON – fix or delete it"):
        _cli(["games"], monkeypatch)
