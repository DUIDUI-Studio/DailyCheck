"""Contract: isolated P1 synth seed entry (CLI + public envelope shape)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rd_p1_synth_seed.py"
PY = os.environ.get("DAILYCHECK_TEST_PYTHON", sys.executable)


def test_synth_seed_requires_db_and_envelope_args():
    proc = subprocess.run(
        [PY, "-B", str(SCRIPT)],
        cwd=str(ROOT),
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    combined = (proc.stderr + proc.stdout).lower()
    assert "usage" in combined or "required" in combined


def test_synth_seed_writes_isolated_envelope_without_echoing_passwords(tmp_path):
    db_dir = tmp_path / "seed_root"
    envelope = tmp_path / "private" / "envelope.json"
    env = os.environ.copy()
    env.pop("DAILYCHECK_DB_DIR", None)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [PY, "-B", "-m", "scripts.rd_p1_synth_seed", "--db-dir", str(db_dir), "--envelope", str(envelope)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    public = json.loads(proc.stdout.strip().splitlines()[-1])
    assert public["ok"] is True
    assert public["adoption_abc"] == {
        "mock_a": "adopted",
        "mock_b": "pending_ack",
        "mock_c": "not_in_scope",
    }
    assert public["trial_unit_cost_per_kg"] == 50
    assert envelope.is_file()
    secrets = json.loads(envelope.read_text(encoding="utf-8"))
    for password in secrets.get("passwords", {}).values():
        assert password and password not in proc.stdout and password not in proc.stderr
    assert (db_dir / "master.db").is_file()
    assert "Isolated synth ONLY" in secrets.get("note", "")
