"""Language codes and names as games write them."""
from __future__ import annotations

import re

from ..unityi2 import _NAMES

# code -> (English name, own name). Chinese is told apart by script, other languages without region.
NAMES: dict[str, tuple[str, str]] = {**_NAMES, "zh-hans": ("Simplified Chinese", "简体中文"),
                                     "zh-hant": ("Traditional Chinese", "繁體中文")}
_ALIASES = {
    "en": "eng english", "de": "ger deu german deutsch", "fr": "fre fra french francais", "ja": "jp jpn jap japanese",
    "ko": "kr kor korean", "zh-hans": "zh cn sc chs zhcn zhhans schinese simplifiedchinese chinesesimplified chinese cns",
    "zh-hant": "tw tc cht hk zhtw zhhk zhhant tchinese traditionalchinese chinesetraditional cnt",
    "es": "sp spa spanish espanol", "it": "ita italian", "pl": "pol polish", "pt": "por portuguese",
    "pt-br": "ptbr br brazilian brazilianportuguese portuguesebrazil", "ru": "rus russian", "tr": "tur turkish",
    "uk": "ukr ukrainian", "cs": "cze ces czech", "nl": "dut nld dutch", "sv": "swe swedish", "th": "tha thai",
}
_BY_ALIAS = {a: code for code, names in _ALIASES.items() for a in (code.replace("-", ""), *names.split())}
# What language menus show; some games write "한국인" (a Korean person) for the language.
_OTHER_OWN = {"ko": ("한국인", "한국말", "조선말"), "zh-hans": ("中文", "中文(简体)", "中文（简体）", "简中", "简体"),
              "zh-hant": ("繁体中文", "中文(繁體)", "中文（繁體）", "繁中", "繁體", "正體中文"), "ja": ("にほんご",),
              "pt-br": ("português (brasil)", "português do brasil")}
OWN_NAMES: dict[str, str] = {}                     # own name, casefolded -> code ("português": pt and pt-br)
for _code, (_en, _own) in NAMES.items():
    for _n in (_own, *_OTHER_OWN.get(_code, ())):
        OWN_NAMES.setdefault(_n.casefold(), _code)


def language_code(text: str) -> str:
    """Our code for a locale code ("ko-KR", "zh-TW") or a language name; "" if unknown."""
    key = re.sub(r"[^a-z]", "", text.lower())
    if key in _BY_ALIAS:
        return _BY_ALIAS[key]
    parts = re.split(r"[-_]", text.lower())
    if len(parts) < 2 or parts[0] not in _BY_ALIAS:
        return ""
    if parts[0] == "zh":
        return "zh-hant" if {"hant", "tw", "hk", "mo"} & set(parts[1:]) else "zh-hans"
    return parts[0] if parts[0] in NAMES else ""
