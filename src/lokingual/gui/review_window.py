"""Review and edit translations of a workspace (one row per unique source string)."""
from __future__ import annotations

import copy
import html
import os
import re
from typing import Any

from PySide6.QtCore import (QAbstractProxyModel, QAbstractTableModel, QEvent, QItemSelectionModel, QModelIndex, QObject,
                            QPersistentModelIndex, QSize, Qt, QTimer, Signal)
from PySide6.QtGui import (QAction, QBrush, QColor, QHelpEvent, QKeyEvent, QKeySequence, QShortcut, QTextLayout,
                           QTextOption)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QFormLayout, QFrame, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPlainTextEdit,
                               QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QTableView, QToolTip,
                               QVBoxLayout, QWidget)

from ..core import replace
from ..core.config import short_model
from ..core.length import (
    DEFAULT_TIERS, PERCENT_MAX, PERCENT_MIN, Tier, clean_tiers, count_chars, describe_tier,
    is_too_long, limit_for, limit_from_count, tier_for,
)
from ..core.masking import placeholders, placeholders_ok
from ..core.memory import DONE, LEGACY, REUSE, STATUSES
from ..core.units import text_hash
from ..core.workspace import Workspace, WorkspaceError, _Breather
from .icons import icon
from .replace_dialog import ReplaceDialog
from .theme import DARK, LIGHT, current_tokens, set_role, status_colors
from .util import NO_MODEL, SAVE_ERRORS, ElidedCombo, FitScrollBody, available_screen_geometry, model_label
from .widgets import CompactEdit
from .workers import Job, detach

COLUMNS = ("Status", "Source", "Translation", "Src chars", "Tr chars", "Model", "Packages")
(
    COL_STATUS,
    COL_SOURCE,
    COL_TRANSLATION,
    COL_SRC_CHARS,
    COL_DST_CHARS,
    COL_MODEL,
    COL_PACKAGES,
) = range(len(COLUMNS))
HEADER_TOOLTIPS = {
    COL_SRC_CHARS: "Characters of the source text",
    COL_DST_CHARS: "Characters of the translation (red: longer than its limit)",
}
ALL = "All"
ATTENTION = "attention"                              # status filter: failed + refused (needs a decision)
ATTENTION_STATUSES = ("failed", "refused")
TOO_LONG = "too_long"                                # status filter: translations over their character limit
GLOSSARY = "glossary"                                # status filter: translations not following the glossary
SCOPE_BOTH = "both"
SCOPE_SOURCE = "source"
SCOPE_TRANSLATION = "translation"
SEARCH_SCOPES = (
    (SCOPE_BOTH, "Source + translation", "Search source and translation…",
     "Search source and translation (Ctrl+F)"),
    (SCOPE_SOURCE, "Source", "Search source…", "Search source (Ctrl+F)"),
    (SCOPE_TRANSLATION, "Translation", "Search translation…", "Search translation (Ctrl+F)"),
)
SEARCH_SCOPE_KEY = "review/search_scope"
MANUAL_LIMIT_MIN, MANUAL_LIMIT_MAX = 1, 100_000
ALL_PACKAGES = "All packages"
ALL_MODELS = None                                  # model filter: any model
ROW_ROLE = Qt.ItemDataRole.UserRole + 1
RULE_REF = re.compile(r"\[([A-Za-z_][\w.]*)\]")      # [keyword] in grammar rule texts (as in core.units)
NOT_TRANSLATED = "not translated yet"
RULE_TIP_VALUES = 12                               # values shown per keyword in a tooltip
RULE_INFO_VALUES = 4                               # ... and in the info panel
SEARCH_DELAY_ROWS = 20000                          # from this many rows the search waits for a typing pause
SEARCH_DELAY_MS = 250
GLOSSARY_JOB_ROWS = 5000                           # from this many unchecked translations the "Glossary" filter uses a worker
SUGGESTION_BUTTONS = {                             # suggestion_source -> (button text, what it is)
    "previous": ("Use previous translation", "The translation before it was replaced or reset"),
    "stale": ("Use stale suggestion", "The translation of the old source text (the source changed since)"),
    "last_output": ("Use last model output", "What the model returned in the last failed or refused attempt "
                                             "(rejected by the checks – review it carefully)"),
    "similar": ("Use similar translation", "The translation of a very similar string (check the differences)"),
}


def _one_line(text: str) -> str:
    return text.replace("\r", "").replace("\n", " ⏎ ")


def row_model(r: dict) -> str:
    """Model of a row's translation; old entries without one ("" or "legacy") -> NO_MODEL."""
    m = r.get("model") or ""
    return NO_MODEL if m == LEGACY else m


_ERROR_BRUSHES = {LIGHT: QBrush(QColor(LIGHT.error)), DARK: QBrush(QColor(DARK.error))}


def _error_brush() -> QBrush:
    t = current_tokens()
    return _ERROR_BRUSHES.get(t) or QBrush(QColor(t.error))


def _src_chars(r: dict) -> int:
    sc = r.get("src_chars")
    if sc is None:
        sc = r["src_chars"] = count_chars(r.get("source"))
    return sc


def _dst_chars(r: dict) -> int:
    dc = r.get("dst_chars")
    if dc is None:
        dc = r["dst_chars"] = count_chars(r.get("translation") or "")
    return dc


def _manual_limit(r: dict) -> int | None:
    mc = r.get("max_chars")
    return mc if isinstance(mc, int) and not isinstance(mc, bool) and mc > 0 else None


SYNC_INDEX_MAX = 20_000       # build a reuse index for up to this many translated strings on the GUI thread (~0.4 s)


class ReviewModel(QAbstractTableModel):
    """Flat table over the dicts returned by ``Workspace.strings``. Cheap ``data()``
    plus lowercase search caches keep it fast for tens of thousands of rows."""

    def __init__(self, rows: list[dict], parent=None):
        super().__init__(parent)
        self._rows: list[dict] = []
        self._haystack: list[str] | None = None
        self._src_haystack: list[str] | None = None
        self._dst_haystack: list[str] | None = None
        self._length_enabled: bool = True
        self._length_tiers: tuple[Tier, ...] = DEFAULT_TIERS
        self._glossary = None                          # core.glossary.Glossary (filter "Glossary")
        self._gloss_cache: dict[tuple[str, str], str] = {}
        self.glossary_pending = False                  # a worker checks the translations: do not check them here
        self.set_rows(rows)

    # ---------------------------------------------------------------- data
    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self._rows = rows
        self._haystack = None
        self._src_haystack = None
        self._dst_haystack = None
        self.endResetModel()

    def set_length_rule(self, enabled: bool, tiers: object = DEFAULT_TIERS) -> None:
        clean_on = bool(enabled)
        if isinstance(tiers, int) and not isinstance(tiers, bool):
            clean_t: tuple[Tier, ...] = ((None, max(PERCENT_MIN, min(PERCENT_MAX, tiers)), 0),)
        else:
            clean_t = clean_tiers(tiers)
        if (clean_on, clean_t) == (self._length_enabled, self._length_tiers):
            return
        self._length_enabled = clean_on
        self._length_tiers = clean_t
        if self._rows:
            self.dataChanged.emit(self.index(0, COL_DST_CHARS), self.index(len(self._rows) - 1, COL_DST_CHARS))

    def row_limit(self, row: dict | int) -> int | None:
        r = row if isinstance(row, dict) else self._rows[row]
        mc = _manual_limit(r)
        if mc is not None:
            return mc
        if not self._length_enabled:
            return None
        return limit_from_count(_src_chars(r), self._length_tiers)

    def too_long(self, row: dict | int) -> bool:
        r = row if isinstance(row, dict) else self._rows[row]
        if not r.get("translation"):
            return False
        limit = self.row_limit(r)
        return limit is not None and _dst_chars(r) > limit

    def set_glossary(self, glossary) -> None:
        self._glossary = glossary
        self._gloss_cache.clear()

    def glossary_problem(self, row: dict | int) -> str:
        """Terms of the glossary a finished translation does not use ("" = none)."""
        r = row if isinstance(row, dict) else self._rows[row]
        if not self._glossary or r.get("status") not in DONE or not r.get("translation"):
            return ""
        key = (r["source"], r["translation"])
        if key not in self._gloss_cache:
            if self.glossary_pending:
                return ""
            self._gloss_cache[key] = self._problem_text(self._glossary, key)
        return self._gloss_cache[key]

    @staticmethod
    def _problem_text(glossary, key: tuple[str, str]) -> str:
        return ", ".join(f"{t.term} → {t.expected()}" for t in glossary.problems(*key))

    def unchecked_pairs(self) -> list[tuple[str, str]]:
        """(source, translation) of the finished rows glossary_problem() has not looked at yet."""
        if not self._glossary:
            return []
        keys = ((r["source"], r["translation"]) for r in self._rows if r.get("status") in DONE and r.get("translation"))
        return [k for k in keys if k not in self._gloss_cache]

    def glossary_check(self, pairs: list[tuple[str, str]]):
        """Job function: the problems of ``pairs`` with the glossary of now, for add_glossary_check."""
        glossary = self._glossary

        def check(_log, should_stop):
            out: dict[tuple[str, str], str] = {}
            breather = _Breather(should_stop)
            for key in pairs:
                if should_stop():
                    break
                breather.tick()
                out[key] = self._problem_text(glossary, key)
            return glossary, out
        return check

    def add_glossary_check(self, result) -> None:
        glossary, problems = result
        if glossary is self._glossary:
            self._gloss_cache.update(problems)

    @staticmethod
    def _hay(row: dict) -> str:
        return (row["source"] + "\n" + (row.get("translation") or "")).lower()

    @staticmethod
    def _src_hay(row: dict) -> str:
        return row["source"].lower()

    @staticmethod
    def _dst_hay(row: dict) -> str:
        return (row.get("translation") or "").lower()

    def _ensure_haystack(self, scope: str = SCOPE_BOTH) -> list[str]:
        if scope == SCOPE_SOURCE:
            hay = self._src_haystack
            if hay is None:
                hay = [self._src_hay(r) for r in self._rows]
                self._src_haystack = hay
            return hay
        if scope == SCOPE_TRANSLATION:
            hay = self._dst_haystack
            if hay is None:
                hay = [self._dst_hay(r) for r in self._rows]
                self._dst_haystack = hay
            return hay
        hay = self._haystack
        if hay is None:
            hay = [self._hay(r) for r in self._rows]
            self._haystack = hay
        return hay

    def _haystack_for(self, scope: str) -> list[str] | None:
        if scope == SCOPE_SOURCE:
            return self._src_haystack
        if scope == SCOPE_TRANSLATION:
            return self._dst_haystack
        return self._haystack

    def row_dict(self, row: int) -> dict:
        return self._rows[row]

    def haystack(self, row: int, scope: str = SCOPE_BOTH) -> str:
        return self._ensure_haystack(scope)[row]

    def update_row(self, row: int, **changes: Any) -> None:
        if "source" in changes and "src_chars" not in changes:
            changes["src_chars"] = count_chars(changes["source"])
        if "translation" in changes and "dst_chars" not in changes:
            changes["dst_chars"] = count_chars(changes["translation"])
        r = self._rows[row]
        r.update(changes)
        if self._haystack is not None:
            self._haystack[row] = self._hay(r)
        if self._src_haystack is not None:
            self._src_haystack[row] = self._src_hay(r)
        if self._dst_haystack is not None:
            self._dst_haystack[row] = self._dst_hay(r)
        self.dataChanged.emit(self.index(row, 0), self.index(row, len(COLUMNS) - 1))

    def packages(self) -> list[str]:
        return sorted({p for r in self._rows for p in r["packages"]})

    def models(self) -> dict[str, int]:
        """Model of the current translation -> number of translated/reviewed rows ("" = no model recorded)."""
        out: dict[str, int] = {}
        for r in self._rows:
            if r["status"] in DONE:
                key = row_model(r)
                out[key] = out.get(key, 0) + 1
        return out

    # ------------------------------------------------------- Qt interface
    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal:
            if role == Qt.ItemDataRole.DisplayRole:
                return COLUMNS[section]
            if role == Qt.ItemDataRole.ToolTipRole:
                return HEADER_TOOLTIPS.get(section)
            if role == Qt.ItemDataRole.TextAlignmentRole:
                align = (
                    Qt.AlignmentFlag.AlignRight
                    if section in (COL_SRC_CHARS, COL_DST_CHARS)
                    else Qt.AlignmentFlag.AlignLeft
                )
                return int(align | Qt.AlignmentFlag.AlignVCenter)
        return None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r, c = self._rows[index.row()], index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            return self._display(r, c)
        if role == Qt.ItemDataRole.TextAlignmentRole and c in (COL_SRC_CHARS, COL_DST_CHARS):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.ForegroundRole and c == COL_DST_CHARS:
            return _error_brush() if self.too_long(r) else None
        if role == Qt.ItemDataRole.ToolTipRole:
            if c == COL_STATUS:
                reason = r.get("fail_reason") or ""
                return f"Reason: {reason}" if reason and r.get("status") in ATTENTION_STATUSES else None
            if c in (COL_SOURCE, COL_TRANSLATION):
                return r["source"] if c == COL_SOURCE else r.get("translation", "")
            if c == COL_DST_CHARS:
                return self._dst_chars_tooltip(r)
            if c == COL_MODEL:
                return model_info(r) if r["status"] in DONE else f"No translation. Last attempt: {attempt_info(r)}"
        if role in (Qt.ItemDataRole.BackgroundRole, Qt.ItemDataRole.ForegroundRole) and c == COL_STATUS:
            bg, fg = status_colors(r["status"])
            return QBrush(bg if role == Qt.ItemDataRole.BackgroundRole else fg)
        if role == ROW_ROLE:
            return r
        return None

    def _dst_chars_tooltip(self, r: dict) -> str | None:
        if not r.get("translation"):
            return None
        dc = _dst_chars(r)
        limit = self.row_limit(r)
        if limit is None:
            unit = "character" if dc == 1 else "characters"
            return f"{dc} {unit} (no limit)"
        unit = "character" if limit == 1 else "characters"
        if _manual_limit(r) is not None:
            rule = "manual limit"
        else:
            tier = tier_for(_src_chars(r), self._length_tiers)
            desc = describe_tier(tier)
            if tier[0] is not None:
                rule = f"≤ {tier[0]} chars: {desc}"
            elif len(self._length_tiers) > 1:
                rule = f"longer: {desc}"
            else:
                rule = desc
        return f"{dc} of max {limit} {unit} ({rule})"

    @staticmethod
    def _display(r: dict, c: int) -> str | int | None:
        if c == COL_STATUS:
            return r["status"]
        if c == COL_SOURCE:
            return _one_line(r["source"])
        if c == COL_TRANSLATION:
            return _one_line(r.get("translation") or "")
        if c == COL_SRC_CHARS:
            return _src_chars(r)
        if c == COL_DST_CHARS:
            return _dst_chars(r) if r.get("translation") else None
        if c == COL_MODEL:                      # the maker of the current translation only
            if r["status"] not in DONE:
                return ""
            return short_model(r.get("model", "")) + (" *" if r.get("backfilled") else "")
        return ", ".join(r["packages"])


def model_info(r: dict) -> str:
    """Maker of the current translation: 'x · provider: y (assigned afterwards)'; '–' without one."""
    model = r.get("model") or ""
    if r.get("status") not in DONE or not model:
        return "–"
    text = model_label(row_model(r))
    if r.get("provider"):
        text += f" · provider: {r['provider']}"
    if r.get("backfilled"):
        text += " (assigned afterwards – the real model is unknown)"
    if r.get("revalidated"):
        text += " (accepted later: the output passes the current checks)"
    if model == REUSE and r.get("reused_from"):
        text += f" · reused from: {r['reused_from']}"
    return text


def context_text(r: dict) -> str:
    """The "Context:" value; grammar rule lines and list items are explained (the raw values are
    just "rule" / "list")."""
    ctx = r.get("context") or ""
    if ctx == "rule":
        kw, where = r.get("rule_keyword") or "", r.get("def") or ""
        text = "grammar rule line"
        if kw:
            text += f" – defines [{kw}]"
        return text + (f" ({where})" if where else "")
    if ctx == "list":
        where = r.get("def") or ""
        return "list item – one text of a list (e.g. opinions, tips)" + (f" ({where})" if where else "")
    return ctx or "–"


def attempt_info(r: dict) -> str:
    """The last model that tried a string without a usable result: 'x · provider: y (refused)'; '–' if none."""
    model = r.get("attempt_model") or ""
    if r.get("status") in DONE or not model:
        return "–"
    text = model
    if r.get("attempt_provider"):
        text += f" · provider: {r['attempt_provider']}"
    return f"{text} ({r.get('status')})"


def row_fields(e: dict | None, source: str = "", row: dict | None = None) -> dict:
    """Row values (as in Workspace.strings) of a memory entry for ``source``. ``row``: the current
    row, whose similar-string suggestion (computed by the workspace) is kept."""
    return Workspace.entry_fields(source, e, row)


def rule_lines(values: list[tuple[str, str | None]], limit: int) -> list[str]:
    """'english → translation' (or 'not translated yet') per value, at most ``limit`` (+ '… N more')."""
    out = [f"{en} → {tr if tr else NOT_TRANSLATED}" for en, tr in values[:limit]]
    if len(values) > limit:
        out.append(f"… {len(values) - limit} more")
    return out


def keyword_at(text: str, column: int) -> str | None:
    """The [keyword] at ``column`` of a line (the cursor may sit on either side of a character)."""
    for m in RULE_REF.finditer(text):
        if m.start() <= column <= m.end():
            return m.group(1)
    return None


class ReviewFilter(QAbstractProxyModel):
    """Status / text / scope / package / model filter and sorting on a ReviewModel.

    Not a QSortFilterProxyModel: that one calls lessThan() in Python about 900,000 times to sort
    100,000 rows (3-5 s). Here Python's own sort does it at once. Rows with equal values keep the
    order they had before (sort by Model, then by Status: the models stay grouped)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status, self._text, self._package = ALL, "", ""
        self._scope = SCOPE_BOTH
        self._model: str | None = ALL_MODELS
        self._src_min: int = 0
        self._src_max: int = 0
        self._sort_col = -1
        self._desc = False
        self._keys: list | None = None             # source row -> value in the sorted column
        self._tie: list[int] = []                  # source row -> position before the last sort
        self._order: list[int] | None = None       # all source rows, sorted (None = has to be computed)
        self._map: list[int] = []                  # proxy row -> source row

    # --------------------------------------------------------------- order
    @staticmethod
    def _sort_key(r: dict, col: int):
        if col == COL_SRC_CHARS:
            return _src_chars(r)
        if col == COL_DST_CHARS:
            return _dst_chars(r) if r.get("translation") else 0
        return ReviewModel._display(r, col)

    def _read_keys(self) -> None:
        model: ReviewModel = self.sourceModel()  # type: ignore[assignment]
        self._keys = [self._sort_key(r, self._sort_col) for r in model._rows] if self._sort_col >= 0 else None
        self._order = None

    def _full_order(self) -> list[int]:
        if self._order is None:
            order = sorted(range(len(self._tie)), key=self._tie.__getitem__)
            if self._keys is not None:
                order.sort(key=self._keys.__getitem__, reverse=self._desc)       # stable, also in reverse
            self._order = order
        return self._order

    def _before(self, a: int, b: int) -> bool:
        if self._keys is not None:
            ka, kb = self._keys[a], self._keys[b]
            if ka != kb:
                return (ka < kb) != self._desc
        return self._tie[a] < self._tie[b]

    def _find(self, source_row: int) -> int:
        """Proxy row of ``source_row``; of the row that follows it when it is filtered out."""
        lo, hi = 0, len(self._map)
        while lo < hi:
            mid = (lo + hi) // 2
            if self._before(self._map[mid], source_row):
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _shown(self, source_row: int, proxy_row: int) -> bool:
        return proxy_row < len(self._map) and self._map[proxy_row] == source_row

    def nearest(self, source_row: int | None) -> int:
        """Proxy row to go on with when ``source_row`` has left the filter (-1 = no rows)."""
        if source_row is None or not 0 <= source_row < len(self._tie):
            return 0 if self._map else -1
        return min(self._find(source_row), len(self._map) - 1)

    def _set_map(self, new: list[int]) -> None:
        """Show ``new``; the current row and the selection stay with their strings."""
        self.layoutAboutToBeChanged.emit()
        old, self._map = self._map, new
        kept = self.persistentIndexList()
        if kept:
            at = {s: p for p, s in enumerate(new)}
            self.changePersistentIndexList(
                kept, [self.index(at.get(old[i.row()], -1), i.column()) for i in kept])
        self.layoutChanged.emit()

    def _filtered(self) -> list[int]:
        return [s for s in self._full_order() if self.filterAcceptsRow(s)]

    def _refilter(self) -> None:
        if self.sourceModel() is None:
            return
        new = self._filtered()
        if new != self._map:
            self._set_map(new)

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        desc = order == Qt.SortOrder.DescendingOrder
        if (column, desc) == (self._sort_col, self._desc):
            return
        before = self._full_order() if column >= 0 else range(len(self._tie))
        for pos, s in enumerate(before):
            self._tie[s] = pos
        self._sort_col, self._desc = column, desc
        if self.sourceModel() is None:
            return
        self._read_keys()
        shown = set(self._map)
        self._set_map([s for s in self._full_order() if s in shown])

    # -------------------------------------------------------- source model
    def setSourceModel(self, model) -> None:       # noqa: N802 (Qt name)
        self.beginResetModel()
        old = self.sourceModel()
        if old is not None:
            old.modelAboutToBeReset.disconnect(self.beginResetModel)
            old.modelReset.disconnect(self._on_reset)
            old.dataChanged.disconnect(self._on_data_changed)
        super().setSourceModel(model)
        model.modelAboutToBeReset.connect(self.beginResetModel)
        model.modelReset.connect(self._on_reset)
        model.dataChanged.connect(self._on_data_changed)
        self._on_reset()

    def _on_reset(self) -> None:
        self._tie = list(range(self.sourceModel().rowCount()))
        self._read_keys()
        self._map = self._filtered()
        self.endResetModel()

    def _on_data_changed(self, top_left, bottom_right, _roles=()) -> None:
        first, last = top_left.row(), bottom_right.row()
        if first != last:
            self._read_keys()
            self._refilter()
            if self._map:
                self.dataChanged.emit(self.index(0, top_left.column()),
                                      self.index(len(self._map) - 1, bottom_right.column()))
            return
        rows, root = self._map, QModelIndex()
        p = self._find(first)                      # still with the old value
        was = self._shown(first, p)
        q = p
        if self._keys is not None:
            key = self._sort_key(self.sourceModel().row_dict(first), self._sort_col)
            if key != self._keys[first]:
                if was:
                    rows.pop(p)
                self._keys[first] = key
                self._order = None
                q = self._find(first)
                if was:
                    rows.insert(p, first)
        if not self.filterAcceptsRow(first):
            if was:
                self.beginRemoveRows(root, p, p)
                rows.pop(p)
                self.endRemoveRows()
            return
        if not was:
            self.beginInsertRows(root, q, q)
            rows.insert(q, first)
            self.endInsertRows()
            return
        if q != p:
            self.beginMoveRows(root, p, p, root, q + 1 if q > p else q)
            rows.insert(q, rows.pop(p))
            self.endMoveRows()
        self.dataChanged.emit(self.index(q, top_left.column()), self.index(q, bottom_right.column()))

    # ------------------------------------------------------- Qt interface
    def rowCount(self, parent=QModelIndex()) -> int:                # noqa: N802 (Qt name)
        return 0 if parent.isValid() else len(self._map)

    def columnCount(self, parent=QModelIndex()) -> int:             # noqa: N802 (Qt name)
        return 0 if parent.isValid() else len(COLUMNS)

    def index(self, row: int, column: int, parent=QModelIndex()) -> QModelIndex:
        if parent.isValid() or not (0 <= row < len(self._map) and 0 <= column < len(COLUMNS)):
            return QModelIndex()
        return self.createIndex(row, column)

    def parent(self, index=None):
        return super().parent() if index is None else QModelIndex()

    def mapToSource(self, index) -> QModelIndex:                    # noqa: N802 (Qt name)
        if not index.isValid() or index.row() >= len(self._map):
            return QModelIndex()
        return self.sourceModel().index(self._map[index.row()], index.column())

    def mapFromSource(self, index) -> QModelIndex:                  # noqa: N802 (Qt name)
        if not index.isValid() or index.row() >= len(self._tie):
            return QModelIndex()
        p = self._find(index.row())
        return self.index(p, index.column()) if self._shown(index.row(), p) else QModelIndex()

    def headerData(self, section: int, orientation: Qt.Orientation,  # noqa: N802 (Qt name)
                   role: int = Qt.ItemDataRole.DisplayRole):
        model = self.sourceModel()                 # the default asks for a cell: no titles without rows
        return model.headerData(section, orientation, role) if model is not None else None

    # -------------------------------------------------------------- filter
    def set_src_length(self, lo: int | None = None, hi: int | None = None) -> None:
        """Only rows whose ``src_chars`` is within ``[lo, hi]`` (0 / None = unbounded)."""
        clean_lo = lo if isinstance(lo, int) and not isinstance(lo, bool) and lo > 0 else 0
        clean_hi = hi if isinstance(hi, int) and not isinstance(hi, bool) and hi > 0 else 0
        if (clean_lo, clean_hi) == (self._src_min, self._src_max):
            return
        self._src_min, self._src_max = clean_lo, clean_hi
        self._refilter()

    def set_model(self, model: str | None) -> None:
        """Only rows whose current translation was made by `model` (None = any; "" = no model recorded)."""
        self._model = model
        self._refilter()

    def set_status(self, status: str) -> None:
        self._status = status
        self._refilter()

    def set_scope(self, scope: str) -> None:
        clean = scope if scope in (SCOPE_BOTH, SCOPE_SOURCE, SCOPE_TRANSLATION) else SCOPE_BOTH
        if self._text:
            model = self.sourceModel()
            if isinstance(model, ReviewModel):
                model._ensure_haystack(clean)
        self._scope = clean
        self._refilter()

    def set_text(self, text: str) -> None:
        needle = text.strip().lower()
        if needle:
            model = self.sourceModel()
            if isinstance(model, ReviewModel):
                model._ensure_haystack(self._scope)
        self._text = needle
        self._refilter()

    def set_package(self, package: str, *, literal: bool = False) -> None:
        self._package = package if literal else ("" if package == ALL_PACKAGES else package)
        self._refilter()

    def filterAcceptsRow(self, source_row: int, _parent=None) -> bool:     # noqa: N802
        model: ReviewModel = self.sourceModel()  # type: ignore[assignment]
        lo, hi = self._src_min, self._src_max
        if self._status == ALL and not self._package and self._model is None and not lo and not hi:     # search only (fast path)
            if not self._text:
                return True
            hay = model._haystack_for(self._scope)
            return self._text in (hay[source_row] if hay is not None else model.haystack(source_row, self._scope))
        r = model.row_dict(source_row)
        if lo or hi:
            sc = _src_chars(r)
            if (lo and sc < lo) or (hi and sc > hi):
                return False
        if self._status == ATTENTION:
            if r["status"] not in ATTENTION_STATUSES:
                return False
        elif self._status == TOO_LONG:
            if not model.too_long(r):
                return False
        elif self._status == GLOSSARY:
            if not model.glossary_problem(r):
                return False
        elif self._status != ALL and r["status"] != self._status:
            return False
        if self._package and self._package not in r["packages"]:
            return False
        if self._model is not None and (r["status"] not in DONE or row_model(r) != self._model):
            return False
        return not self._text or self._text in model.haystack(source_row, self._scope)


class _ClampedLabel(QLabel):
    """Plain-text info label capped at ``max_lines`` wrapped lines (elided with '…'), re-elided on resize,
    with the full text in the tooltip."""

    def __init__(self, parent: QWidget | None = None, max_lines: int = 3):
        super().__init__(parent)
        self._max_lines = max_lines
        self._full_text = ""
        self.setWordWrap(True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)

    def setText(self, text: str) -> None:                          # noqa: N802 (Qt name)
        self._full_text = str(text)
        self.setToolTip("" if (not self._full_text or self._full_text == "–") else self._full_text)
        self._relayout()

    def full_text(self) -> str:
        return self._full_text

    def hasHeightForWidth(self) -> bool:                           # noqa: N802 (Qt name)
        return True

    def _effective_width(self, width: int | None = None) -> int:
        if width is not None:
            raw = width
        elif self.isVisible() or self.width() > 100:
            raw = self.contentsRect().width()
        else:
            win = self.window()
            raw = max(200, (win.width() if win is not None else 800) - 160)
        return max(1, raw - 2 * self.margin() - 2)

    def _wrap_and_elide(self, width: int) -> tuple[str, int]:
        text = self._full_text
        if not text or text == "–":
            return text, 1
        fm = self.fontMetrics()
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        paragraphs = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n").split("\n")
        lines: list[str] = []
        truncated = False
        for p_idx, para in enumerate(paragraphs):
            has_more_paras = p_idx + 1 < len(paragraphs)
            if not para:
                if len(lines) + 1 == self._max_lines and has_more_paras:
                    rest = " ".join(p.strip() for p in paragraphs[p_idx + 1:] if p.strip())
                    elided = fm.elidedText(rest + "…", Qt.TextElideMode.ElideRight, width) if rest else "…"
                    lines.append(elided)
                    truncated = True
                    break
                lines.append("")
                if len(lines) == self._max_lines:
                    break
                continue
            lay = QTextLayout(para, self.font())
            lay.setTextOption(opt)
            lay.beginLayout()
            while True:
                line = lay.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(width)
                start = line.textStart()
                length = line.textLength()
                if len(lines) + 1 == self._max_lines:
                    rem_in_para = para[start + length:].strip()
                    if rem_in_para:
                        elided = fm.elidedText(para[start:].rstrip(), Qt.TextElideMode.ElideRight, width)
                        if not elided.endswith("…"):
                            elided = fm.elidedText(
                                para[start:start + length].rstrip() + "…",
                                Qt.TextElideMode.ElideRight,
                                width,
                            )
                        lines.append(elided)
                        truncated = True
                    elif has_more_paras:
                        base = para[start:start + length].rstrip()
                        lines.append(fm.elidedText(base + "…", Qt.TextElideMode.ElideRight, width))
                        truncated = True
                    else:
                        lines.append(para[start:start + length].rstrip())
                    break
                lines.append(para[start:start + length].rstrip())
            lay.endLayout()
            if len(lines) >= self._max_lines:
                break
        n_lines = max(1, min(self._max_lines, len(lines)))
        if not truncated:
            return text, n_lines
        return "\n".join(lines[:self._max_lines]), n_lines

    def _line_height(self, n_lines: int) -> int:
        fm = self.fontMetrics()
        margins = (
            self.contentsMargins().top()
            + self.contentsMargins().bottom()
            + 2 * self.frameWidth()
            + 2 * self.margin()
        )
        return max(1, n_lines) * fm.lineSpacing() + margins

    def heightForWidth(self, width: int) -> int:                   # noqa: N802 (Qt name)
        _, n_lines = self._wrap_and_elide(self._effective_width(width))
        return self._line_height(n_lines)

    def sizeHint(self) -> QSize:                                   # noqa: N802 (Qt name)
        w = max(200, self._effective_width())
        return QSize(w, self.heightForWidth(w))

    def minimumSizeHint(self) -> QSize:                            # noqa: N802 (Qt name)
        return QSize(40, self._line_height(1))

    def resizeEvent(self, event) -> None:                          # noqa: N802 (Qt name)
        super().resizeEvent(event)
        self._relayout()

    def showEvent(self, event) -> None:                            # noqa: N802 (Qt name)
        super().showEvent(event)
        self._relayout()

    def _relayout(self) -> None:
        shown, _ = self._wrap_and_elide(self._effective_width())
        if super().text() != shown:
            QLabel.setText(self, shown)


class _CompactSpinBox(QSpinBox):
    """QSpinBox that shrinks cleanly in narrow windows and gets its full width when there is room."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def minimumSizeHint(self) -> QSize:                            # noqa: N802 (Qt name)
        h = super().minimumSizeHint()
        return QSize(min(h.width(), 64), h.height())

    def sizeHint(self) -> QSize:                                   # noqa: N802 (Qt name)
        h = super().sizeHint()
        self.setMaximumWidth(h.width())
        return QSize(min(h.width(), 92), h.height())               # the rest comes from its stretch factor


EDITOR_HEIGHT_KEY = "review/editor_height"
MIN_TABLE_ROWS = 6


class ReviewWindow(QWidget):
    """Top-level window to review, edit, approve or reset translations."""

    changed = Signal()
    retranslate_requested = Signal(list)           # source texts to re-translate (opens the Translate dialog)
    retranslate_limited = Signal(str, int)         # (source, max_chars) for manual-limit re-translation

    def __init__(
        self,
        workspace: Workspace,
        packages: list[str] | None,
        parent: QWidget | None = None,
        embedded: bool = False,
    ):
        super().__init__(parent, Qt.WindowType.Widget if embedded else Qt.WindowType.Window)
        self.embedded = embedded
        self.ws, self.packages = workspace, packages
        self.setWindowTitle(f"Review translations – {workspace.plugin.name}")
        if not embedded:
            self.resize(1100, 750)
        # similar translated strings are looked up per shown row (all 100k at once take long)
        rows = workspace.strings(packages, similar=False)
        self.model = ReviewModel(rows, self)
        self.model.set_length_rule(*workspace.length_settings())
        self.model.set_glossary(self._load_glossary())
        self._similar_lookup = None                # Workspace.similar_snapshot, made on first use
        self._similar_job: Job | None = None       # builds a large reuse index off the GUI thread
        self._similar_pending = False              # ... and its result has not arrived yet
        self._glossary_row: int | None = None      # the row that was open when that check started
        self._glossary_job: Job | None = None      # checks many translations for the "Glossary" filter
        self._similar_checked: set[int] = set()    # source rows looked up already
        # source rows built without memory entry (as no entry); _sync_rows_from_memory skips them
        # while they still have none
        entries = workspace.memory.entries
        self._no_entry = {
            i for i, r in enumerate(rows)
            if not entries.get(r.get("hash") or text_hash(r["source"]))
        }
        self._last_row_change: tuple[str, str, str, list[str]] | None = None
        self.proxy = ReviewFilter(self)
        self.proxy.setSourceModel(self.model)
        self._current: int | None = None          # source row shown in the editor
        self._baseline = ""                         # editor text right after loading the row
        self._next_target: int | None = None       # source row "Next" goes to when nothing is selected
        self._next_hint = 0                        # fallback proxy row for "Next" when nothing is selected
        self._syncing = False                      # True while the window moves the selection itself
        self._constructing = True
        self._saved_editor_height = self._read_saved_editor_height()
        self._min_editor_height = self._saved_editor_height
        self._shown_once = False
        self._rule_cache: dict[str, dict] = {}     # source -> Workspace.rule_values (for the shown row)
        self._last_replace: list[replace.Change] = []   # applied by the last search & replace (undo)
        self._build_ui()
        self._fill_packages()
        self._fill_models()
        self._update_count()
        self._show_row(None)
        if self.attention_count():                 # open on what needs a decision first
            self.status_combo.setCurrentIndex(self.status_combo.findData(ATTENTION))
        if self.proxy.rowCount():
            self.select_proxy_row(0)
        self._constructing = False
        if not self.embedded:
            self.fit_editor_pane()

    def attention_count(self) -> int:
        """Rows that are failed or refused."""
        return sum(1 for i in range(self.model.rowCount())
                   if self.model.row_dict(i)["status"] in ATTENTION_STATUSES)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self._filters_layout = self._build_filters()
        layout.addLayout(self._filters_layout)
        splitter = QSplitter(Qt.Orientation.Vertical, self)
        splitter.addWidget(self._build_table())
        # the editor scrolls when the window is small, so the table keeps a usable number of rows
        editor_scroll = QScrollArea(self)
        editor_scroll.setWidgetResizable(True)
        editor_scroll.setFrameShape(QFrame.Shape.NoFrame)
        editor_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.editor_body = self._build_editor()
        editor_scroll.setWidget(self.editor_body)          # sized by need, not by the editors' preferred size
        editor_scroll.setMinimumHeight(120)
        self.editor_scroll = editor_scroll
        splitter.addWidget(editor_scroll)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([500, 500])               # table : editor = 1 : 1 at any window size
        splitter.splitterMoved.connect(self._on_splitter_moved)
        self.splitter = splitter
        layout.addWidget(splitter, 1)
        self._buttons_layout = self._build_buttons(self)
        layout.addLayout(self._buttons_layout)          # outside the scrolling editor: always visible
        self._build_shortcuts()

    def _build_shortcuts(self) -> None:
        for seq in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(QKeySequence(seq), self, self._save_and_next_if_enabled)
        self.focus_search_action = self._shortcut_action("Focus search", "Ctrl+F", self.focus_search)
        self.replace_action = self._shortcut_action("Replace in translations", "Ctrl+H", self.open_replace)
        self.save_action = self._shortcut_action("Save as reviewed", "Ctrl+S", self._save_if_enabled)
        self.next_action = self._shortcut_action("Next row", "Alt+Down", self._next_if_enabled)
        self.prev_action = self._shortcut_action("Previous row", "Alt+Up", self._prev_if_enabled)
        self.use_suggestion_action = self._shortcut_action(
            "Use suggestion", "Ctrl+U", self._use_suggestion_if_enabled
        )

    def _shortcut_action(self, text: str, shortcut: str, slot) -> QAction:
        action = QAction(text, self)
        action.setShortcut(QKeySequence(shortcut))
        action.triggered.connect(lambda _checked=False: slot())
        self.addAction(action)
        return action

    def focus_search(self) -> None:
        if self.search_edit.isEnabled():
            self.search_edit.setFocus()
            self.search_edit.selectAll()

    def _save_if_enabled(self) -> None:
        if self.save_btn.isEnabled():
            self.save_current()

    def _save_and_next_if_enabled(self) -> None:
        if self.save_btn.isEnabled():
            self.save_and_next()

    def _use_suggestion_if_enabled(self) -> None:
        if self.use_suggestion_btn.isEnabled():
            self.use_suggestion()

    def _next_if_enabled(self) -> None:
        if self.next_btn.isEnabled():
            self.next_row()

    def _prev_if_enabled(self) -> None:
        if self.next_btn.isEnabled():
            self.prev_row()

    def _build_filters(self) -> QVBoxLayout:
        """Search (+ scope + count) on top, the Status/Model/Package filters below – fits narrow windows."""
        row = QHBoxLayout()
        self.status_combo = ElidedCombo(self, max_width=260)
        # its few short texts stay readable; the package and model filters give way first
        self.status_combo.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.status_combo.addItem(ALL, ALL)
        self.status_combo.addItem("Failed + refused", ATTENTION)
        self.status_combo.setItemData(1, "Strings the model could not translate or refused – "
                                         "fix them by hand or re-translate them", Qt.ItemDataRole.ToolTipRole)
        self.status_combo.addItem("Too long", TOO_LONG)
        self.status_combo.setItemData(2, "Translations longer than their character limit",
                                      Qt.ItemDataRole.ToolTipRole)
        self.status_combo.addItem("Glossary", GLOSSARY)
        self.status_combo.setItemData(3, "Translations that do not use the wording of the glossary",
                                      Qt.ItemDataRole.ToolTipRole)
        for status in STATUSES:
            self.status_combo.addItem(status.capitalize(), status)
        self.status_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.status_combo.setMinimumContentsLength(6)
        self.status_combo.currentIndexChanged.connect(
            lambda _i: self._on_filter_status(self.status_combo.currentData() or ALL))
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search source and translation…")
        self.search_edit.setToolTip("Search source and translation (Ctrl+F)")
        self.search_edit.addAction(icon("search", "muted"), QLineEdit.ActionPosition.LeadingPosition)
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(160)
        self.search_edit.textChanged.connect(self._on_filter_text)
        self._search_timer = QTimer(self, singleShot=True, interval=SEARCH_DELAY_MS, timeout=self._apply_search)
        self.scope_combo = QComboBox(self)
        self.scope_combo.setToolTip("Where to search: source text, translation, or both")
        for scope_val, scope_label, _ph, _tip in SEARCH_SCOPES:
            self.scope_combo.addItem(scope_label, scope_val)
        saved_scope = self._read_saved_search_scope()
        scope_idx = self.scope_combo.findData(saved_scope)
        if scope_idx >= 0:
            self.scope_combo.setCurrentIndex(scope_idx)
        self.proxy.set_scope(saved_scope)
        self._update_search_scope_ui(saved_scope)
        self.scope_combo.currentIndexChanged.connect(
            lambda _i: self._on_filter_scope(self.scope_combo.currentData() or SCOPE_BOTH)
        )
        self.package_combo = ElidedCombo(self, max_width=260, hint_width=118)     # grows when there is room
        self.package_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.package_combo.setMinimumContentsLength(6)     # shrinks at 700 px also with Windows fonts
        self.package_combo.currentIndexChanged.connect(
            lambda _i: self._on_filter_package(self.package_combo.currentData()))
        self.model_combo = ElidedCombo(self, max_width=260)
        self.model_combo.setToolTip("Only translations made by this model")
        # long model ids are capped at 260 px and elided; the popup still shows them in full
        self.model_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.model_combo.setMinimumContentsLength(4)       # shrinks to keep the window usable at 700 px
        self.model_combo.currentIndexChanged.connect(self._on_filter_model)
        self.src_min_spin = _CompactSpinBox(self)
        self.src_min_spin.setRange(0, MANUAL_LIMIT_MAX)
        self.src_min_spin.setSpecialValueText("any")
        self.src_min_spin.setSuffix(" chars")
        self.src_min_spin.setToolTip("Minimum source length in characters (0 = any)")
        self.src_min_spin.valueChanged.connect(self._on_filter_length)
        self.src_max_spin = _CompactSpinBox(self)
        self.src_max_spin.setRange(0, MANUAL_LIMIT_MAX)
        self.src_max_spin.setSpecialValueText("any")
        self.src_max_spin.setSuffix(" chars")
        self.src_max_spin.setToolTip("Maximum source length in characters (0 = any)")
        self.src_max_spin.valueChanged.connect(self._on_filter_length)
        self.count_label = QLabel(self)
        self.count_label.setTextFormat(Qt.TextFormat.PlainText)
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Search:", self))
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.scope_combo)
        search_row.addWidget(self.count_label)
        self.replace_btn = QPushButton("Replace…", self)
        self.replace_btn.setToolTip("Search and replace in the translations (Ctrl+H)")
        self.replace_btn.clicked.connect(self.open_replace)
        search_row.addWidget(self.replace_btn)
        for label, w in (("Status:", self.status_combo), ("Model:", self.model_combo),
                         ("Package:", self.package_combo)):
            row.addWidget(QLabel(label, self))
            row.addWidget(w, 100 if w is self.package_combo else 0)
        row.addWidget(QLabel("Length:", self))
        row.addWidget(self.src_min_spin, 20)
        row.addWidget(QLabel("to", self))
        row.addWidget(self.src_max_spin, 20)
        row.addStretch(1)
        box = QVBoxLayout()
        box.addLayout(search_row)
        box.addLayout(row)
        return box

    def _build_table(self) -> QTableView:
        self.table = QTableView(self)
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        # no sort column before sorting is enabled: enabling would sort all rows by column 0 first
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(22)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for col, width in (
            (COL_STATUS, 90),
            (COL_SOURCE, 380),
            (COL_TRANSLATION, 380),
            (COL_SRC_CHARS, 90),
            (COL_DST_CHARS, 90),
            (COL_MODEL, 120),
        ):
            self.table.setColumnWidth(col, width)
        header.setStretchLastSection(True)
        self.table.selectionModel().currentRowChanged.connect(self._on_current_changed)
        return self.table

    def _build_editor(self) -> FitScrollBody:
        box = FitScrollBody(self)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        self.source_edit = CompactEdit(4, box)
        self.source_edit.setReadOnly(True)
        self.translation_edit = CompactEdit(5, box)
        self.translation_edit.setPlaceholderText("Translation")
        self.translation_edit.installEventFilter(self)
        self.translation_edit.textChanged.connect(self._update_length_line)
        for edit in (self.source_edit, self.translation_edit):
            edit.viewport().installEventFilter(self)       # tooltips with the values of [keywords]
        self.length_label = QLabel(box)
        self.length_label.setTextFormat(Qt.TextFormat.PlainText)
        self.length_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.length_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.length_label.setMinimumWidth(80)
        set_role(self.length_label, "muted")
        self.max_chars_label = QLabel("Max:", box)
        self.limit_spin = QSpinBox(box)
        self.limit_spin.setRange(MANUAL_LIMIT_MIN, MANUAL_LIMIT_MAX)
        self.limit_spin.setSuffix(" chars")
        self.limit_spin.setToolTip("Maximum number of characters for re-translating this string")
        self.clear_limit_btn = QPushButton("Clear limit", box)
        self.clear_limit_btn.setToolTip(
            "Remove the manual character limit for this string and use the general length rule again"
        )
        self.clear_limit_btn.clicked.connect(self.clear_manual_limit)
        self.clear_limit_btn.hide()
        self.retranslate_limit_btn = QPushButton("Re-translate with limit…", box)
        self.retranslate_limit_btn.setToolTip(
            "Translate this string again; the model gets this maximum number of characters"
        )
        self.retranslate_limit_btn.clicked.connect(self.retranslate_with_limit)
        length_row = QHBoxLayout()
        length_row.setContentsMargins(0, 0, 0, 0)
        length_row.addWidget(self.length_label, 1)
        length_row.addWidget(self.max_chars_label)
        length_row.addWidget(self.limit_spin)
        length_row.addWidget(self.clear_limit_btn)
        length_row.addWidget(self.retranslate_limit_btn)
        self.context_label = self._info_label(box)
        self.refused_label = self._info_label(box)
        self.model_info_label = self._info_label(box)
        self.attempt_label = self._info_label(box)
        self.reason_label = self._info_label(box)
        self.previous_label = _ClampedLabel(box, max_lines=3)
        self.suggestion_label = _ClampedLabel(box, max_lines=3)
        self.last_output_edit = CompactEdit(3, box)
        self.last_output_edit.setReadOnly(True)
        self.rule_words_label = self._info_label(box)
        self.rule_words_label.setToolTip("Values of the [keywords] the source uses (grammar rules) and their "
                                         "translations – hover a [keyword] in the text for all of them")
        form = QFormLayout()
        form.addRow("Source:", self.source_edit)
        form.addRow("Translation:", self.translation_edit)
        form.addRow("Length:", length_row)
        form.addRow("Context:", self.context_label)
        form.addRow("Rule words:", self.rule_words_label)
        self._editor_form = form
        form.addRow("Translated by:", self.model_info_label)
        form.addRow("Last attempt:", self.attempt_label)
        form.addRow("Reason:", self.reason_label)
        form.addRow("Previous:", self.previous_label)
        form.addRow("Refused by:", self.refused_label)
        form.addRow("Suggestion:", self.suggestion_label)
        form.addRow("Last output:", self.last_output_edit)
        layout.addLayout(form)
        return box

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Ctrl+Enter inside the editor = save as reviewed and next (also works without an active window);
        hovering a [keyword] in the source or translation shows its rule values."""
        if event.type() == QEvent.Type.ToolTip and isinstance(event, QHelpEvent):
            for edit in (self.source_edit, self.translation_edit):
                if obj is edit.viewport():
                    tip = self.rule_tooltip_at(edit, event.pos())
                    if tip:
                        QToolTip.showText(event.globalPos(), tip, obj)
                    else:
                        QToolTip.hideText()
                    return True
        if (obj is self.translation_edit and event.type() == QEvent.Type.KeyPress
                and isinstance(event, QKeyEvent) and self._handle_key_shortcut(event)):
            return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:         # noqa: N802 (Qt name)
        if self._handle_key_shortcut(event):
            event.accept()
            return
        super().keyPressEvent(event)

    def _handle_key_shortcut(self, event: QKeyEvent) -> bool:
        """Fallback for window shortcuts when the window is not active (e.g. headless tests)."""
        mods = event.modifiers() & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.MetaModifier
        )
        key = event.key()
        if mods == Qt.KeyboardModifier.ControlModifier:
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._save_and_next_if_enabled()
                return True
            if key == Qt.Key.Key_S:
                self._save_if_enabled()
                return True
            if key == Qt.Key.Key_F:
                self.focus_search()
                return True
            if key == Qt.Key.Key_U:
                self._use_suggestion_if_enabled()
                return True
        elif mods == Qt.KeyboardModifier.AltModifier:
            if key == Qt.Key.Key_Down:
                self._next_if_enabled()
                return True
            if key == Qt.Key.Key_Up:
                self._prev_if_enabled()
                return True
        return False

    # ---------------------------------------------------------- rule words
    def rule_values(self, source: str | None = None) -> dict[str, list[tuple[str, str | None]]]:
        """Workspace.rule_values of ``source`` (default: the shown row), cached per source."""
        if source is None:
            r = self.current_row()
            if r is None:
                return {}
            source = r["source"]
        if source not in self._rule_cache:
            try:
                self._rule_cache[source] = self.ws.rule_values(source) or {}
            except Exception:                      # never let a tooltip break the window
                self._rule_cache[source] = {}
        return self._rule_cache[source]

    def rule_tooltip(self, keyword: str) -> str:
        """Rich-text tooltip for [keyword] of the shown row ('' if it is no rule keyword of the source)."""
        values = self.rule_values().get(keyword)
        if not values:
            return ""
        lines = [html.escape(line).replace(html.escape(NOT_TRANSLATED), f"<i>{NOT_TRANSLATED}</i>")
                 for line in rule_lines(values, RULE_TIP_VALUES)]
        return f"<b>[{html.escape(keyword)}]</b><br>" + "<br>".join(lines)

    def rule_tooltip_at(self, edit: QPlainTextEdit, pos) -> str:
        cursor = edit.cursorForPosition(pos)
        rect = edit.cursorRect(cursor)
        if abs(rect.center().y() - pos.y()) > rect.height():      # below the last line
            return ""
        keyword = keyword_at(cursor.block().text(), cursor.positionInBlock())
        return self.rule_tooltip(keyword) if keyword else ""

    def _show_rule_words(self, r: dict) -> None:
        values = self.rule_values(r["source"]) if r else {}
        lines = [f"[{kw}]: " + "; ".join(rule_lines(vals, RULE_INFO_VALUES))
                 for kw, vals in values.items() if vals]
        self.rule_words_label.setText("\n".join(lines))
        self._editor_form.setRowVisible(self.rule_words_label, bool(lines))

    @staticmethod
    def _info_label(parent: QWidget) -> QLabel:
        label = QLabel(parent)
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _build_buttons(self, parent: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        self.use_suggestion_btn = QPushButton("Use suggestion", parent)
        self.use_suggestion_btn.clicked.connect(self.use_suggestion)
        self.reset_btn = QPushButton("Reset to open", parent)
        self.reset_btn.clicked.connect(self.reset_current)
        self.save_btn = QPushButton(icon("success", "primary"), "Save as reviewed", parent)
        set_role(self.save_btn, "primary")
        self.save_btn.setToolTip("Save as reviewed (Ctrl+S) · Ctrl+Enter: save as reviewed and go to the next row")
        self.save_btn.clicked.connect(self.save_current)
        self.next_btn = QPushButton("Next", parent)
        self.next_btn.setToolTip("Next row (Alt+Down; previous row: Alt+Up)")
        self.next_btn.clicked.connect(self.next_row)
        self.retranslate_btn = QPushButton("Re-translate selected…", parent)
        self.retranslate_btn.setToolTip("Open the Translate dialog for the selected rows (choose a provider there)")
        self.retranslate_btn.clicked.connect(self.retranslate_selected)
        row.addWidget(self.use_suggestion_btn)
        row.addWidget(self.retranslate_btn)
        row.addStretch(1)
        for b in (self.reset_btn, self.save_btn, self.next_btn):
            row.addWidget(b)
        return row

    def _fill_models(self, keep: bool = False) -> None:
        """Model filter entries: "All models" + each model of a translation, with counts.
        ``keep``: the chosen model stays chosen even when it has no translation left."""
        current = self.model_combo.currentData() if self.model_combo.count() else ALL_MODELS
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItem("All models", ALL_MODELS)
        models = self.model.models()
        if keep and current is not None:
            models.setdefault(current, 0)
        for model, n in sorted(models.items(), key=lambda kv: (-kv[1], kv[0])):
            label = f"reused translations ({n:,})" if model == REUSE else model_label(model, n)
            self.model_combo.addItem(label, model)
        index = self.model_combo.findData(current) if current is not None else 0
        self.model_combo.setCurrentIndex(max(index, 0))
        self.model_combo.blockSignals(False)
        if index < 0 and current is not None:      # the model has no translations any more
            self._on_filter_model(0)

    def set_model_filter(self, model: str | None) -> bool:
        index = self.model_combo.findData(model) if model is not None else 0
        if index >= 0:
            self.model_combo.setCurrentIndex(index)
        return index >= 0

    def _fill_packages(self) -> None:
        self.package_combo.blockSignals(True)
        self.package_combo.clear()
        self.package_combo.addItem(ALL_PACKAGES, "")
        for pkg in self.model.packages():
            self.package_combo.addItem(pkg, pkg)
        self.package_combo.blockSignals(False)

    # -------------------------------------------------------------- filters
    @staticmethod
    def _read_saved_search_scope() -> str:
        from . import main_window as _mw
        raw = _mw.qsettings().value(SEARCH_SCOPE_KEY)
        return raw if isinstance(raw, str) and raw in (SCOPE_BOTH, SCOPE_SOURCE, SCOPE_TRANSLATION) else SCOPE_BOTH

    def _update_search_scope_ui(self, scope: str) -> None:
        for val, _label, placeholder, tip in SEARCH_SCOPES:
            if val == scope:
                self.search_edit.setPlaceholderText(placeholder)
                self.search_edit.setToolTip(tip)
                return

    def _on_filter_scope(self, scope: str) -> None:
        clean = scope if scope in (SCOPE_BOTH, SCOPE_SOURCE, SCOPE_TRANSLATION) else SCOPE_BOTH
        self._update_search_scope_ui(clean)
        from . import main_window as _mw
        s = _mw.qsettings()
        s.setValue(SEARCH_SCOPE_KEY, clean)
        s.sync()
        if self._search_timer.isActive():
            self._search_timer.stop()
            self.proxy.set_text(self.search_edit.text())
        self._apply_filter(self.proxy.set_scope, clean)

    def _on_filter_status(self, status: str) -> None:
        self._stop_glossary_job()
        if status == GLOSSARY:
            pairs = self.model.unchecked_pairs()
            if len(pairs) >= GLOSSARY_JOB_ROWS:    # seconds for 100k rows: the table fills when it is done
                job = Job(self.model.glossary_check(pairs))
                job.done.connect(self._on_glossary_checked)
                job.failed.connect(lambda _msg: self._on_glossary_checked(None))
                self._glossary_job = job
                self._glossary_row = self._current
                self.model.glossary_pending = True
                job.start()
        self._apply_filter(self.proxy.set_status, status)

    def _on_glossary_checked(self, result) -> None:
        self._glossary_job = None
        self.model.glossary_pending = False
        if result is not None:
            self.model.add_glossary_check(result)
        self._apply_filter(self.proxy.set_status, GLOSSARY)
        row = self._proxy_of(self._glossary_row)
        if self._current is not None and self._current != self._glossary_row and row >= 0 and not self.is_dirty():
            self.select_proxy_row(row)
        elif self._current is not None:
            self._show_info(self.current_row())

    def _stop_glossary_job(self) -> None:
        if self._glossary_job is not None:
            detach(self._glossary_job)
            self._glossary_job = None
            self.model.glossary_pending = False

    def _on_filter_text(self, text: str) -> None:
        if text.strip() and self.model.rowCount() >= SEARCH_DELAY_ROWS:      # filtering 100k rows per keystroke: wait for a pause
            self._search_timer.start()
            return
        self._search_timer.stop()
        self._apply_filter(self.proxy.set_text, text)

    def _flush_search(self) -> None:
        if self._search_timer.isActive():
            self._search_timer.stop()
            self._apply_search()

    def _apply_search(self) -> None:
        self._apply_filter(self.proxy.set_text, self.search_edit.text())

    def _on_filter_package(self, package: str | None = None) -> None:
        if package is None:
            package = self.package_combo.currentData() or ""
        self._apply_filter(lambda p: self.proxy.set_package(p, literal=True), package)

    def _on_filter_model(self, _index: int) -> None:
        self._apply_filter(self.proxy.set_model, self.model_combo.currentData())

    def _on_filter_length(self, _value: int = 0) -> None:
        self._apply_filter(
            lambda bounds: self.proxy.set_src_length(*bounds),
            (self.src_min_spin.value(), self.src_max_spin.value()),
        )

    def _apply_filter(self, setter, value: str) -> None:
        """Change a filter without losing the editor's row: it stays selected while visible;
        a row with unsaved edits stays in the editor even if it leaves the filter."""
        self._syncing = True                       # Qt may move the current index while filtering
        try:
            setter(value)
        finally:
            self._syncing = False
        self._update_count()
        proxy_row = self._proxy_of(self._current)
        if proxy_row >= 0:
            self._set_current_index(proxy_row)
        elif self.is_dirty():
            self._set_current_index(-1)            # keep unsaved edits of a row that left the filter
            self._next_target, self._next_hint = None, 0
        elif self.proxy.rowCount():
            idx = self.table.currentIndex()
            self.select_proxy_row(idx.row() if idx.isValid() else self.proxy.nearest(self._current))
        else:
            self._set_current_index(-1)
            self._show_row(None)

    def _update_count(self) -> None:
        self.count_label.setText("checking…" if self._glossary_job is not None else
                                 f"{self.proxy.rowCount()} / {self.model.rowCount()} strings")

    # ------------------------------------------------------------ selection
    def _source_of(self, proxy_row: int) -> int | None:
        idx = self.proxy.index(proxy_row, 0)
        return self.proxy.mapToSource(idx).row() if idx.isValid() else None

    def _proxy_of(self, source_row: int | None) -> int:
        if source_row is None:
            return -1
        idx = self.proxy.mapFromSource(self.model.index(source_row, 0))
        return idx.row() if idx.isValid() else -1

    def _set_current_index(self, proxy_row: int) -> None:
        """Move the table's current row without triggering row-change handling."""
        sel = self.table.selectionModel()
        self._syncing = True
        try:
            idx = self.proxy.index(proxy_row, 0)
            if idx.isValid():
                flags = QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows
                sel.setCurrentIndex(idx, flags)
                self.table.scrollTo(idx)
            else:
                sel.clearSelection()
                sel.setCurrentIndex(QModelIndex(), QItemSelectionModel.SelectionFlag.NoUpdate)
        finally:
            self._syncing = False

    def select_proxy_row(self, row: int) -> None:
        src = self._source_of(row)
        if src is not None:
            self.select_source_row(src)

    def select_source_row(self, source_row: int) -> bool:
        """Show ``source_row`` (asks about unsaved edits first). Returns False if cancelled."""
        if source_row != self._current and not self._resolve_unsaved():
            return False
        proxy_row = self._proxy_of(source_row)
        if proxy_row >= 0:
            self._set_current_index(proxy_row)
            self._next_target, self._next_hint = None, 0
        self._show_row(source_row)
        return True

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if self._syncing:
            return
        if not current.isValid():                  # e.g. the current row left the filter
            self._next_target, self._next_hint = None, 0
            if not self.is_dirty():
                self._show_row(None)
            return
        target = self.proxy.mapToSource(current).row()   # identity, before a save may re-sort
        if target == self._current:
            return
        if not self._resolve_unsaved():
            self._set_current_index(self._proxy_of(self._current))   # stay on the edited row
            return
        self._set_current_index(self._proxy_of(target))
        self._next_target, self._next_hint = None, 0
        self._show_row(target)

    def current_row(self) -> dict | None:
        return None if self._current is None else self.model.row_dict(self._current)

    def is_dirty(self) -> bool:
        """True if the editor holds text that differs from the stored translation."""
        # compare with the editor's own text right after loading: QPlainTextEdit normalises
        # \r\n, \r and non-breaking spaces, so the raw stored string is not a usable baseline
        return self.current_row() is not None and self.translation_edit.toPlainText() != self._baseline

    def _ask_unsaved(self) -> str:
        """Ask what to do with unsaved edits: "save", "discard" or "cancel" (tests patch this)."""
        b = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self, "Unsaved changes", "The translation has unsaved changes. Save it as reviewed?",
            b.Save | b.Discard | b.Cancel, b.Cancel)
        return {b.Save: "save", b.Discard: "discard"}.get(answer, "cancel")

    def _resolve_unsaved(self) -> bool:
        """Handle unsaved edits before leaving the current row. False = stay (cancelled or not saved)."""
        if not self.is_dirty():
            return True
        answer = self._ask_unsaved()
        if answer == "save":
            return self.save_current()
        if answer == "discard":
            r = self.current_row()
            self.translation_edit.setPlainText((r.get("translation") or "") if r else "")
            self._baseline = self.translation_edit.toPlainText()
            return True
        return False

    def active_jobs(self) -> list[Job]:
        return [j for j in (self._similar_job, self._glossary_job) if j is not None and j.is_running()]

    def stop_jobs(self) -> None:
        """Cancel the background jobs without waiting: no event loop runs here, so nothing else (a
        second change of the game) can happen in between."""
        self._stop_similar_job()
        self._stop_glossary_job()

    @staticmethod
    def _read_saved_editor_height() -> int:
        from . import main_window as _mw
        raw = _mw.qsettings().value(EDITOR_HEIGHT_KEY)
        if raw is None or isinstance(raw, bool):
            return 0
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return 0
        return val if val > 0 else 0

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        sizes = self.splitter.sizes()
        if len(sizes) >= 2 and sizes[1] > 0:
            self._saved_editor_height = sizes[1]
            self._min_editor_height = sizes[1]
            from . import main_window as _mw
            s = _mw.qsettings()
            s.setValue(EDITOR_HEIGHT_KEY, int(sizes[1]))
            s.sync()

    def _can_fit_pane(self) -> bool:
        if self._constructing:
            return False
        if not self.embedded or self.isVisible():
            return True
        win = self.window()
        if isinstance(win, QMainWindow) and hasattr(win, "central_stack") and hasattr(win, "review_page"):
            return win.central_stack.currentWidget() is win.review_page
        return False

    def _activate_layouts(self) -> None:
        win = self.window()
        if win is not None and win.isVisible():
            QApplication.sendEvent(win, QEvent(QEvent.Type.LayoutRequest))
        central = win.centralWidget() if isinstance(win, QMainWindow) else None
        for w in (win, central, getattr(win, "central_stack", None), self.parentWidget(), self):
            if w is not None and w.layout() is not None:
                w.layout().activate()

    def _effective_editor_width(self) -> int:
        if self.isVisible() and self.editor_scroll.width() > 100:
            scroll_w = self.editor_scroll.width()
        elif self.splitter.isVisible() and self.splitter.width() > 100:
            scroll_w = self.splitter.width()
        else:
            win = self.window()
            if self.embedded and isinstance(win, QMainWindow):
                rail_w = win.nav_rail.width() if hasattr(win, "nav_rail") else 150
                rev_w = max(200, win.width() - rail_w)
            else:
                rev_w = max(200, self.width())
            lay = self.layout()
            m = lay.contentsMargins() if lay is not None else self.contentsMargins()
            scroll_w = max(100, rev_w - m.left() - m.right())
        return max(100, scroll_w - 2 * self.editor_scroll.frameWidth())

    def needed_editor_height(self, width: int | None = None) -> int:
        """Height the editor pane needs at ``width`` so source (4), translation (5), last output (3)
        and all visible info rows fit without scrolling."""
        body_w = self._effective_editor_width() if width is None else max(100, width)
        return max(
            self.editor_scroll.minimumHeight(),
            self.editor_body.preferred_height(body_w) + 2 * self.editor_scroll.frameWidth(),
        )

    def _min_table_height(self) -> int:
        hdr = self.table.horizontalHeader()
        header_h = max(hdr.height(), hdr.sizeHint().height())
        rh = self.table.rowHeight(0) if self.proxy.rowCount() > 0 else 0
        if rh <= 0:
            rh = self.table.verticalHeader().defaultSectionSize()
        frame = 2 * self.table.frameWidth()
        hbar = self.table.horizontalScrollBar()
        total_cols_w = sum(self.table.columnWidth(c) for c in range(self.model.columnCount()))
        avail_table_w = max(self.table.width(), self._effective_editor_width()) - frame
        need_hbar = hbar.isVisible() if self.table.isVisible() else total_cols_w > avail_table_w
        hbar_h = hbar.sizeHint().height() if need_hbar else 0
        return header_h + MIN_TABLE_ROWS * rh + frame + hbar_h

    def _splitter_height_and_chrome(self, target_win: QWidget) -> tuple[int, int]:
        if self.isVisible() and self.splitter.height() > 0:
            split_h = self.splitter.height()
            return split_h, max(0, target_win.height() - split_h)
        lay = self.layout()
        m = lay.contentsMargins() if lay is not None else self.contentsMargins()
        sp = max(0, lay.spacing()) if lay is not None and lay.spacing() >= 0 else 6
        rev_chrome = (
            m.top()
            + m.bottom()
            + self._filters_layout.sizeHint().height()
            + self._buttons_layout.sizeHint().height()
            + 2 * sp
        )
        win_chrome = 0
        if self.embedded and isinstance(target_win, QMainWindow):
            mb = target_win.menuBar().sizeHint().height() if not target_win.menuBar().isHidden() else 0
            tb = (
                target_win.toolbar.sizeHint().height()
                if hasattr(target_win, "toolbar") and not target_win.toolbar.isHidden()
                else 0
            )
            sb = target_win.statusBar().sizeHint().height() if not target_win.statusBar().isHidden() else 0
            win_chrome = mb + tb + sb
        chrome_h = win_chrome + rev_chrome
        return max(0, target_win.height() - chrome_h), chrome_h

    def fit_editor_pane(self) -> None:
        """Size the splitter (and window if needed and allowed) so the current row's details fit."""
        if getattr(self, "_in_fit_pane", False) or not self._can_fit_pane():
            return
        self._in_fit_pane = True
        try:
            self._do_fit_editor_pane()
        finally:
            self._in_fit_pane = False

    def _do_fit_editor_pane(self) -> None:
        self._activate_layouts()
        target_win = self.window()
        can_resize_win = (
            (not self.embedded and self.isWindow())
            or (self.embedded and isinstance(target_win, QMainWindow))
        )
        needed_h = self.needed_editor_height()
        min_table_h = self._min_table_height()
        handle_h = max(0, self.splitter.handleWidth())

        if self._shown_once and self.isVisible():
            cur_sizes = self.splitter.sizes()
            cur_editor_h = cur_sizes[1] if len(cur_sizes) >= 2 else 0
        else:
            cur_editor_h = 0

        desired_editor_h = max(cur_editor_h, self._min_editor_height, needed_h)
        split_h, chrome_h = self._splitter_height_and_chrome(target_win)
        needed_split_h = min_table_h + handle_h + desired_editor_h

        is_max_or_full = (
            bool(target_win.windowState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen))
            or target_win.isMaximized()
            or target_win.isFullScreen()
        )
        if can_resize_win and not is_max_or_full and needed_split_h > split_h:
            wanted_win_h = chrome_h + needed_split_h
            avail = available_screen_geometry(target_win)
            new_win_h = min(wanted_win_h, avail.height()) if avail is not None else wanted_win_h
            if new_win_h > target_win.height():
                geo = target_win.geometry()
                y = geo.y()
                if avail is not None:
                    if y + new_win_h > avail.top() + avail.height():
                        y = max(avail.top(), avail.top() + avail.height() - new_win_h)
                    elif y < avail.top():
                        y = avail.top()
                target_win.setGeometry(geo.x(), y, geo.width(), new_win_h)
                self._activate_layouts()
                split_h, chrome_h = self._splitter_height_and_chrome(target_win)

        avail_split_h = max(0, split_h - handle_h)
        max_editor_h = max(self.editor_scroll.minimumHeight(), avail_split_h - min_table_h)
        use_half = (
            not self._shown_once
            and self._saved_editor_height <= 0
            and avail_split_h > 0
            and (avail_split_h // 2) >= desired_editor_h
            and avail_split_h - (avail_split_h // 2) >= min_table_h
        )
        chosen_h = (avail_split_h // 2) if use_half else desired_editor_h
        editor_h = min(chosen_h, max_editor_h)
        table_h = max(min_table_h, avail_split_h - editor_h)
        if self.isVisible():
            self._min_editor_height = max(self._min_editor_height, editor_h)
            self._shown_once = True
        else:
            self._min_editor_height = max(self._min_editor_height, min(desired_editor_h, max_editor_h))
        if avail_split_h > 0:
            self.splitter.setSizes([table_h, editor_h])
        if self.isVisible():
            QApplication.sendEvent(self.editor_scroll, QEvent(QEvent.Type.LayoutRequest))

    def showEvent(self, event) -> None:                        # noqa: N802 (Qt name)
        super().showEvent(event)
        self.fit_editor_pane()

    def closeEvent(self, event) -> None:
        if not self._resolve_unsaved():
            event.ignore()
            return
        self.stop_jobs()
        super().closeEvent(event)

    def _show_row(self, source_row: int | None) -> None:
        if source_row is not None and source_row == self._current and self.current_row() is not None:
            return
        self._current = source_row
        self._fill_similar(source_row)
        r = self.current_row()
        self.source_edit.setPlainText(r["source"] if r else "")
        self.translation_edit.setPlainText((r.get("translation") or "") if r else "")
        self._baseline = self.translation_edit.toPlainText()
        self._show_info(r)
        for b in (
            self.save_btn, self.reset_btn, self.next_btn, self.translation_edit, self.retranslate_btn,
            self.limit_spin, self.retranslate_limit_btn,
            self.save_action, self.next_action, self.prev_action,
        ):
            b.setEnabled(r is not None)
        self.fit_editor_pane()

    def _fill_similar(self, source_row: int | None) -> None:
        """Look up a very similar translated string for a row without translation or better
        suggestion (as Workspace.strings does with similar=True), once per row."""
        if source_row is None or source_row in self._similar_checked:
            return
        r = self.model.row_dict(source_row)
        if r["status"] in DONE or r.get("suggestion_source"):
            self._similar_checked.add(source_row)
            return
        if self._similar_lookup is None:
            if self._similar_pending:
                return                             # the index is being built: filled in when ready
            try:
                if self.ws.reuse_index_pending() > SYNC_INDEX_MAX:
                    self._start_similar_job()
                    return
                self._similar_lookup = self.ws.similar_snapshot()
            except WorkspaceError:
                self._similar_lookup = lambda _source: None
        self._similar_checked.add(source_row)
        m = self._similar_lookup(r["source"])
        if m is not None:                          # not shown in the table: no dataChanged needed
            r["similar"], r["similar_source"] = m.translation, m.source
            r["suggestion_source"], r["suggestion_text"] = Workspace.suggestion_for(r)

    def _start_similar_job(self) -> None:
        """Build the reuse index (seconds for 100k translated strings) in a worker."""
        ws = self.ws

        def build(_log, should_stop):
            ws.reuse_index(should_stop)            # the slow part, can be cancelled
            return ws.similar_snapshot()

        job = Job(build)
        job.done.connect(self._on_similar_ready)
        job.failed.connect(self._on_similar_failed)
        self._similar_job = job
        self._similar_pending = True
        job.start()

    def _on_similar_failed(self, _message: str) -> None:
        self._on_similar_ready(lambda _source: None)

    def _stop_similar_job(self) -> None:
        if self._similar_job is not None and self._similar_pending:
            detach(self._similar_job)
        self._similar_pending = False

    def _on_similar_ready(self, lookup) -> None:
        self._similar_pending = False
        self._similar_lookup = lookup
        cur = self._current
        if cur is not None and cur not in self._similar_checked:
            self._fill_similar(cur)
            self._show_info(self.current_row())
            self.fit_editor_pane()

    def _show_info(self, r: dict | None) -> None:
        raw_r = r if r else None
        r = r or {}
        self._update_length_controls(raw_r)
        self.context_label.setText(context_text(r))
        self.refused_label.setText(", ".join(r.get("refused_by") or []) or "–")
        self.model_info_label.setText(model_info(r) if r else "–")
        self.attempt_label.setText(attempt_info(r) if r else "–")
        self._editor_form.setRowVisible(self.attempt_label, self.attempt_label.text() != "–")
        reason = (r.get("fail_reason") or "") if r.get("status") in ATTENTION_STATUSES else ""
        if not reason and raw_r is not None:
            missing = self.model.glossary_problem(raw_r)
            reason = f"glossary not followed: {missing}" if missing else ""
        self.reason_label.setText(reason or "–")
        self._editor_form.setRowVisible(self.reason_label, bool(reason))
        prev = r.get("previous") or {}
        if prev.get("dst"):
            prev_text = f"{prev['dst']}  ({model_label(prev.get('model') or '')}, {prev.get('status', '')})"
        else:
            prev_text = ""
        self.previous_label.setText(prev_text or "–")
        self._editor_form.setRowVisible(self.previous_label, bool(prev_text))
        if r.get("suggestion"):
            sugg_text = r["suggestion"]
        elif r.get("similar") and r.get("status") not in DONE:
            sugg_text = f"{r['similar']}  (translation of the similar string: {r.get('similar_source', '')})"
        else:
            sugg_text = ""
        self.suggestion_label.setText(sugg_text or "–")
        last_out = r.get("last_output") or ""
        self.last_output_edit.setPlainText(last_out)
        self._editor_form.setRowVisible(self.refused_label, self.refused_label.text() != "–")
        self._editor_form.setRowVisible(self.suggestion_label, bool(sugg_text))
        self._editor_form.setRowVisible(self.last_output_edit, bool(last_out))
        self._show_rule_words(r)
        self._update_suggestion_button(r)

    def suggestion(self, r: dict | None = None) -> tuple[str, str]:
        """(suggestion_source, text) the "Use …" button offers for a row ("", "" = none)."""
        r = self.current_row() if r is None else r
        if not r:
            return "", ""
        if "suggestion_source" not in r:                    # rows built elsewhere: compute like the workspace
            return Workspace.suggestion_for(r)
        return r.get("suggestion_source") or "", r.get("suggestion_text") or ""

    def _update_suggestion_button(self, r: dict) -> None:
        kind, text = self.suggestion(r) if r else ("", "")
        label, what = SUGGESTION_BUTTONS.get(kind, ("Use suggestion", ""))
        self.use_suggestion_btn.setText(label)
        enabled = bool(text)
        self.use_suggestion_btn.setEnabled(enabled)
        if hasattr(self, "use_suggestion_action"):
            self.use_suggestion_action.setEnabled(enabled)
        self.use_suggestion_btn.setToolTip(
            f"{what} (Ctrl+U):\n{text}" if text else "No suggestion for this string (Ctrl+U)"
        )

    def _next_source(self) -> int | None:
        """Source row "Next" goes to, determined before any action that may re-sort or filter."""
        idx = self.table.currentIndex()
        if idx.isValid():
            return self._source_of(idx.row() + 1)
        if self._next_target is not None and self._proxy_of(self._next_target) >= 0:
            return self._next_target
        return self._source_of(self._next_hint)

    def _prev_source(self) -> int | None:
        """Source row "Previous" goes to."""
        idx = self.table.currentIndex()
        if idx.isValid():
            return self._source_of(idx.row() - 1) if idx.row() > 0 else None
        if self._next_hint > 0 and self.proxy.rowCount() > 0:
            return self._source_of(min(self._next_hint - 1, self.proxy.rowCount() - 1))
        return None

    def next_row(self) -> None:
        nxt = self._next_source()
        if nxt is not None:
            self.select_source_row(nxt)

    def prev_row(self) -> None:
        prv = self._prev_source()
        if prv is not None:
            self.select_source_row(prv)

    # --------------------------------------------------------------- actions
    def use_suggestion(self) -> None:
        """Put the offered suggestion (previous translation, stale suggestion or last output) into the editor."""
        _kind, text = self.suggestion()
        if text:
            self.translation_edit.setPlainText(text)

    def _snapshot_entry(self, source: str, row_hash: str = "") -> tuple[str, dict | None, bool, float | None]:
        h = row_hash or text_hash(source)
        entry = self.ws.memory.entries.get(h)
        overwrote = getattr(self.ws.memory, "_overwrote", {})
        return h, copy.deepcopy(entry) if entry is not None else None, h in overwrote, overwrote.get(h)

    def _restore_entry(self, snap: tuple[str, dict | None, bool, float | None]) -> None:
        h, entry, had_overwrote, old_overwrote = snap
        if entry is None:
            self.ws.memory.entries.pop(h, None)
        else:
            self.ws.memory.entries[h] = entry
        getattr(self.ws.memory, "_dirty_reviews", set()).discard(h)      # the change was never saved
        overwrote = getattr(self.ws.memory, "_overwrote", None)
        if isinstance(overwrote, dict):
            if had_overwrote:
                overwrote[h] = old_overwrote  # type: ignore[assignment]
            else:
                overwrote.pop(h, None)

    def save_current(self) -> bool:
        """Save the editor text as human-reviewed. Returns True if saved."""
        r = self.current_row()
        if r is None:
            return False
        text = self.translation_edit.toPlainText()
        if not text.strip():
            QMessageBox.warning(self, "Empty translation", "The translation is empty – nothing saved.")
            return False
        source = r["source"]
        if not placeholders_ok(source, text, self.ws.memory.plain_brackets) \
                and not self._confirm_placeholders(source, text):
            return False
        nxt = self._next_source()
        old_status = self.ws.memory.status(source)
        packages = list(r.get("packages") or ())
        snap = self._snapshot_entry(source, r.get("hash") or "")
        self.ws.memory.review(source, text)
        try:
            merged = bool(self.ws.memory.save())   # merges changes other processes saved meanwhile
        except SAVE_ERRORS as e:
            self._restore_entry(snap)
            QMessageBox.critical(
                self, "Could not save",
                f"The translation memory could not be saved: {e}\n\nYour change is kept in this window; try again.")
            return False
        new_status = self.ws.memory.status(source)
        self._last_row_change = None if merged else (source, old_status, new_status, packages)
        try:
            self._refresh_current(nxt)
        finally:
            self._last_row_change = None
        if merged:
            self._sync_rows_from_memory()
        return True

    def _confirm_placeholders(self, source: str, text: str) -> bool:
        missing = sorted(placeholders(source) - placeholders(text))
        extra = sorted(placeholders(text) - placeholders(source))
        details = []
        if missing:
            details.append("Missing: " + ", ".join(missing))
        if extra:
            details.append("Unexpected: " + ", ".join(extra))
        answer = QMessageBox.question(
            self, "Placeholders differ",
            "The placeholders in the translation differ from the source.\n\n" + "\n".join(details)
            + "\n\nSave anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_reset(self) -> bool:
        """Ask before demoting a human-reviewed translation (tests patch this)."""
        answer = QMessageBox.question(
            self, "Reset reviewed translation",
            "This translation was reviewed by a human. Reset it to open?\n"
            "The current text is kept as suggestion.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def reset_current(self) -> bool:
        r = self.current_row()
        if r is None:
            return False
        source = r["source"]
        # live status: a save may have merged another process's review into memory
        old_status = self.ws.memory.status(source)
        if old_status == "reviewed" and not self._confirm_reset():
            return False
        nxt = self._next_source()
        packages = list(r.get("packages") or ())
        snap = self._snapshot_entry(source, r.get("hash") or "")
        self.ws.memory.reset(source)
        try:
            merged = bool(self.ws.memory.save())
        except SAVE_ERRORS as e:
            self._restore_entry(snap)
            QMessageBox.critical(
                self, "Could not save",
                f"The translation memory could not be saved: {e}\n\nYour change is kept in this window; try again.")
            return False
        new_status = self.ws.memory.status(source)
        self._last_row_change = None if merged else (source, old_status, new_status, packages)
        try:
            self._refresh_current(nxt)
        finally:
            self._last_row_change = None
        if merged:
            self._sync_rows_from_memory()
        return True

    def _sync_rows_from_memory(self) -> None:
        """After a save merged entries from another process, show them in the other rows too."""
        current = self._current
        entries = self.ws.memory.entries
        no_entry = self._no_entry
        self._syncing = True
        try:
            for i in range(self.model.rowCount()):
                if i == current:
                    continue
                row = self.model.row_dict(i)
                h = row.get("hash") or text_hash(row["source"])
                e = entries.get(h)
                if not e:
                    if i in no_entry:              # no entry then and now: nothing can have changed
                        continue
                    no_entry.add(i)
                    e = {}
                else:
                    no_entry.discard(i)
                status, dst = e.get("status", "open"), e.get("dst", "")
                fields = row_fields(e, row["source"], row)
                if any(row.get(k) != v for k, v in fields.items()):
                    self.model.update_row(i, **fields)
        finally:
            self._syncing = False
        self._update_count()

    def _update_length_controls(self, r: dict | None) -> None:
        mc = _manual_limit(r) if r else None
        has_manual = mc is not None
        self.clear_limit_btn.setVisible(has_manual)
        self.clear_limit_btn.setEnabled(has_manual)
        if r:
            if mc is not None:
                prefill = max(MANUAL_LIMIT_MIN, min(MANUAL_LIMIT_MAX, mc))
            else:
                enabled, tiers = self.ws.length_settings()
                prefill = max(
                    MANUAL_LIMIT_MIN,
                    min(MANUAL_LIMIT_MAX, limit_for(r["source"], tiers if enabled else DEFAULT_TIERS)),
                )
            self.limit_spin.setValue(prefill)
        self._update_length_line()

    def _update_length_line(self) -> None:
        r = self.current_row()
        if r is None:
            self.length_label.setText("–")
            if self.length_label.property("role") != "muted":
                set_role(self.length_label, "muted")
            return
        src_len = _src_chars(r)
        text = self.translation_edit.toPlainText()
        dst_len = count_chars(text)
        limit = self.model.row_limit(r)
        if limit is None:
            self.length_label.setText(f"Source {src_len} · Translation {dst_len} · no limit")
            role = "muted"
        else:
            manual_tag = " (manual)" if _manual_limit(r) is not None else ""
            self.length_label.setText(f"Source {src_len} · Translation {dst_len} / max {limit}{manual_tag}")
            role = "error" if is_too_long(text, limit) else "muted"
        if self.length_label.property("role") != role:
            set_role(self.length_label, role)

    def clear_manual_limit(self) -> bool:
        """Clear the stored manual character limit of the current string and fall back to the general rule."""
        r = self.current_row()
        if r is None or _manual_limit(r) is None:
            return False
        row = self._current
        assert row is not None
        source = r["source"]
        was_dirty = self.is_dirty()
        nxt = self._next_source()
        status = self.ws.memory.status(source)
        packages = list(r.get("packages") or ())
        snap = self._snapshot_entry(source, r.get("hash") or "")
        self.ws.memory.set_max_chars(source, None)
        try:
            merged = bool(self.ws.memory.save())
        except SAVE_ERRORS as e:
            self._restore_entry(snap)
            QMessageBox.critical(
                self, "Could not save",
                f"The translation memory could not be saved: {e}\n\nYour change is kept in this window; try again.")
            return False
        self._last_row_change = None if merged else (source, status, status, packages)
        try:
            if was_dirty:
                old_proxy_row = self._proxy_of(row)
                h = r.get("hash") or text_hash(source)
                entry = self.ws.memory.entries.get(h)
                if entry:
                    self._no_entry.discard(row)
                else:
                    self._no_entry.add(row)
                self._syncing = True
                try:
                    self.model.update_row(row, **row_fields(entry or {}, source, r))
                finally:
                    self._syncing = False
                proxy_row = self._proxy_of(row)
                self._set_current_index(proxy_row)
                if proxy_row < 0:
                    self._next_target = nxt
                    if old_proxy_row >= 0:
                        self._next_hint = old_proxy_row
                self._update_length_controls(self.current_row())
                self._update_count()
                self.changed.emit()
            else:
                self._refresh_current(nxt)
        finally:
            self._last_row_change = None
        if merged:
            self._sync_rows_from_memory()
        return True

    def reload_from_memory(self) -> None:
        """After a translation run: show the new memory state in all rows (unsaved edits stay)."""
        old_rule = (self.model._length_enabled, self.model._length_tiers)
        self.model.set_length_rule(*self.ws.length_settings())
        rule_changed = (self.model._length_enabled, self.model._length_tiers) != old_rule
        self._rule_cache.clear()                   # translations of rule words may have changed
        self._stop_similar_job()                   # an index of the old translations: look up again
        self._similar_lookup = None
        self._similar_checked.clear()
        self._sync_rows_from_memory()
        if rule_changed and self.proxy._status == TOO_LONG:
            self.proxy.set_status(self.proxy._status)
        if self._current is not None and not self.is_dirty():
            cur = self.model.row_dict(self._current)
            h = cur.get("hash") or text_hash(cur["source"])
            entry = self.ws.memory.entries.get(h)
            if entry:
                self._no_entry.discard(self._current)
            else:
                self._no_entry.add(self._current)
            e = entry or {}
            self._syncing = True
            try:
                self.model.update_row(self._current, **row_fields(e, cur["source"], cur))
            finally:
                self._syncing = False
            row, self._current = self._current, None
            self._set_current_index(self._proxy_of(row))
            self._show_row(row)
        elif self._current is not None:
            self._update_length_line()
            self._fill_similar(self._current)      # its lookup was reset above
            self._show_info(self.current_row())
        self._fill_models()
        self._update_count()

    # ------------------------------------------------------------ re-translate
    def selected_sources(self) -> list[str]:
        """Source texts of the selected rows (the current row if nothing else is selected)."""
        sel = self.table.selectionModel()
        rows = sorted({self.proxy.mapToSource(i).row() for i in sel.selectedRows()})
        if not rows and self._current is not None:
            rows = [self._current]
        return [self.model.row_dict(r)["source"] for r in rows]

    def shown_sources(self) -> list[str]:
        """Source texts of all rows the filters show."""
        self._flush_search()
        return [self.model.row_dict(self._source_of(i))["source"] for i in range(self.proxy.rowCount())]

    def retranslate_selected(self) -> None:
        self._request_retranslate(self.selected_sources())

    def retranslate_shown(self) -> None:
        self._flush_search()
        self._request_retranslate(self.shown_sources())

    def retranslate_with_limit(self) -> None:
        r = self.current_row()
        if r is None:
            return
        source, limit = r["source"], self.limit_spin.value()
        if not self._resolve_unsaved():
            return
        self.retranslate_limited.emit(source, limit)

    def _request_retranslate(self, texts: list[str]) -> None:
        if not texts or not self._resolve_unsaved():
            return
        self.retranslate_requested.emit(texts)

    def _context_menu(self, pos) -> None:
        self._flush_search()
        menu = QMenu(self)
        n_sel, n_shown = len(self.selected_sources()), self.proxy.rowCount()
        a_sel = menu.addAction(f"Re-translate selected ({n_sel:,})…", self.retranslate_selected)
        a_sel.setEnabled(n_sel > 0)
        a_shown = menu.addAction(f"Re-translate all shown ({n_shown:,})…", self.retranslate_shown)
        a_shown.setEnabled(n_shown > 0)
        menu.addSeparator()
        term = self.source_edit.textCursor().selectedText().strip()
        menu.addAction(f"Add “{term[:30]}” to the glossary…" if term else "Glossary…",
                       lambda: self.open_glossary(term))
        menu.addAction("Replace in translations…", self.open_replace)
        if self._last_replace:
            menu.addAction(f"Undo last replace ({len(self._last_replace):,})", self.undo_replace)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------ glossary
    def _load_glossary(self):
        try:
            return self.ws.glossary()
        except (AttributeError, OSError):
            return None

    def _glossary_dialog(self, term: str):
        from .glossary_dialog import GlossaryDialog
        return GlossaryDialog(self.ws, self, term)

    def open_glossary(self, term: str = "") -> None:
        dlg = self._glossary_dialog(term)
        try:
            saved = dlg.exec()
        finally:
            if isinstance(dlg, QObject):
                dlg.deleteLater()
        if saved:
            self.glossary_changed()

    def glossary_changed(self) -> None:
        """Re-read the glossary (after the editor saved) and refresh the "Glossary" filter."""
        self.model.set_glossary(self._load_glossary())
        if self.status_combo.currentData() == GLOSSARY:
            self._on_filter_status(GLOSSARY)
        if self._current is not None:
            self._show_info(self.current_row())

    # ------------------------------------------------------------ search & replace
    def _done_pairs(self, source_rows) -> list[tuple[str, str]]:
        out = []
        for i in source_rows:
            r = self.model.row_dict(i)
            if r.get("status") in DONE and r.get("translation"):
                out.append((r["source"], r["translation"]))
        return out

    def _replace_dialog(self, shown, everything, find: str) -> ReplaceDialog:
        return ReplaceDialog(shown, everything, find, self,
                             plain_brackets=self.ws.memory.plain_brackets)

    def _replace_backup(self) -> str:
        """Copy of the memory before a search & replace (one file, the last replace)."""
        path = os.path.join(os.path.dirname(self.ws.memory.path) or ".",
                            f"memory-{self.ws.lang}.before-replace.sqlite")
        return self.ws.memory.backup(path)

    def open_replace(self) -> None:
        """Search & replace in the finished translations of the shown (or all) rows."""
        if not self._resolve_unsaved():
            return
        self._flush_search()
        shown = self._done_pairs(self._source_of(i) for i in range(self.proxy.rowCount()))
        everything = self._done_pairs(range(self.model.rowCount()))
        find = self.search_edit.text() if self.proxy._scope != SCOPE_SOURCE else ""
        dlg = self._replace_dialog(shown, everything, find)
        try:
            changes = dlg.changes() if dlg.exec() else []
        finally:
            if isinstance(dlg, QObject):
                dlg.deleteLater()                  # holds all texts
        if not any(not c.skip for c in changes):
            return
        try:
            backup = self._replace_backup()
        except SAVE_ERRORS as e:
            QMessageBox.critical(self, "No backup", f"The translation memory could not be backed up: {e}\n\n"
                                                    f"Nothing was replaced.")
            return
        applied = replace.apply(self.ws.memory, changes)
        try:
            self.ws.memory.save()
        except SAVE_ERRORS as e:
            replace.undo(self.ws.memory, applied)
            QMessageBox.critical(self, "Could not save",
                                 f"The translation memory could not be saved: {e}\n\nNothing was replaced.")
            return
        self._last_replace = applied
        self.reload_from_memory()
        self.changed.emit()
        QMessageBox.information(
            self, "Replaced",
            f"{len(applied):,} translation{'s' if len(applied) != 1 else ''} changed.\n\n"
            f"Undo: right-click in the table → \"Undo last replace\" (while this window is open).\n"
            f"Backup of the memory before the change: {backup}")

    def undo_replace(self) -> None:
        if not self._last_replace or not self._resolve_unsaved():
            return
        n = replace.undo(self.ws.memory, self._last_replace)
        try:
            self.ws.memory.save()
        except SAVE_ERRORS as e:
            replace.apply(self.ws.memory, self._last_replace)
            QMessageBox.critical(self, "Could not save", f"The translation memory could not be saved: {e}")
            return
        self._last_replace = []
        self.reload_from_memory()
        self.changed.emit()
        QMessageBox.information(self, "Undone", f"{n:,} translation{'s' if n != 1 else ''} restored.")

    def save_and_next(self) -> None:
        nxt = self._next_source()                  # before saving: a sorted table re-sorts the saved row
        if self.save_current() and nxt is not None:
            self.select_source_row(nxt)

    def _refresh_current(self, next_source: int | None) -> None:
        """Reload the current row from memory, update it in place and notify listeners.
        ``next_source`` is the row "Next" should go to if the current row leaves the filter."""
        row = self._current
        if row is None:
            return
        old_proxy_row = self._proxy_of(row)
        cur_row = self.model.row_dict(row)
        source = cur_row["source"]
        h = cur_row.get("hash") or text_hash(source)
        self._rule_cache.clear()                   # the saved text may be a value of a rule word
        entry = self.ws.memory.entries.get(h)
        if entry:
            self._no_entry.discard(row)
        else:
            self._no_entry.add(row)
        e = entry or {}
        self._syncing = True                       # the row may leave the filter; keep the editor on it
        try:
            self.model.update_row(row, **row_fields(e, source, cur_row))
        finally:
            self._syncing = False
        proxy_row = self._proxy_of(row)
        self._set_current_index(proxy_row)
        if proxy_row < 0:
            self._next_target = next_source
            if old_proxy_row >= 0:
                self._next_hint = old_proxy_row
        self._current = None                       # force the editor to reload
        self._show_row(row)
        self._fill_models(keep=True)
        self._update_count()
        self.changed.emit()
