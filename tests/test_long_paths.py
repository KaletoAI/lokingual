"""Windows paths past MAX_PATH (260): file operations use the extended-length form."""
import os
import sys

import pytest

from lokingual.core.fsutil import atomic_write_text, extended_path, long_path


def test_extended_path_forms():
    assert extended_path("C:\\Games\\RimWorld\\Mods") == "\\\\?\\C:\\Games\\RimWorld\\Mods"
    assert extended_path("\\\\nas\\share\\Mods") == "\\\\?\\UNC\\nas\\share\\Mods"
    assert extended_path("\\\\?\\C:\\x") == "\\\\?\\C:\\x"


@pytest.mark.skipif(sys.platform == "win32", reason="checks the non-Windows passthrough")
def test_long_path_is_unchanged_off_windows(tmp_path):
    p = str(tmp_path / "a" / "b.xml")
    assert long_path(p) == p and long_path("") == ""


@pytest.mark.skipif(sys.platform != "win32", reason="MAX_PATH only exists on Windows")
def test_atomic_write_past_max_path(tmp_path):
    deep = os.path.join(str(tmp_path), *(["DefInjected_" + "x" * 40] * 6), "Opinions_" + "y" * 60 + ".xml")
    assert len(deep) > 300
    atomic_write_text(deep, "<LanguageData/>")
    with open(long_path(deep), encoding="utf-8") as f:
        assert f.read() == "<LanguageData/>"
