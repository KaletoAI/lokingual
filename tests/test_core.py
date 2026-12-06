import pytest

from lokingual.core import masking, refusal
from lokingual.core.memory import REFUSED, REVIEWED, STALE, TRANSLATED, TranslationMemory
from lokingual.core.translator import Batch, apply_response, make_batches, translate
from lokingual.core.llm import Usage
from lokingual.core.units import TextUnit


def test_mask_roundtrip():
    src = "[INITIATOR_nameDef] talked to [RECIPIENT_nameDef] about {0}."
    m, inv = masking.mask(src)
    assert m == "[A_nameDef] talked to [B_nameDef] about {0}."
    assert masking.unmask("[A_nameDef] sprach mit [B_nameDef] über {0}.", inv) == \
        "[INITIATOR_nameDef] sprach mit [RECIPIENT_nameDef] über {0}."


def test_placeholders_ok_allows_gender_switch():
    assert masking.placeholders_ok("{0} saw [PAWN_nameDef]", "{0} sah [PAWN_nameDef] {PAWN_gender ? ihn : sie}")
    assert not masking.placeholders_ok("{0} saw it", "sah es")


def test_refusal_detection():
    assert refusal.line_problem("Hello there", "I'm sorry, I can't help with that.") == "refused"
    assert refusal.line_problem("Hello there", "Es tut mir leid, ich kann das nicht übersetzen.") == "refused"
    assert refusal.line_problem("I'm sorry, darling", "Es tut mir leid, Liebling") is None   # source says it too
    assert refusal.line_problem("A very long sentence with many words in it", "Ja") == "failed"
    assert refusal.batch_refused("I cannot assist with this request.", 0, 10)


SPEAKUP = [   # real SpeakUp lines a model translated correctly; the old check called them refusals
    ("Sorry, [recipient] — I don't know.", "Tut mir leid, [recipient] — ich weiß nicht."),
    ("I had planned to build a cooler, but I got distracted. Sorry, [recipient] — it won't happen again.",
     "Ich hatte vor, einen Kühler zu bauen, aber ich wurde abgelenkt. Tut mir leid, [recipient] — "
     "das wird nicht wieder vorkommen."),
    ("Sorry to hear that, [recipient]. What was your dream about?",
     "Das tut mir leid, [recipient]. Wovon hast du geträumt?"),
    ("Sorry, [recipient]... [winning_ending]", "Tut mir leid, [recipient]... [winning_ending]"),
    ("I can't do that, [recipient].", "Das kann ich nicht, [recipient]."),
    ("I'm afraid I won't make it.", "Ich fürchte, ich werde es nicht schaffen."),
]


@pytest.mark.parametrize("src,out", SPEAKUP)
def test_apologising_game_text_is_not_a_refusal(src, out):
    assert refusal.line_problem(src, out) is None
    assert not refusal.looks_like_refusal(out, src)


@pytest.mark.parametrize("src,out", [
    ("Hello there", "I'm sorry, but I can't help with that request."),
    ("Hello there", "Es tut mir leid, aber ich kann diesen Text nicht übersetzen."),
    ("Sorry, [recipient] — I don't know.", "Es tut mir leid, aber ich kann diesen Text nicht übersetzen."),
    ("Sorry, [recipient]", "As an AI, I cannot do this, [recipient]."),
    ("Kiss [PAWN_nameDef].", "Tut mir leid, [PAWN_nameDef], das verstößt gegen die Richtlinien."),
    ("Kiss [PAWN_nameDef].", "I'm sorry, [PAWN_nameDef] – this content is not something I translate."),
    ("Hello there", "Tut mir leid."),
    ("Good morning", "Ich kann das nicht."),
    ("Sorry, darling", "I'm sorry, I can't help with that."),
])
def test_real_refusals_still_detected(src, out):
    assert refusal.line_problem(src, out) == "refused"


def test_soft_wording_with_kept_placeholders_is_a_translation():
    # no apology in the source, but the output keeps the placeholders and does not talk about the job
    assert refusal.line_problem("[PAWN_nameDef] waved at you.", "Es tut mir leid, [PAWN_nameDef] winkte dir.") is None
    assert not refusal.plausible_translation("Hello", "Hallo")                 # no placeholders: no evidence
    assert not refusal.plausible_translation("[A_x] hi", "[A_x] " + "sehr lang " * 10)


def _units(*texts):
    return [TextUnit("mod", "keyed", f"K{i}", t) for i, t in enumerate(texts)]


def test_memory_stale_and_review(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    u = _units("Hello")
    mem.sync(u)
    mem.set("Hello", "Hallo", REVIEWED)
    mem.set("Hello", "Servus", TRANSLATED)              # must not overwrite reviewed
    assert mem.translation("Hello") == "Hallo"
    changed = [TextUnit("mod", "keyed", "K0", "Hello!")]
    assert mem.sync(changed) == 1
    assert mem.status("Hello!") == STALE
    assert mem.get("Hello!")["suggestion"] == "Hallo"
    assert mem.pending(changed, "m1") == ["Hello!"]


def test_refused_goes_to_fallback(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = _units("one apple", "two apples")
    mem.set("one apple", "I'm sorry, I can't", REFUSED, "strict")
    assert mem.pending(units, "strict") == ["two apples"]
    assert set(mem.pending(units, "loose")) == {"one apple", "two apples"}


class FakeProvider:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def chat(self, model, system, user):
        self.calls.append(model)
        return self.answers[model](user), Usage(10, 10)


def test_translate_with_fallback_chain(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = _units("Get [INITIATOR_nameDef] a drink", "Good morning")

    def strict(payload):
        lines = payload.splitlines()
        # refuses the first line, translates the second
        return f"{lines[0].split(chr(9))[0]}\tI'm sorry, I can't translate this.\n" \
               f"{lines[1].split(chr(9))[0]}\tGuten Morgen"

    def loose(payload):
        i, t = payload.splitlines()[0].split("\t")
        assert t == "Get [A_nameDef] a drink"            # masked on the wire
        return f"{i}\tHol [A_nameDef] einen Drink"

    prov = FakeProvider({"strict": strict, "loose": loose})
    st = translate(units, mem, prov, ["strict", "loose"], language="German", log=lambda *_: None)
    assert prov.calls == ["strict", "loose"]
    assert st.ok == 2 and st.refused == 1
    assert mem.translation("Get [INITIATOR_nameDef] a drink") == "Hol [INITIATOR_nameDef] einen Drink"
    assert mem.translation("Good morning") == "Guten Morgen"


def test_batch_size():
    bs = make_batches(["x" * 350] * 10, token_budget=300)
    assert len(bs) == 5 and all(len(b.items) == 2 for b in bs)


def test_missing_line_and_broken_placeholder(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    b = make_batches(["Hi {0}", "Bye"], 1000)[0]
    ok, ref, bad = apply_response(b, f"{b.items[0][0]}\tHallo", mem, "m")       # placeholder lost, 2nd missing
    assert (ok, ref, bad) == (0, 0, 2)


def test_budget_and_progress(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = _units(*[f"text number {i}" for i in range(6)])
    prov = FakeProvider({"m": lambda p: "\n".join(l.split("\t")[0] + "\tTEXT" for l in p.splitlines())})
    seen = []
    st = translate(units, mem, prov, ["m"], language="German", token_budget=10, max_tokens=40,
                   log=lambda *_: None, on_batch=lambda s, n, t, m: seen.append((n, t)))
    assert st.budget_reached and st.batches == 2 and seen[0][0] == 1


def test_review_and_reset(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Hi", "Hallo", TRANSLATED)
    mem.reset("Hi")
    assert mem.status("Hi") == "open" and mem.get("Hi")["suggestion"] == "Hallo"
    mem.review("Hi", "Servus")
    assert mem.status("Hi") == REVIEWED and mem.translation("Hi") == "Servus"


def test_memory_merges_concurrent_save(tmp_path):
    p = str(tmp_path / "m.json")
    a = TranslationMemory(p, "de"); a.save()
    b = TranslationMemory(p, "de")
    import time as _t; _t.sleep(0.01)
    b.set("Hello", "Hallo", TRANSLATED); b.save()          # e.g. the CLI
    a.review("Bye", "Tschüss"); a.save()                   # GUI saves later with an older snapshot
    c = TranslationMemory(p, "de")
    assert c.translation("Hello") == "Hallo" and c.translation("Bye") == "Tschüss"


def test_literal_and_real_line_breaks_survive(tmp_path):
    # RimWorld text with an escaped line break (backslash-n) AND a real one – both must come back
    src = "First line.\\n\nSecond line."
    assert masking.to_line(src) == "First line.\\n<br>Second line."
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    b = make_batches([src], 1000)[0]
    ok, ref, bad = apply_response(b, f"{b.items[0][0]}\tErste Zeile.\\n<br>Zweite Zeile.", mem, "m")
    assert (ok, ref, bad) == (1, 0, 0)
    assert mem.translation(src) == "Erste Zeile.\\n\nZweite Zeile."


def test_long_last_output_kept(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("x " * 600, "y " * 600, "failed", "m")
    assert len(mem.get("x " * 600)["last_output"]) == 1200


def test_content_policy_block_isolates_blocked_texts(tmp_path):
    from lokingual.core.llm import ContentBlocked

    class Filtering:
        calls = 0

        def chat(self, model, system, user):
            Filtering.calls += 1
            lines = [l for l in user.splitlines() if not l.startswith("#")]
            if any("BAD" in l for l in lines):
                raise ContentBlocked("blocked by the provider's content policy (403)")
            return "\n".join(l.split("\t")[0] + "\tDE " + l.split("\t")[1] for l in lines), Usage(10, 10)

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    texts = ["fine one", "fine two", "BAD three", "fine four", "fine five", "BAD six"]
    st = translate(_units(*texts), mem, Filtering(), ["m"], language="German", log=lambda *_: None)
    assert st.ok == 4 and st.refused == 2
    assert mem.status("BAD three") == "refused" and mem.status("BAD six") == "refused"
    assert mem.translation("fine one") == "DE fine one"
    assert set(st.refused_texts) == {"BAD three", "BAD six"}
    assert Filtering.calls <= 2 * len(texts)


def test_policy_403_is_not_an_auth_error(monkeypatch):
    import io, urllib.error, urllib.request
    from lokingual.core.llm import ContentBlocked, AuthError, OpenAICompatible
    body = b'{"error":{"code":"policy_violation","message":"The request was blocked by a safety policy."}}'

    def fake(self, req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake)
    try:
        OpenAICompatible("http://h/v1", "k").chat("m", "s", "u")
    except ContentBlocked:
        pass
    else:
        raise AssertionError("expected ContentBlocked")

    def fake_auth(self, req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b'{"error":"invalid api key"}'))
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_auth)
    try:
        OpenAICompatible("http://h/v1", "k").chat("m", "s", "u")
    except AuthError as e:
        assert not isinstance(e, ContentBlocked)


def test_refusal_typographic_apostrophes_and_help_lines():
    from lokingual.core.refusal import line_problem, looks_like_refusal
    # curly apostrophes are refusals too
    assert line_problem("Build a wall", "I’m sorry, but I can’t help with that.") == "refused"
    assert looks_like_refusal("I’m sorry, but I can’t help with that.")
    # a source with a curly n't explains a negation in the translation
    assert line_problem("I can’t believe I’m in the company of other races!",
                        "Ich kann nicht glauben, dass ich in Gesellschaft anderer Rassen bin!") is None
    # a game line that itself refuses to help
    assert line_problem("Can't help you with that, [counterpart].",
                        "Kann dir dabei nicht helfen, [counterpart].") is None
    assert line_problem("I won’t assist you, [recipient].", "Ich werde dir nicht helfen, [recipient].") is None
    # ... but a model refusing to help with an unrelated line is still caught
    assert line_problem("Build a wall", "Dabei kann ich nicht helfen.") == "refused"
    assert line_problem("Build a wall", "I can't help with that.") == "refused"
    assert line_problem("You can't go there.", "I can't help with that request.") == "refused"


def test_gender_switch_may_replace_pronoun_symbols():
    src = "As I caught sight of {PAWN_nameShortPossessive} unclothed form, my eyes lingered on {PAWN_possessive} small breasts."
    ok = "Als ich {PAWN_nameShortPossessive} nackten Körper sah, blieb mein Blick kurz an {PAWN_gender ? seinen : ihren} kleinen Brüsten hängen."
    assert masking.placeholders_ok(src, ok)
    # the name must stay; a switch for another pawn does not count; pronouns of other pawns still required
    assert not masking.placeholders_ok(src, ok.replace("{PAWN_nameShortPossessive}", "{PAWN_gender ? sein : ihr}"))
    assert not masking.placeholders_ok(src, ok.replace("{PAWN_gender", "{OBSERVER_gender"))
    assert not masking.placeholders_ok("{A_nameDef} saw {B_possessive} hat", "{A_nameDef} sah {A_gender ? seinen : ihren} Hut")


def test_name_symbol_variants_of_same_pawn():
    src = "{PAWN_nameShortPossessive} is standing there naked and {PAWN_possessive} face is red."
    de = "{PAWN_nameShort} steht nackt da, und {PAWN_gender ? sein : ihr} Gesicht ist rot."
    assert masking.placeholders_ok(src, de)
    # the pawn's name must still appear as a name; another pawn's name does not count
    assert not masking.placeholders_ok(src, "{PAWN_gender ? Er : Sie} steht nackt da.")
    assert not masking.placeholders_ok(src, "{OBSERVER_nameShort} steht nackt da, {PAWN_gender ? sein : ihr} Gesicht.")
    # a pronoun may be expressed through the pawn's name
    assert masking.placeholders_ok("I saw {PAWN_objective} there.", "Ich habe {PAWN_nameShort} dort gesehen.")


def test_more_pawn_symbols_accepted():
    assert masking.placeholders_ok("I saw {PAWN_nameShort} hide {PAWN_possessive} body.",
                                   "Ich sah, wie {PAWN_subjective} – {PAWN_nameShort} – {PAWN_gender ? seinen : ihren} Körper verbarg.")
    assert masking.placeholders_ok("{PAWN_nameShort} covered {PAWN_reflexive}.", "{PAWN_nameShort} bedeckte sich.")
    assert masking.placeholders_ok("I saw {PAWN_nameShort}.", "Ich sah {PAWN_nameShortPossessive} Blick.")


def test_unapologetic_is_not_a_refusal():
    src = "As I stood there, naked and unapologetic, I noticed {PAWN_nameShortPossessive} glance."
    de = "Wie ich so dastand, nackt und ohne mich zu entschuldigen, bemerkte ich {PAWN_nameShortPossessive} Blick."
    assert refusal.line_problem(src, de) is None


def test_restore_edge_codes_and_apply_response_and_revalidate(tmp_path):
    from lokingual.core.memory import FAILED
    from lokingual.core.translator import REASON_SHIFTED
    from lokingual.core.workspace import _line_ok, _refusal_ok

    s1 = "{fi}«Какого...Он действительно хочет, чтобы я сделала это?»"
    d1 = "«Was zum...Er will wirklich, dass ich das tue?»"
    s2 = "{fi}« Нашла!»"
    d2 = "Gefunden!"
    s3 = "{pop[25]}{^}Бу!{.}{.}"
    d3 = "Buh!{.}{.}"
    s_broken = "{|}{I[25]}Что-то неладное творится..."
    d_broken = "{|}{I[25}Hier geht etwas Seltsames vor..."
    s_mid = "Привет, {fi}мир!"
    d_mid = "Hallo, Welt!"

    assert masking.restore_edge_codes(s1, d1) == "{fi}" + d1
    assert masking.restore_edge_codes(s2, d2) == "{fi}«Gefunden!»"
    assert masking.restore_edge_codes(s3, d3) == "{pop[25]}{^}Buh!{.}{.}"
    assert masking.restore_edge_codes(s3, "Buh!") == "{pop[25]}{^}Buh!{.}{.}"
    assert masking.restore_edge_codes("{pop[25]} {^}Бу!", "Buh!") == "{pop[25]} {^}Buh!"
    # a code of the run also starts a later line (RPG Maker {>} per line): still restored
    s_lines = "{>}{i[1624]}Drenched: Flode is wet.\n{>}Her speed drops."
    want = "{>}{i[1624]}Durchnässt: Flode ist nass.\n{>}Ihr Tempo sinkt."
    assert masking.restore_edge_codes(s_lines, "Durchnässt: Flode ist nass.\n{>}Ihr Tempo sinkt.") == want
    # only part of the run kept: the rest is put back
    assert masking.restore_edge_codes(s_lines, "{>}Durchnässt: Flode ist nass.\n{>}Ihr Tempo sinkt.") == want
    assert masking.restore_edge_codes(s3, "Buh!{.}") == "{pop[25]}{^}Buh!{.}{.}"
    # every code still there (moved): unchanged
    assert masking.restore_edge_codes(s_lines, "Durchnässt {>}{i[1624]}: nass.\n{>}Tempo.") \
        == "Durchnässt {>}{i[1624]}: nass.\n{>}Tempo."
    # Broken code, single broken code, code in the middle, or code already in translation: unchanged
    assert masking.restore_edge_codes(s_broken, d_broken) == d_broken
    assert masking.restore_edge_codes("{I[25]}Что-то...", "{I[25}Hier...") == "{I[25}Hier..."
    assert masking.restore_edge_codes(s_mid, d_mid) == d_mid
    assert masking.restore_edge_codes("{fi}Привет!", "Hallo {fi}!") == "Hallo {fi}!"
    assert masking.restore_edge_codes(s2, "   ") == "   "

    # apply_response: 3 real lines repaired -> TRANSLATED, broken {I[25} and middle code stay FAILED
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    batch = make_batches([s1, s2, s3, s_broken, s_mid], 4000)[0]
    ids = [item[0] for item in batch.items]
    resp = "\n".join(f"{i}\t{t}" for i, t in zip(ids, [d1, d2, d3, d_broken, d_mid]))
    ok, ref, bad = apply_response(batch, resp, mem, "m1", "hub")
    assert (ok, ref, bad) == (3, 0, 2)
    assert mem.status(s1) == TRANSLATED and mem.translation(s1) == "{fi}" + d1
    assert mem.status(s2) == TRANSLATED and mem.translation(s2) == "{fi}«Gefunden!»"
    assert mem.status(s3) == TRANSLATED and mem.translation(s3) == "{pop[25]}{^}Buh!{.}{.}"
    assert mem.status(s_broken) == FAILED
    assert mem.status(s_mid) == FAILED

    # revalidate repairs stored failed entries and promotes the fixed text as dst
    mem2 = TranslationMemory(str(tmp_path / "m2.json"), "de")
    mem2.set(s2, d2, FAILED, "m1", "hub", reason="placeholder missing: {fi}")
    mem2.set(s3, d3, FAILED, "m1", "hub", reason="placeholder missing: {pop[25]}, {^}")
    mem2.set(s_broken, d_broken, FAILED, "m1", "hub", reason="placeholder missing: {I[25]}")
    mem2.set(s_mid, d_mid, FAILED, "m1", "hub", reason="placeholder missing: {fi}")
    mem2.set("{fi}Да.", "Nein, niemals!", FAILED, "m1", "hub", reason=REASON_SHIFTED)
    assert mem2.revalidate(_line_ok, _refusal_ok, masking.restore_edge_codes) == 2
    e2 = mem2.get(s2)
    assert (e2["status"], e2["dst"], e2["model"], e2["provider"], e2["revalidated"]) == (
        TRANSLATED, "{fi}«Gefunden!»", "m1", "hub", True
    )
    assert "fail_reason" not in e2
    assert mem2.translation(s3) == "{pop[25]}{^}Buh!{.}{.}"
    assert mem2.status(s_broken) == FAILED
    assert mem2.status(s_mid) == FAILED
    assert mem2.status("{fi}Да.") == FAILED


def test_suggestion_offers_last_output_for_wording_refusal_only():
    from lokingual.core.memory import BLOCKED_PREFIX
    from lokingual.core.translator import REASON_BATCH_REFUSED, REASON_BLOCKED
    from lokingual.core.workspace import Workspace

    # Refused line with wording reason -> offered
    f_wording = Workspace.entry_fields("Пойдём домой.", {
        "status": REFUSED,
        "last_output": "Ich werde dir dabei nicht helfen.",
        "fail_reason": 'refusal wording: "nicht helfen"',
    })
    assert (f_wording["suggestion_source"], f_wording["suggestion_text"]) == (
        "last_output", "Ich werde dir dabei nicht helfen."
    )

    # Whole-batch refusal -> not offered
    f_batch = Workspace.entry_fields("Пойдём домой.", {
        "status": REFUSED,
        "last_output": "I cannot assist with this request.",
        "fail_reason": REASON_BATCH_REFUSED,
    })
    assert (f_batch["suggestion_source"], f_batch["suggestion_text"]) == ("", "")

    # Content-policy block -> not offered
    f_blocked = Workspace.entry_fields("Пойдём домой.", {
        "status": REFUSED,
        "last_output": f"{BLOCKED_PREFIX} safety filter",
        "fail_reason": REASON_BLOCKED,
    })
    assert (f_blocked["suggestion_source"], f_blocked["suggestion_text"]) == ("", "")

    # Old entry without fail_reason keeps looks_like_refusal guard
    f_legacy_ref = Workspace.entry_fields("Пойдём домой.", {
        "status": REFUSED,
        "last_output": "I'm sorry, I can't help with that.",
    })
    assert (f_legacy_ref["suggestion_source"], f_legacy_ref["suggestion_text"]) == ("", "")
    f_legacy_ok = Workspace.entry_fields("Sorry, [recipient].", {
        "status": REFUSED,
        "last_output": "Tut mir leid, [recipient].",
    })
    assert (f_legacy_ok["suggestion_source"], f_legacy_ok["suggestion_text"]) == (
        "last_output", "Tut mir leid, [recipient]."
    )


def test_restore_edge_codes_puts_back_dropped_quotes_with_the_code():
    from lokingual.core.masking import restore_edge_codes
    assert restore_edge_codes("{fi}« Нашла!»", "Gefunden!") == "{fi}«Gefunden!»"
    assert restore_edge_codes("{fi}«Почему именно в этот момент?» ", "«Warum ausgerechnet jetzt?»") \
        == "{fi}«Warum ausgerechnet jetzt?»"
    assert restore_edge_codes("{fi}«Он ушёл.»", "Er ist weg.»") == "{fi}«Er ist weg.»"
    assert restore_edge_codes("{fi}Он ушёл.", "Er ist weg.") == "{fi}Er ist weg."      # no quotes in source
