"""Gene Web：采购单 / 纸单与 WMS 来源 / 普通入库防重与越权。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from app import create_app
from permissions_manifest import BUILTIN_PACKAGE_SIZES, ROLE_PACKAGES


@pytest.fixture()
def gene_web_env(tmp_path, monkeypatch):
    db_dir = tmp_path / "db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True)
    master = db_dir / "master.db"
    dc = wh_dir / "dc_synth.db"

    monkeypatch.setenv("DAILYCHECK_DB_DIR", str(db_dir))
    monkeypatch.setenv("DAILYCHECK_SECRET_KEY", "test")
    import config as config_module
    import db as db_module
    from db import init_master_db, init_warehouse_db

    config_module.MASTER_DB = master
    config_module.WAREHOUSE_DB_DIR = wh_dir
    config_module.DB_DIR = db_dir
    db_module.MASTER_DB = master
    db_module.WAREHOUSE_DB_DIR = wh_dir

    init_master_db()
    init_warehouse_db(dc)

    ts = "2026-12-09 10:00:00"
    m = sqlite3.connect(str(master))
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('gene', 'x', 0, 1, 1, ?)", (ts,),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('gene_base', 'x', 0, 1, 1, ?)", (ts,),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('staffy', 'x', 0, 1, 1, ?)", (ts,),
    )
    m.execute(
        "INSERT INTO warehouses (code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES ('dc_synth', '合成仓', ?, 'distribution_center', 1, ?)",
        (str(dc), ts),
    )
    gene_id = m.execute("SELECT id FROM users WHERE username='gene'").fetchone()[0]
    gene_base_id = m.execute("SELECT id FROM users WHERE username='gene_base'").fetchone()[0]
    staff_id = m.execute("SELECT id FROM users WHERE username='staffy'").fetchone()[0]
    dc_id = m.execute("SELECT id FROM warehouses WHERE code='dc_synth'").fetchone()[0]
    # 全流程经办：gene_procurement；既有 gene_ops 不自动获新动作
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'gene_procurement')",
        (gene_id, dc_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'gene_ops')",
        (gene_base_id, dc_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'staff')",
        (staff_id, dc_id),
    )
    m.execute(
        "INSERT INTO suppliers "
        "(tenant_id, warehouse_code, code, name, source_ref, is_active, created_by, created_at) "
        "VALUES (1, 'dc_synth', 'SUP-A', '核准供应商A', 'decision:242', 1, 1, ?)",
        (ts,),
    )
    supplier_id = m.execute("SELECT id FROM suppliers WHERE code='SUP-A'").fetchone()[0]
    m.commit()
    m.close()

    wh = sqlite3.connect(str(dc))
    cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    wh.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
        "VALUES ('DC-A', '合成品', ?, 5, '件', ?)",
        (cat, ts),
    )
    wh.commit()
    item_id = wh.execute("SELECT id FROM items WHERE sku='DC-A'").fetchone()[0]
    wh.close()

    fixture = tmp_path / "wms_fixture.json"
    fixture.write_text(json.dumps([{
        "doc_no": "WMS-IN-G1",
        "line_no": "01",
        "goods_code": "DC-A",
        "qty": 8,
        "unit": "件",
        "warehouse_code": "dc_synth",
        "source_ref": "synth:WMS-IN-G1:01",
    }]), encoding="utf-8")
    monkeypatch.setenv("DAILYCHECK_INBOUND_SOURCE_VERIFY", "synthetic")
    monkeypatch.setenv("DAILYCHECK_INBOUND_SOURCE_FIXTURE", str(fixture))

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    def login(uid: int, warehouse_id: int = dc_id):
        with client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["warehouse_id"] = warehouse_id

    return {
        "app": app,
        "client": client,
        "login": login,
        "gene_id": gene_id,
        "gene_base_id": gene_base_id,
        "staff_id": staff_id,
        "item_id": item_id,
        "supplier_id": supplier_id,
        "master": master,
        "dc": dc,
        "dc_id": dc_id,
    }


def test_gene_ops_stays_without_new_procurement_actions():
    assert ROLE_PACKAGES["gene_ops"] == frozenset({
        "order.create", "order.approve", "order.ship", "transfer.create",
        "order.receive", "stock.purchase_receive",
    })
    assert BUILTIN_PACKAGE_SIZES["gene_ops"] == 6
    assert "procurement.po.manage" not in ROLE_PACKAGES["gene_ops"]
    assert "procurement.source.register" not in ROLE_PACKAGES["gene_ops"]
    assert "procurement.cost.view" not in ROLE_PACKAGES["gene_ops"]
    assert "item.price.view" not in ROLE_PACKAGES["gene_ops"]
    assert "stock.restock" not in ROLE_PACKAGES["gene_ops"]


def test_gene_procurement_packages_enable_by_action():
    assert ROLE_PACKAGES["gene_po"] >= frozenset({
        "procurement.po.manage", "procurement.cost.view", "stock.purchase_receive",
    })
    assert "procurement.source.register" not in ROLE_PACKAGES["gene_po"]
    assert ROLE_PACKAGES["gene_source"] >= frozenset({
        "procurement.source.register", "stock.purchase_receive",
    })
    assert "procurement.po.manage" not in ROLE_PACKAGES["gene_source"]
    assert ROLE_PACKAGES["gene_source_po"] == (
        ROLE_PACKAGES["gene_source"] | frozenset({"procurement.po.manage"})
    )
    assert "procurement.cost.view" not in ROLE_PACKAGES["gene_source_po"]
    assert ROLE_PACKAGES["gene_procurement"] >= frozenset({
        "procurement.po.manage", "procurement.source.register", "procurement.cost.view",
    })
    assert "item.price.view" not in ROLE_PACKAGES["gene_procurement"]
    assert BUILTIN_PACKAGE_SIZES["gene_po"] == 8
    assert BUILTIN_PACKAGE_SIZES["gene_source"] == 7
    assert BUILTIN_PACKAGE_SIZES["gene_source_po"] == 8
    assert BUILTIN_PACKAGE_SIZES["gene_procurement"] == 9


def test_existing_gene_ops_denied_po_and_source(gene_web_env):
    env = gene_web_env
    env["login"](env["gene_base_id"])
    assert env["client"].get("/procurement/orders").status_code == 403
    assert env["client"].get("/procurement/sources").status_code == 403
    assert env["client"].get("/procurement/inbound").status_code == 200


def test_gene_po_create_revise_submit(gene_web_env):
    env = gene_web_env
    env["login"](env["gene_id"])
    # 缺供应商拒
    denied = env["client"].post("/procurement/orders/new", data={
        "item_id": str(env["item_id"]),
        "quantity": "10",
        "unit": "件",
        "factor": "1",
        "line_no": "01",
    }, follow_redirects=True)
    assert "supplier_required" in denied.data.decode("utf-8")

    r = env["client"].post("/procurement/orders/new", data={
        "supplier_id": str(env["supplier_id"]),
        "item_id": str(env["item_id"]),
        "quantity": "10",
        "unit": "件",
        "factor": "1",
        "unit_cost": "2.5",
        "line_no": "01",
        "note": "synth-po",
    }, follow_redirects=True)
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert "draft" in body
    assert "PO-" in body

    m = sqlite3.connect(str(env["master"]))
    po_id = m.execute("SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1").fetchone()[0]
    m.close()

    r2 = env["client"].post(f"/procurement/orders/{po_id}/revise", data={
        "item_id": str(env["item_id"]),
        "quantity": "12",
        "unit": "件",
        "factor": "1",
        "unit_cost": "2.5",
        "line_no": "01",
        "note": "revised",
    }, follow_redirects=True)
    assert r2.status_code == 200
    assert b"12" in r2.data

    # 有成本权：表单行即全部明细（换号不保留旧行）
    env["client"].post(f"/procurement/orders/{po_id}/revise", data={
        "item_id": str(env["item_id"]),
        "quantity": "8",
        "unit": "件",
        "factor": "1",
        "unit_cost": "3.0",
        "line_no": "02",
        "note": "renumber",
    }, follow_redirects=True)
    m = sqlite3.connect(str(env["master"]))
    rows = m.execute(
        "SELECT line_no, quantity, unit_cost FROM purchase_order_lines WHERE po_id=? ORDER BY line_no",
        (po_id,),
    ).fetchall()
    m.close()
    assert len(rows) == 1
    assert rows[0][0] == "02" and float(rows[0][1]) == 8.0 and float(rows[0][2]) == 3.0

    r3 = env["client"].post(f"/procurement/orders/{po_id}/submit", follow_redirects=True)
    assert r3.status_code == 200
    assert b"submitted" in r3.data


def test_staff_denied_po_and_source(gene_web_env):
    env = gene_web_env
    env["login"](env["staff_id"])
    assert env["client"].get("/procurement/orders").status_code == 403
    assert env["client"].get("/procurement/sources").status_code == 403
    assert env["client"].get("/procurement/inbound").status_code == 403


def test_gene_ops_denied_generic_restock_submit(gene_web_env):
    """gene_procurement / gene_ops 均不含 stock.restock：Web 通用补货提交仍拒。"""
    env = gene_web_env
    env["login"](env["gene_id"])
    assert env["client"].post("/restock/submit", data={
        f"restock_{env['item_id']}": "1",
    }).status_code == 403


def test_gene_cannot_correct_source(gene_web_env):
    env = gene_web_env
    env["login"](env["gene_id"])
    r = env["client"].post("/procurement/sources/register", data={
        "source_kind": "paper_voucher",
        "doc_no": "PAPER-CORR-1",
        "line_no": "01",
        "item_id": str(env["item_id"]),
        "expected_qty": "2",
        "correct": "1",
        "correction_reason": "should-fail",
    }, follow_redirects=True)
    assert "未授权" in r.data.decode("utf-8")


def test_paper_requires_voucher_and_wms_rejects_conflict(gene_web_env):
    env = gene_web_env
    env["login"](env["gene_id"])
    missing = env["client"].post("/procurement/sources/register", data={
        "source_kind": "paper_voucher",
        "doc_no": "",
        "line_no": "01",
        "item_id": str(env["item_id"]),
        "expected_qty": "2",
    }, follow_redirects=True)
    assert "paper_voucher_id_required" in missing.data.decode("utf-8")

    conflict = env["client"].post("/procurement/sources/register", data={
        "source_kind": "external_mirror",
        "doc_no": "WMS-IN-G1",
        "line_no": "01",
        "item_id": str(env["item_id"]),
        "source_qty": "99",
    }, follow_redirects=True)
    assert "source_qty_conflict" in conflict.data.decode("utf-8")


def test_paper_and_wms_source_then_inbound_idempotent(gene_web_env):
    env = gene_web_env
    env["login"](env["gene_id"])

    r_wms = env["client"].post("/procurement/sources/register", data={
        "source_kind": "external_mirror",
        "doc_no": "WMS-IN-G1",
        "line_no": "01",
        "item_id": str(env["item_id"]),
    }, follow_redirects=True)
    assert r_wms.status_code == 200
    assert b"external_mirror" in r_wms.data

    r_paper = env["client"].post("/procurement/sources/register", data={
        "source_kind": "paper_voucher",
        "doc_no": "PAPER-SYN-1",
        "line_no": "01",
        "item_id": str(env["item_id"]),
        "expected_qty": "5",
    }, follow_redirects=True)
    assert r_paper.status_code == 200
    assert b"paper_voucher" in r_paper.data

    # Gene cannot skip_verify / correct
    r_skip = env["client"].post("/procurement/sources/register", data={
        "source_kind": "external_mirror",
        "doc_no": "WMS-IN-G1",
        "line_no": "02",
        "item_id": str(env["item_id"]),
        "skip_verify": "1",
    }, follow_redirects=True)
    assert "未授权" in r_skip.data.decode("utf-8")

    first = env["client"].post("/procurement/inbound", data={
        "doc_no": "WMS-IN-G1",
        "line_no": "01",
        "item_id": str(env["item_id"]),
        "quantity": "3",
        "factor": "1",
        "batch_code": "LOT-G1",
    }, follow_redirects=True)
    assert first.status_code == 200
    first_body = first.data.decode("utf-8")
    assert "入库成功" in first_body or "单 #" in first_body

    qty1 = sqlite3.connect(str(env["dc"])).execute(
        "SELECT quantity FROM items WHERE id=?", (env["item_id"],)
    ).fetchone()[0]

    replay = env["client"].post("/procurement/inbound", data={
        "doc_no": "WMS-IN-G1",
        "line_no": "01",
        "item_id": str(env["item_id"]),
        "quantity": "3",
        "factor": "1",
        "batch_code": "LOT-G1",
    }, follow_redirects=True)
    replay_body = replay.data.decode("utf-8")
    assert "重复" in replay_body or "原入库" in replay_body

    qty2 = sqlite3.connect(str(env["dc"])).execute(
        "SELECT quantity FROM items WHERE id=?", (env["item_id"],)
    ).fetchone()[0]
    assert float(qty2) == float(qty1)

    moves = sqlite3.connect(str(env["dc"])).execute(
        "SELECT COUNT(*) FROM stock_movements WHERE item_id=?", (env["item_id"],)
    ).fetchone()[0]
    assert moves == 1

    over = env["client"].post("/procurement/inbound", data={
        "doc_no": "PAPER-SYN-1",
        "line_no": "01",
        "item_id": str(env["item_id"]),
        "quantity": "99",
        "factor": "1",
        "batch_code": "LOT-OVER",
    }, follow_redirects=True)
    over_body = over.data.decode("utf-8")
    assert "source_qty_exceeded" in over_body or "入库失败" in over_body
