"""G06：po_revise 同事务读改写，避免并发覆盖新成本。"""
from __future__ import annotations

import sqlite3
import threading
import time

from blueprints.purchase_order_pure import (
    create_purchase_order,
    get_purchase_order,
    merge_nocost_revise_lines,
    revise_draft_purchase_order,
)


def _master(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE warehouses (
          id INTEGER PRIMARY KEY, code TEXT, name TEXT, tenant_id INTEGER, db_path TEXT
        );
        CREATE TABLE suppliers (
          id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER,
          warehouse_code TEXT NOT NULL, code TEXT, name TEXT,
          source_ref TEXT NOT NULL, is_active INTEGER, created_by INTEGER,
          created_at TEXT, updated_by INTEGER, updated_at TEXT,
          UNIQUE(tenant_id, warehouse_code, code)
        );
        CREATE TABLE purchase_orders (
          id INTEGER PRIMARY KEY AUTOINCREMENT, po_no TEXT UNIQUE, supplier_id INTEGER,
          warehouse_code TEXT, status TEXT, note TEXT, created_by INTEGER, created_at TEXT,
          updated_by INTEGER, updated_at TEXT, submitted_at TEXT, voided_at TEXT
        );
        CREATE TABLE purchase_order_lines (
          id INTEGER PRIMARY KEY AUTOINCREMENT, po_id INTEGER, line_no TEXT, item_id INTEGER,
          quantity REAL, unit TEXT, factor REAL, unit_cost REAL, note TEXT,
          UNIQUE(po_id, line_no)
        );
        INSERT INTO warehouses VALUES (1, 'wh_005', '蓝天', 1, 'x');
        INSERT INTO suppliers (tenant_id, warehouse_code, code, name, source_ref, is_active,
          created_by, created_at) VALUES (1, 'wh_005', 'S', '甲', 'r', 1, 1, 't');
        """
    )
    conn.commit()
    return conn


def test_immediate_revise_sees_committed_cost(tmp_path):
    """无成本修订在 BEGIN IMMEDIATE 后读到的成本，不得被并发有成本写覆盖为旧快照。"""
    db = tmp_path / "master.db"
    seed = _master(db)
    order = create_purchase_order(
        seed,
        tenant_id=1,
        warehouse_code="wh_005",
        supplier_id=1,
        actor_id=3,
        now="2026-12-10 21:00:00",
        lines=[{"item_id": 1, "quantity": 2, "unit": "件", "unit_cost": 4.5}],
        allow_unit_cost=True,
        po_no="PO-CONC-0001",
    )
    seed.commit()
    po_id = order["id"]
    seed.close()

    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def cost_writer():
        conn = sqlite3.connect(str(db), timeout=5.0)
        conn.row_factory = sqlite3.Row
        barrier.wait()
        conn.execute("BEGIN IMMEDIATE")
        revise_draft_purchase_order(
            conn,
            po_id=po_id,
            actor_id=3,
            now="2026-12-10 21:00:01",
            lines=[{
                "line_no": "01", "item_id": 1, "quantity": 2, "unit": "件",
                "factor": 1, "unit_cost": 9.9, "note": None,
            }],
            allow_unit_cost=True,
        )
        conn.commit()
        results["cost"] = get_purchase_order(conn, po_id=po_id, include_cost=True)[
            "lines"
        ][0]["unit_cost"]
        conn.close()

    def nocost_writer():
        conn = sqlite3.connect(str(db), timeout=5.0)
        conn.row_factory = sqlite3.Row
        barrier.wait()
        time.sleep(0.05)
        conn.execute("BEGIN IMMEDIATE")
        existing = get_purchase_order(conn, po_id=po_id, include_cost=True)
        lines = merge_nocost_revise_lines(existing["lines"], [{
            "line_no": "01", "item_id": 1, "quantity": 3, "unit": "件",
            "factor": 1, "note": "q",
        }])
        revise_draft_purchase_order(
            conn,
            po_id=po_id,
            actor_id=2,
            now="2026-12-10 21:00:02",
            lines=lines,
            allow_unit_cost=True,
        )
        conn.commit()
        results["after"] = get_purchase_order(conn, po_id=po_id, include_cost=True)[
            "lines"
        ][0]
        conn.close()

    t1 = threading.Thread(target=cost_writer)
    t2 = threading.Thread(target=nocost_writer)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert results.get("cost") == 9.9
    after = results["after"]
    assert float(after["quantity"]) == 3.0
    assert float(after["unit_cost"]) == 9.9


def test_revision_conflict_code_when_updated_at_mismatch(tmp_path, monkeypatch):
    import blueprints.audit_pure as audit_pure
    import config as config_module
    import db as db_module
    from app import create_app
    from db import init_master_db, init_warehouse_db

    db_dir = tmp_path / "db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True)
    master = db_dir / "master.db"
    pilot = wh_dir / "wh_005.db"
    audit = tmp_path / "a.log"
    audit.write_text("", encoding="utf-8")
    audit.chmod(0o600)
    monkeypatch.setenv("DAILYCHECK_DB_DIR", str(db_dir))
    monkeypatch.setenv("DAILYCHECK_SECRET_KEY", "t")
    monkeypatch.setenv("DAILYCHECK_ADMIN_AUDIT_LOG", str(audit))
    config_module.MASTER_DB = master
    config_module.WAREHOUSE_DB_DIR = wh_dir
    config_module.DB_DIR = db_dir
    db_module.MASTER_DB = master
    db_module.WAREHOUSE_DB_DIR = wh_dir
    monkeypatch.setattr(audit_pure, "ADMIN_AUDIT_LOG", audit)
    monkeypatch.setattr(audit_pure, "_CONFIGURED_AUDIT_LOG", audit)
    init_master_db()
    init_warehouse_db(pilot)
    ts = "2026-12-10 21:10:00"
    m = sqlite3.connect(str(master))
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (1,'admin','x',1,1,1,?), (2,'gene','x',0,1,1,?), (3,'cost','x',0,1,1,?)",
        (ts, ts, ts),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (1,'wh_005','蓝天',?,'distribution_center',1,?)",
        (str(pilot), ts),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES "
        "(2,1,'gene_source_po'), (3,1,'gene_po')"
    )
    m.execute(
        "INSERT INTO suppliers (tenant_id, warehouse_code, code, name, source_ref, is_active, "
        "created_by, created_at) VALUES (1,'wh_005','S','甲','r',1,1,?)",
        (ts,),
    )
    sid = m.execute("SELECT id FROM suppliers").fetchone()[0]
    m.commit()
    m.close()
    wh = sqlite3.connect(str(pilot))
    cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    wh.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
        "VALUES ('A','品',?,1,'件',?)",
        (cat, ts),
    )
    wh.commit()
    wh.close()

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = 3
        s["warehouse_id"] = 1
    client.post("/procurement/orders/new", data={
        "supplier_id": str(sid), "item_id": "1", "quantity": "1",
        "unit": "件", "factor": "1", "unit_cost": "1.0", "line_no": "01",
    }, follow_redirects=True)
    po_id = sqlite3.connect(str(master)).execute(
        "SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    with client.session_transaction() as s:
        s["user_id"] = 2
        s["warehouse_id"] = 1
    resp = client.post(f"/procurement/orders/{po_id}/revise", data={
        "updated_at": "1999-01-01 00:00:00",
        "item_id": "1", "quantity": "2", "unit": "件", "factor": "1",
        "line_no": "01",
    }, follow_redirects=True)
    assert b"po_revision_conflict" in resp.data
