"""Fixes from the M4 review: reasoning switch choice and merge, revalidation credit/scope,
placeholder rule, rule-plan depth, skipped-batch progress, export safety and the content heuristic.
Local fakes only (tmp folders, a local HTTP server); nothing real is touched."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lokingual.core import reasoning
from lokingual.core.exchange import animal_sex_hits
from lokingual.core.llm import OpenAICompatible, ProviderError, Usage
from lokingual.core.masking import placeholders_ok
from lokingual.core.memory import FAILED, TRANSLATED, TranslationMemory
from lokingual.core.rules import RuleIndex
from lokingual.core.translator import check_line, plan_batches, translate
from lokingual.core.units import ModInfo, TextUnit
from lokingual.core.workspace import _line_ok
from lokingual.plugins.base import dest_problem, export_base_name, free_file

from test_export import TRANSLATIONS, make_game                        # noqa: F401 (fixture helpers)
from test_export import setup                                          # noqa: F401 (pytest fixture)
from test_reasoning_rules import Hub, OUT, SRC, hub                    # noqa: F401 (fixture)


# --------------------------------------------------------------- reasoning: hide-only switch
class HideHub(BaseHTTPRequestHandler):
    """include_reasoning=false and reasoning.exclude report 0 reasoning tokens but still bill the
    full completion (420); every other switch is ignored (400 reasoning / 420 completion)."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        hidden = body.get("include_reasoning") is False or (body.get("reasoning") or {}).get("exclude")
        usage = {"prompt_tokens": 40, "completion_tokens": 420,
                 "completion_tokens_details": {"reasoning_tokens": 0 if hidden else 400}}
        data = json.dumps({"choices": [{"message": {"content": "0\tDer Kolonist winkte dem Händler zu."}}],
                           "usage": usage}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture
def hide_hub():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), HideHub)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()
    srv.server_close()
    t.join(5)


def test_hide_only_switch_is_never_chosen_as_off(hide_hub):
    res = reasoning.probe(OpenAICompatible(hide_hub, "sk"), "m", include_effort=False)
    assert res.off is None
    kinds = {v.name: v.kind for v in reasoning.VARIANTS}
    assert kinds["include_reasoning_false"] == "hide"


def test_clearly_lower_needs_completion_drop():
    base = reasoning.VariantResult("b", "b", reasoning_tokens=400, completion_tokens=420, output_ok=True)
    hidden = reasoning.VariantResult("x", "x", reasoning_tokens=0, completion_tokens=420, output_ok=True)
    real = reasoning.VariantResult("y", "y", reasoning_tokens=0, completion_tokens=20, output_ok=True)
    assert not reasoning._clearly_lower(hidden, base) and reasoning._clearly_lower(real, base)
    # a server whose completion count excludes the reasoning: reasoning 0 is enough
    excl = reasoning.VariantResult("b", "b", reasoning_tokens=400, completion_tokens=20, output_ok=True)
    assert reasoning._clearly_lower(real, excl)


def test_probe_usage_counts_each_request_once(hub):
    Hub.bodies = []
    res = reasoning.probe(OpenAICompatible(hub, "sk"), "think")
    cached = [r for r in res.effort_results if r.cached]
    assert cached                                      # effort "low" = an off-list variant, not sent again
    answered = [b for b in Hub.bodies if (b.get("reasoning") or {}).get("effort") != "none"]
    assert res.usage[0] == 40 * len(answered)


# --------------------------------------------------------------- reasoning: merge
def test_request_extra_is_deep_merged_with_the_switch():
    pcfg = {"model": "m", "request_extra": {"thinking": {"budget_tokens": 5}, "top_k": 3},
            "reasoning": {"mode": "off", "model": "m", "off": {"thinking": {"type": "disabled"}}}}
    extra, suffix, note, mode = reasoning.request_options(pcfg)
    assert extra == {"thinking": {"type": "disabled", "budget_tokens": 5}, "top_k": 3}
    assert mode == "off" and note == "" and suffix == ""
    # a manual value that contradicts the switch is reported
    pcfg["request_extra"] = {"thinking": {"type": "enabled"}}
    extra, _, note, mode = reasoning.request_options(pcfg)
    assert extra == {"thinking": {"type": "enabled"}} and "thinking.type" in note


# --------------------------------------------------------------- memory / revalidation
def test_revalidate_credits_the_model_that_wrote_the_output(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set(SRC, OUT, FAILED, "modelA", "pA")
    mem.set(SRC, None, FAILED, "modelB", "pB")           # B left the line out
    assert mem.revalidate(lambda s, o: check_line(s, o) is None) == 1
    e = mem.get(SRC)
    assert (e["dst"], e["model"], e["provider"]) == (OUT, "modelA", "pA")


def test_revalidation_only_promotes_the_relaxed_placeholder_case(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Short.", "Hier sind die Übersetzungen:", FAILED, "m")      # old failure of another kind
    mem.set(SRC, OUT, FAILED, "m")
    assert mem.revalidate(_line_ok) == 1
    assert mem.status("Short.") == FAILED and mem.status(SRC) == TRANSLATED


# --------------------------------------------------------------- placeholders
@pytest.mark.parametrize("src, dst, ok", [
    ("[RECIPIENT_nameDef] left.", "[RECIPIENT_nameDef] ging, [RECIPIENT_pronoun].", True),
    ("{PAWN_nameDef} left.", "{PAWN_nameDef} ging, {PAWN_pronoun}.", True),
    ("[RECIPIENT_nameDef] left.", "[RECIPIENT_nameDef] ging, {RECIPIENT_pronoun}.", False),   # wrong brackets
    ("{PAWN_nameDef} left.", "{PAWN_nameDef} ging, [PAWN_pronoun].", False),
    ("[RECIPIENT_nameDef] left.", "[RECIPIENT_nameDef] ging [RECIPIENT_foo_bar].", False),    # unknown symbol
    ("[RECIPIENT_nameDef] left.", "[RECIPIENT_nameDef] ging [RECIPIENT_nameDef_x].", False),
    ("[RECIPIENT_nameDef] left.", "[RECIPIENT_nameDef] ging [INITIATOR_pronoun].", False),    # other pawn
    ("[RECIPIENT_nameDef] left.", "[RECIPIENT_nameDef] ging [adj].", False),
])
def test_pawn_symbol_brackets_and_names(src, dst, ok):
    assert placeholders_ok(src, dst) is ok


# --------------------------------------------------------------- rule plan depth
def _rule(prefix, text):
    return TextUnit("mod", "def", f"R.rulesStrings.{prefix}", text, prefix, "rule",
                    {"type": "RulePackDef", "defName": "R"}, True)


def test_deep_building_block_chain_never_shares_a_batch(tmp_path):
    chain = [("a->", "alpha"), ("b->", "[a] beta"), ("c->", "[b] gamma"), ("d->", "[c] delta"),
             ("e->", "[d] eps"), ("f->", "[e] zeta"), ("g->", "[f] eta")]
    units = [_rule(p, t) for p, t in chain]
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    texts = [t for _, t in chain]
    batches = plan_batches(texts, 100000, RuleIndex(units), mem)
    assert [b.sources for b in batches] == [[t] for t in texts]


# --------------------------------------------------------------- skipped batch progress
class Flaky:
    base_url, api_key = "http://x", "k"

    def __init__(self):
        self.n = 0

    def chat(self, model, system, user):
        self.n += 1
        if self.n == 2:
            raise ProviderError("HTTP 504 gateway timeout")
        return "\n".join(f"{line.split(chr(9))[0]}\tDE" for line in user.splitlines()), Usage(1, 1)


def test_progress_reaches_the_end_when_the_last_batch_is_skipped(tmp_path):
    units = [TextUnit("mod", "keyed", f"K{i}", f"Text number {i}") for i in range(2)]
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    calls = []
    translate(units, mem, Flaky(), ["m"], language="German", token_budget=8, log=lambda _m: None,
              on_batch=lambda st, n, total, model: calls.append((n, total)))
    assert calls == [(1, 2), (2, 2)]


# --------------------------------------------------------------- export safety
def test_reexport_never_deletes_a_real_mod(setup):                       # noqa: F811
    p, inst, mods, units, mem, tmp = setup
    dest = tmp / "dev"
    first = p.export(inst, units, mods, mem, "de", ["testmod"], "author_folder", str(dest))[0]
    # the user copies the export INTO a copy of the mod living in the same folder
    real = dest / "Test Mod"
    (real / "About").mkdir(parents=True, exist_ok=True)
    (real / "About" / "About.xml").write_text("<ModMetaData><name>Test Mod</name></ModMetaData>")
    (real / "Defs").mkdir()
    (real / "Defs" / "d.xml").write_text("<Defs/>")
    assert first == str(real)
    again = p.export(inst, units, mods, mem, "de", ["testmod"], "author_folder", str(dest))[0]
    assert again == str(dest / "Test Mod (2)")
    assert (real / "Defs" / "d.xml").read_text() == "<Defs/>"
    assert (real / "About" / "About.xml").exists()


def test_export_into_a_mod_folder_is_refused(setup):                     # noqa: F811
    p, inst, mods, units, mem, tmp = setup
    inside = os.path.join(mods["testmod"].path, "export")
    for fmt in ("author_folder", "standalone_mod", "lokingual_file"):
        with pytest.raises(ValueError, match="inside the folder of the package"):
            p.export(inst, units, mods, mem, "de", ["testmod"], fmt, inside)
    assert not os.path.exists(inside)
    assert dest_problem(str(tmp / "RimWorld" / "Mods"), inst, mods)[0] == "warning"
    assert dest_problem(str(tmp / "elsewhere"), inst, mods) == ("", "")


def test_standalone_export_replaces_its_own_earlier_export(setup):        # noqa: F811
    p, inst, mods, units, mem, tmp = setup
    dest = tmp / "out"
    a = p.export(inst, units, mods, mem, "de", ["testmod"], "standalone_mod", str(dest))
    b = p.export(inst, units, mods, mem, "de", ["testmod"], "standalone_mod", str(dest))
    z1 = p.export(inst, units, mods, mem, "de", ["testmod"], "standalone_mod", str(dest), zip=True)
    z2 = p.export(inst, units, mods, mem, "de", ["testmod"], "standalone_mod", str(dest), zip=True)
    assert a == b and z1 == z2 and len(os.listdir(dest)) == 2


def _twin(mods, units, pid=None):
    src = mods["testmod"]
    twin = ModInfo(**{**src.__dict__, "mod_id": "123456", "package_id": pid or src.package_id})
    return {**mods, "123456": twin}, {**units, "123456": units["testmod"]}


@pytest.mark.parametrize("fmt", ["author_folder", "standalone_mod", "lokingual_file"])
def test_same_name_packages_do_not_overwrite_each_other(setup, fmt):      # noqa: F811
    p, inst, mods, units, mem, tmp = setup
    mods2, units2 = _twin(mods, units)
    dest = tmp / "out"
    a = p.export(inst, units2, mods2, mem, "de", ["testmod"], fmt, str(dest))
    b = p.export(inst, units2, mods2, mem, "de", ["123456"], fmt, str(dest))
    assert len(set(a + b)) == 2 and all(os.path.exists(x) for x in a + b)
    assert "[testmod]" in a[0] and "[123456]" in b[0]                    # same packageId -> folder name
    # exporting again replaces each one in place
    assert p.export(inst, units2, mods2, mem, "de", ["testmod"], fmt, str(dest)) == a


def test_base_name_uses_a_unique_package_id(setup):                       # noqa: F811
    _p, _i, mods, units, _m, _t = setup
    mods2, _ = _twin(mods, units, pid="other.copy")
    assert export_base_name(mods2["123456"], mods2) == "Test Mod [other.copy]"
    assert export_base_name(mods["testmod"], mods) == "Test Mod"


def test_lokingual_file_never_overwrites_a_foreign_file(setup):          # noqa: F811
    p, inst, mods, units, mem, tmp = setup
    dest = tmp / "out"
    dest.mkdir()
    (dest / "Test Mod.de.lokingual.json").write_text("user's own data")
    out = p.export(inst, units, mods, mem, "de", ["testmod"], "lokingual_file", str(dest))
    assert out == [str(dest / "Test Mod (2).de.lokingual.json")]
    assert (dest / "Test Mod.de.lokingual.json").read_text() == "user's own data"
    assert p.export(inst, units, mods, mem, "de", ["testmod"], "lokingual_file", str(dest)) == out


def test_free_file_counts_up(tmp_path):
    (tmp_path / "a.x.json").write_text("1")
    (tmp_path / "a (2).x.json").write_text("2")
    assert free_file(str(tmp_path / "a.x.json"), lambda _p: False) == str(tmp_path / "a (3).x.json")


# --------------------------------------------------------------- content heuristic
@pytest.mark.parametrize("text, hit", [
    ("Animals with high armor penetration attacks.", False),
    ("A bite from this animal has good armor penetration.", False),
    ("Tamed animals will breed with others of their species.", False),
    ("Allows animals to breed with each other more often.", False),
    ("A creature of bestial rage; sharp armor penetration.", False),
    ("Reaches sexual maturity early. Animal sex: female", False),
    ("Cats are sexually dimorphic.", False),
    ("[INITIATOR_nameDef] fucked the dog.", True),
    ("[INITIATOR_nameDef] mounted the horse and had intercourse with it.", True),
    ("The colonist raped the animal.", True),
])
def test_heuristic_false_positives_and_species(text, hit):
    assert bool(animal_sex_hits("Mod", [text])) is hit
