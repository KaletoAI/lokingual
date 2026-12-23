"""Findings of the final review (2026-12): mass rejections, short outages, paid answers, limits on reviews."""
import re

import pytest

from lokingual.core.llm import AuthError, BadRequest, TransientError, Usage
from lokingual.core.masking import restore_edge_codes
from lokingual.core.memory import FAILED, OPEN, REVIEWED, TRANSLATED, TranslationMemory
from lokingual.core.units import TextUnit
from lokingual.core.translator import translate
from lokingual.plugins.renpy import HEADER, OUTPUT_NAME, _older_builds


def _units(n):
    return [TextUnit("mod", "keyed", f"K{i}", f"Room number {i} is here") for i in range(n)]


def _echo(user):
    out = []
    for line in user.splitlines():
        m = re.match(r"^(\w+)\t(Room number \d+ is here)", line)
        if m:
            out.append(f"{m.group(1)}\tRaum {re.search(r'[0-9]+ is', m.group(2)).group(0)[:-3]} ist hier")
    return "\n".join(out)


class Provider:
    def __init__(self, fn):
        self.fn, self.calls = fn, 0

    def chat(self, model, system, user):
        self.calls += 1
        return self.fn(self.calls, user), Usage(10, 10)


def _run(tmp_path, n, fn, parallel, budget=200):
    mem, p, log = TranslationMemory(str(tmp_path / "m.sqlite"), "de"), Provider(fn), []
    error = st = None
    try:
        st = translate(_units(n), mem, p, ["m"], language="German", token_budget=budget, log=log.append,
                       parallel=parallel)
    except Exception as e:
        error = e
    return mem, p, st, error, log


def _count(mem, status):
    return sum(e.get("status") == status for e in mem.entries.values())


@pytest.mark.parametrize("parallel", [1, 4])
def test_provider_that_starts_rejecting_everything_costs_few_requests_and_marks_nothing(tmp_path, parallel):
    def fn(call, user):
        if call == 1:
            return _echo(user)
        raise BadRequest("Your credit balance is too low", status=400, detail="Your credit balance is too low")

    mem, p, _st, error, _log = _run(tmp_path, 600, fn, parallel, budget=600)
    assert isinstance(error, BadRequest) and p.calls < 50
    assert _count(mem, FAILED) == 0 and _count(mem, TRANSLATED) > 0


@pytest.mark.parametrize("parallel", [1, 3])
def test_a_bad_text_in_each_of_the_first_batches_does_not_end_the_run(tmp_path, parallel):
    bad = [f"number {k} is" for k in range(5, 200, 15)]

    def fn(_call, user):
        if any(b in user for b in bad):
            raise BadRequest("bad char", status=400, detail="bad char")
        return _echo(user)

    mem, _p, st, error, _log = _run(tmp_path, 200, fn, parallel)
    assert error is None and st.failed == len(bad) and st.ok == 200 - len(bad)


def test_wrong_setting_marks_nothing(tmp_path):
    def fn(_call, _user):
        raise BadRequest("unknown parameter", status=400)

    mem, p, _st, error, _log = _run(tmp_path, 200, fn, 1)
    assert isinstance(error, BadRequest) and p.calls <= 12 and mem.entries == {}


def test_one_short_outage_does_not_end_a_parallel_run(tmp_path):
    def fn(call, user):
        if 2 <= call <= 7:
            raise TransientError("connection failed: connection reset by peer")
        return _echo(user)

    _mem, _p, st, error, log = _run(tmp_path, 400, fn, 6)
    assert error is None and st.ok >= 250 and not any("in a row" in line for line in log)


@pytest.mark.parametrize("parallel", [1, 6])
def test_a_lasting_outage_still_ends_the_run(tmp_path, parallel):
    def fn(_call, _user):
        raise TransientError("connection failed")

    _mem, p, _st, error, log = _run(tmp_path, 2000, fn, parallel)
    assert error is None and p.calls <= 5 * parallel + parallel and any("in a row" in line for line in log)


def test_paid_answer_is_kept_when_splitting_the_first_batch_fails(tmp_path):
    def fn(call, user):
        if call == 1:
            raise BadRequest("rejected", status=400)
        if call == 2:
            return _echo(user)
        raise AuthError("access denied (401)")

    mem, _p, _st, error, _log = _run(tmp_path, 60, fn, 1)
    assert isinstance(error, AuthError)
    assert _count(TranslationMemory(mem.path, "de"), TRANSLATED) > 0


@pytest.mark.parametrize("source, answer, want", [
    ('{i}"Hello there."{/i}', '"Hallo du."{/i}', '{i}"Hallo du."{/i}'),
    ('{i}"Hello there."{/i}', 'Hallo du.{/i}', '{i}"Hallo du."{/i}'),
    ('{i}"Hello there."{/i}', 'Hallo du.', '{i}"Hallo du."{/i}'),
    ('{b}“Stop!”{/b}{w}', '“Halt!”{/b}{w}', '{b}“Halt!”{/b}{w}'),
])
def test_quotes_stay_inside_the_trailing_codes(source, answer, want):
    assert restore_edge_codes(source, answer) == want


@pytest.mark.parametrize("other", ["reset", "overwrite"])
def test_a_limit_does_not_bring_back_a_review_another_process_replaced(tmp_path, other):
    path = str(tmp_path / "m.sqlite")
    a = TranslationMemory(path, "de")
    a.review("Hello", "Hallo")
    a.save()
    b = TranslationMemory(path, "de")
    a.set_max_chars("Hello", 12)
    if other == "reset":
        b.reset("Hello")
    else:
        b.set("Hello", "Servus", TRANSLATED, "m", "p", overwrite_reviewed=True)
    b.save()
    a.save()
    e = TranslationMemory(path, "de").get("Hello")
    assert (e["status"], e.get("dst"), e["max_chars"]) == (
        (OPEN, None, 12) if other == "reset" else (TRANSLATED, "Servus", 12))


def test_unsaved_review_still_beats_a_later_machine_result(tmp_path):
    path = str(tmp_path / "m.sqlite")
    a, b = TranslationMemory(path, "de"), TranslationMemory(path, "de")
    a.review("Hello", "Hallo")
    b.set("Hello", "Servus", TRANSLATED, "m", "p")
    b.save()
    a.save()
    e = TranslationMemory(path, "de").get("Hello")
    assert (e["status"], e["dst"]) == (REVIEWED, "Hallo")


def test_renpy_languages_of_older_builds_are_named(tmp_path):
    for name, body in (("german", "_lokingual_languages lokingual_toggle"), ("french", "lokingual_toggle"),
                       ("spanish", "")):
        d = tmp_path / "game" / "tl" / name
        d.mkdir(parents=True)
        (d / OUTPUT_NAME).write_text(f"{HEADER}\n{body}\n", encoding="utf-8")
    assert _older_builds(str(tmp_path), "german") == ["french"]
