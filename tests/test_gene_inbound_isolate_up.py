"""Smoke coverage for the Gene inbound same-commit isolate bootstrap script."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path  # noqa: I001 — keep local imports grouped with stdlib

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gene_inbound_isolate_up.py"


def test_isolate_up_seeds_source_and_transfer_without_launch(tmp_path, monkeypatch):
    isolate_root = tmp_path / "iso"
    private = tmp_path / "private"
    env = os.environ.copy()
    env.update({
        "GENE_INBOUND_ISOLATE_ROOT": str(isolate_root),
        "GENE_INBOUND_PRIVATE_DIR": str(private),
        "GENE_INBOUND_ISOLATE_LAUNCH": "0",
        "GENE_INBOUND_ISOLATE_PORT": "5002",
    })
    # Avoid inheriting a live DB dir from the parent test process.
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
    assert meta["url"].startswith("http://127.0.0.1:5002")
    assert len(meta["head"]) == 40
    assert Path(meta["db_dir"]).is_dir()
    assert Path(meta["private_delivery"]).is_file()
    assert "password" not in json.dumps(meta).lower()
    assert "token" not in json.dumps(meta).lower() or "mcp_token" not in meta

    fixture = Path(meta["wms_fixture"])
    assert fixture.is_file()
    rows = json.loads(fixture.read_text(encoding="utf-8"))
    assert rows[0]["doc_no"] == meta["purchase_doc"]
    master = Path(meta["db_dir"]) / "master.db"
    conn = sqlite3.connect(str(master))
    # 正式路径：启动时不预置 inbound_source_lines，须管理员登记
    seeded = conn.execute(
        "SELECT COUNT(*) FROM inbound_source_lines WHERE doc_no=? AND line_no=?",
        (meta["purchase_doc"], meta["purchase_line"]),
    ).fetchone()[0]
    assert seeded == 0
    order = conn.execute(
        "SELECT status FROM store_orders WHERE id=?",
        (meta["transfer_order_id"],),
    ).fetchone()
    assert order is not None and order[0] == "shipped"
    role = conn.execute(
        """SELECT wu.role FROM warehouse_users wu
           JOIN users u ON u.id=wu.user_id
           WHERE u.username='iso_gene' LIMIT 1"""
    ).fetchone()
    assert role is not None and role[0] == "gene_ops"
    conn.close()

    secrets = json.loads(Path(meta["private_delivery"]).read_text())
    assert "mcp_token" in secrets and "gene_pass" in secrets
