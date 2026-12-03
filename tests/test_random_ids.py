"""Tests for non-sequential deterministic 3-character batch item IDs."""
from __future__ import annotations

import re

from lokingual.core.memory import FAILED, TRANSLATED, TranslationMemory
from lokingual.core.translator import (
    PROMPT,
    PROMPT_LIMITS,
    REASON_SHIFTED,
    _ID_DIGITS,
    _ID_LETTERS,
    _ID_SPACE,
    _LINE,
    _STRICT_LINE,
    _answers_shifted,
    _item_id,
    apply_response,
    make_batches,
)

ID_RE = re.compile(r"^[a-km-np-z][2-9][a-km-np-z]$")


def _id_index(item_id: str) -> int:
    c1 = _ID_LETTERS.index(item_id[0])
    d = _ID_DIGITS.index(item_id[1])
    c2 = _ID_LETTERS.index(item_id[2])
    return (c1 * len(_ID_DIGITS) + d) * len(_ID_LETTERS) + c2


def _colliding_distinct_texts() -> tuple[str, str]:
    seen: dict[str, str] = {}
    for idx in range(_ID_SPACE + 2):
        candidate = f"Distinct source sentence #{idx} for collision test."
        cid = _item_id(candidate, set())
        if cid in seen:
            return seen[cid], candidate
        seen[cid] = candidate
    raise AssertionError("expected pigeonhole collision within ID space")


def test_format_regex_and_parser_patterns():
    for i in range(300):
        gid = _item_id(f"Sample text {i}", set())
        assert ID_RE.match(gid)
        assert not set(gid) & {"l", "o", "0", "1"}

    for valid in ("k7q", "a2a", "z9z", "m5n", "K7Q", "A2Z"):
        m_strict = _STRICT_LINE.match(f"  {valid}\tÜbersetzung")
        assert m_strict is not None and m_strict.groups() == (valid, "Übersetzung")
        for sep in ("\t", " | ", ": ", "   "):
            m_lenient = _LINE.match(f"{valid}{sep}Übersetzung")
            assert m_lenient is not None and m_lenient.groups() == (valid, "Übersetzung")

    invalid_ids = (
        "0",
        "1",
        "9",
        "a",
        "f",
        "1a",
        "c8",
        "l2a",
        "a2l",
        "L2A",
        "o2a",
        "a2o",
        "O2A",
        "a0b",
        "a1b",
        "k7",
        "k7qx",
        "ab2",
        "2ab",
        "234",
        "abc",
    )
    for bad in invalid_ids:
        assert _STRICT_LINE.match(f"{bad}\tText") is None
        assert _LINE.match(f"{bad}\tText") is None
        assert _LINE.match(f"{bad}: Text") is None


def test_unique_ids_in_batch_of_200_including_collision_without_duplicate_texts():
    t1, t2 = _colliding_distinct_texts()
    assert t1 != t2
    base_id = _item_id(t1, set())
    assert _item_id(t2, set()) == base_id

    texts = [t1, t2] + [f"Dialogue line {i}: The trader arrived at dawn." for i in range(198)]
    assert len(texts) == 200
    assert len(set(texts)) == 200

    (batch,) = make_batches(texts, token_budget=100_000)
    ids = [i for i, *_ in batch.items]
    assert len(ids) == 200
    assert len(set(ids)) == 200
    assert all(ID_RE.match(i) for i in ids)
    assert ids[0] == base_id
    assert ids[1] != base_id
    assert _id_index(ids[1]) == (_id_index(base_id) + 1) % _ID_SPACE

    # Multi-step collision chain advances to the next free combination deterministically
    used = {base_id, ids[1]}
    third = _item_id(t2, used)
    assert ID_RE.match(third)
    assert _id_index(third) == (_id_index(base_id) + 2) % _ID_SPACE
    assert len(used) == 3


def test_ids_are_deterministic_per_batch():
    t1, t2 = _colliding_distinct_texts()
    texts = [t1, t2] + [f"Deterministic line {i}" for i in range(40)]

    b1 = make_batches(texts, token_budget=50_000)[0]
    b2 = make_batches(texts, token_budget=50_000)[0]
    assert [i for i, *_ in b1.items] == [i for i, *_ in b2.items]

    # Same text at the start of another batch receives the same hash-derived ID
    other = make_batches([texts[5], "Another sentence."], token_budget=50_000)[0]
    assert other.items[0][0] == _item_id(texts[5], set())


def test_ids_are_not_sequential():
    texts = [f"Sequential input text number {i}." for i in range(30)]
    (batch,) = make_batches(texts, token_budget=50_000)
    ids = [i for i, *_ in batch.items]
    indices = [_id_index(i) for i in ids]
    steps = [(b - a) % _ID_SPACE for a, b in zip(indices, indices[1:])]

    assert steps != [1] * len(steps)
    assert len(set(steps)) > 5
    assert ids != sorted(ids)


def test_shifted_answer_is_still_caught_by_answers_shifted(tmp_path):
    srcs = [
        "Да.",
        "{fi}«Поддельные ID — редкая вещь.»",
        "Никаких.",
        "[INITIATOR_nameDef] waved at {0}.",
    ]
    (batch,) = make_batches(srcs, token_budget=5000)
    ids = [i for i, *_ in batch.items]

    # Model placed a context translation under ids[0] and shifted each real translation one ID down
    shifted_lines = [
        f"{ids[0]}\tGefälschte Ausweise brauchen Marker aus dem Register.",
        f"{ids[1]}\tJa.",
        f"{ids[2]}\t{{fi}}«Gefälschte IDs sind selten.»",
        f"{ids[3]}\tKeine.",
    ]
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    ok, ref, bad = apply_response(batch, "\n".join(shifted_lines), mem, "m1")
    assert (ok, ref, bad) == (0, 0, 4)
    for s in srcs:
        assert mem.status(s) == FAILED
        assert mem.get(s)["fail_reason"] == REASON_SHIFTED
        assert mem.translation(s) is None

    # Direct check on _answers_shifted with non-sequential 3-char IDs
    results = {
        ids[0]: (srcs[0], "Gefälschte Ausweise brauchen Marker aus dem Register.", None, ""),
        ids[1]: (srcs[1], "Ja.", FAILED, "placeholder missing: {fi}"),
        ids[2]: (srcs[2], "{fi}«Gefälschte IDs sind selten.»", FAILED, "unexpected placeholder: {fi}"),
        ids[3]: (srcs[3], "Keine.", FAILED, "placeholder missing: [INITIATOR_nameDef], {0}"),
    }
    assert _answers_shifted(ids, results) is True


def test_extra_line_without_valid_id_does_not_move_other_translations(tmp_path):
    srcs = ["Yes.", "No.", "Wait here, {0}.", "[INITIATOR_nameDef] smiled."]
    contexts = {"No.": ["Noemi: Do you have any guesses?"]}
    (batch,) = make_batches(srcs, token_budget=5000, contexts=contexts)
    ids = [i for i, *_ in batch.items]

    payload = batch.payload()
    assert f"# Before ID {ids[1]} (context only, do not translate): «Noemi: Do you have any guesses?»" in payload

    unused_id = next(
        cand for cand in (_item_id(f"unused-{k}", set()) for k in range(50)) if cand not in set(ids)
    )
    response = "\n".join([
        f"{ids[0]}\tJa.",
        "# Before ID echoed as comment",
        "Noemi: Hast du irgendwelche Vermutungen?",
        "1\tNoemi: Hast du irgendwelche Vermutungen?",
        f"{unused_id}\tÜbersetzung einer fremden ID.",
        f"{ids[1]}\tNein.",
        f"{ids[2]}\tWarte hier, {{0}}.",
        f"{ids[3]}\t[A_nameDef] lächelte.",
    ])

    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    ok, ref, bad = apply_response(batch, response, mem, "m1")
    assert (ok, ref, bad) == (4, 0, 0)
    assert mem.translation("Yes.") == "Ja."
    assert mem.translation("No.") == "Nein."
    assert mem.translation("Wait here, {0}.") == "Warte hier, {0}."
    assert mem.translation("[INITIATOR_nameDef] smiled.") == "[INITIATOR_nameDef] lächelte."


def test_round_trip_through_apply_response_and_prompt_consistency(tmp_path):
    for prompt in (PROMPT, PROMPT_LIMITS):
        assert "Copy each ID exactly from the line it belongs to." in prompt

    srcs = [
        "[INITIATOR_nameDef] greeted [RECIPIENT_nameDef].",
        "First line.\\n\nSecond line.",
        "Save {0}",
    ]
    limits = {"Save {0}": 20}
    contexts = {"Save {0}": ["Menu button"]}
    references = {"Save {0}": {"French": "Sauvegarder {0}"}}
    (batch,) = make_batches(srcs, token_budget=5000, max_chars=limits.get, contexts=contexts, references=references)
    ids = [i for i, *_ in batch.items]
    assert all(ID_RE.match(i) for i in ids)

    payload = batch.payload()
    assert f"# Before ID {ids[2]} (context only, do not translate): «Menu button»" in payload
    assert f"# Reference (French, may be inaccurate) for ID {ids[2]}: Sauvegarder {{0}}" in payload
    assert f"{ids[2]}\t20\tSave {{0}}" in payload

    # Out-of-order response, uppercase ID on one line, echoed MAX on limited line
    response = "\n".join([
        f"{ids[2].upper()}\t20\tSpeichere {{0}}",
        f"{ids[0]}\t[A_nameDef] grüßte [B_nameDef].",
        f"{ids[1]}\tErste Zeile.\\n<br>Zweite Zeile.",
    ])
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    ok, ref, bad = apply_response(batch, response, mem, "test-model", provider="hub")
    assert (ok, ref, bad) == (3, 0, 0)
    assert mem.status(srcs[0]) == TRANSLATED
    assert mem.translation(srcs[0]) == "[INITIATOR_nameDef] grüßte [RECIPIENT_nameDef]."
    assert mem.translation(srcs[1]) == "First line.\\n\nSecond line.".replace("First line.", "Erste Zeile.").replace(
        "Second line.", "Zweite Zeile."
    )
    assert mem.translation(srcs[2]) == "Speichere {0}"
