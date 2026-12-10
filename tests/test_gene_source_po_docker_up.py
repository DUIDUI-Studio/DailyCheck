"""Stem-aligned smoke for scripts/gene_source_po_docker_up.sh."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gene_source_po_docker_up.sh"


def test_docker_up_script_exists_and_is_executable():
    assert SCRIPT.is_file()
    text = SCRIPT.read_text(encoding="utf-8")
    assert "dailycheck-gene-source-po" in text
    assert "gene_source_po_accept_headless" in text
    assert "wdg-data-foundation-systemd-stack" in text
    assert "5301" in text
    assert SCRIPT.stat().st_mode & 0o111
