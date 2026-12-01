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
    ok, ref, bad = apply_response(b, "0\tHallo", mem, "m")       # placeholder lost, 2nd missing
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

    def fake(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    try:
        OpenAICompatible("http://h/v1", "k").chat("m", "s", "u")
    except ContentBlocked:
        pass
    else:
        raise AssertionError("expected ContentBlocked")

    def fake_auth(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b'{"error":"invalid api key"}'))
    monkeypatch.setattr(urllib.request, "urlopen", fake_auth)
    try:
        OpenAICompatible("http://h/v1", "k").chat("m", "s", "u")
    except AuthError as e:
        assert not isinstance(e, ContentBlocked)
