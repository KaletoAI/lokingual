"""Mods that replace their {PAWN_x} tokens with plain string replacement (e.g. Nudity Matters
More - Opinions): no gender switches, no pawn tokens the mod does not know."""
from lokingual.core import masking
from lokingual.core.memory import FAILED, TRANSLATED, TranslationMemory
from lokingual.core.translator import (LITERAL_NOTE, apply_response, check_line_reason,
                                       make_batches, unit_literals)
from lokingual.core.units import TextUnit
from lokingual.plugins.rimworld import RimWorldPlugin

from test_rimworld import make_game

TOKENS = {"{OBSERVER_nameShort}", "{OBSERVER_nameShortPossessive}", "{OBSERVER_possessive}",
          "{OBSERVER_objective}", "{OBSERVER_gender}", "{OBSERVED_nameShort}", "{OBSERVED_sizeLabel}"}
SRC = "I caught {OBSERVER_nameShortPossessive} glance, {OBSERVER_possessive} eyes darting away."
SPEC = masking.literal_spec(TOKENS, SRC)
SWITCH = "Ich fing {OBSERVER_nameShortPossessive} Blick auf, {OBSERVER_gender ? seine : ihre} Augen huschten weg."
NAME = "Ich fing {OBSERVER_nameShortPossessive} Blick auf, die Augen von {OBSERVER_nameShort} huschten weg."
NAMEDEF = "Ich fing {OBSERVER_nameShortPossessive} Blick auf, die Augen von {OBSERVER_nameDef} huschten weg."


def _dll(*strings: str, odd: bool = False) -> bytes:
    """Bytes like a .NET assembly with its user strings (UTF-16LE), at an odd offset if asked."""
    body = b"".join(b"\x2a" + s.encode("utf-16-le") + b"\x00" for s in strings)
    return b"MZ\x90\x00" + (b"\x01" if odd else b"") + body + b"\x00" * 8


def test_literal_tokens_found_at_both_alignments():
    assert masking.literal_tokens(_dll("{PAWN_nameShort}", "x")) == {"{PAWN_nameShort}"}
    assert masking.literal_tokens(_dll("{OBSERVER_possessive}", odd=True)) == {"{OBSERVER_possessive}"}
    assert masking.literal_tokens(b"{PAWN_nameShort} as ascii only") == set()


def test_literal_spec():
    assert SPEC is not None
    allowed = set(SPEC.split())
    # name and pronoun symbols of the source's pawn that the mod knows – not other pawns, not labels
    assert allowed == {"{OBSERVER_nameShort}", "{OBSERVER_nameShortPossessive}", "{OBSERVER_possessive}",
                       "{OBSERVER_objective}"}
    assert masking.literal_spec(TOKENS, "No pawn here.") is None
    assert masking.literal_spec(TOKENS, "{PAWN_nameShort} smiles.") is None      # pawn the mod does not handle
    assert masking.literal_spec(TOKENS, "[OBSERVER_nameShort] smiles.") is None  # rule syntax: grammar resolver


def test_check_line_reason_literal():
    problem, reason = check_line_reason(SRC, SWITCH, SPEC)
    assert problem == FAILED and reason.startswith(masking.LITERAL_SWITCH_REASON)
    assert "{OBSERVER_gender ? seine : ihre}" in reason
    problem, reason = check_line_reason(SRC, NAMEDEF, SPEC)
    assert problem == FAILED and reason == masking.LITERAL_UNKNOWN_REASON + ": {OBSERVER_nameDef}"
    assert check_line_reason(SRC, NAME, SPEC) == (None, "")
    # without the literal mark everything stays as before (RimWorld's resolver handles switches)
    assert check_line_reason(SRC, SWITCH) == (None, "")
    assert check_line_reason(SRC, NAMEDEF) == (None, "")


def test_unit_literals():
    a = TextUnit("m", "def", "k1", SRC, extra={"literal": SPEC})
    b = TextUnit("n", "def", "k2", SRC, extra={"literal": "{OBSERVER_nameShort}"})
    c = TextUnit("m", "def", "k3", "plain", extra={})
    assert unit_literals([a]) == {SRC: SPEC}
    assert unit_literals([a, b, c]) == {SRC: "{OBSERVER_nameShort}"}      # only what both mods know


def test_batch_note_and_apply(tmp_path):
    other = "Hello {OBSERVER_possessive} friend."
    batch = make_batches([SRC, other], 4000, literal={SRC: SPEC})[0]
    ids = {s: i for i, s, _, _ in batch.items}
    assert batch.literal == {ids[SRC]: SPEC}
    payload = batch.payload()
    assert LITERAL_NOTE.format(ids="IDs " + ids[SRC]) in payload
    assert payload.index("# IDs") < payload.index(f"{ids[SRC]}\t")
    only = make_batches([SRC], 4000, literal={SRC: SPEC})[0].payload()
    assert LITERAL_NOTE.format(ids="All IDs") in only               # no ID list when all are literal
    plain = make_batches([SRC], 4000)[0].payload()
    assert "# IDs" not in plain

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    answer = f"{ids[SRC]}\t{SWITCH}\n{ids[other]}\tHallo {{OBSERVER_gender ? sein : ihr}} Freund."
    ok, ref, bad = apply_response(batch, answer, mem, "m")
    assert (ok, ref, bad) == (1, 0, 1)
    e = mem.get(SRC)
    assert e["status"] == FAILED and e["fail_reason"].startswith(masking.LITERAL_SWITCH_REASON)
    assert mem.get(other)["status"] == TRANSLATED                   # not from a literal mod

    ok, ref, bad = apply_response(batch, f"{ids[SRC]}\t{NAME}\n{ids[other]}\tHallo Freund {{OBSERVER_possessive}}.",
                                  mem, "m")
    assert mem.get(SRC)["status"] == TRANSLATED and mem.get(SRC)["dst"] == NAME


def test_revalidate_keeps_literal_failures(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    batch = make_batches([SRC], 4000, literal={SRC: SPEC})[0]
    apply_response(batch, f"{batch.items[0][0]}\t{SWITCH}", mem, "m")
    assert mem.get(SRC)["status"] == FAILED
    # the generic check (without the literal mark) would pass the stored output
    n = mem.revalidate(lambda s, o: check_line_reason(s, o)[0] is None)
    assert n == 0 and mem.get(SRC)["status"] == FAILED


def test_split_blocked_keeps_literal(tmp_path):
    from lokingual.core.llm import ContentBlocked, Usage
    from lokingual.core.translator import _split_blocked
    batch = make_batches([SRC, "Plain text."], 4000, literal={SRC: SPEC})[0]
    ids = {s: i for i, s, _, _ in batch.items}
    payloads = []

    class Prov:
        def chat(self, model, system, payload):
            payloads.append(payload)
            return f"{ids[SRC]}\t{SWITCH}\n{ids['Plain text.']}\tEinfacher Text.", Usage()

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    _split_blocked(batch, ContentBlocked("x"), Prov(), "m", "sys", None, mem, "", False, {}, lambda _: None)
    assert any(LITERAL_NOTE.format(ids="All IDs") in p for p in payloads)
    assert mem.get(SRC)["status"] == FAILED


def test_plugin_marks_units_of_literal_mod(tmp_path):
    game = make_game(tmp_path)
    m = game / "Mods" / "testmod"
    (m / "1.6" / "Defs" / "op.xml").write_text(
        "<Defs><Def Class=\"Ns.OpinionDef\"><defName>Op1</defName>"
        f"<description>{SRC}</description></Def></Defs>")
    (m / "1.6" / "Assemblies").mkdir()
    (m / "1.6" / "Assemblies" / "Mod.dll").write_bytes(_dll(*sorted(TOKENS)))
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path)})[0]
    mod = p.list_mods(inst, {})[0]
    units = {u.source: u for u in p.extract(inst, mod)}
    assert units[SRC].extra["literal"] == SPEC
    assert "literal" not in units["I feel good."].extra                  # no pawn token
    assert "literal" not in units["[INITIATOR_nameDef] waved."].extra    # rule string

    # a mod without such strings in its assemblies is not marked
    (m / "1.6" / "Assemblies" / "Mod.dll").write_bytes(_dll("hello"))
    units = {u.source: u for u in p.extract(inst, mod)}
    assert "literal" not in units[SRC].extra


def test_literal_failures_do_not_look_shifted(tmp_path):
    """Neighbouring texts of such mods share tokens and length: a line failing only the literal
    check fits its neighbour's translation, but the batch is not shifted."""
    words = ["hands", "boots", "plate", "sword"]
    de = ["Hände", "Stiefel", "Teller", "Schwert"]
    srcs = [f"{{OBSERVER_nameShort}} looked at {{OBSERVER_possessive}} {w}." for w in words]
    spec = masking.literal_spec(TOKENS, srcs[0])
    batch = make_batches(srcs, 4000, literal={s: spec for s in srcs})[0]
    lines = []
    for n, (i, s, _, _) in enumerate(batch.items):
        w = de[srcs.index(s)]
        pron = "{OBSERVER_possessive}" if n == 0 else "{OBSERVER_gender ? seine : ihre}"
        lines.append(f"{i}\t{{OBSERVER_nameShort}} sah auf {pron} {w}.")
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    assert apply_response(batch, "\n".join(lines), mem, "m") == (1, 0, 3)
    reasons = {mem.get(s).get("fail_reason") or "" for s in srcs}
    assert not any(r.startswith("answer lines shifted") for r in reasons)


def test_switch_from_source_allowed():
    src = "{OBSERVER_nameShort} hid {OBSERVER_gender ? his : her} face."
    spec = masking.literal_spec(TOKENS, src)
    assert check_line_reason(src, "{OBSERVER_nameShort} verbarg {OBSERVER_gender ? his : her} Gesicht.", spec) \
        == (None, "")
    bad = check_line_reason(src, "{OBSERVER_nameShort} verbarg {OBSERVER_gender ? sein : ihr} Gesicht.", spec)
    assert bad[0] == FAILED


def test_tokens_of_other_pawns_not_judged():
    src = "{OBSERVER_nameShort} saw {PAWN_nameShort}."
    spec = masking.literal_spec(TOKENS, src)
    # PAWN is not handled by this mod: its tokens are left to the generic check
    assert check_line_reason(src, "{OBSERVER_nameShort} sah {PAWN_nameShort} und {PAWN_possessive} Hund.",
                             spec)[0] is None


def test_similar_examples_with_switch_left_out():
    from lokingual.core.reuse import Match
    from lokingual.core.translator import similar_line

    def similar(_src):
        return Match("I saw {OBSERVER_possessive} boots.", "Ich sah {OBSERVER_gender ? seine : ihre} Stiefel.", 0.9)
    assert "gender" in similar_line([SRC], similar)
    assert similar_line([SRC], similar, no_switch=True) == ""


def test_fifo_dll_does_not_block(tmp_path):
    import os
    import pytest
    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs on this system")
    game = make_game(tmp_path)
    asm = game / "Mods" / "testmod" / "1.6" / "Assemblies"
    asm.mkdir()
    os.mkfifo(asm / "a.dll")
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path)})[0]
    assert p._literal_tokens(str(game / "Mods" / "testmod"), "1.6", set()) == set()
