"""Stem-aligned smoke for scripts/gene_procurement_accept_headless.py."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gene_procurement_accept_headless.py"


def _load():
    spec = importlib.util.spec_from_file_location(
        "gene_procurement_accept_headless", SCRIPT,
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_accept_headless_script_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("ACCEPT_HEAD", "deadbeef")
    # CI stem：flask_client 冒烟；正式无头回执须 ACCEPT_MODE=playwright（默认）。
    monkeypatch.setenv("ACCEPT_MODE", "flask_client")
    mod = _load()
    assert mod.main() == 0
