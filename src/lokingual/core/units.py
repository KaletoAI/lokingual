"""Translatable text units."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, asdict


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

    @property
    def uid(self) -> str:
        return f"{self.mod_id}|{self.kind}|{self.extra.get('type', '')}|{self.key}"

    @property
    def hash(self) -> str:
        return text_hash(self.source)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "TextUnit":
        return cls(**d)


@dataclass
class ModInfo:
    mod_id: str
    name: str
    path: str
    package_id: str = ""
    author: str = ""
    url: str = ""
