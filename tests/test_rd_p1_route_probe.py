"""P1 synth seed + HTTP surfaces for Carl click paths.

Runs the probe in a subprocess so DAILYCHECK_DB_DIR / config reloads cannot
pollute the shared pytest process used by other route suites.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "rd_p1_route_probe.py"
PY = os.environ.get("DAILYCHECK_TEST_PYTHON", sys.executable)


def test_p1_synth_seed_and_readbacks(tmp_path):
    db_dir = tmp_path / "db"
    envelope = tmp_path / "credentials.envelope.json"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["RD_P1_SYNTH_PORT"] = "5108"
    proc = subprocess.run(
        [
            PY,
            "-B",
            "-m",
            "scripts.rd_p1_route_probe",
            "--db-dir",
            str(db_dir),
            "--envelope",
            str(envelope),
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    # seed() prints a public JSON line; probe prints a final {"ok": true}.
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    assert lines, proc.stdout
    payload = json.loads(lines[-1])
    assert payload.get("ok") is True
