"""Carrying translations over when a plugin changes its text split (core/migration.py)."""
import copy

from lokingual.core.memory import FAILED, OPEN, REFUSED, REVIEWED, STALE, TRANSLATED, TranslationMemory
from lokingual.core.migration import migrate_legacy
from lokingual.core.translator import check_line_reason
from lokingual.core.units import TextUnit


class Plugin:
    """Old sources looked like 'NAME:line'; new messages are 'line', names 'NAME'."""
    def __init__(self, boom=False):
        self.boom = boom

    def migrate_translation(self, unit, legacy_source, legacy_dst):
        if self.boom:
            raise RuntimeError("broken")
        name, _, line = legacy_dst.partition(":")
        if unit.kind == "speaker_name":
            return name if line else None
        return line if line else legacy_dst


def unit(kind, source, legacy, translatable=True):
    return TextUnit("main", kind, f"k/{source}", source, extra={"legacy_sources": legacy}, translatable=translatable)


def mem(tmp_path):
    return TranslationMemory(str(tmp_path / "m.sqlite"), "de")


def test_statuses_and_qa(tmp_path):
    m = mem(tmp_path)
    m.review("Ann:Hello", "Anna:Hallo")
    m.set("Ann:Bye", "Anna:Tschüss", TRANSLATED, "m1", "p1")
    m.set("Ann:Yes", "Ja", FAILED, "m1", "p1")                       # model dropped the name: line kept
    m.set("Ann:Help {0}", "Anna:Hilfe", FAILED, "m1", "p1")          # still misses {0} -> failed
    m.set("Ann:No", "I can't translate this.", REFUSED, "m1", "p1")  # refused: skipped
    before = copy.deepcopy(m.entries)
    units = [unit("message", "Hello", ["Ann:Hello"]), unit("message", "Bye", ["Ann:Bye"]),
             unit("message", "Yes", ["Ann:Yes"]), unit("message", "Help {0}", ["Ann:Help {0}"]),
             unit("message", "No", ["Ann:No"]), unit("message", "Unknown", ["Ann:Unknown"])]
    r = migrate_legacy(units, m, Plugin(), check_line_reason)
    assert (r.migrated, r.reviewed, r.failed) == (3, 1, 1)
    assert m.get("Hello")["status"] == REVIEWED and m.get("Hello")["dst"] == "Hallo"
    assert m.get("Bye")["status"] == TRANSLATED and m.get("Bye")["model"] == "m1"
    assert m.get("Bye")["provider"] == "p1" and m.get("Bye")["migrated_from"]
    assert m.get("Yes")["dst"] == "Ja"
    assert m.get("Help {0}")["status"] == FAILED and m.get("Help {0}")["fail_reason"].startswith("migrated: ")
    assert m.get("No") is None and m.get("Unknown") is None
    for h, e in before.items():                                      # legacy entries untouched
        assert m.entries[h] == e
    assert migrate_legacy(units, m, Plugin(), check_line_reason).total == 0   # idempotent


def test_names_majority_and_mixed_script(tmp_path):
    m = mem(tmp_path)
    for src, dst in [("Ann:a", "Anna:x"), ("Ann:b", "Anne:y"), ("Ann:c", "Anna:z"),
                     ("Bob:a", "Bоб:x")]:                             # 'Bоб' mixes Latin and Cyrillic
        m.set(src, dst, TRANSLATED, "m", "p")
    r = migrate_legacy([unit("speaker_name", "Ann", ["Ann:a", "Ann:b", "Ann:c"]),
                        unit("speaker_name", "Bob", ["Bob:a"])], m, Plugin(), check_line_reason)
    assert m.get("Ann")["dst"] == "Anna" and r.migrated == 1
    assert m.get("Bob") is None


def test_existing_entry_never_overwritten_and_errors_counted(tmp_path):
    m = mem(tmp_path)
    m.set("Ann:Hi", "Anna:Hallo", TRANSLATED, "m", "p")
    m.set("Hi", "Grüß dich", TRANSLATED, "other", "p")
    assert migrate_legacy([unit("message", "Hi", ["Ann:Hi"])], m, Plugin(), check_line_reason).total == 0
    assert m.get("Hi")["dst"] == "Grüß dich"
    m.set("Ann:Yo", "Anna:Jo", TRANSLATED, "m", "p")
    r = migrate_legacy([unit("message", "Yo", ["Ann:Yo"])], m, Plugin(boom=True), check_line_reason)
    assert r.errors == 1 and "broken" in r.first_error and "could not be migrated" in r.summary()
    assert migrate_legacy([unit("message", "Yo", ["Ann:Yo"])], m, object(), check_line_reason).total == 0


def test_sync_marks_stale_only_when_old_source_was_translated(tmp_path):
    m = mem(tmp_path)
    m.sync([TextUnit("main", "message", "u1", "Ann:Hi"), TextUnit("main", "message", "u2", "Ann:Bye")])
    m.set("Ann:Hi", "Anna:Hallo", TRANSLATED, "m", "p")
    n = m.sync([TextUnit("main", "message", "u1", "Hi"), TextUnit("main", "message", "u2", "Bye")])
    assert n == 1 and m.get("Hi")["status"] == STALE and m.get("Hi")["suggestion"] == "Anna:Hallo"
    assert m.get("Bye") is None and m.status("Bye") == OPEN       # nothing to suggest: simply open
