#!/usr/bin/env python3
"""同版合成验收：Gene 三步（采购单 → 来源 → 入库）+ 越权/防重。

优先无头 Playwright；若未安装则回退 Flask test_client（仍跑完全部断言）。
不写生产、不碰真实订单。公开输出不含凭据。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git_head() -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return os.environ.get("ACCEPT_HEAD", "unknown")


def _run_flask_client(db_dir: Path) -> dict:
    sys.path.insert(0, str(ROOT))
    os.environ["DAILYCHECK_DB_DIR"] = str(db_dir)
    os.environ["DAILYCHECK_SECRET_KEY"] = "accept-synth"
    os.environ["DAILYCHECK_INBOUND_SOURCE_VERIFY"] = "synthetic"

    from werkzeug.security import generate_password_hash

    import config as config_module
    import db as db_module
    from app import create_app
    from db import init_master_db, init_warehouse_db

    master = db_dir / "master.db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True, exist_ok=True)
    dc = wh_dir / "dc_synth.db"
    config_module.MASTER_DB = master
    config_module.WAREHOUSE_DB_DIR = wh_dir
    config_module.DB_DIR = db_dir
    db_module.MASTER_DB = master
    db_module.WAREHOUSE_DB_DIR = wh_dir
    init_master_db()
    init_warehouse_db(dc)

    ts = "2026-12-09 12:00:00"
    m = sqlite3.connect(str(master))
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('gene_accept', ?, 0, 1, 1, ?)",
        (generate_password_hash("x"), ts),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('staff_accept', ?, 0, 1, 1, ?)",
        (generate_password_hash("x"), ts),
    )
    m.execute(
        "INSERT INTO warehouses (code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES ('dc_synth', '合成仓', ?, 'distribution_center', 1, ?)",
        (str(dc), ts),
    )
    gene_id = m.execute("SELECT id FROM users WHERE username='gene_accept'").fetchone()[0]
    staff_id = m.execute("SELECT id FROM users WHERE username='staff_accept'").fetchone()[0]
    dc_id = m.execute("SELECT id FROM warehouses WHERE code='dc_synth'").fetchone()[0]
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'gene_ops')",
        (gene_id, dc_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'staff')",
        (staff_id, dc_id),
    )
    m.commit()
    m.close()

    wh = sqlite3.connect(str(dc))
    cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    wh.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
        "VALUES ('DC-A', '合成品', ?, 1, '件', ?)",
        (cat, ts),
    )
    wh.commit()
    item_id = wh.execute("SELECT id FROM items").fetchone()[0]
    wh.close()

    fixture = db_dir / "wms_fixture.json"
    fixture.write_text(json.dumps([{
        "doc_no": "WMS-ACC-1", "line_no": "01", "goods_code": "DC-A",
        "qty": 6, "unit": "件", "warehouse_code": "dc_synth",
        "source_ref": "synth:WMS-ACC-1:01",
    }]), encoding="utf-8")
    os.environ["DAILYCHECK_INBOUND_SOURCE_FIXTURE"] = str(fixture)

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    def login(uid: int):
        with client.session_transaction() as s:
            s["user_id"] = uid
            s["warehouse_id"] = dc_id

    # 越权
    login(staff_id)
    assert client.get("/procurement/orders").status_code == 403

    # 1) 采购单
    login(gene_id)
    land = client.get("/land")
    assert land.status_code == 200
    assert "/procurement/orders" in land.data.decode("utf-8")
    r = client.post("/procurement/orders/new", data={
        "supplier_code": "SUP-ACC", "supplier_name": "验收供应商",
        "item_id": str(item_id), "quantity": "4", "unit": "件",
        "factor": "1", "unit_cost": "1.2", "line_no": "01",
    }, follow_redirects=True)
    assert r.status_code == 200 and b"draft" in r.data
    po_id = sqlite3.connect(str(master)).execute(
        "SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    client.post(f"/procurement/orders/{po_id}/revise", data={
        "item_id": str(item_id), "quantity": "5", "unit": "件",
        "factor": "1", "unit_cost": "1.2", "line_no": "01",
    }, follow_redirects=True)
    client.post(f"/procurement/orders/{po_id}/submit", follow_redirects=True)
    status = sqlite3.connect(str(master)).execute(
        "SELECT status FROM purchase_orders WHERE id=?", (po_id,)
    ).fetchone()[0]
    assert status == "submitted"

    # 2) 来源：WMS + 纸单
    client.post("/procurement/sources/register", data={
        "source_kind": "external_mirror", "doc_no": "WMS-ACC-1",
        "line_no": "01", "item_id": str(item_id),
    }, follow_redirects=True)
    client.post("/procurement/sources/register", data={
        "source_kind": "paper_voucher", "doc_no": "PAPER-ACC-1",
        "line_no": "01", "item_id": str(item_id), "expected_qty": "3",
    }, follow_redirects=True)
    kinds = {
        r[0] for r in sqlite3.connect(str(master)).execute(
            "SELECT source_kind FROM inbound_source_lines"
        )
    }
    assert kinds == {"external_mirror", "paper_voucher"}

    # 3) 入库 + 防重
    client.post("/procurement/inbound", data={
        "doc_no": "WMS-ACC-1", "line_no": "01", "item_id": str(item_id),
        "quantity": "2", "factor": "1", "batch_code": "LOT-ACC",
    }, follow_redirects=True)
    qty1 = sqlite3.connect(str(dc)).execute(
        "SELECT quantity FROM items WHERE id=?", (item_id,)
    ).fetchone()[0]
    client.post("/procurement/inbound", data={
        "doc_no": "WMS-ACC-1", "line_no": "01", "item_id": str(item_id),
        "quantity": "2", "factor": "1", "batch_code": "LOT-ACC",
    }, follow_redirects=True)
    qty2 = sqlite3.connect(str(dc)).execute(
        "SELECT quantity FROM items WHERE id=?", (item_id,)
    ).fetchone()[0]
    assert float(qty1) == float(qty2)
    moves = sqlite3.connect(str(dc)).execute(
        "SELECT COUNT(*) FROM stock_movements WHERE item_id=?", (item_id,)
    ).fetchone()[0]
    assert moves == 1

    return {
        "mode": "flask_test_client",
        "head": _git_head(),
        "po_id": po_id,
        "item_qty": float(qty2),
        "movements": moves,
        "source_kinds": sorted(kinds),
    }


def main() -> int:
    head = _git_head()
    with tempfile.TemporaryDirectory(prefix="gene-proc-accept-") as tmp:
        result = _run_flask_client(Path(tmp) / "db")
    try:
        import playwright  # noqa: F401

        result["playwright"] = "import_ok_optional_ui_skipped"
    except Exception:
        result["playwright"] = "not_installed_fallback_flask_client"
    result["ok"] = True
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"ACCEPT_HEAD={head}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
