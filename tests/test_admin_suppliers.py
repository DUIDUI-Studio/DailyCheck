"""平台管理员按仓供应商登记入口：越权拒绝 + 审计。"""
from __future__ import annotations

import sqlite3

import pytest

from db import init_master_db, init_warehouse_db

TS = "2026-12-09 13:00:00"
DC = "dc_sup"


@pytest.fixture
def admin_sup_env(tmp_path, monkeypatch):
    import config as config_module
    import db as db_module
    from blueprints import audit_pure

    master_path = tmp_path / "master.db"
    wh_dir = tmp_path / "warehouses"
    wh_dir.mkdir()
    dc_path = wh_dir / f"{DC}.db"
    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config_module, "DB_DIR", tmp_path / "db")
    audit_log = tmp_path / "admin_audit.log"
    monkeypatch.setattr(audit_pure, "ADMIN_AUDIT_LOG", audit_log)

    init_master_db()
    init_warehouse_db(dc_path)
    m = sqlite3.connect(str(master_path))
    m.row_factory = sqlite3.Row
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (1, 'admin', 'x', 1, 1, 1, ?), (2, 'gene', 'x', 0, 1, 1, ?)",
        (TS, TS),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (1, ?, 'DC', ?, 'distribution_center', 1, ?)",
        (DC, str(dc_path), TS),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (2, 1, 'gene_procurement')"
    )
    m.commit()

    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()
    yield {
        "client": client,
        "master": m,
        "audit_log": audit_log,
        "dc_path": dc_path,
    }
    m.close()


def test_admin_register_enable_and_audit(admin_sup_env):
    client = admin_sup_env["client"]
    with client.session_transaction() as sess:
        sess["user_id"] = 1
        sess["warehouse_id"] = 1
    page = client.get("/admin/suppliers")
    assert page.status_code == 200
    assert "暂无供应商".encode() in page.data or b"supplier" in page.data.lower()

    resp = client.post("/admin/suppliers/register", data={
        "warehouse_code": DC,
        "code": "SUP-1",
        "name": "核准甲",
        "source_ref": "decision:242",
    }, follow_redirects=True)
    assert resp.status_code == 200
    row = admin_sup_env["master"].execute(
        "SELECT warehouse_code, code, name, source_ref, is_active "
        "FROM suppliers WHERE code='SUP-1'"
    ).fetchone()
    assert row is not None
    assert row["warehouse_code"] == DC
    assert row["name"] == "核准甲"
    assert row["source_ref"] == "decision:242"
    assert int(row["is_active"]) == 1
    audit = admin_sup_env["audit_log"].read_text(encoding="utf-8")
    assert "supplier.register" in audit
    assert "source_ref=decision:242" in audit
    assert "核准甲" in audit or "name=核准甲" in audit

    sid = admin_sup_env["master"].execute(
        "SELECT id FROM suppliers WHERE code='SUP-1'"
    ).fetchone()[0]
    client.post(f"/admin/suppliers/{sid}/set-active", data={
        "warehouse_code": DC,
        "is_active": "0",
    }, follow_redirects=True)
    assert int(admin_sup_env["master"].execute(
        "SELECT is_active FROM suppliers WHERE id=?", (sid,),
    ).fetchone()[0]) == 0
    assert "supplier.set_active" in admin_sup_env["audit_log"].read_text(encoding="utf-8")


def test_non_admin_denied(admin_sup_env):
    client = admin_sup_env["client"]
    with client.session_transaction() as sess:
        sess["user_id"] = 2
        sess["warehouse_id"] = 1
    assert client.get("/admin/suppliers").status_code == 403
    assert client.post("/admin/suppliers/register", data={
        "warehouse_code": DC, "code": "X", "name": "Y",
    }).status_code == 403
