"""受控采购来源登记：纯函数冲突规则 + 平台管理员入口 + 核实夹具。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from blueprints.inbound_source_pure import InboundSourceError, register_external_mirror
from db import init_master_db, init_warehouse_db
from mcp_server.infra.errors import WriteError
from mcp_server.protocol.tools.inbound import purchase_receive_impl
from mcp_server.service.auth import AuthContext, set_current_auth
from mcp_server.service.inbound_source_verify import SourceVerifyError, verify_inbound_source_line

TS = "2026-12-01 10:00:00"
DC = "dc_reg"


@pytest.fixture
def reg_env(tmp_path, monkeypatch):
    import config as config_module
    import db as db_module
    import mcp_server.data.unit_of_work as uow

    master_path = tmp_path / "master.db"
    wh_dir = tmp_path / "warehouses"
    wh_dir.mkdir()
    dc_path = wh_dir / "dc_reg.db"
    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config_module, "DB_DIR", tmp_path / "db")
    monkeypatch.setattr(uow, "MASTER_DB", str(master_path))

    init_master_db()
    init_warehouse_db(dc_path)
    m = sqlite3.connect(str(master_path))
    m.row_factory = sqlite3.Row
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (1, 'admin', 'x', 1, 1, 1, ?), (6, 'gene', 'x', 0, 1, 1, ?)",
        (TS, TS),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (1, ?, 'DC', ?, 'distribution_center', 1, ?)",
        (DC, str(dc_path), TS),
    )
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (6, 1, 'gene_ops')")
    m.commit()
    wh = sqlite3.connect(str(dc_path))
    cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    wh.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, is_orderable, updated_at) "
        "VALUES ('DC-SKU-1', 'A', ?, 10, '件', 1, ?)",
        (cat, TS),
    )
    wh.commit()
    wh.close()

    fixture = tmp_path / "wms_fixture.json"
    fixture.write_text(json.dumps([
        {
            "doc_no": "WMS-IN-1",
            "line_no": "10",
            "goods_code": "DC-SKU-1",
            "qty": 5,
            "unit": "件",
            "warehouse_code": DC,
            "source_ref": "synth:WMS-IN-1:10",
        }
    ]), encoding="utf-8")
    monkeypatch.setenv("DAILYCHECK_INBOUND_SOURCE_VERIFY", "synthetic")
    monkeypatch.setenv("DAILYCHECK_INBOUND_SOURCE_FIXTURE", str(fixture))

    yield {"master": m, "master_path": master_path, "dc_path": dc_path, "tmp": tmp_path}
    m.close()
    set_current_auth(None)


def test_register_idempotent_and_conflict(reg_env):
    m = reg_env["master"]
    first = register_external_mirror(
        m, doc_no="WMS-IN-1", line_no="10", warehouse_code=DC, item_id=1,
        actor_id=1, now=TS, expected_qty=5, source_qty=5, source_unit="件",
        source_ref="synth:WMS-IN-1:10",
    )
    assert first["applied"] is True and first["replayed"] is False
    m.commit()
    replay = register_external_mirror(
        m, doc_no="WMS-IN-1", line_no="10", warehouse_code=DC, item_id=1,
        actor_id=1, now=TS, expected_qty=5, source_qty=5, source_unit="件",
        source_ref="synth:WMS-IN-1:10",
    )
    assert replay["replayed"] is True
    with pytest.raises(InboundSourceError) as exc:
        register_external_mirror(
            m, doc_no="WMS-IN-1", line_no="10", warehouse_code=DC, item_id=1,
            actor_id=1, now=TS, expected_qty=9, source_qty=5, source_unit="件",
            source_ref="synth:WMS-IN-1:10",
        )
    assert exc.value.code == "source_register_conflict"
    corrected = register_external_mirror(
        m, doc_no="WMS-IN-1", line_no="10", warehouse_code=DC, item_id=1,
        actor_id=1, now=TS, expected_qty=4, source_qty=5, source_unit="件",
        source_ref="synth:WMS-IN-1:10", correct=True, correction_reason="qty adjust",
    )
    assert corrected["corrected"] is True
    assert corrected["row"]["expected_qty"] == 4.0
    m.commit()


def test_verify_fixture_and_mismatch(reg_env):
    ok = verify_inbound_source_line(
        doc_no="WMS-IN-1", line_no="10", warehouse_code=DC, item_id=1, item_sku="DC-SKU-1",
    )
    assert ok["source_qty"] == 5.0
    with pytest.raises(SourceVerifyError):
        verify_inbound_source_line(
            doc_no="WMS-IN-1", line_no="10", warehouse_code=DC, item_id=1, item_sku="OTHER",
        )


def test_purchase_respects_expected_qty_after_register(reg_env):
    m = reg_env["master"]
    register_external_mirror(
        m, doc_no="WMS-IN-1", line_no="10", warehouse_code=DC, item_id=1,
        actor_id=1, now=TS, expected_qty=5, source_qty=5, source_unit="件",
        source_ref="synth:WMS-IN-1:10",
    )
    m.commit()
    set_current_auth(AuthContext(
        token_id=1,
        allowed_read_paths=["/api/v1/restock/*"],
        allowed_write_paths=["/api/v1/restock/receive", "/api/v1/restock/receive/*"],
        allowed_warehouses=[DC],
        read_only=False,
        bound_actor_id=6,
    ))
    with pytest.raises(WriteError) as exc:
        purchase_receive_impl({
            "warehouse_code": DC, "item_id": 1, "quantity": 6, "factor": 1,
            "doc_no": "WMS-IN-1", "line_no": "10", "batch_code": "B1", "actor_id": 6,
        })
    assert exc.value.code == "source_qty_exceeded"
    ok = purchase_receive_impl({
        "warehouse_code": DC, "item_id": 1, "quantity": 2, "factor": 1,
        "doc_no": "WMS-IN-1", "line_no": "10", "batch_code": "B1", "actor_id": 6,
    })
    assert ok["applied"] is True


def test_admin_register_route(reg_env, monkeypatch):
    from app import create_app
    from blueprints import audit_pure

    audit_log = reg_env["tmp"] / "admin_audit.log"
    monkeypatch.setattr(audit_pure, "ADMIN_AUDIT_LOG", audit_log)
    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = 1
        sess["warehouse_id"] = 1
    resp = client.post("/admin/inbound-sources/register", data={
        "doc_no": "WMS-IN-1",
        "line_no": "10",
        "warehouse_code": DC,
        "item_id": "1",
        "expected_qty": "5",
    }, follow_redirects=True)
    assert resp.status_code == 200
    row = reg_env["master"].execute(
        "SELECT source_kind, expected_qty, created_by FROM inbound_source_lines "
        "WHERE doc_no='WMS-IN-1' AND line_no='10'"
    ).fetchone()
    assert row is not None
    assert row["source_kind"] == "external_mirror"
    assert float(row["expected_qty"]) == 5.0
    assert int(row["created_by"]) == 1
    assert audit_log.exists()
    assert "inbound_source.register" in audit_log.read_text(encoding="utf-8")
