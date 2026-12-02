"""Translatable text units."""
from __future__ import annotations

import functools
import hashlib
import re
from dataclasses import dataclass, field, fields, asdict

_TAG = re.compile(r"\[[^\[\]\s]*\]")              # [INITIATOR_nameDef], [exclaim_low]
_PLACEHOLDER = re.compile(r"\{[^{}\s]*\}")          # {0}, {PAWN_nameDef} (not {X ? he : she})
_LETTER = re.compile(r"[^\W\d_]")
_IDENT = re.compile(
    r"^@[^@]+@$"                                   # runtime marker @ACI_INBRED_LABEL@
    r"|[^\W_]_[^\W_]"                              # snake_case / Some_Identifier_(Positive)
    r"|(?<!\w)(?!(?:Mrs?|Ms|Dr|St|Jr|Sr)\.)\w{2,}\.\w{2,}"  # dotted name: Namespace.Class (not Mr.Smith)
    r"|[A-Za-z]Def(?:$|[A-Z_.])"              # defName-like: ThingDef, PawnKindDefOf
)


def is_translatable(text: str, rule: bool = False) -> bool:
    """False for strings that are not natural language: placeholder/tag-only
    strings, numbers, booleans and identifiers (snake_case, @MARKER@, defNames).
    Single real words ("Nun", "OK", "FishnetA") count as text.

    ``rule=True`` is for the text of a grammar rule item (after ``key->``): there
    "True"/"False" are ordinary words (e.g. ``adj->True``), not XML booleans."""
    t = (text or "").strip()
    if not t or (not rule and t.lower() in ("true", "false")):
        return False
    rest = t
    while True:                                    # remove tags/placeholders (also when adjacent)
        nxt = _PLACEHOLDER.sub(" ", _TAG.sub(" ", rest))
        if nxt == rest:
            break
        rest = nxt
    if not _LETTER.search(rest):
        return False
    if not any(c.isspace() for c in t) and _IDENT.search(rest.strip()):
        return False
    return True


_RULE_KEY = re.compile(r"^\s*([\w.]+)\s*(?:\([^()]*\)\s*)*->")
_RULE_REF = re.compile(r"\[([A-Za-z_][\w.]*)\]")


def rule_keyword(prefix: str) -> str:
    """Keyword a grammar rule item defines: ``"saw(p=2)->"`` -> ``"saw"``; "" if ``prefix`` is no rule key."""
    m = _RULE_KEY.match(prefix or "")
    return m.group(1) if m else ""


def rule_refs(text: str) -> list[str]:
    """Names inside ``[...]`` in order of appearance, unique (rule keywords and pawn symbols alike;
    the caller decides which of them are known rule keywords)."""
    return list(dict.fromkeys(_RULE_REF.findall(text or "")))


@functools.lru_cache(maxsize=1 << 18)          # memory lookups hash the same ~100k texts again and again
def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


@dataclass
class TextUnit:
    """One translatable string inside one mod.

    ``source`` is the part that gets translated. ``prefix`` is kept verbatim
    (e.g. ``r_logentry->`` of a grammar rule).
    """
    mod_id: str
    kind: str                      # plugin specific, e.g. "keyed" / "def"
    key: str                       # location inside the mod
    source: str
    prefix: str = ""
    context: str = ""              # label / description / dialogue / rule ...
    extra: dict = field(default_factory=dict)
    translatable: bool = True      # False: kept only so the build can write complete lists

    @property
    def uid(self) -> str:
        return f"{self.mod_id}|{self.kind}|{self.extra.get('type', '')}|{self.key}"

    @property
    def rule_keyword(self) -> str:
        """Keyword this unit defines when it is a grammar rule item (``saw->...`` -> "saw"), else ""."""
        return rule_keyword(self.prefix) if self.prefix else ""

    @property
    def def_key(self) -> tuple[str, str] | None:
        """(def type, defName) for units inside a def (rule packs are grouped by it), else None."""
        if self.extra.get("defName"):
            return self.extra.get("type", ""), self.extra["defName"]
        return None

    @property
    def hash(self) -> str:
        return text_hash(self.source)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "TextUnit":
        known = _UNIT_FIELDS
        if known.issuperset(d):
            return cls(**d)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class ModInfo:
    mod_id: str
    name: str
    path: str
    package_id: str = ""
    author: str = ""
    url: str = ""


_UNIT_FIELDS = frozenset(f.name for f in fields(TextUnit))
