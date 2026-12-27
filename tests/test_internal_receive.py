"""按仓按渠道内部普通入库：权限、身份、预览、换算、复用既有入库事务。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from mcp_server.infra.errors import ForbiddenError, NotFoundError, ValidationError
from mcp_server.protocol.tools.inbound import internal_receive_impl
from mcp_server.service import internal_receive as internal_service
from mcp_server.service.auth import AuthContext
from mcp_server.service.inbound import create_restock
from permission_catalog import ACTOR_CODES, MCP_CODES, WEB_CODES
from permissions_manifest import ROLE_PACKAGES

TS = "2026-12-22 09:00:00"
WH_A = "wh_a"
WH_B = "wh_b"
WH_ISO = "wh_iso"
WH_OTHER = "other_tenant"
TABLE_NAMES = (
    "items",
    "restock_requests",
    "document_write_keys",
    "stock_movements",
    "audit_log",
)


def _state(path: Path) -> dict:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return {
            table: [tuple(row) for row in conn.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            )]
            for table in TABLE_NAMES
        }
    finally:
        conn.close()


def _db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _login(client, user_id: int, warehouse_id: int) -> None:
    with client.session_transaction() as session:
        session.clear()
        session["user_id"] = user_id
        session["warehouse_id"] = warehouse_id


def _form(**overrides) -> dict:
    data = {
        "item_id": "1",
        "quantity": "24",
        "unit": "个",
        "batch_code": "BATCH-1",
        "purpose": "内部整理入库",
    }
    data.update({key: value for key, value in overrides.items() if value is not None})
    for key, value in overrides.items():
        if value is None:
            data.pop(key, None)
    return data


def _mcp_args(**overrides) -> dict:
    data = {
        "warehouse_code": WH_A,
        "item_id": 1,
        "quantity": 12,
        "unit": "个",
        "batch_code": "BATCH-M1",
        "purpose": "内部领用退回整理",
    }
    data.update(overrides)
    return data


def _ctx(
    *, actor=4, warehouses=(WH_A,), writes=("/api/v1/internal-receive",),
    permission_codes=None, managed=False, read_only=False,
) -> AuthContext:
    return AuthContext(
        token_id=99,
        allowed_read_paths=[],
        allowed_write_paths=list(writes),
        allowed_warehouses=None if warehouses is None else list(warehouses),
        read_only=read_only,
        bound_actor_id=actor,
        permission_codes=permission_codes,
        managed_access=managed,
    )


def _seed_warehouse(path: Path) -> None:
    from db import init_warehouse_db

    init_warehouse_db(path)
    conn = _db(path)
    category_id = conn.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    conn.execute(
        """INSERT INTO items
           (id, sku, name, category_id, quantity, unit, aux_unit, aux_rate, is_active, updated_at)
           VALUES (1, 'SKU-1', '内部品项A', ?, 10, '箱', '个', 12, 1, ?)""",
        (category_id, TS),
    )
    conn.execute(
        """INSERT INTO items
           (id, sku, name, category_id, quantity, unit, is_active, updated_at)
           VALUES (2, 'SKU-2', '内部品项B', ?, 5, '件', 1, ?)""",
        (category_id, TS),
    )
    conn.execute(
        """INSERT INTO items
           (id, sku, name, category_id, quantity, unit, is_active, updated_at)
           VALUES (3, 'SKU-3', '停用品项', ?, 0, '件', 0, ?)""",
        (category_id, TS),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    import config as config_module
    import db as db_module
    import mcp_server.data.unit_of_work as uow
    from db import init_master_db

    db_dir = tmp_path / "db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True)
    master_path = db_dir / "master.db"
    paths = {
        WH_A: wh_dir / "wh_a.db",
        WH_B: wh_dir / "wh_b.db",
        WH_ISO: wh_dir / "wh_iso.db",
        WH_OTHER: wh_dir / "other_tenant.db",
    }
    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config_module, "DB_DIR", db_dir)
    monkeypatch.setattr(uow, "MASTER_DB", str(master_path))

    init_master_db()
    for path in paths.values():
        _seed_warehouse(path)

    master = _db(master_path)
    master.execute(
        "INSERT OR IGNORE INTO tenants (id, name, status, created_at) VALUES (2, '租户二', 'active', ?)",
        (TS,),
    )
    users = (
        (1, "admin", 1, 1, 1),
        (2, "web_actor", 0, 1, 1),
        (3, "inactive_actor", 0, 0, 1),
        (4, "mcp_actor", 0, 1, 1),
        (5, "plain_staff", 0, 1, 1),
    )
    for uid, name, admin, active, tenant in users:
        master.execute(
            """INSERT INTO users
               (id, username, password_hash, is_admin, is_active, tenant_id, created_at)
               VALUES (?, ?, 'x', ?, ?, ?, ?)""",
            (uid, name, admin, active, tenant, TS),
        )
    warehouses = (
        (1, WH_A, "内部仓A", paths[WH_A], 1),
        (2, WH_B, "他仓B", paths[WH_B], 1),
        (3, WH_ISO, "隔离仓C", paths[WH_ISO], 1),
        (4, WH_OTHER, "跨租户仓", paths[WH_OTHER], 2),
    )
    for wid, code, name, path, tenant in warehouses:
        master.execute(
            """INSERT INTO warehouses
               (id, code, name, db_path, warehouse_type, tenant_id, created_at)
               VALUES (?, ?, ?, ?, 'storefront', ?, ?)""",
            (wid, code, name, str(path), tenant, TS),
        )
    for uid, wid, role in ((2, 2, "staff"), (5, 1, "staff")):
        master.execute(
            "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, ?)",
            (uid, wid, role),
        )

    role_id = master.execute(
        """INSERT INTO roles (code, tenant_id, name, is_builtin, created_at)
           VALUES ('custom_internal_receive', 1, '内部入库专属包', 0, ?)""",
        (TS,),
    ).lastrowid
    master.execute("INSERT INTO access_packages (role_id, version) VALUES (?, 1)", (role_id,))
    master.execute(
        "INSERT INTO role_permissions (role_id, permission_code) VALUES (?, ?)",
        (role_id, "stock.internal_receive"),
    )
    for subject_id, warehouse_id, channel in (
        (2, 1, "web"), (2, 3, "web"), (4, 1, "actor"), (4, 3, "actor"),
    ):
        master.execute(
            """INSERT INTO access_bindings
               (role_id, subject_kind, subject_id, warehouse_id, channel, starts_at, expires_at)
               VALUES (?, 'user', ?, ?, ?, '2025-01-01T00:00:00Z', '2039-01-01T00:00:00Z')""",
            (role_id, subject_id, warehouse_id, channel),
        )
    master.commit()

    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    yield {
        "master": master,
        "master_path": master_path,
        "paths": paths,
        "client": client,
        "app": app,
    }
    master.close()


def test_permission_is_default_off_and_not_in_builtin_packages():
    assert "stock.internal_receive" in WEB_CODES
    assert "stock.internal_receive" in MCP_CODES
    assert "stock.internal_receive" in ACTOR_CODES
    assert all("stock.internal_receive" not in codes for codes in ROLE_PACKAGES.values())


def test_web_preview_zero_side_effects_submit_aux_and_base_readback(env):
    from db import WAREHOUSE_SCHEMA_VERSION

    path = env["paths"][WH_A]
    client = env["client"]
    _login(client, 2, 1)

    before = _state(path)
    preview = client.post("/internal-receive/preview", data=_form())
    assert preview.status_code == 200
    body = preview.get_data(as_text=True)
    assert "预览结果（未落账）" in body
    assert "24 个 → 2.0 箱" in body
    assert "10.0 → 12.0" in body
    assert _state(path) == before

    submitted = client.post("/internal-receive/submit", data=_form())
    assert submitted.status_code == 200
    assert "入库结果" in submitted.get_data(as_text=True)

    conn = _db(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == WAREHOUSE_SCHEMA_VERSION == 9
    table_names = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "internal_receive_requests" not in table_names
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 12.0
    receipt = conn.execute("SELECT * FROM restock_requests WHERE id=1").fetchone()
    assert receipt["item_id"] == 1
    assert receipt["requested_quantity"] == 2.0
    assert receipt["input_quantity"] == "24"
    assert float(receipt["factor"]) == pytest.approx(1 / 12)
    assert receipt["doc_no"] is None and receipt["line_no"] is None
    assert receipt["batch_code"] == "BATCH-1"
    assert receipt["reason"] == "内部整理入库"
    assert receipt["status"] == "入库"
    assert receipt["created_by"] == 2
    assert conn.execute("SELECT COUNT(*) FROM document_write_keys").fetchone()[0] == 0
    movement = conn.execute("SELECT * FROM stock_movements WHERE id=1").fetchone()
    assert movement["item_id"] == 1
    assert movement["action"] == "补货入库"
    assert movement["delta"] == 2.0
    assert "batch=BATCH-1" in movement["note"] and "by=2" in movement["note"]
    conn.close()

    repeated = client.post("/internal-receive/submit", data=_form())
    assert repeated.status_code == 200
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 14.0
    assert conn.execute("SELECT COUNT(*) FROM restock_requests").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM stock_movements").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM document_write_keys").fetchone()[0] == 0
    conn.close()

    base_preview = client.post("/internal-receive/preview", data=_form(
        quantity="3", unit="箱", batch_code="BATCH-2", purpose="基础单位入库",
    ))
    assert base_preview.status_code == 200
    assert "3 箱 → 3.0 箱" in base_preview.get_data(as_text=True)
    settled = _state(path)
    base = client.post("/internal-receive/submit", data=_form(
        quantity="3", unit="箱", batch_code="BATCH-2", purpose="基础单位入库",
    ))
    assert base.status_code == 200
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 17.0
    third = conn.execute("SELECT * FROM restock_requests WHERE id=3").fetchone()
    assert third["requested_quantity"] == 3.0
    assert third["input_quantity"] == "3"
    assert third["factor"] == "1"
    assert third["batch_code"] == "BATCH-2"
    assert third["created_by"] == 2
    assert conn.execute("SELECT COUNT(*) FROM stock_movements").fetchone()[0] == 3
    conn.close()
    assert len(_state(path)["restock_requests"]) == len(settled["restock_requests"]) + 1


def test_mcp_preview_submit_and_repeat_are_separate_receipts(env):
    path = env["paths"][WH_A]
    client = env["client"]
    _login(client, 2, 1)
    web_first = client.post("/internal-receive/submit", data=_form(
        batch_code="BATCH-M1", purpose="内部领用退回整理",
    ))
    assert web_first.status_code == 200
    web_state = _state(path)
    assert _db(path).execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 12.0

    preview = internal_receive_impl(_mcp_args(preview=True), ctx=_ctx())
    assert preview["preview"] is True and preview["applied"] is False
    assert preview["id"] is None and preview["movement_id"] is None
    assert preview["warehouse_code"] == WH_A
    assert preview["unit"] == "个" and preview["base_unit"] == "箱"
    assert preview["input_quantity"] == 12 and preview["quantity"] == 1.0
    assert preview["factor"] == pytest.approx(1 / 12)
    assert preview["channel"] == "mcp" and preview["created_by"] == 4
    assert preview["before_quantity"] == 12.0 and preview["after_quantity"] == 13.0
    assert _state(path) == web_state

    first = internal_receive_impl(_mcp_args(), ctx=_ctx())
    assert first["applied"] is True and first["preview"] is False
    assert first["id"] == 2 and first["movement_id"] == 2
    assert first["warehouse_code"] == WH_A
    assert first["quantity"] == 1.0 and first["input_quantity"] == 12
    assert first["batch_code"] == "BATCH-M1"
    assert first["purpose"] == "内部领用退回整理"
    assert first["channel"] == "mcp" and first["created_by"] == 4
    assert first["before_quantity"] == 12.0 and first["after_quantity"] == 13.0
    assert first["status"] == "入库" and first["created_at"]

    second = internal_receive_impl(_mcp_args(), ctx=_ctx())
    assert second["applied"] is True
    assert second["id"] == 3 and second["movement_id"] == 3
    assert second["created_by"] == 4 and second["channel"] == "mcp"
    assert second["before_quantity"] == 13.0 and second["after_quantity"] == 14.0

    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 14.0
    rows = conn.execute("SELECT * FROM restock_requests ORDER BY id").fetchall()
    assert [row["created_by"] for row in rows] == [2, 4, 4]
    assert all(row["doc_no"] is None and row["line_no"] is None for row in rows)
    assert conn.execute(
        "SELECT COUNT(*) FROM document_write_keys"
    ).fetchone()[0] == 0
    movements = conn.execute("SELECT * FROM stock_movements ORDER BY id").fetchall()
    assert [row["delta"] for row in movements] == [2.0, 1.0, 1.0]
    assert all(row["action"] == "补货入库" for row in movements)
    assert "by=4" in movements[1]["note"] and "batch=BATCH-M1" in movements[1]["note"]
    conn.close()


def test_warehouse_isolation_and_authorization_scope_denials(env):
    ctx_both = _ctx(warehouses=(WH_A, WH_ISO))
    first = internal_receive_impl(_mcp_args(quantity=24), ctx=ctx_both)
    second = internal_receive_impl(
        _mcp_args(warehouse_code=WH_ISO, quantity=24), ctx=ctx_both,
    )
    assert first["applied"] is True and second["applied"] is True
    assert first["id"] == second["id"] == 1
    for code in (WH_A, WH_ISO):
        conn = _db(env["paths"][code])
        assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 12.0
        assert conn.execute("SELECT COUNT(*) FROM restock_requests").fetchone()[0] == 1
        conn.close()

    with pytest.raises(ForbiddenError) as exc:
        internal_receive_impl(_mcp_args(), ctx=_ctx(writes=()))
    assert exc.value.message == "forbidden_path"
    with pytest.raises(ForbiddenError) as exc:
        internal_receive_impl(_mcp_args(), ctx=_ctx(writes=("/api/v1/internal-receive/*",)))
    assert exc.value.message == "forbidden_path"
    with pytest.raises(ForbiddenError) as exc:
        internal_receive_impl(_mcp_args(), ctx=_ctx(
            permission_codes=frozenset({"stock.restock"}), managed=True, writes=(),
        ))
    assert exc.value.message == "forbidden_path"
    managed_ok = internal_receive_impl(
        _mcp_args(preview=True),
        ctx=_ctx(permission_codes=frozenset({"stock.internal_receive"}), managed=True, writes=()),
    )
    assert managed_ok["preview"] is True

    for ctx, message in (
        (_ctx(actor=None), "forbidden_unbound_actor"),
        (_ctx(actor=1), "forbidden_admin_actor"),
        (_ctx(actor=3), "forbidden_actor"),
        (_ctx(actor=5), "forbidden_actor_permission"),
        (_ctx(read_only=True), "forbidden_read_only"),
        (_ctx(warehouses=None), "forbidden_unscoped_write"),
    ):
        with pytest.raises(ForbiddenError) as exc:
            internal_receive_impl(_mcp_args(), ctx=ctx)
        assert exc.value.message == message

    with pytest.raises(ForbiddenError) as exc:
        internal_receive_impl(_mcp_args(warehouse_code=WH_B), ctx=_ctx(warehouses=(WH_B,)))
    assert exc.value.message == "forbidden_actor_permission"
    with pytest.raises(ForbiddenError) as exc:
        internal_receive_impl(_mcp_args(warehouse_code=WH_ISO), ctx=_ctx(warehouses=(WH_A,)))
    assert exc.value.message == "forbidden_warehouse"
    with pytest.raises(ForbiddenError) as exc:
        internal_receive_impl(_mcp_args(warehouse_code=WH_OTHER), ctx=_ctx(warehouses=(WH_OTHER,)))
    assert exc.value.message == "forbidden_actor_permission"

    for spoof in ({"actor_id": 4}, {"created_by": 4}, {"operator": "4"}):
        with pytest.raises(ForbiddenError) as exc:
            internal_receive_impl(_mcp_args(**spoof), ctx=_ctx())
        assert exc.value.message == "forbidden_operator"
    for unknown in (
        {"doc_no": "internal:X", "line_no": "1"},
        {"manufacturer_lot": "LOT-1"},
        {"unit_cost": 1},
        {"extra": "x"},
    ):
        with pytest.raises(ValidationError) as exc:
            internal_receive_impl(_mcp_args(**unknown), ctx=_ctx())
        assert exc.value.message == "unknown_field"

    client = env["client"]
    _login(client, 2, 1)
    before = _state(env["paths"][WH_A])
    for payload in (
        _form(actor_id="2"),
        _form(price="1"),
        _form(warehouse_code=WH_B),
        _form(extra_field="x"),
        _form(doc_no="internal:X"),
    ):
        rejected = client.post("/internal-receive/preview", data=payload)
        assert rejected.status_code in (400, 403), payload
        rejected = client.post("/internal-receive/submit", data=payload)
        assert rejected.status_code in (400, 403), payload
    assert _state(env["paths"][WH_A]) == before

    service_master = _db(env["master_path"])
    for code in (WH_B, WH_OTHER):
        with pytest.raises(ForbiddenError):
            internal_service.receive_internal_for_web(
                service_master, warehouse_code=code, actor_id=2, item_id=1, quantity=2,
                unit="箱", batch_code="B", purpose="P", preview=True,
                base_dir=env["paths"][WH_A].parents[0],
                db_dir=env["paths"][WH_A].parents[1],
            )
    service_master.close()

    _login(client, 5, 1)
    assert client.get("/internal-receive").status_code == 403
    assert client.post("/internal-receive/submit", data=_form()).status_code == 403
    _login(client, 1, 1)
    assert client.get("/internal-receive").status_code == 403
    assert client.post("/internal-receive/preview", data=_form()).status_code == 403
    with client.session_transaction() as session:
        session["user_id"] = 3
        session["warehouse_id"] = 1
    assert client.get("/internal-receive").status_code == 403
    assert _state(env["paths"][WH_A]) == before


def test_validation_rejections_keep_zero_delta(env):
    path = env["paths"][WH_A]
    client = env["client"]
    _login(client, 2, 1)
    before = _state(path)
    invalid_cases = [
        (_form(item_id="3"), 400),
        (_form(item_id="999"), 404),
        (_form(item_id="x"), 400),
        (_form(quantity="0"), 400),
        (_form(quantity="-1"), 400),
        (_form(quantity="NaN"), 400),
        (_form(quantity="abc"), 400),
        (_form(unit="托"), 400),
        (_form(unit=None), 400),
        (_form(batch_code=None), 400),
        (_form(batch_code=""), 400),
        (_form(purpose=None), 400),
        (_form(purpose=""), 400),
        (_form(doc_no="internal:X"), 400),
        (_form(line_no="1"), 400),
        (_form(manufacturer_lot="LOT-1"), 400),
    ]
    for data, status in invalid_cases:
        response = client.post("/internal-receive/submit", data=data)
        assert response.status_code == status, (data, response.get_data(as_text=True))
    for data, status in invalid_cases:
        response = client.post("/internal-receive/preview", data=data)
        assert response.status_code == status, (data, response.get_data(as_text=True))
    assert _state(path) == before

    ctx = _ctx()
    for args, error in (
        (_mcp_args(item_id=3), ValidationError),
        (_mcp_args(item_id=999), NotFoundError),
        (_mcp_args(item_id=0), ValidationError),
        (_mcp_args(quantity=0), ValidationError),
        (_mcp_args(quantity=-1), ValidationError),
        (_mcp_args(quantity="2"), ValidationError),
        (_mcp_args(quantity=True), ValidationError),
        (_mcp_args(unit="托"), ValidationError),
        (_mcp_args(unit=12), ValidationError),
        (_mcp_args(batch_code=""), ValidationError),
        (_mcp_args(batch_code=None), ValidationError),
        (_mcp_args(purpose=""), ValidationError),
        (_mcp_args(purpose=None), ValidationError),
        (_mcp_args(preview="true"), ValidationError),
        (_mcp_args(preview=1), ValidationError),
    ):
        with pytest.raises(error):
            internal_receive_impl(args, ctx=ctx)
    assert _state(path) == before


def test_transaction_failure_rolls_back_all_rows_and_no_auto_backfill(env, monkeypatch):
    path = env["paths"][WH_A]
    before = _state(path)
    real_writer = internal_service._create_restock

    def fail_after_write(conn, *args, **kwargs):
        real_writer(conn, *args, **kwargs)
        raise RuntimeError("injected transaction failure")

    monkeypatch.setattr(internal_service, "_create_restock", fail_after_write)
    with pytest.raises(RuntimeError):
        internal_receive_impl(_mcp_args(), ctx=_ctx())
    assert _state(path) == before

    monkeypatch.setattr(internal_service, "_create_restock", real_writer)
    applied = internal_receive_impl(_mcp_args(), ctx=_ctx())
    assert applied["applied"] is True and applied["id"] == 1
    assert applied["movement_id"] == 1
    assert applied["created_by"] == 4


def test_old_generic_restock_behavior_unchanged(env):
    path = env["paths"][WH_A]
    client = env["client"]
    _login(client, 2, 1)
    assert client.post("/internal-receive/submit", data=_form(
        quantity="2", unit="箱", batch_code="BATCH-OLD", purpose="旧流程隔离",
    )).status_code == 200

    endpoints = {
        rule.endpoint for rule in env["app"].url_map.iter_rules()
        if rule.endpoint.startswith("internal_receive.")
    }
    assert endpoints == {
        "internal_receive.form", "internal_receive.preview", "internal_receive.submit",
    }

    legacy = create_restock(
        1, 1.5, WH_A, _ctx(actor=None), "旧接口同键",
        doc_no="internal:OLD-2", line_no="1",
    )
    assert legacy["applied"] is True and legacy["id"] == 2
    replay = create_restock(
        1, 1.5, WH_A, _ctx(actor=None), "旧接口同键",
        doc_no="internal:OLD-2", line_no="1",
    )
    assert replay["replayed"] is True and replay["id"] == 2
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 13.5
    assert conn.execute(
        "SELECT COUNT(*) FROM document_write_keys WHERE direction='restock'"
    ).fetchone()[0] == 1
    conn.close()

    internal = internal_receive_impl(_mcp_args(
        warehouse_code=WH_A, quantity=12, unit="个", batch_code="BATCH-OLD",
        purpose="旧流程隔离",
    ), ctx=_ctx())
    assert internal["applied"] is True and internal["id"] == 3
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 14.5
    assert conn.execute(
        "SELECT COUNT(*) FROM document_write_keys WHERE direction='restock'"
    ).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM document_write_keys").fetchone()[0] == 1
    conn.close()

    admin = env["app"].test_client()
    _login(admin, 1, 1)
    assert admin.post("/restock/2/status", data={"status": "入库"}).status_code == 302
    assert admin.post("/restock/2/delete").status_code == 302
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 13.0
    remaining = conn.execute("SELECT id FROM restock_requests ORDER BY id").fetchall()
    assert [row["id"] for row in remaining] == [1, 3]
    assert conn.execute(
        "SELECT COUNT(*) FROM document_write_keys WHERE direction='restock'"
    ).fetchone()[0] == 1
    movements = [tuple(row) for row in conn.execute(
        "SELECT id, item_id, action, delta, note FROM stock_movements ORDER BY id"
    )]
    assert sum(row[2] == "补货入库" for row in movements) == 3, movements
    assert conn.execute(
        "SELECT COUNT(*) FROM stock_movements WHERE action='补货删除回滚'"
    ).fetchone()[0] == 1
    conn.close()


def test_authorized_web_get_and_daily_navigation_visibility(env):
    conn = _db(env["master_path"])
    conn.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (2, 1, 'staff')"
    )
    conn.commit()
    conn.close()
    client = env["client"]
    _login(client, 2, 1)
    page = client.get("/internal-receive")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "内部普通入库" in body
    assert 'action="/internal-receive/submit"' in body
    assert 'name="doc_no"' not in body and 'name="line_no"' not in body

    for route in ("/dashboard", "/land"):
        response = client.get(route)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert 'href="/internal-receive"' in html, route
        assert "内部普通入库" in html

    _login(client, 5, 1)
    assert client.get("/internal-receive").status_code == 403
    for route in ("/dashboard", "/land"):
        html = client.get(route).get_data(as_text=True)
        assert 'href="/internal-receive"' not in html, route
        assert "内部普通入库" not in html
    assert client.post("/internal-receive/preview", data=_form()).status_code == 403
    assert client.post("/internal-receive/submit", data=_form()).status_code == 403

    _login(client, 1, 1)
    assert client.get("/internal-receive").status_code == 403
    for route in ("/dashboard", "/land"):
        html = client.get(route).get_data(as_text=True)
        assert 'href="/internal-receive"' not in html, route
        assert "内部普通入库" not in html
    assert client.post("/internal-receive/submit", data=_form()).status_code == 403


def test_managed_token_route_level_internal_receive(env, monkeypatch):
    asyncio.run(_exercise_managed_internal_receive(env, monkeypatch))


async def _exercise_managed_internal_receive(env, monkeypatch):
    import httpx

    import access_packages as access
    from mcp_server import main
    from mcp_server.infra import access_log
    from mcp_server.service.auth import authenticate

    path = env["paths"][WH_A]
    master = env["master"]
    monkeypatch.setattr(
        access_log, "_ACCESS_LOG_PATH", env["master_path"].parent / "access.log",
    )
    monkeypatch.delenv("DAILYCHECK_MCP_TOKEN", raising=False)
    role_id = master.execute(
        "SELECT id FROM roles WHERE code='custom_internal_receive' AND tenant_id=1"
    ).fetchone()[0]

    def configure(action, payload, request_id):
        return access.change(
            master, issuer=1, request_id=request_id, action=action, payload=payload,
            expected=access.preview(master, 1, action, payload),
        )

    receipt, raw = configure(
        "issue", {"actor_id": 4, "name": "synthetic internal token"}, "issue-internal-token",
    )
    scope = {
        "role_id": role_id, "version": 1, "warehouse_id": 1,
        "starts_at": "2025-01-01T00:00:00Z", "expires_at": "2039-01-01T00:00:00Z",
    }
    credential, _ = configure(
        "bind",
        {**scope, "kind": "agent", "subject_id": receipt["token_id"], "channel": "mcp"},
        "bind-internal-credential",
    )
    ctx = authenticate(f"Bearer {raw}")
    assert ctx is not None and ctx.managed_access
    assert ctx.allowed_warehouses == [WH_A]
    assert "stock.internal_receive" in ctx.permission_codes

    args = {
        "warehouse_code": WH_A, "item_id": 1, "quantity": 24, "unit": "个",
        "batch_code": "BATCH-T1", "purpose": "受管凭证内部入库",
    }
    initial = _state(path)
    app = main._build_app()
    headers = {
        "Authorization": f"Bearer {raw}",
        "Accept": "application/json, text/event-stream",
    }
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=app), headers=headers,
    ) as client:
        async def rpc(method, params, request_id):
            response = await client.post("/api/mcp/", json={
                "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
            })
            assert response.status_code == 200
            return response.json()

        tools = (await rpc("tools/list", {}, 1))["result"]["tools"]
        assert "internal_receive" in {tool["name"] for tool in tools}
        preview = await rpc("tools/call", {
            "name": "internal_receive", "arguments": {**args, "preview": True},
        }, 2)
        preview_body = json.loads(preview["result"]["content"][0]["text"])
        assert preview_body["preview"] is True
        assert preview_body["applied"] is False
        assert preview_body["id"] is None and preview_body["created_by"] == 4
        assert _state(path) == initial

        submitted = await rpc("tools/call", {
            "name": "internal_receive", "arguments": args,
        }, 3)
        body = json.loads(submitted["result"]["content"][0]["text"])
        assert body["applied"] is True
        assert body["id"] == 1 and body["movement_id"] == 1
        assert body["channel"] == "mcp" and body["created_by"] == 4
        assert body["before_quantity"] == 10.0 and body["after_quantity"] == 12.0
        settled = _state(path)
        assert settled != initial

        for i, expected_id in ((4, 2), (5, 3)):
            repeated = await rpc("tools/call", {
                "name": "internal_receive", "arguments": args,
            }, i)
            repeated_body = json.loads(repeated["result"]["content"][0]["text"])
            assert repeated_body["applied"] is True
            assert repeated_body["id"] == expected_id
            assert repeated_body["created_by"] == 4 and repeated_body["channel"] == "mcp"
        conn = _db(path)
        assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 16.0
        assert conn.execute("SELECT COUNT(*) FROM restock_requests").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM document_write_keys").fetchone()[0] == 0
        conn.close()
        settled = _state(path)

        spoof = await rpc("tools/call", {
            "name": "internal_receive", "arguments": {**args, "actor_id": 2},
        }, 6)
        spoof_body = json.loads(spoof["result"]["content"][0]["text"])
        assert spoof_body.get("message") == "forbidden_operator"
        no_key = await rpc("tools/call", {
            "name": "internal_receive", "arguments": {**args, "doc_no": "internal:TOKEN"},
        }, 7)
        no_key_body = json.loads(no_key["result"]["content"][0]["text"])
        assert no_key_body.get("message") == "unknown_field"
        assert _state(path) == settled

        actor_binding = master.execute(
            """SELECT id, version FROM access_bindings
               WHERE subject_kind='user' AND subject_id=4 AND warehouse_id=1
                 AND channel='actor' AND withdrawn_at IS NULL"""
        ).fetchone()
        assert actor_binding is not None
        withdraw = {"binding_id": actor_binding[0], "version": actor_binding[1]}
        access.change(
            master, issuer=1, request_id="withdraw-internal-actor", action="withdraw",
            payload=withdraw, expected=access.preview(master, 1, "withdraw", withdraw),
        )
        denied = await rpc("tools/call", {
            "name": "internal_receive", "arguments": args,
        }, 8)
        denied_body = json.loads(denied["result"]["content"][0]["text"])
        assert denied_body.get("message") == "forbidden_actor_permission"
        assert _state(path) == settled

        withdraw_cred = {"binding_id": credential["binding_id"], "version": 1}
        access.change(
            master, issuer=1, request_id="withdraw-internal-credential", action="withdraw",
            payload=withdraw_cred,
            expected=access.preview(master, 1, "withdraw", withdraw_cred),
        )
        revoked = await client.post("/api/mcp/", json={
            "jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {},
        })
        assert revoked.status_code == 401
        assert _state(path) == settled
    assert raw not in " ".join(
        row[0] for row in master.execute("SELECT payload FROM access_changes")
    )
