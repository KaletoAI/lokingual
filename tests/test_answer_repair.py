"""Duplicate IDs, unusable answers and lone Japanese quotes."""
from __future__ import annotations

import pytest

from lokingual.core.llm import TransientError, Usage
from lokingual.core.masking import align_quotes
from lokingual.core.memory import FAILED, REVIEWED, TRANSLATED, TranslationMemory
from lokingual.core.translator import apply_response, make_batches, translate
from lokingual.core.units import TextUnit


@pytest.mark.parametrize("src, dst, want", [
    ("「Hello.", "„Hallo.“", "「Hallo."),
    ("「Hello.", "«Hallo.»", "「Hallo."),
    ("「Hello.", "„Hallo.", "「Hallo."),
    ("「Hello.", "「Hallo.」", "「Hallo."),
    ("「Hello.", "Hallo.", "「Hallo."),
    ("{c[2]}「Hello.{|}  ", "{c[2]}„Hallo.“{|}  ", "{c[2]}「Hallo.{|}  "),
    ("「Hello.」", "„Hallo.“", "„Hallo.“"),                       # closed in the source: a style choice
    ("「The \"Inn\" is near.", "„Das „Gasthaus“ ist nah.", "„Das „Gasthaus“ ist nah."),
    ("「Say it.", "„Sag „Ja“.", "„Sag „Ja“."),
    ("\"Hello.\"", "„Hallo.“", "„Hallo.“"),
    ("Hello.", "„Hallo.“", "„Hallo.“"),
    ("「…", "“", "“"),
])
def test_align_quotes(src, dst, want):
    assert align_quotes(src, dst) == want
    assert align_quotes(src, want) == want


def test_context_echoed_under_the_same_id(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    b = make_batches(["Shall we go?", "Yes."], 1000, contexts={"Shall we go?": ["Anna: Thank you."]})[0]
    i, j = (x[0] for x in b.items)
    assert apply_response(b, f"{i}\tVielen Dank.\n{i}\tWollen wir los?\n{j}\tJa.\n{j}\tNein.", mem, "m") == (2, 0, 0)
    assert mem.translation("Shall we go?") == "Wollen wir los?"
    assert mem.translation("Yes.") == "Ja."                      # no context line: the first one


class _Provider:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def chat(self, model, system, user):
        self.calls += 1
        a = self.answers.pop(0) if self.answers else "ok"
        if isinstance(a, Exception):
            raise a
        if a == "ok":
            a = "\n".join(ln.split("\t")[0] + "\tHallo Welt" for ln in user.split("\n") if "\t" in ln)
        return a, Usage(10, 5, truncated=(a == "cut"))


@pytest.mark.parametrize("parallel", [1, 3])
@pytest.mark.parametrize("answers, calls, status", [
    (["garbage"], 2, TRANSLATED),
    ([""], 2, TRANSLATED),
    (["garbage", "garbage"], 2, FAILED),
    (["garbage", TransientError("down")], 2, FAILED),
    (["cut"], 1, FAILED),
])
def test_unusable_answer_is_asked_once_more(tmp_path, parallel, answers, calls, status):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    p, log = _Provider(*answers), []
    st = translate([TextUnit("m", "k", "1", "Hello world")], mem, p, ["m"], language="German",
                   log=log.append, parallel=parallel)
    assert p.calls == calls and mem.status("Hello world") == status
    if calls == 2:
        assert any("asking once more" in x for x in log)
        if status == TRANSLATED:
            assert st.usage.prompt_tokens == 20


def test_rewrite_once(tmp_path):
    path = str(tmp_path / "m.json")
    mem = TranslationMemory(path, "de")
    mem.set("「Hi.", "„Hallo.“", TRANSLATED)
    mem.set("「Bye.", "„Tschüss.“", TRANSLATED)
    mem.review("「Bye.", "„Tschüss.“")
    assert mem.status("「Bye.") == REVIEWED
    assert mem.rewrite_once("q", align_quotes) == 1
    mem.edit_dst("「Hi.", "„Hallo.“")                            # the user wants it otherwise
    mem.save()
    mem.close()
    mem = TranslationMemory(path, "de")
    assert mem.rewrite_once("q", align_quotes) == 0
    assert mem.translation("「Hi.") == "„Hallo.“"
