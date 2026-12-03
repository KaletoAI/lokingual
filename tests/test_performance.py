"""Synthetic large RimWorld install for performance tests (Nudity Matters More sized).

``make_big_game(root, units=130_000, unique=100_000, translated=10_000)`` writes one mod with
sentence lists (``<opinionTexts>``) of pawn-placeholder sentences, a small rule-pack mod, and a
translation memory with ``translated`` translated entries (some equal to scanned strings after
normalising, some very similar). Deterministic (fixed seed). Nothing outside ``root`` is touched.
"""
from __future__ import annotations

import bisect
import itertools
import json
import os
import random
import sys
import time
from xml.sax.saxutils import escape

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

WORDS = ("the a an and but or so very quite rather really never always sometimes often seldom "
         "body chest legs back skin clothes shirt pants dress look looked looks glance glanced stare "
         "stared smile smiled blush blushed laugh laughed think thought feel felt warm cold soft hard "
         "beautiful strong slim tall short shy bold calm nervous happy sad curious amazed annoyed "
         "proud embarrassed relaxed tense quick slow quiet loud gentle rough bright dark pale tanned "
         "at to from with without in on over under near behind before after while when because "
         "colony room bed bath river field kitchen workshop barracks hospital garden prison yard "
         "morning evening night day moment second minute time again still just only even almost").split()
# content words with a Zipf distribution (real opinion texts: a few common words, many rare ones;
# the rarest words of a sentence then occur in a few hundred of 10k strings, as in the real data)
_SYL = ("ka", "lo", "mi", "ren", "tas", "vi", "dor", "pel", "su", "gra", "ne", "bo", "lin", "ter", "ach", "um")
CONTENT = [a + b + c for a, b, c in itertools.product(_SYL, _SYL, _SYL)][:4000]
_CUM = list(itertools.accumulate(1 / (r + 1) for r in range(len(CONTENT))))


def word(rng: random.Random) -> str:
    if rng.random() < 0.55:
        return rng.choice(WORDS)
    return CONTENT[bisect.bisect(_CUM, rng.random() * _CUM[-1])]


PAWNS = ("PAWN", "OBSERVER", "INITIATOR", "RECIPIENT", "TARGET")
SYMBOLS = ("nameShort", "nameShortPossessive", "pronoun", "possessive", "objective", "labelShort")

ABOUT = '<ModMetaData><name>{name}</name><packageId>perf.{pid}</packageId></ModMetaData>'
RULES = ('<Defs>' + ''.join(
    f'<RulePackDef><defName>R_{i}</defName><rulePack><rulesStrings>'
    f'<li>r_logentry->[INITIATOR_nameDef] [saw_{i}] [RECIPIENT_nameDef].</li>'
    f'<li>saw_{i}->looked at</li><li>saw_{i}->stared at</li>'
    '</rulesStrings></rulePack></RulePackDef>' for i in range(300)) + '</Defs>')


def sentence(rng: random.Random) -> str:
    words = [word(rng) for _ in range(rng.randint(8, 22))]
    pawn = rng.choice(PAWNS)
    words.insert(rng.randint(0, 3), "{%s_%s}" % (pawn, rng.choice(SYMBOLS)))
    if rng.random() < 0.4:
        words.insert(rng.randint(4, len(words)), "{%s_%s}" % (rng.choice(PAWNS), rng.choice(SYMBOLS)))
    s = " ".join(words)
    return s[0].upper() + s[1:] + rng.choice(".!?")


def make_big_game(root, units: int = 130_000, unique: int = 100_000, translated: int = 10_000,
                  per_def: int = 26, files: int = 40, lang: str = "de"):
    """Returns (game path, data dir with ``rimworld/memory-<lang>.json``, sorted unique sources)."""
    rng = random.Random(1234)
    texts: list[str] = []
    seen: set[str] = set()
    while len(texts) < unique:
        if texts and rng.random() < 0.1:            # near duplicate of an earlier sentence
            words = rng.choice(texts).split(" ")
            words[rng.randrange(len(words))] = word(rng)
            s = " ".join(words)
        else:
            s = sentence(rng)
        if s not in seen:
            seen.add(s)
            texts.append(s)
    items = texts + [rng.choice(texts) for _ in range(units - unique)]
    rng.shuffle(items)

    game = root / "RimWorld"
    (game / "Mods").mkdir(parents=True)
    (game / "Version.txt").write_text("1.6.4871 rev600")
    mod = game / "Mods" / "opinions"
    (mod / "About").mkdir(parents=True)
    (mod / "About" / "About.xml").write_text(ABOUT.format(name="Big Opinions", pid="opinions"))
    (mod / "Defs").mkdir()
    defs = [items[i:i + per_def] for i in range(0, len(items), per_def)]
    per_file = -(-len(defs) // files)
    for f in range(files):
        chunk = defs[f * per_file:(f + 1) * per_file]
        body = "".join(
            f"<NudityMattersMore_opinions.OpinionDef_Situational><defName>Op_{f}_{d}</defName><opinionTexts>"
            + "".join(f"<li>{escape(t)}</li>" for t in lst)
            + "</opinionTexts></NudityMattersMore_opinions.OpinionDef_Situational>"
            for d, lst in enumerate(chunk))
        (mod / "Defs" / f"d{f}.xml").write_text(f"<Defs>{body}</Defs>", encoding="utf-8")
    rules = game / "Mods" / "rules"
    (rules / "About").mkdir(parents=True)
    (rules / "About" / "About.xml").write_text(ABOUT.format(name="Rule Packs", pid="rules"))
    (rules / "Defs").mkdir()
    (rules / "Defs" / "r.xml").write_text(RULES)

    # memory: translated entries; ~1 % are case/punctuation variants of scanned strings (exact
    # reuse), ~5 % near variants (fuzzy), the rest translations of scanned strings
    from lokingual.core.units import text_hash
    entries = {}
    now = time.time()
    picks = rng.sample(texts, translated)
    for n, src in enumerate(picks):
        r = rng.random()
        if r < 0.01:
            src = src[:-1] + ("!" if src[-1] != "!" else ".")
        elif r < 0.06:
            words = src.split(" ")
            words[-2] = word(rng)
            src = " ".join(words)
        entries[text_hash(src)] = {"src": src, "dst": "DE " + src, "status": "translated",
                                   "model": "m", "provider": "p", "ts": now - n}
    data = root / "data" / "lokingual"
    (data / "rimworld").mkdir(parents=True)
    (data / "rimworld" / f"memory-{lang}.json").write_text(
        json.dumps({"version": 1, "lang": lang, "entries": entries, "units": {}}, ensure_ascii=False),
        encoding="utf-8")
    return game, data, sorted(seen)


# ====================================================================== tests
# A 26k-unit workspace (built once per module); the time limits are generous (slow CI machines):
# they catch accidental O(n²) work or a full recomputation per call, not small regressions.
import pytest  # noqa: E402
from _winenv import install_windows_env_mirror  # noqa: E402

from lokingual.core import reuse  # noqa: E402
from lokingual.core.memory import DONE  # noqa: E402

UNITS, UNIQUE, TRANSLATED_N = 26_000, 20_000, 2_500


def _elapsed(fn, *a, **k):
    t = time.perf_counter()
    r = fn(*a, **k)
    return r, time.perf_counter() - t


@pytest.fixture(scope="module")
def big(tmp_path_factory):
    root = tmp_path_factory.mktemp("perf")
    with pytest.MonkeyPatch.context() as mp:
        if sys.platform == "win32":                    # own MonkeyPatch: the autouse Windows mirror does not apply
            install_windows_env_mirror(mp, str(root / "appdata"), str(root / "localappdata"))
        mp.setenv("XDG_CONFIG_HOME", str(root / "config"))
        mp.setenv("XDG_DATA_HOME", str(root / "data"))
        import lokingual.core.secrets as sec
        mp.setattr(sec, "get_key", lambda p: "test-key")
        mp.setattr(sec, "set_key", lambda p, k: None)
        mp.setattr(sec, "delete_key", lambda p: None)
        game, _, sources = make_big_game(root, units=UNITS, unique=UNIQUE, translated=TRANSLATED_N)
        from lokingual.core.config import Config
        from lokingual.core.workspace import Workspace
        cfg = Config(str(root / "config" / "lokingual" / "config.json"))
        cfg.game("rimworld")["added"] = True
        cfg.game("rimworld")["game_path"] = str(game)
        cfg.game("rimworld")["config_path"] = str(root / "rwconfig")
        cfg["providers"]["fake"] = {"url": "http://fake.invalid/v1", "model": "fake-model"}
        cfg["default_provider"] = "fake"
        cfg.save()
        ws = Workspace(cfg, "rimworld")
        _, took = _elapsed(ws.scan)
        assert took < 20                                    # ~0.3 s; 130k units: ~1.5 s
        assert ws.memory.path.startswith(str(root))
        yield ws, sources


def test_scan_status_estimate_and_plan(big):
    ws, sources = big
    ws._scan = ws._rules = None
    (mods, units), took = _elapsed(ws.load_scan)
    assert sum(len(v) for v in units.values()) > UNITS and took < 10
    rows, took = _elapsed(ws.status)
    assert sum(r.total for r in rows) >= UNIQUE and took < 5
    (todo, tokens), took = _elapsed(ws.total_todo)
    assert UNIQUE - TRANSLATED_N <= todo < UNIQUE + 1000 and tokens > todo and took < 5
    plan, took = _elapsed(ws.batch_plan)
    assert plan[0] == todo and took < 10
    _, took = _elapsed(ws.batch_plan)
    assert took < 5                                         # batch sizes of the texts are cached


def test_count_batches_equals_plan_batches(big):
    from lokingual.core.translator import count_batches, plan_batches
    ws, _ = big
    texts = ws.strings_for()[:3000]
    for budget in (50, 400, 4000):
        assert count_batches(texts, budget, ws.rule_index(), ws.memory) == \
            len(plan_batches(texts, budget, ws.rule_index(), ws.memory))
    rules = [s for s in ws.rule_index().rule_sources][:200]
    assert count_batches(rules, 60, ws.rule_index(), ws.memory) == \
        len(plan_batches(rules, 60, ws.rule_index(), ws.memory))


def test_reuse_report_is_fast_and_cached(big):
    ws, _ = big
    ws._reuse = None
    rep, took = _elapsed(ws.reuse_report)
    assert rep.exact > 0 and rep.fuzzy > 0 and took < 30    # ~2 s here, ~10 s for 100k strings
    again, took = _elapsed(ws.reuse_report)
    assert (again.exact, again.fuzzy, again.remaining) == (rep.exact, rep.fuzzy, rep.remaining) and took < 3
    calls = []
    with pytest.raises(Exception, match="cancelled"):
        ws._reuse = None
        ws.reuse_report(should_stop=lambda: calls.append(1) or len(calls) > 1)


def test_strings_without_similar_matches_full_rows(big):
    ws, _ = big
    full, _ = _elapsed(ws.strings)
    fast, took = _elapsed(ws.strings, similar=False)
    assert took < 10 and len(fast) == len(full)
    keys = ("similar", "similar_source", "suggestion_source", "suggestion_text")
    for a, b in zip(full, fast):
        if a["similar"]:
            assert a["suggestion_source"] == "similar" and not b["similar"]
            a = {k: v for k, v in a.items() if k not in keys}
            b = {k: v for k, v in b.items() if k not in keys}
        assert a == b
    assert any(r["similar"] for r in full)


def _reference_similar(index: reuse.ReuseIndex, source: str, threshold: float = reuse.SIMILAR):
    """The straightforward version of ReuseIndex.similar (before the speed-ups) as reference."""
    from collections import Counter
    from difflib import SequenceMatcher
    norm = reuse.normalize(source)
    n = len(norm)
    if n < reuse.MIN_FUZZY_CHARS:
        return None
    toks = [t for t in set(reuse._WORD.findall(norm)) if t in index.postings]
    toks.sort(key=lambda t: len(index.postings[t]))
    lo, hi = n * reuse._LEN_WINDOW, n / reuse._LEN_WINDOW
    counts: Counter = Counter()
    for t in toks[:reuse.RARE_TOKENS]:
        for i in index.postings[t]:
            if lo <= index.lengths[i] <= hi:
                counts[i] += 1
    best = None
    for i, _ in counts.most_common(reuse.MAX_CANDIDATES):
        d = index.docs[i]
        if d[1] == source:
            continue
        r = SequenceMatcher(None, d[0], norm, autojunk=False).ratio()
        if r < threshold or (best is not None and r <= best[0]):
            continue
        if SequenceMatcher(None, d[0].split(), norm.split(), autojunk=False).ratio() < reuse.SIMILAR_WORDS:
            continue
        best = (r, i)
        if r == 1.0:
            break
    return None if best is None else (index.docs[best[1]][1], round(best[0], 3))


def test_similar_equals_reference(big):
    ws, sources = big
    index = reuse.ReuseIndex.from_memory(ws.memory)
    rng = random.Random(7)
    queries = rng.sample(sources, 200) + [s.lower() + " again" for s in rng.sample(sources, 60)]
    found = 0
    for q in queries:
        m = index.similar(q)
        assert (None if m is None else (m.source, m.score)) == _reference_similar(index, q), q
        found += m is not None
    assert found > 3


def test_memory_save_and_lookups(big):
    ws, sources = big
    _, took = _elapsed(ws.memory.save)
    assert took < 5
    _, took = _elapsed(lambda: [ws.memory.status(s) for s in sources])
    assert took < 2                                         # hashes of known texts are cached


def test_sqlite_memory_100k_open_and_incremental_save(tmp_path):
    from lokingual.core.memory import TRANSLATED, TranslationMemory
    from lokingual.core.units import text_hash

    db_path = str(tmp_path / "memory-de.sqlite")
    seed = TranslationMemory(db_path, "de", game="rimworld")
    now = time.time()
    for i in range(100_000):
        src = f"Perf sentence number {i} for translation memory scaling."
        dst = f"Perf Satz Nummer {i} für Übersetzungsspeicher."
        seed.entries[text_hash(src)] = {
            "src": src,
            "dst": dst,
            "status": TRANSLATED,
            "model": "m",
            "provider": "p",
            "ts": now,
            "src_chars": len(src),
            "dst_chars": len(dst),
        }
    seed.save()
    seed.close()

    mem, open_took = _elapsed(TranslationMemory, db_path, "de", "rimworld")
    assert len(mem.entries) == 100_000
    assert open_took < 3.0                                  # ~0.3 s; generous limit for slow CI

    for i in range(50):
        src = f"Perf sentence number {i} for translation memory scaling."
        mem.review(src, f"Geprüfter Satz {i}")
    _, save_took = _elapsed(mem.save)
    assert save_took < 0.2                                  # ~0.002 s; writes only the 50 dirty rows
    mem.close()


# ------------------------------------------------------------------------ GUI
def test_gui_review_and_translate_dialog(big, qtbot, monkeypatch):
    from lokingual.gui import review_window as rwmod
    from lokingual.gui.review_window import ReviewWindow
    from lokingual.gui.translate_dialog import TranslateDialog
    ws, _ = big
    ws._reuse = None
    win, took = _elapsed(ReviewWindow, ws, None)
    qtbot.addWidget(win)
    assert took < 10 and win.model.rowCount() >= UNIQUE
    assert win.model.rowCount() >= rwmod.SEARCH_DELAY_ROWS
    # the search waits for a typing pause with this many rows; then filters once
    win.status_combo.setCurrentIndex(0)
    _, took = _elapsed(win.search_edit.setText, "kaka")
    assert took < 2 and win.proxy.rowCount() == win.model.rowCount()
    qtbot.waitUntil(lambda: win.proxy.rowCount() < win.model.rowCount(), timeout=5000)
    hay = sum(1 for i in range(win.model.rowCount()) if "kaka" in win.model.haystack(i))
    assert win.proxy.rowCount() == hay
    # a row without translation: the similar translated string is looked up when it is shown
    row = next(i for i in range(win.model.rowCount())
               if win.model.row_dict(i)["status"] not in DONE and ws.similar(win.model.row_dict(i)["source"]))
    win.search_edit.setText("")
    win._apply_search()
    assert win.select_source_row(row)
    assert win.suggestion()[0] == "similar"
    win.translation_edit.setPlainText(win.current_row()["source"] + " DE")
    _, took = _elapsed(win.save_and_next)
    assert took < 5
    assert ws.memory.status(win.model.row_dict(row)["source"]) == "reviewed"
    win.close()

    dlg, took = _elapsed(TranslateDialog, ws, None)
    qtbot.addWidget(dlg)
    assert took < 15
    qtbot.waitUntil(lambda: dlg.reuse_report() is not None, timeout=60000)
    assert dlg.reuse_report().exact > 0 and "can reuse existing translations" in dlg.reuse_label.text()
    dlg.close()
    assert all(not j.is_running() for j in dlg._reuse_jobs)
