"""Command line output that is redirected to a file with a narrow encoding (Windows code page)."""
import io
import sys

from lokingual import cli


def test_names_outside_the_code_page_do_not_end_the_command(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252", errors="strict"))
    cli._tolerant_output()
    print("Paket 介面 – fertig")
    sys.stdout.flush()
    assert raw.getvalue().decode("cp1252").strip() == "Paket ?? – fertig"
