"""Smoke/contracts for the RD synthetic seed acceptance entry."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rd_center_dev_seed.py"
PY = os.environ.get("DAILYCHECK_TEST_PYTHON", sys.executable)


def _load_module():
    spec = importlib.util.spec_from_file_location("rd_center_dev_seed", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.path.insert(0, str(ROOT))
    spec.loader.exec_module(module)
    return module


def test_dev_seed_requires_db_and_envelope_args():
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


def test_dev_seed_prepare_paths_creates_warehouse_files(tmp_path):
    module = _load_module()
    paths = module.prepare_paths(tmp_path / "seed_root")
    assert set(paths) >= {"mock_rd", "mock_a", "mock_b", "mock_c"}
    for path in paths.values():
        assert path.parent.is_dir()


def test_dev_seed_host_layout_writes_envelope_without_echoing_passwords(tmp_path):
    # Avoid db_dir.name == "db" so seed keeps host paths instead of /opt/dailycheck.
    db_dir = tmp_path / "seed_root"
    envelope = tmp_path / "private" / "envelope.json"
    env = os.environ.copy()
    env.pop("DAILYCHECK_DB_DIR", None)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [PY, "-B", str(SCRIPT), "--db-dir", str(db_dir), "--envelope", str(envelope)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    public = json.loads(proc.stdout)
    assert public["ok"] is True
    assert envelope.is_file()
    secrets = json.loads(envelope.read_text(encoding="utf-8"))
    for password in secrets.get("passwords", {}).values():
        assert password and password not in proc.stdout and password not in proc.stderr
    assert (db_dir / "master.db").is_file()
