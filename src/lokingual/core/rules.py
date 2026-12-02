"""Grammar rule building blocks (RimWorld rule packs and alike).

A rule item ``saw->gesehen`` defines the keyword ``saw``; other texts of the same def (rule pack)
use it as ``[saw]``. Rule packs can also be shared (included from another def), so a keyword
that its own def does not define is looked up across the whole scan.

``RuleIndex`` answers: which keywords does a text use, which texts define them, what are their
current translations (context for the model, tooltips in the review), and in which order a run
should send texts so that building blocks are translated before the sentences that use them.
"""
from __future__ import annotations

from typing import Iterable

from .units import TextUnit, rule_refs

DefKey = tuple[str, str]
MAX_LEVELS = 32                # deferral depth (nested building blocks); deeper chains share the last level
GLOBAL_DEFINERS = 50           # cap for keywords looked up across all defs


class RuleIndex:
    def __init__(self, units: Iterable[TextUnit] = ()):
        by_kw: dict[str, dict[DefKey | None, dict[str, None]]] = {}
        self.defs_of: dict[str, set] = {}                            # source -> defs it occurs in
        self.verbatim: set[str] = set()                              # rule items kept untranslated
        self.rule_sources: set[str] = set()                          # texts of rule items (only they resolve [kw])
        for u in units:
            dk = u.def_key
            if u.source:
                self.defs_of.setdefault(u.source, set()).add(dk)
            kw = u.rule_keyword
            if not kw:
                continue
            self.rule_sources.add(u.source)
            by_kw.setdefault(kw, {}).setdefault(dk, {})[u.source] = None
            if not u.translatable:
                self.verbatim.add(u.source)
        self.by_kw: dict[str, dict[DefKey | None, list[str]]] = {
            kw: {dk: list(srcs) for dk, srcs in defs.items()} for kw, defs in by_kw.items()
        }

    def __bool__(self) -> bool:
        return bool(self.by_kw)

    # --------------------------------------------------------------- lookup
    def refs(self, source: str) -> list[str]:
        """Known rule keywords used as ``[keyword]`` in the rule item text ``source`` (in order,
        unique). Other texts (labels, descriptions, keyed strings) are not grammar-resolved: []."""
        if source not in self.rule_sources:
            return []
        return [k for k in rule_refs(source) if k in self.by_kw]

    def definers(self, keyword: str, source: str | None = None) -> list[str]:
        """Texts of the rule items defining ``keyword``: those in the def(s) of ``source`` first;
        when none of its defs defines it (shared rule pack), the ones across all defs."""
        per_def = self.by_kw.get(keyword) or {}
        out: list[str] = []
        seen: set[str] = set()
        for dk in (self.defs_of.get(source, ()) if source is not None else ()):
            for s in per_def.get(dk, ()):
                if s not in seen:
                    seen.add(s)
                    out.append(s)
        if not out:
            for lst in per_def.values():
                for s in lst:
                    if s not in seen:
                        seen.add(s)
                        out.append(s)
                        if len(out) >= GLOBAL_DEFINERS:
                            return out
        return out

    def values(self, source: str, memory, limit: int = 10) -> dict[str, list[tuple[str, str | None]]]:
        """keyword -> [(english, translation or None), ...] for every rule keyword ``source`` uses.
        Rule items kept verbatim (only tags, no text) count as their own translation."""
        out = {}
        for kw in self.refs(source):
            vals = []
            for s in self.definers(kw, source)[:limit]:
                vals.append((s, s if s in self.verbatim else memory.translation(s)))
            out[kw] = vals
        return out

    def context(self, sources: Iterable[str], memory, max_keywords: int = 8, max_chars: int = 200,
                per_keyword: int = 3) -> str:
        """Compact "[saw] = gesehen / erblickt; [staring] = starrend" with the current
        translations of the keywords ``sources`` use ("" when nothing is known yet)."""
        parts, used, total = [], set(), 0
        for src in sources:
            for kw in self.refs(src):
                if kw in used or len(parts) >= max_keywords:
                    continue
                used.add(kw)
                vals = []
                for s in self.definers(kw, src):
                    if s in self.verbatim:
                        continue
                    t = memory.translation(s)
                    if t and t not in vals:
                        vals.append(" ".join(t.split()))
                    if len(vals) >= per_keyword:
                        break
                if not vals:
                    continue
                part = f"[{kw}] = " + " / ".join(vals)
                if total + len(part) + 2 > max_chars:
                    if parts:
                        continue
                    part = part[:max_chars - 1] + "…"
                parts.append(part)
                total += len(part) + 2
        return "; ".join(parts)

    # ---------------------------------------------------------------- order
    def plan(self, texts: list[str], memory) -> list[list[str]]:
        """Split the texts of a run into levels that are sent one after the other: a text that
        uses ``[keyword]`` whose defining rule items are still untranslated and part of this run
        goes to a later level than those items. Inside a level, building blocks that other texts
        of the run use come first; otherwise the order is kept."""
        if not self.by_kw:
            return [list(texts)] if texts else []
        in_run = set(texts)
        deps: dict[str, list[str]] = {}
        needed: set[str] = set()
        for t in texts:
            d: dict[str, None] = {}
            for kw in self.refs(t):
                for s in self.definers(kw, t):
                    if s != t and s in in_run:
                        needed.add(s)
                        if s not in d and memory.translation(s) is None:
                            d[s] = None
            if d:
                deps[t] = list(d)
        level: dict[str, int] = {}

        def depth(t: str, stack: set) -> int:
            if t in level:
                return level[t]
            if t in stack or t not in deps:
                return 0
            stack.add(t)
            lv = min(MAX_LEVELS - 1, 1 + max(depth(s, stack) for s in deps[t]))
            stack.discard(t)
            level[t] = lv
            return lv

        out: list[list[str]] = [[] for _ in range(MAX_LEVELS)]
        for t in texts:
            out[depth(t, set())].append(t)      # levels only as deep as the chains of this run
        return [sorted(lv, key=lambda t: t not in needed) for lv in out if lv]   # stable sort
