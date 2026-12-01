"""Smoke: Carl synthetic replay entry remains importable and runnable."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rd_center_carl_replay.py"
PY = os.environ.get(
    "DAILYCHECK_TEST_PYTHON",
    sys.executable,
)


def test_carl_replay_script_runs_and_emits_c1_c2_c3():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [PY, "-B", str(SCRIPT)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(proc.stdout)
    assert set(payload) >= {"C1", "C2", "C3"}
    assert payload["C1"]["independent_approve"] == 302
