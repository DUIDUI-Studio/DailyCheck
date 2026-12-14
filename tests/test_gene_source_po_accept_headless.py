"""Stem-aligned smoke for scripts/gene_source_po_accept_headless.py."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests.conftest import candidate_python_env

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gene_source_po_accept_headless.py"


def test_accept_headless_script_runs(tmp_path):
    env = candidate_python_env(ROOT)
    env.update(ACCEPT_HEAD="deadbeef", ACCEPT_MODE="flask_client", TMPDIR=str(tmp_path))
    # The CLI binds the synthetic DB and audit path at import time.
    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] and report["mode"] == "flask_test_client"
    assert report["g01_bind_rollback"] is True
    assert report["g02_pilot_ok_ctrl_denied"] is True
    assert report["g03_no_cost"] is True
    assert report["g04_source_inbound"] is True
