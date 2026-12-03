"""Reasoning probe, per-provider batch size, pawn-symbol placeholder rule + revalidation,
grammar building blocks (order + context) and review suggestions. No real network: a local
fake OpenAI-compatible server and monkeypatched chat calls only."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lokingual.core import reasoning
from lokingual.core.llm import AuthError, OpenAICompatible, Usage
from lokingual.core.masking import placeholders_ok
from lokingual.core.memory import FAILED, OPEN, REFUSED, STALE, TRANSLATED, Selection, TranslationMemory
from lokingual.core.rules import RuleIndex
from lokingual.core.translator import apply_response, make_batches, plan_batches, translate
from lokingual.core.units import TextUnit, rule_keyword, rule_refs

REAL_CHAT = OpenAICompatible.chat
SRC = "I froze. [RECIPIENT_nameDef] was just [staring], having [saw] me during my [masturbation]."
OUT = ("Ich erstarrte. [RECIPIENT_nameDef] war einfach [staring], nachdem [RECIPIENT_pronoun] mich "
       "während meiner [masturbation] [saw] hatte.")


# ------------------------------------------------------------ placeholders
def test_pawn_symbols_of_source_pawn_allowed():
    assert placeholders_ok(SRC, OUT)
    for extra in ("[RECIPIENT_objective]", "[RECIPIENT_possessive]", "[RECIPIENT_label]"):
        assert placeholders_ok("[RECIPIENT_nameDef] left.", f"[RECIPIENT_nameDef] ging, {extra}.")


def test_placeholder_rule_still_strict():
    assert not placeholders_ok(SRC, OUT.replace(" [saw]", ""))                   # missing
    assert not placeholders_ok(SRC, OUT + " [INITIATOR_pronoun]")                # other pawn
    assert not placeholders_ok(SRC, OUT + " [hug]")                              # unrelated keyword
    assert not placeholders_ok(SRC, OUT + " {0}")
    assert not placeholders_ok("Hi {0}", "Hallo")


def test_real_case_passes_apply_response(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    b = make_batches([SRC], 1000)[0]
    item_id, _, masked, _ = b.items[0]
    assert "[A_nameDef]" in masked
    wire = OUT.replace("RECIPIENT_", "A_")
    assert apply_response(b, f"{item_id}\t{wire}", mem, "m", "hub") == (1, 0, 0)
    assert mem.translation(SRC) == OUT


def test_revalidate_promotes_failed_last_output(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set(SRC, OUT, FAILED, "m1", "hub")                     # failed under the old rule
    mem.set("Hi {0}", "Hallo", FAILED, "m1", "hub")            # still broken
    mem.set("Bye", "I'm sorry, I can't.", REFUSED, "m1", "hub")
    from lokingual.core.translator import check_line
    n = mem.revalidate(lambda s, o: check_line(s, o) is None)
    assert n == 1
    e = mem.get(SRC)
    assert (e["status"], e["dst"], e["model"], e["provider"], e["revalidated"]) == \
        (TRANSLATED, OUT, "m1", "hub", True)
    assert mem.status("Hi {0}") == FAILED and mem.status("Bye") == REFUSED
    mem.set(SRC, "Neu [RECIPIENT_nameDef] [staring] [saw] [masturbation] ganz anders", TRANSLATED, "m2")
    assert "revalidated" not in mem.get(SRC)


def test_revalidate_skips_possibly_truncated(tmp_path):
    from lokingual.core.memory import LAST_OUTPUT_MAX, LEGACY_LAST_OUTPUT_CUT
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    long_src = "word " * 2000
    mem.set(long_src, "Wort " * 2000, FAILED, "m1")              # cut at LAST_OUTPUT_MAX (8000 chars)
    assert len(mem.get(long_src)["last_output"]) == LAST_OUTPUT_MAX
    assert mem.get(long_src)["last_output_cut"] is True
    # legacy memories without last_output_cut at 500 or 8000 chars are also skipped
    mem.set("legacy500", "x" * LEGACY_LAST_OUTPUT_CUT, FAILED, "m1")
    mem.set("legacy8000", "y" * LAST_OUTPUT_MAX, FAILED, "m1")
    assert "last_output_cut" not in mem.get("legacy500")
    assert "last_output_cut" not in mem.get("legacy8000")
    assert mem.revalidate(lambda s, o: True) == 0


def test_revalidate_promotes_1000_char_failed_output(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    long_src = "word " * 200
    long_out = "Wort " * 200                                     # 1000 chars: not truncated
    mem.set(long_src, long_out, FAILED, "m1")
    assert "last_output_cut" not in mem.get(long_src)
    assert mem.revalidate(lambda s, o: True) == 1
    assert mem.translation(long_src) == long_out


# ------------------------------------------------------------------ rules
def _rule(defname, prefix, text, translatable=True):
    return TextUnit("mod", "def", f"{defname}.rulesStrings.{prefix}", text, prefix, "rule",
                    {"type": "RulePackDef", "defName": defname}, translatable)


def _pack():
    return [
        _rule("R1", "r_logentry->", SRC),
        _rule("R1", "saw->", "seen"), _rule("R1", "saw(p=2)->", "spotted"),
        _rule("R1", "staring->", "staring blankly"),
        _rule("R1", "masturbation->", "[private]", translatable=False),
        _rule("R2", "saw->", "sawed"),                          # same keyword, other pack
        _rule("R2", "r_logentry->", "Someone [hug] me."),
        _rule("Shared", "hug->", "hugged"),                     # only defined in a shared pack
        TextUnit("mod", "keyed", "K1", "Plain text"),
    ]


def test_rule_helpers():
    assert rule_keyword("saw->") == "saw" and rule_keyword(" saw(p=2)(INITIATOR_age>3) -> ") == "saw"
    assert rule_keyword("") == "" and rule_keyword("no rule") == ""
    assert rule_refs(SRC) == ["RECIPIENT_nameDef", "staring", "saw", "masturbation"]
    assert _pack()[1].rule_keyword == "saw" and _pack()[1].def_key == ("RulePackDef", "R1")


def test_rule_index_values_and_context(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    idx = RuleIndex(_pack())
    assert idx.refs(SRC) == ["staring", "saw", "masturbation"]          # pawn symbols are no keywords
    assert idx.definers("saw", SRC) == ["seen", "spotted"]              # own pack only
    assert idx.definers("hug", "Someone [hug] me.") == ["hugged"]       # shared pack
    assert idx.values(SRC, mem) == {"staring": [("staring blankly", None)],
                                    "saw": [("seen", None), ("spotted", None)],
                                    "masturbation": [("[private]", "[private]")]}
    assert idx.context([SRC], mem) == ""                                # nothing translated yet
    mem.set("seen", "gesehen", TRANSLATED, "m")
    mem.set("spotted", "erblickt", TRANSLATED, "m")
    mem.set("staring blankly", "starrend", TRANSLATED, "m")
    assert idx.context([SRC], mem) == "[staring] = starrend; [saw] = gesehen / erblickt"
    assert len(idx.context([SRC], mem, max_chars=30)) <= 30
    many = [_rule("R9", f"k{i}->", f"value {i}") for i in range(12)]
    big = RuleIndex(many + [_rule("R9", "r->", " ".join(f"[k{i}]" for i in range(12)))])
    for i in range(12):
        mem.set(f"value {i}", f"Wert {i}", TRANSLATED, "m")
    assert big.context([" ".join(f"[k{i}]" for i in range(12))], mem).count("=") == 8


def test_plan_orders_blocks_first_and_defers_users(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    idx = RuleIndex(_pack())
    texts = ["Plain text", SRC, "seen", "spotted", "staring blankly", "Someone [hug] me.", "hugged"]
    levels = idx.plan(texts, mem)
    assert levels[0][:4] == ["seen", "spotted", "staring blankly", "hugged"]
    assert "Plain text" in levels[0]
    assert levels[1] == [SRC, "Someone [hug] me."]
    # already translated building blocks: nothing to defer
    for s in ("seen", "spotted", "staring blankly", "hugged"):
        mem.set(s, "x " + s, TRANSLATED, "m")
    assert len(idx.plan([SRC, "Someone [hug] me."], mem)) == 1
    # big budget: users still never share a batch with their blocks
    batches = plan_batches(texts, 100000, idx, TranslationMemory(str(tmp_path / "n.json"), "de"))
    assert len(batches) == 2 and SRC in batches[1].sources


class Recorder:
    def __init__(self, translate_fn=lambda s: "DE " + s):
        self.users, self.fn = [], translate_fn
        self.extra_body, self.prompt_suffix = {}, ""

    def chat(self, model, system, user):
        self.users.append(user)
        out = []
        for line in user.splitlines():
            if "\t" in line:
                i, t = line.split("\t", 1)
                out.append(f"{i}\t{self.fn(t)}")
        return "\n".join(out), Usage(10, 10)


def test_translate_sends_blocks_first_with_context(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    words = {"seen": "gesehen", "spotted": "erblickt", "staring blankly": "starrend"}
    rec = Recorder(lambda t: words.get(t) or t.replace("I froze.", "Ich erstarrte."))
    logs = []
    st = translate(_pack(), mem, rec, ["m"], language="German", log=logs.append)
    assert st.ok == 8 and st.failed == 0                       # context line is no item
    first, second = rec.users
    assert not first.startswith("#") and "1\tseen" not in second
    head, *items = second.splitlines()
    assert head.startswith("# ") and "[staring] = starrend" in head and "[saw] = gesehen / erblickt" in head
    assert all("\t" in i for i in items) and len(items) == 2
    assert any("2 batches" in l for l in logs)


def test_batch_log_relative_to_full_plan(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = [TextUnit("mod", "keyed", f"K{i}", f"text number {i}") for i in range(6)]
    logs, seen = [], []
    translate(units, mem, Recorder(), ["m"], language="German", token_budget=10, max_batches=2,
              log=logs.append, on_batch=lambda s, n, t, m: seen.append((n, t)))
    assert "running 2 of 6 batches (limit)" in logs[0]
    assert [l.strip().split(":")[0] for l in logs[1:]] == ["batch 1/6", "batch 2/6"]
    assert seen == [(1, 2), (2, 2)]                            # progress: batches of this run


# ------------------------------------------------------------- workspace
RULES = '''<Defs><RulePackDef><defName>R_story</defName><rulePack><rulesStrings>
  <li>r_logentry->I froze. [RECIPIENT_nameDef] was just [staring], having [saw] me.</li>
  <li>saw->seen</li><li>staring->staring blankly</li>
</rulesStrings></rulePack></RulePackDef></Defs>'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    from gui.conftest import _make_game
    import lokingual.core.secrets as sec
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    store = {"hub": "sk"}
    monkeypatch.setattr(sec, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(sec, "_keyring_key", lambda p: store.get(p, ""))
    from lokingual.core.config import Config
    game = _make_game(tmp_path)
    (game / "Mods" / "alpha" / "Defs" / "r.xml").write_text(RULES)
    c = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    c.game("rimworld")["added"] = True
    c.game("rimworld")["game_path"] = str(game)
    c.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    c.set_provider("hub", "http://fake.invalid/v1", "think-model", {"in": 1, "out": 2})
    c.save()
    sent = []

    def chat(self, model, system, user):
        sent.append((model, user, dict(self.extra_body), self.prompt_suffix))
        out = []
        for line in user.splitlines():
            if "\t" in line:
                i, *_, t = line.split("\t")
                out.append(f"{i}\tDE {t}")
        return "\n".join(out), Usage(10, 12)
    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    return c, sent


@pytest.fixture
def ws(env):
    from lokingual.core.workspace import Workspace
    w = Workspace(env[0], "rimworld")
    w.scan()
    return w


def test_workspace_batch_tokens_and_plan(ws, env):
    cfg, sent = env
    n, _ = ws.estimate(None, "hub")
    assert ws.batch_tokens_for("hub") == 2000
    texts, batches, avg, tokens = ws.batch_plan(None, "hub")
    assert texts == n and batches == 2 and tokens > 0                  # rule users deferred
    assert avg == round(n / 2, 1)
    ws.set_batch_tokens("hub", 5)
    assert cfg["providers"]["hub"]["batch_tokens"] == 5 and ws.provider_info("hub").batch_tokens == 5
    assert ws.batch_plan(None, "hub")[1] == n
    assert ws.batch_plan(None, "hub", batch_tokens=100000)[1] == 2     # run override wins
    ws.translate("hub", log=lambda *_: None)
    assert len(sent) == n
    sent.clear()
    ws.set_batch_tokens("hub", None)
    assert "batch_tokens" not in cfg["providers"]["hub"]
    assert ws.batch_plan(None, "hub") == (0, 0, 0.0, 0)


def test_workspace_rule_values_and_context(ws, env):
    _, sent = env
    src = "I froze. [RECIPIENT_nameDef] was just [staring], having [saw] me."
    assert ws.rule_values(src) == {"staring": [("staring blankly", None)], "saw": [("seen", None)]}
    ws.translate("hub", log=lambda *_: None)
    assert ws.rule_values(src) == {"staring": [("staring blankly", "DE staring blankly")],
                                   "saw": [("seen", "DE seen")]}
    last = sent[-1][1]
    assert last.splitlines()[0].startswith("# ") and "[saw] = DE seen" in last
    assert ws.memory.status(src) == TRANSLATED


def test_workspace_revalidates_on_open(ws, env):
    from lokingual.core.workspace import Workspace
    ws.memory.set(SRC, OUT, FAILED, "m1", "hub")
    ws.memory.save()
    again = Workspace(env[0], "rimworld")
    assert again.revalidated == 1 and again.memory.get(SRC)["revalidated"] is True
    assert TranslationMemory(again.memory.path, "de").status(SRC) == TRANSLATED    # saved


def test_strings_suggestion_source(ws):
    rows = {r["source"]: r for r in ws.strings()}
    a, b, c, d = list(rows)[:4]
    m = ws.memory
    m.set(a, "kaputt {9}", FAILED, "m1")
    m.set(b, "Hallo", TRANSLATED, "m1")
    m.set(b, "Servus", TRANSLATED, "m2")
    m.set(c, "Alt", TRANSLATED, "m1")
    m.reset(c)
    m.set(d, "I'm sorry, I can't help.", REFUSED, "m1")
    rows = {r["source"]: r for r in ws.strings()}
    assert (rows[a]["suggestion_source"], rows[a]["suggestion_text"]) == ("last_output", "kaputt {9}")
    assert (rows[b]["suggestion_source"], rows[b]["suggestion_text"]) == ("previous", "Hallo")
    assert (rows[c]["suggestion_source"], rows[c]["suggestion_text"]) == ("previous", "Alt")
    assert rows[d]["suggestion_source"] == ""
    from lokingual.core.workspace import _suggestion
    assert _suggestion({"source": "x", "status": STALE, "suggestion": "old"}) == ("stale", "old")
    assert _suggestion({"source": "x", "status": OPEN}) == ("", "")


# ------------------------------------------------------------- reasoning
class Hub(BaseHTTPRequestHandler):
    """Like the measured hub: reasoning model; only thinking.type=disabled and
    chat_template_kwargs.enable_thinking=false switch reasoning off; reasoning.effort=none is
    rejected; thinking budgets are honoured (``budget`` flag)."""
    bodies: list = []
    budget = False

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.bodies.append(body)
        if self.headers.get("Authorization") != "Bearer sk":
            return self._send(401, {"error": "bad key"})
        if (body.get("reasoning") or {}).get("effort") == "none":
            return self._send(400, {"error": "invalid effort"})
        thinking = body.get("thinking") or {}
        off = thinking.get("type") == "disabled" or \
            (body.get("chat_template_kwargs") or {}).get("enable_thinking") is False
        reason = 0 if off else 300
        if self.budget and thinking.get("type") == "enabled":
            reason = min(thinking.get("budget_tokens", 0) // 20, 500)
        text = "0\tDer Kolonist winkte dem Händler zu und lächelte."
        self._send(200, {"choices": [{"message": {"content": text}}],
                         "usage": {"prompt_tokens": 40, "completion_tokens": reason + 15,
                                   "completion_tokens_details": {"reasoning_tokens": reason}}})

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture
def hub():
    Hub.bodies, Hub.budget = [], False
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()
    srv.server_close()
    t.join(5)


def test_probe_finds_working_off_switch(hub):
    res = reasoning.probe(OpenAICompatible(hub, "sk"), "think", today="2026-12-01")
    assert res.reasoning_detected and res.baseline.reasoning_tokens == 300
    by = {r.name: r for r in res.results}
    assert by["openrouter_effort_none"].status == "unsupported"
    assert by["openrouter_enabled_false"].ok and by["openrouter_enabled_false"].reasoning_tokens == 300
    assert by["enable_thinking_false"].reasoning_tokens == 0 and by["thinking_disabled"].reasoning_tokens == 0
    assert res.off.name == "thinking_disabled"
    assert res.effort is None                                   # no effort switch works there
    assert any(b.get("messages")[1]["content"].endswith("\n/no_think") for b in Hub.bodies)
    cfg = res.to_config()
    assert cfg["mode"] == "off" and cfg["off"] == {"thinking": {"type": "disabled"}}
    assert (cfg["tested"], cfg["model"], cfg["effort"]) == ("2026-12-01", "think", None)
    assert len(Hub.bodies) <= reasoning.probe_requests()
    assert any("best 'off' switch" in l for l in res.summary())


def test_probe_effort_levels_and_auth(hub):
    Hub.budget = True
    res = reasoning.probe(OpenAICompatible(hub, "sk"), "think")
    assert res.effort_variant == "thinking_budget"
    assert res.effort["high"] == {"thinking": {"type": "enabled", "budget_tokens": 16384}}
    with pytest.raises(AuthError):
        reasoning.probe(OpenAICompatible(hub, "wrong"), "think")
    stopped = reasoning.probe(OpenAICompatible(hub, "sk"), "think", should_stop=lambda: True)
    assert stopped.stopped and stopped.results == []


def test_estimate_probe_cost():
    e = reasoning.estimate_probe_cost({"in": 1.055, "out": 2.11})
    assert e.requests == reasoning.probe_requests() == 1 + len(reasoning.VARIANTS) + 9
    assert e.usd == pytest.approx((e.prompt_tokens * 1.055 + e.completion_tokens * 2.11) / 1e6)
    assert reasoning.estimate_probe_cost(None).usd is None
    assert reasoning.estimate_probe_cost((1, 2), include_effort=False).requests == 1 + len(reasoning.VARIANTS)


def test_request_options_modes_and_stale_model():
    entry = {"mode": "off", "tested": "2026-12-01", "model": "think", "off": {"thinking": {"type": "disabled"}},
             "off_suffix": "", "effort": {"low": {"reasoning_effort": "low"}}}
    p = {"url": "u", "model": "think", "reasoning": entry, "request_extra": {"top_k": 5}}
    assert reasoning.request_options(p) == ({"thinking": {"type": "disabled"}, "top_k": 5}, "", "", "off")
    entry["mode"] = "low"
    assert reasoning.request_options(p)[0] == {"reasoning_effort": "low", "top_k": 5}
    entry["mode"] = "high"
    extra, _, note, mode = reasoning.request_options(p)
    assert extra == {"top_k": 5} and mode == "default" and "high" in note
    entry["mode"] = "off"
    p["model"] = "other"
    extra, _, note, mode = reasoning.request_options(p)
    assert extra == {"top_k": 5} and mode == "default" and "think" in note and "other" in note
    st = reasoning.state(p)
    assert st.stale and st.modes == ["default"] and st.mode == "off" and st.effective == "default"
    p["model"] = "think"
    assert reasoning.state(p).modes == ["default", "off", "low"]
    entry.update(off=None, off_suffix="/no_think")
    assert reasoning.request_options(p)[:2] == ({"top_k": 5}, "/no_think")
    with pytest.raises(ValueError):
        reasoning.set_mode({}, "off")


def test_workspace_reasoning_roundtrip(ws, env, hub):
    cfg, sent = env
    cfg["providers"]["hub"]["url"] = hub
    assert ws.reasoning_state("hub").tested == ""
    est = ws.probe_estimate("hub")
    assert est.usd is not None and est.requests > 10
    from lokingual.core.workspace import Workspace
    fake = OpenAICompatible.chat
    OpenAICompatible.chat = REAL_CHAT            # the probe talks to the local fake hub
    try:
        res = ws.probe_reasoning("hub")
    finally:
        OpenAICompatible.chat = fake
    assert Hub.bodies[0].keys() == {"model", "temperature", "stream", "messages"}   # baseline: no switch
    ws.store_reasoning("hub", res)
    stored = Workspace(cfg.__class__(cfg.path), "rimworld").cfg["providers"]["hub"]["reasoning"]
    assert stored["mode"] == "off" and stored["off"] == {"thinking": {"type": "disabled"}}
    logs = []
    ws.translate("hub", log=logs.append, max_batches=1)
    assert sent[-1][2] == {"thinking": {"type": "disabled"}} and "reasoning: off" in logs
    with pytest.raises(Exception):
        ws.set_reasoning_mode("hub", "bogus")
    assert ws.set_reasoning_mode("hub", "default").effective == "default"
    ws.set_reasoning_mode("hub", "off")
    cfg.set_provider("hub", hub, "another-model")                    # model changed after the test
    logs.clear()
    ws.translate("hub", Selection.retry([s for s in ws.strings_for(Selection({TRANSLATED}))]),
                 log=logs.append, max_batches=1)
    assert sent[-1][2] == {} and "Run the reasoning test again" in logs[0]
    assert ws.reasoning_state("hub").stale


def test_cli_batch_reasoning_and_probe(env, hub, capsys, monkeypatch):
    from lokingual import cli
    from lokingual.core.config import Config
    cfg, _ = env
    cfg["providers"]["hub"]["url"] = hub
    cfg.save()
    monkeypatch.setattr(OpenAICompatible, "chat", REAL_CHAT)
    cli.main(["provider", "batch", "hub", "500"])
    assert Config(cfg.path)["providers"]["hub"]["batch_tokens"] == 500
    cli.main(["provider", "batch", "hub", "0"])
    assert "batch_tokens" not in Config(cfg.path)["providers"]["hub"]
    with pytest.raises(SystemExit):
        cli.main(["provider", "reasoning", "hub", "off"])                  # not tested yet
    cli.main(["provider", "test-reasoning", "hub", "-y", "--no-effort"])
    out = capsys.readouterr().out
    assert "thinking.type = disabled" in out and "Reasoning mode: off" in out
    r = Config(cfg.path)["providers"]["hub"]["reasoning"]
    assert r["off"] == {"thinking": {"type": "disabled"}} and r["model"] == "think-model"
    cli.main(["provider", "reasoning", "hub", "default"])
    assert "reasoning: default" in capsys.readouterr().out


def test_effort_accepted_by_family_and_by_reduction():
    from lokingual.core.reasoning import VariantResult, _effort_works, VARIANTS
    def r(rt, ct=None):
        return VariantResult("x", "x", "ok", rt, ct if ct is not None else rt + 20, output_ok=True)
    flat = {"low": r(40), "medium": r(45), "high": r(50)}           # small sentence: tiny differences
    base = r(166)
    off_openai = next(v for v in VARIANTS if v.name == "openai_effort_none")
    assert not _effort_works(flat)                                  # no evidence at all
    assert _effort_works(flat, "openai_effort", None, off_openai)    # same family as the working off switch
    assert not _effort_works(flat, "openrouter_effort", None, off_openai)
    assert _effort_works(flat, "openai_effort", base, None)         # low clearly below the baseline
    ignored = {"low": r(160), "medium": r(170), "high": r(165)}     # switch ignored: like the baseline
    assert not _effort_works(ignored, "openai_effort", base, None)


def test_request_options_per_run_override():
    from lokingual.core.reasoning import request_options
    pcfg = {"model": "m", "reasoning": {"mode": "off", "model": "m", "off": {"reasoning_effort": "none"},
                                        "effort": {lv: {"reasoning_effort": lv} for lv in ("low", "medium", "high")}}}
    assert request_options(pcfg)[0] == {"reasoning_effort": "none"} and request_options(pcfg)[3] == "off"
    extra, _, note, mode = request_options(pcfg, "high")
    assert extra == {"reasoning_effort": "high"} and mode == "high" and not note
    assert request_options(pcfg, "default")[0] == {} and request_options(pcfg, "default")[3] == "default"


def test_request_options_untested_override_note():
    from lokingual.core.reasoning import request_options
    for pcfg in ({"model": "m"}, {"model": ""}, {"model": "m", "reasoning": {}}):
        extra, suffix, note, mode = request_options(pcfg, "high")
        assert (extra, suffix, mode) == ({}, "", "default")
        assert note == "Reasoning setting 'high' ignored: no reasoning test has been run for this provider yet."


def test_cli_test_reasoning_passes_target_language_and_unused_ws_helpers_removed(env, monkeypatch, capsys):
    from lokingual import cli
    from lokingual.core.workspace import Workspace
    assert not hasattr(Workspace, "_pcfg") and not hasattr(Workspace, "_extra")

    cfg, _ = env
    cfg["target_language"] = "fr"
    cfg["providers"]["hub"]["url"] = "http://127.0.0.1:9999/v1"
    cfg.save()
    seen_lang = []

    def fake_probe(client, model, *, language="German", include_effort=True, log=None, should_stop=None):
        seen_lang.append(language)
        base = reasoning.VariantResult("baseline", "baseline (no switch)", "ok", 0, 10, 10, output_ok=True)
        return reasoning.ProbeResult(model, base, tested="2026-12-02")

    monkeypatch.setattr(reasoning, "probe", fake_probe)
    cli.main(["provider", "test-reasoning", "hub", "-y", "--no-effort"])
    capsys.readouterr()
    assert seen_lang == ["French"]


def test_rule_index_deduplication_preserves_order_and_types(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = [
        _rule("D1", "k->", "alpha"),
        _rule("D1", "k(p=2)->", "beta"),
        _rule("D1", "k(p=3)->", "alpha"),   # duplicate in same def
        _rule("D2", "g->", "x"),
        _rule("D3", "g->", "y"),
        _rule("D3", "g(p=2)->", "x"),       # duplicate across defs
        _rule("D1", "r->", "Use [k] and [g] and [k]."),
    ]
    idx = RuleIndex(units)
    assert idx.by_kw["k"][("RulePackDef", "D1")] == ["alpha", "beta"]
    assert idx.definers("k", "Use [k] and [g] and [k].") == ["alpha", "beta"]
    assert idx.definers("g", "Use [k] and [g] and [k].") == ["x", "y"]
    levels = idx.plan(["Use [k] and [g] and [k].", "beta", "alpha", "x", "y"], mem)
    assert levels == [["beta", "alpha", "x", "y"], ["Use [k] and [g] and [k]."]]
