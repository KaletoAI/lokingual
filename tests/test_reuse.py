"""Reuse of existing translations (exact after normalising, similar as context) and the
revalidation of false refusals."""
import random
import time

import pytest

from lokingual.core import reuse
from lokingual.core.llm import Usage
from lokingual.core.memory import BLOCKED_PREFIX, REFUSED, REUSE, REVIEWED, TRANSLATED, TranslationMemory
from lokingual.core.reuse import ReuseIndex, map_translation, normalize
from lokingual.core.translator import CONTEXT_CHARS, SIMILAR_HEAD, Batch, batch_payload, similar_line, translate
from lokingual.core.units import TextUnit

from test_selection import env, ws                                   # noqa: F401 (pytest fixtures)


def _units(*texts):
    return [TextUnit("mod", "keyed", f"K{i}", t) for i, t in enumerate(texts)]


# ------------------------------------------------------------------ normalize
def test_normalize_case_space_punctuation_and_placeholder_names():
    assert normalize("{PAWN_nameShort} smiled.") == normalize("{OBSERVED_nameShort}   Smiled") \
        == "{A_nameShort} smiled"
    assert normalize("[INITIATOR_nameDef] hit [RECIPIENT_nameDef]") == "[A_nameDef] hit [B_nameDef]"
    assert normalize("{0} died") == normalize("{1} died!")
    assert normalize("[A_x] and {B_y}") != normalize("{A_x} and [B_y]")         # bracket kind kept
    assert normalize("[PAWN_nameDef] ate") != normalize("[PAWN_pronoun] ate")    # symbol kept
    assert normalize("line one\nline two") != normalize("line one line two")     # line breaks matter
    assert normalize("[saw] it") != normalize("[ate] it")                       # rule words are not pawns


# -------------------------------------------------------------- map back
def test_map_translation_renames_placeholders():
    assert map_translation("{OBSERVED_nameShort} smiled!", "{PAWN_nameShort} smiled.",
                           "{PAWN_nameShort} lächelte. {PAWN_gender ? Er : Sie} war froh.") == \
        "{OBSERVED_nameShort} lächelte. {OBSERVED_gender ? Er : Sie} war froh!"
    # positional: the first pawn of the reused source becomes the first pawn of the new one
    assert map_translation("[INITIATOR_nameDef] hit [RECIPIENT_nameDef]",
                           "[RECIPIENT_nameDef] hit [INITIATOR_nameDef]",
                           "[RECIPIENT_nameDef] schlug [INITIATOR_nameDef]") == \
        "[INITIATOR_nameDef] schlug [RECIPIENT_nameDef]"
    assert map_translation("{1} died", "{0} died", "{0} ist gestorben") == "{1} ist gestorben"


def test_map_translation_case_and_punctuation():
    assert map_translation("hello there", "Hello there", "Hallo da") == "hallo da"
    assert map_translation("Dance", "dance", "Tanz") == "Tanz"                  # noun stays capitalised
    assert map_translation("default", "Default:", "Standard:") == "standard"


def test_map_translation_refuses_ambiguous_cases():
    assert map_translation("Hello", "Hello.", "Hallo!") is None                 # punctuation changed: unclear
    # the translation uses a pawn the reused source does not have
    assert map_translation("{OTHER_nameDef} ate", "{PAWN_nameDef} ate", "{PAWN_nameDef} aß mit {X_nameDef}") is None
    assert map_translation("Something else", "Hello", "Hallo") is None


# ------------------------------------------------------------------- index
def test_index_exact_and_similar():
    idx = ReuseIndex([("{PAWN_nameShort} smiled.", "{PAWN_nameShort} lächelte."),
                      ("The raiders are coming from the north tonight.", "Die Angreifer kommen heute Nacht aus dem Norden."),
                      ("{0} won {1}", "{0} gewann {1}")])
    m = idx.exact_match("{OBSERVED_nameShort} smiled.")
    assert m.translation == "{OBSERVED_nameShort} lächelte." and m.source == "{PAWN_nameShort} smiled." \
        and m.score == 1.0
    assert idx.exact_match("{PAWN_nameShort} smiled.") is None                  # itself is no reuse
    s = idx.similar("The raiders are coming from the south tonight.")
    assert s is not None and s.score >= 0.9 and s.translation.startswith("Die Angreifer")
    assert idx.similar("Completely different text that has nothing in common") is None
    assert idx.similar("{0} on {1}") is None                                    # too short for fuzzy


def test_index_prefers_reviewed(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Open the door", "Tür auf", TRANSLATED, "m")
    mem.review("open the door", "Öffne die Tür")
    assert ReuseIndex.from_memory(mem).exact_match("Open the door!").translation == "Öffne die Tür!"


def test_similar_is_fast_for_large_memories():
    rnd = random.Random(1)
    words = [f"w{i}" for i in range(3000)] + ["the", "a", "of", "[PAWN_nameDef]", "{0}"] * 50

    def sent():
        return " ".join(rnd.choice(words) for _ in range(rnd.randint(4, 16)))
    docs = [(sent(), "x") for _ in range(30000)]
    t = time.perf_counter()
    idx = ReuseIndex(docs)
    queries = [sent() for _ in range(2500)] + [d[0] + " w1" for d in docs[:500]]
    found = sum(1 for q in queries if idx.similar(q))
    assert time.perf_counter() - t < 15                                         # ~1-2 s on a normal machine
    assert found >= 400


# ------------------------------------------------------------------ memory
def test_memory_reuse_marks_entry(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    assert mem.reuse("Hello!", "Hallo!", "Hello.")
    e = mem.get("Hello!")
    assert (e["status"], e["model"], e["reused_from"], e["dst"]) == (TRANSLATED, REUSE, "Hello.", "Hallo!")
    assert not mem.reuse("Hello!", "Servus", "x")                               # never replaces a translation
    mem.review("Hello!", "Grüß dich!")
    assert "reused_from" not in mem.get("Hello!")


def test_revalidate_promotes_false_refusals(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    src = "Sorry to hear that, [recipient]. What was your dream about?"
    mem.set(src, "Das tut mir leid, [recipient]. Wovon hast du geträumt?", REFUSED, "m1", "p1")
    mem.set("Hi", "I'm sorry, I can't help with that.", REFUSED, "m1", "p1")
    mem.set("Kiss [PAWN_nameDef]", f"{BLOCKED_PREFIX} filtered", REFUSED, "m1", "p1")
    from lokingual.core.workspace import _line_ok, _refusal_ok
    assert mem.revalidate(_line_ok) == 0                                        # without refused checker: old behaviour
    assert mem.revalidate(_line_ok, _refusal_ok) == 1
    e = mem.get(src)
    assert (e["status"], e["model"], e["provider"], e.get("revalidated")) == (TRANSLATED, "m1", "p1", True)
    assert "refused_by" not in e
    assert mem.status("Hi") == REFUSED and mem.status("Kiss [PAWN_nameDef]") == REFUSED


# ------------------------------------------------------------- translator
def test_similar_context_line_within_budget(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    idx = ReuseIndex([("The raiders are coming from the north tonight.", "Die Angreifer kommen heute Nacht aus dem Norden."),
                      ("The traders are coming from the north tonight.", "Die Händler kommen heute Nacht aus dem Norden."),
                      ("The raiders are leaving to the north tonight.", "Die Angreifer ziehen heute Nacht nach Norden."),
                      ])
    texts = ["The raiders are coming from the south tonight.", "The traders are coming from the west tonight.",
             "The raiders are leaving to the south tonight."]
    line = similar_line(texts, idx.similar, target="DE")
    assert line.startswith(SIMILAR_HEAD) and line.count("EN: ") == 2 and "=> DE: Die " in line
    assert similar_line(texts, idx.similar, used=CONTEXT_CHARS - 50, target="DE") == ""    # no room left
    assert similar_line(texts, None) == ""
    b = Batch([("0", texts[0], texts[0], {})])
    payload = batch_payload(b, None, mem, idx.similar, "DE")
    assert payload.splitlines()[0].startswith("# Similar translated") and payload.splitlines()[1] == f"0\t{texts[0]}"
    assert len(payload.splitlines()[0]) <= CONTEXT_CHARS


def test_translate_sends_similar_context(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    idx = ReuseIndex([("The raiders are coming from the north tonight.", "Die Angreifer kommen heute Nacht aus dem Norden.")])
    sent = []

    class P:
        def chat(self, model, system, user):
            sent.append(user)
            items = [l.split("\t", 1) for l in user.splitlines() if not l.startswith("#")]
            return "\n".join(f"{i}\tDE {t}" for i, t in items), Usage(1, 1)
    translate(_units("The raiders are coming from the south tonight."), mem, P(), ["m"], language="German",
              log=lambda *_: None, similar=idx.similar, target="DE")
    assert sent[0].startswith(SIMILAR_HEAD) and "Norden" in sent[0]
    assert mem.translation("The raiders are coming from the south tonight.").startswith("DE ")


# --------------------------------------------------------------- workspace
def test_workspace_reuse_report_and_apply(ws):
    # "Hello {0} from alpha" is a keyed string of the fake install; translate a variant of it
    ws.memory.set("hello {1} from alpha!", "Hallo {1} von alpha!", TRANSLATED, "m", "p")
    ws.memory.save()
    rep = ws.reuse_report(None, None)
    assert rep.exact == 1 and rep.saved_tokens > 0
    assert rep.examples[0][:2] == ("Hello {0} from alpha", "hello {1} from alpha!")
    before = ws.estimate()[0]
    assert rep.remaining == before - 1
    assert ws.apply_reuse(None) == 1
    e = ws.memory.get("Hello {0} from alpha")
    assert (e["dst"], e["model"], e["reused_from"]) == ("Hallo {0} von alpha", REUSE, "hello {1} from alpha!")
    assert ws.estimate()[0] == before - 1 and ws.reuse_report().exact == 0
    row = next(r for r in ws.strings() if r["source"] == "Hello {0} from alpha")
    assert row["model"] == REUSE and row["reused_from"] == "hello {1} from alpha!"
    assert ws.models()[REUSE] == 1
    assert TranslationMemory(ws.memory.path, "de").get("Hello {0} from alpha")["model"] == REUSE    # saved


def test_workspace_review_offers_similar_suggestion(ws):
    src = next(r["source"] for r in ws.strings() if r["source"].startswith("[INITIATOR_nameDef] waved"))
    ws.memory.set(src.replace("waved at", "waved at the"), "[INITIATOR_nameDef] winkte dem X zu.", TRANSLATED, "m")
    row = next(r for r in ws.strings() if r["source"] == src)
    assert row["suggestion_source"] == "similar" and row["suggestion_text"] == "[INITIATOR_nameDef] winkte dem X zu."
    assert row["similar_source"] == src.replace("waved at", "waved at the")
    assert ws.reuse_report().fuzzy >= 1


def test_workspace_open_revalidates_false_refusal(ws):
    from lokingual.core.workspace import Workspace
    src = "Sorry, [recipient] — I don't know."
    ws.memory.set(src, "Tut mir leid, [recipient] — ich weiß nicht.", REFUSED, "m1", "hub")
    ws.memory.save()
    again = Workspace(ws.cfg, "rimworld")
    assert again.revalidated == 1 and again.memory.status(src) == TRANSLATED
    assert TranslationMemory(ws.memory.path, "de").status(src) == TRANSLATED


@pytest.mark.parametrize("reviewed", [False, True])
def test_reuse_takes_reviewed_translations(ws, reviewed):
    if reviewed:
        ws.memory.review("HELLO {7} FROM ALPHA", "HALLO {7} VON ALPHA")
    else:
        ws.memory.set("HELLO {7} FROM ALPHA", "HALLO {7} VON ALPHA", TRANSLATED, "m")
    assert ws.apply_reuse() == 1
    assert ws.memory.translation("Hello {0} from alpha") == "HALLO {0} VON ALPHA"
    assert ws.memory.status("HELLO {7} FROM ALPHA") == (REVIEWED if reviewed else TRANSLATED)


# ------------------------------------------------------- review follow-ups
def test_map_translation_keeps_acronym_case():
    assert map_translation("ok", "OK", "OK") == "OK"                          # not "oK"
    assert map_translation("dance", "Dance", "Tanz") == "tanz"                 # ordinary first letter


def test_normalize_keeps_questions_apart():
    assert normalize("You are ready?") != normalize("You are ready.")
    assert normalize("Ready?!") == normalize("Ready?") == "ready?"
    assert normalize("Hello.") == normalize("Hello!") == "hello"
    idx = ReuseIndex([("You are ready?", "Bist du bereit?")])
    assert idx.exact_match("You are ready.") is None
    assert idx.exact_match("you are ready?").translation == "bist du bereit?"


def test_revalidate_clears_all_refused_by(tmp_path):
    from lokingual.core.workspace import _line_ok, _refusal_ok
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    src = "Sorry, [recipient]... [winning_ending]"
    mem.set(src, None, REFUSED, "flash", "p")                                  # refused, no output kept
    mem.set(src, "Tut mir leid, [recipient]... [winning_ending]", REFUSED, "large", "p")
    assert mem.get(src)["refused_by"] == ["flash", "large"]
    assert mem.revalidate(_line_ok, _refusal_ok) == 1
    e = mem.get(src)
    assert e["status"] == TRANSLATED and "refused_by" not in e                 # the old refusals were false
    # an entry promoted by the earlier code (kept the other model's refusal) is cleaned up
    src2 = "Sorry, [recipient]. I lost."
    mem.set(src2, "Tut mir leid, [recipient]. Ich habe verloren.", REFUSED, "large", "p")
    e2 = mem.get(src2)
    e2.update(status=TRANSLATED, dst=e2["last_output"], model="large", revalidated=True, refused_by=["flash"])
    assert mem.revalidate(_line_ok, _refusal_ok) == 1 and "refused_by" not in mem.get(src2)
    assert mem.revalidate(_line_ok, _refusal_ok) == 0


def test_reuse_skips_switch_for_literal_mod(ws, monkeypatch):
    """A text of a mod that replaces its tokens literally never takes over a gender switch."""
    src = "{PAWN_nameShort} smiled at me."
    ws.memory.set("{OBSERVED_nameShort} smiled at me.", "{OBSERVED_nameShort} lächelte {OBSERVED_gender ? mich : mich} an.",
                  TRANSLATED, "m", "p")
    monkeypatch.setattr(ws, "strings_for", lambda *a, **k: [src])
    monkeypatch.setattr(ws, "_literals", lambda: {src: "{PAWN_nameShort}"})
    assert ws.reuse_report().exact == 0
    assert ws.apply_reuse() == 0
    monkeypatch.setattr(ws, "_literals", lambda: {})
    assert ws.reuse_report().exact == 1
    assert ws.apply_reuse() == 1
    assert ws.memory.translation(src) == "{PAWN_nameShort} lächelte {PAWN_gender ? mich : mich} an."
