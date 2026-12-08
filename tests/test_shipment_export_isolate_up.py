"""Smoke coverage for the Issue #87 shipment-export isolate bootstrap script."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "shipment_export_isolate_up.py"


def test_shipment_export_isolate_up_seeds_batches_without_launch(tmp_path, monkeypatch):
    isolate_root = tmp_path / "iso"
    private = tmp_path / "private"
    env = os.environ.copy()
    env.update({
        "SHIPMENT_EXPORT_ISOLATE_ROOT": str(isolate_root),
        "SHIPMENT_EXPORT_PRIVATE_DIR": str(private),
        "SHIPMENT_EXPORT_ISOLATE_LAUNCH": "0",
        "SHIPMENT_EXPORT_ISOLATE_PORT": "5003",
    })
    env.pop("DAILYCHECK_DB_DIR", None)

    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    meta = json.loads((isolate_root / "public-meta.json").read_text())
    assert meta["url"].startswith("http://127.0.0.1:5003")
    assert len(meta["head"]) == 40
    assert Path(meta["db_dir"]).is_dir()
    assert Path(meta["private_delivery"]).is_file()
    assert "password" not in json.dumps(meta).lower()
    assert "mcp_token" not in meta
    assert meta["batches"]["dc_a"]["order_id"] == 9001
    assert meta["web_paths"]["dc_a_export"].endswith("/export.xlsx")

    master = Path(meta["db_dir"]) / "master.db"
    conn = sqlite3.connect(str(master))
    role = conn.execute(
        """SELECT wu.role FROM warehouse_users wu
           JOIN users u ON u.id=wu.user_id
           WHERE u.username='iso_order_ops' AND wu.warehouse_id=1"""
    ).fetchone()
    assert role is not None and role[0] == "order_ops"
    assert conn.execute(
        "SELECT COUNT(*) FROM store_order_deliveries"
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM store_order_delivery_items"
    ).fetchone()[0] == 2
    conn.close()

    secrets = json.loads(Path(meta["private_delivery"]).read_text())
    assert "mcp_token" in secrets and "ops_pass" in secrets
    assert Path(secrets["profile_path"]).is_file()
