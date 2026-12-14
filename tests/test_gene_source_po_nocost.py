"""gene_source_po：保持 gene_source 全权限，仅加采购单经办；无成本；可审计改绑/回退。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from app import create_app
from permissions_manifest import ROLE_PACKAGES

TS = "2026-12-10 20:00:00"


def _role(master: str, user_id: int, warehouse_id: int) -> str | None:
    row = sqlite3.connect(master).execute(
        "SELECT role FROM warehouse_users WHERE user_id=? AND warehouse_id=?",
        (user_id, warehouse_id),
    ).fetchone()
    return None if row is None else row[0]


@pytest.fixture()
def nocost_env(tmp_path, monkeypatch):
    db_dir = tmp_path / "db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True)
    master = db_dir / "master.db"
    pilot = wh_dir / "wh_005.db"
    other = wh_dir / "wh_ctrl.db"
    audit_log = tmp_path / "admin_audit.log"

    monkeypatch.setenv("DAILYCHECK_DB_DIR", str(db_dir))
    monkeypatch.setenv("DAILYCHECK_SECRET_KEY", "test")
    audit_log.write_text("", encoding="utf-8")
    audit_log.chmod(0o600)
    monkeypatch.setenv("DAILYCHECK_ADMIN_AUDIT_LOG", str(audit_log))
    import blueprints.audit_pure as audit_pure
    import config as config_module
    import db as db_module
    from db import init_master_db, init_warehouse_db

    monkeypatch.setattr(config_module, "MASTER_DB", master)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "DB_DIR", db_dir)
    monkeypatch.setattr(db_module, "MASTER_DB", master)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(audit_pure, "ADMIN_AUDIT_LOG", audit_log)
    monkeypatch.setattr(audit_pure, "_CONFIGURED_AUDIT_LOG", audit_log)

    init_master_db()
    init_warehouse_db(pilot)
    init_warehouse_db(other)

    m = sqlite3.connect(str(master))
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (1, 'admin', 'x', 1, 1, 1, ?), (2, 'gene', 'x', 0, 1, 1, ?), "
        "(3, 'costful', 'x', 0, 1, 1, ?)",
        (TS, TS, TS),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (1, 'wh_005', '蓝天大厦', ?, 'distribution_center', 1, ?), "
        "(2, 'wh_ctrl', '对照仓', ?, 'distribution_center', 1, ?)",
        (str(pilot), TS, str(other), TS),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES "
        "(2, 1, 'gene_source'), (2, 2, 'gene_source'), (3, 1, 'gene_po')"
    )
    m.execute(
        "INSERT INTO suppliers "
        "(tenant_id, warehouse_code, code, name, source_ref, is_active, created_by, created_at) "
        "VALUES (1, 'wh_005', 'SUP-A', '核准甲', 'decision:242', 1, 1, ?)",
        (TS,),
    )
    supplier_id = m.execute("SELECT id FROM suppliers").fetchone()[0]
    m.commit()
    m.close()

    for path in (pilot, other):
        wh = sqlite3.connect(str(path))
        cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
        wh.execute(
            "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
            "VALUES ('DC-A', '合成品', ?, 5, '件', ?)",
            (cat, TS),
        )
        wh.commit()
        wh.close()

    fixture = tmp_path / "wms.json"
    fixture.write_text(json.dumps([{
        "doc_no": "WMS-1", "line_no": "01", "goods_code": "DC-A",
        "qty": 4, "unit": "件", "warehouse_code": "wh_005",
        "source_ref": "synth:WMS-1:01",
    }]), encoding="utf-8")
    monkeypatch.setenv("DAILYCHECK_INBOUND_SOURCE_VERIFY", "synthetic")
    monkeypatch.setenv("DAILYCHECK_INBOUND_SOURCE_FIXTURE", str(fixture))

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    def login(uid: int, warehouse_id: int):
        with client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["warehouse_id"] = warehouse_id

    return {
        "client": client,
        "login": login,
        "master": str(master),
        "audit_log": audit_log,
        "supplier_id": supplier_id,
        "pilot_id": 1,
        "ctrl_id": 2,
        "pilot_db": str(pilot),
    }


def test_package_is_source_plus_po_without_cost():
    assert ROLE_PACKAGES["gene_source_po"] == (
        ROLE_PACKAGES["gene_source"] | {"procurement.po.manage"}
    )
    assert "procurement.cost.view" not in ROLE_PACKAGES["gene_source_po"]


def test_admin_change_role_and_rollback_audited(nocost_env):
    client = nocost_env["client"]
    master = nocost_env["master"]
    nocost_env["login"](1, nocost_env["pilot_id"])

    r1 = client.post("/users/2/change-role", data={
        "warehouse_id": "1", "role": "gene_source_po",
    })
    assert r1.status_code in (200, 302)
    assert _role(master, 2, 1) == "gene_source_po"
    assert _role(master, 2, 2) == "gene_source"
    audit = nocost_env["audit_log"].read_text(encoding="utf-8")
    assert "change-role" in audit and "gene_source_po" in audit

    r2 = client.post("/users/2/change-role", data={
        "warehouse_id": "1", "role": "gene_source",
    })
    assert r2.status_code in (200, 302)
    assert _role(master, 2, 1) == "gene_source"
    audit2 = nocost_env["audit_log"].read_text(encoding="utf-8")
    assert audit2.count("change-role") >= 2
    assert "role=gene_source" in audit2 or "-> gene_source" in audit2


def test_pilot_po_ok_ctrl_denied_and_no_cost(nocost_env):
    client = nocost_env["client"]
    master = nocost_env["master"]
    nocost_env["login"](1, nocost_env["pilot_id"])
    client.post("/users/2/change-role", data={
        "warehouse_id": "1", "role": "gene_source_po",
    })

    nocost_env["login"](2, nocost_env["pilot_id"])
    assert client.get("/procurement/orders").status_code == 200
    assert client.get("/procurement/sources").status_code == 200
    assert client.get("/procurement/inbound").status_code == 200
    form = client.get("/procurement/orders/new")
    assert form.status_code == 200
    assert b'name="unit_cost"' not in form.data
    assert "无 procurement.cost.view".encode() in form.data

    created = client.post("/procurement/orders/new", data={
        "supplier_id": str(nocost_env["supplier_id"]),
        "item_id": "1", "quantity": "2", "unit": "件", "factor": "1",
        "unit_cost": "9.9", "line_no": "01",
    }, follow_redirects=True)
    assert created.status_code == 200
    row = sqlite3.connect(master).execute(
        "SELECT unit_cost FROM purchase_order_lines ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row is not None and row[0] is None

    nocost_env["login"](2, nocost_env["ctrl_id"])
    assert client.get("/procurement/orders").status_code == 403


def test_cost_role_still_sees_cost_field(nocost_env):
    client = nocost_env["client"]
    nocost_env["login"](3, nocost_env["pilot_id"])
    form = client.get("/procurement/orders/new")
    assert form.status_code == 200
    assert b'name="unit_cost"' in form.data


def test_source_and_inbound_remain(nocost_env):
    client = nocost_env["client"]
    nocost_env["login"](1, nocost_env["pilot_id"])
    client.post("/users/2/change-role", data={
        "warehouse_id": "1", "role": "gene_source_po",
    })
    nocost_env["login"](2, nocost_env["pilot_id"])
    client.post("/procurement/sources/register", data={
        "source_kind": "external_mirror", "doc_no": "WMS-1",
        "line_no": "01", "item_id": "1",
    }, follow_redirects=True)
    client.post("/procurement/inbound", data={
        "doc_no": "WMS-1", "line_no": "01", "item_id": "1",
        "quantity": "2", "factor": "1", "batch_code": "LOT-1",
    }, follow_redirects=True)
    qty = sqlite3.connect(nocost_env["pilot_db"]).execute(
        "SELECT quantity FROM items WHERE id=1"
    ).fetchone()[0]
    assert float(qty) == 7.0


def test_revise_preserves_existing_cost_without_cost_view(nocost_env):
    """无成本权修订：数量可改、成本归属原明细；改品项须拒绝。"""
    client = nocost_env["client"]
    master = nocost_env["master"]
    # 第二品项，供「改品项」攻击
    wh = sqlite3.connect(nocost_env["pilot_db"])
    cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    wh.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
        "VALUES ('DC-B', '对照品', ?, 1, '件', ?)",
        (cat, TS),
    )
    wh.commit()
    item_b = wh.execute("SELECT id FROM items WHERE sku='DC-B'").fetchone()[0]
    wh.close()

    nocost_env["login"](3, nocost_env["pilot_id"])
    client.post("/procurement/orders/new", data={
        "supplier_id": str(nocost_env["supplier_id"]),
        "item_id": "1", "quantity": "2", "unit": "件", "factor": "1",
        "unit_cost": "4.5", "line_no": "01",
    }, follow_redirects=True)
    po_id = sqlite3.connect(master).execute(
        "SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert sqlite3.connect(master).execute(
        "SELECT unit_cost FROM purchase_order_lines WHERE po_id=?", (po_id,),
    ).fetchone()[0] == 4.5

    nocost_env["login"](1, nocost_env["pilot_id"])
    client.post("/users/2/change-role", data={
        "warehouse_id": "1", "role": "gene_source_po",
    })
    nocost_env["login"](2, nocost_env["pilot_id"])

    # 改品项 → 拒绝，行保持原样
    denied = client.post(f"/procurement/orders/{po_id}/revise", data={
        "item_id": str(item_b), "quantity": "9", "unit": "件", "factor": "1",
        "unit_cost": "99", "line_no": "01",
    }, follow_redirects=True)
    assert denied.status_code == 200
    # Web 中性提示；内部码 priced_line_* 不得出现在页面
    assert "该明细不可改品项".encode() in denied.data
    assert b"priced_line_" not in denied.data
    assert b"revise_line_" not in denied.data
    row = sqlite3.connect(master).execute(
        "SELECT item_id, quantity, unit_cost FROM purchase_order_lines WHERE po_id=?",
        (po_id,),
    ).fetchone()
    assert int(row[0]) == 1 and float(row[1]) == 2.0 and float(row[2]) == 4.5

    # 仅改数量 + 注入成本 → 数量更新、成本仍属原品项
    client.post(f"/procurement/orders/{po_id}/revise", data={
        "item_id": "1", "quantity": "3", "unit": "件", "factor": "1",
        "unit_cost": "99", "line_no": "01",
    }, follow_redirects=True)
    row = sqlite3.connect(master).execute(
        "SELECT item_id, quantity, unit_cost FROM purchase_order_lines WHERE po_id=?",
        (po_id,),
    ).fetchone()
    assert int(row[0]) == 1 and float(row[1]) == 3.0 and float(row[2]) == 4.5

    detail = client.get(f"/procurement/orders/{po_id}")
    assert detail.status_code == 200
    assert b'name="unit_cost"' not in detail.data
    # 不得向无成本角色暗示是否已录成本
    assert "已计价".encode() not in detail.data
    assert "计价基础锁定".encode() not in detail.data
    assert "无成本权限不可查看或改写采购成本".encode() in detail.data
    assert b'name="updated_at"' in detail.data


def test_revise_unpriced_draft_allows_item_change(nocost_env):
    client = nocost_env["client"]
    master = nocost_env["master"]
    wh = sqlite3.connect(nocost_env["pilot_db"])
    cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    wh.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
        "VALUES ('DC-C', '无成本品', ?, 1, '件', ?)",
        (cat, TS),
    )
    wh.commit()
    item_c = wh.execute("SELECT id FROM items WHERE sku='DC-C'").fetchone()[0]
    wh.close()

    nocost_env["login"](1, nocost_env["pilot_id"])
    client.post("/users/2/change-role", data={
        "warehouse_id": "1", "role": "gene_source_po",
    })
    nocost_env["login"](2, nocost_env["pilot_id"])
    client.post("/procurement/orders/new", data={
        "supplier_id": str(nocost_env["supplier_id"]),
        "item_id": "1", "quantity": "1", "unit": "件", "factor": "1",
        "unit_cost": "9.9", "line_no": "01",
    }, follow_redirects=True)
    po_id = sqlite3.connect(master).execute(
        "SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert sqlite3.connect(master).execute(
        "SELECT unit_cost FROM purchase_order_lines WHERE po_id=?", (po_id,),
    ).fetchone()[0] is None

    client.post(f"/procurement/orders/{po_id}/revise", data={
        "item_id": str(item_c), "quantity": "2", "unit": "袋", "factor": "2",
        "line_no": "01",
    }, follow_redirects=True)
    row = sqlite3.connect(master).execute(
        "SELECT item_id, quantity, unit, factor, unit_cost FROM purchase_order_lines WHERE po_id=?",
        (po_id,),
    ).fetchone()
    assert int(row[0]) == item_c
    assert float(row[1]) == 2.0
    assert row[2] == "袋" and float(row[3]) == 2.0
    assert row[4] is None


def test_dynamic_po_authority_no_cost_and_revoke_preserves_existing_role(nocost_env):
    """Replay a synthetic active grant; approval admission is exercised separately."""
    from contextlib import closing

    import access_packages as access

    client = nocost_env["client"]
    master = sqlite3.connect(nocost_env["master"])
    master.row_factory = sqlite3.Row
    with closing(master) as conn:
        with conn:
            role_id = conn.execute(
                """INSERT INTO roles(code,tenant_id,name,created_at)
                   VALUES ('custom_po_nocost',1,'Synthetic no-cost PO','fixture')""",
            ).lastrowid
            conn.execute("INSERT INTO access_packages VALUES (?,1)", (role_id,))
            conn.execute("INSERT INTO role_permissions VALUES (?,'procurement.po.manage')", (role_id,))
            binding_id = conn.execute(
                """INSERT INTO access_bindings
                   (role_id,subject_kind,subject_id,warehouse_id,channel,starts_at,expires_at)
                   VALUES (?,'user',2,1,'web','2025-01-01T00:00:00Z','2039-01-01T00:00:00Z')""",
                (role_id,),
            ).lastrowid
        nocost_env["login"](2, nocost_env["pilot_id"])
        assert client.get("/procurement/orders").status_code == 200
        assert b'name="unit_cost"' not in client.get("/procurement/orders/new").data
        created = client.post("/procurement/orders/new", data={
            "supplier_id": str(nocost_env["supplier_id"]), "item_id": "1", "quantity": "2",
            "unit": "件", "factor": "1", "unit_cost": "99.99", "line_no": "01",
        }, follow_redirects=True)
        assert created.status_code == 200 and b"99.99" not in created.data
        assert conn.execute("SELECT unit_cost FROM purchase_order_lines ORDER BY id DESC").fetchone()[0] is None
        nocost_env["login"](2, nocost_env["ctrl_id"])
        assert client.get("/procurement/orders").status_code == 403
        nocost_env["login"](2, nocost_env["pilot_id"])
        payload = {"binding_id": binding_id, "version": 1}
        access.change(
            conn, issuer=1, request_id="withdraw-no-cost-po", reference="fixture",
            action="withdraw", payload=payload, expected=access.preview(conn, 1, "withdraw", payload),
        )
        assert client.get("/procurement/orders").status_code == 403
        assert client.get("/procurement/sources").status_code == 200
        assert client.get("/procurement/inbound").status_code == 200
