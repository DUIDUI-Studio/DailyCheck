"""Smoke: add_pending CLI rejects missing required args (entry stays mapped)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rd_center_add_pending.py"


def test_add_pending_requires_db_and_envelope_args():
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "usage" in (proc.stderr + proc.stdout).lower() or "required" in (
        proc.stderr + proc.stdout
    ).lower()


def test_add_pending_module_exposes_main():
    import importlib.util

    spec = importlib.util.spec_from_file_location("rd_center_add_pending", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    assert callable(module.main)
