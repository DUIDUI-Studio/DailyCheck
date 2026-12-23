"""按仓按渠道内部普通入库：权限、身份、换算、幂等、冲突、回滚和旧流程隔离。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from mcp_server.infra.errors import ForbiddenError, NotFoundError, ValidationError, WriteError
from mcp_server.protocol.tools.inbound import internal_receive_impl
from mcp_server.service import document_writes as documents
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
    "internal_receive_requests",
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
        "doc_no": "internal:WEB-1",
        "line_no": "01",
        "batch_code": "BATCH-1",
        "purpose": "内部整理入库",
        "manufacturer_lot": "",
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
        "doc_no": "internal:MCP-1",
        "line_no": "1",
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
    path = env["paths"][WH_A]
    client = env["client"]
    _login(client, 2, 1)

    before = _state(path)
    response = client.post("/internal-receive/preview", data=_form())
    assert response.status_code == 200
    assert "预览结果（未落账）" in response.get_data(as_text=True)
    assert "replayed=False" in response.get_data(as_text=True)
    assert _state(path) == before

    response = client.post("/internal-receive/submit", data=_form())
    assert response.status_code == 200
    assert "入库结果" in response.get_data(as_text=True)

    conn = _db(path)
    item = conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()
    assert item["quantity"] == 12.0
    receipt = conn.execute("SELECT * FROM internal_receive_requests").fetchone()
    assert receipt["id"] == 1
    assert receipt["item_id"] == 1
    assert receipt["requested_quantity"] == 2.0
    assert receipt["input_quantity"] == "24"
    assert receipt["factor"] == "0.08333333333333333333333333333333333"
    assert Decimal(receipt["input_quantity"]) * Decimal(receipt["factor"]) == pytest.approx(
        Decimal("2"), abs=Decimal("0.001"),
    )
    assert receipt["unit"] == "个"
    assert receipt["base_unit"] == "箱"
    assert receipt["batch_code"] == "BATCH-1"
    assert receipt["manufacturer_lot"] == "unknown"
    assert receipt["reason"] == "内部整理入库"
    assert receipt["status"] == "入库"
    assert receipt["created_by"] == 2
    assert receipt["channel"] == "web"
    assert receipt["doc_no"] == "internal:WEB-1"
    assert receipt["line_no"] == "01"
    assert receipt["movement_id"] == 1
    assert receipt["before_quantity"] == 10.0
    assert receipt["after_quantity"] == 12.0

    key = conn.execute("SELECT * FROM document_write_keys").fetchone()
    assert key["direction"] == "internal_receive"
    assert key["request_id"] == 1
    assert key["item_id"] == 1
    assert key["input_quantity"] == "24"
    assert key["factor"] == receipt["factor"]
    assert key["effective_quantity"] == "2.00"
    assert key["reason"] == "内部整理入库"

    movement = conn.execute("SELECT * FROM stock_movements").fetchone()
    assert movement["id"] == 1
    assert movement["item_id"] == 1
    assert movement["action"] == "内部普通入库"
    assert movement["delta"] == 2.0
    assert "doc=internal:WEB-1" in movement["note"]
    assert "line=01" in movement["note"]
    assert "batch=BATCH-1" in movement["note"]
    assert "lot=unknown" in movement["note"]
    assert "by=2" in movement["note"]
    assert "channel=web" in movement["note"]

    audit = conn.execute("SELECT * FROM audit_log").fetchone()
    assert audit["user_id"] == 2
    assert audit["username"] == "web_actor"
    assert audit["action"] == "internal_receive.submit"
    assert audit["target_type"] == "internal_receive_request"
    assert audit["target_id"] == 1
    detail = json.loads(audit["detail"])
    assert detail["channel"] == "web"
    assert detail["before_quantity"] == 10.0
    assert detail["after_quantity"] == 12.0
    assert detail["movement_id"] == 1
    assert not any("cost" in key or "price" in key for key in detail)

    settled = _state(path)
    preview_again = client.post("/internal-receive/preview", data=_form())
    assert preview_again.status_code == 200
    body = preview_again.get_data(as_text=True)
    assert "预览结果（未落账）" in body
    assert "replayed=True" in body
    assert "applied=False" in body
    assert _state(path) == settled
    conn.close()

    base = client.post("/internal-receive/submit", data=_form(
        doc_no="internal:WEB-2", line_no="02", quantity="3", unit="箱",
        batch_code="BATCH-2", purpose="基础单位入库", manufacturer_lot="LOT-9",
    ))
    assert base.status_code == 200
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 15.0
    second = conn.execute("SELECT * FROM internal_receive_requests WHERE id=2").fetchone()
    assert second["requested_quantity"] == 3.0
    assert second["unit"] == "箱" and second["base_unit"] == "箱"
    assert second["factor"] == "1"
    assert second["manufacturer_lot"] == "LOT-9"
    assert second["before_quantity"] == 12.0 and second["after_quantity"] == 15.0
    conn.close()


def test_cross_channel_replay_conflict_and_zero_delta(env):
    path = env["paths"][WH_A]
    client = env["client"]
    _login(client, 2, 1)
    submitted = client.post("/internal-receive/submit", data=_form(
        doc_no="internal:CROSS-1", line_no="1", quantity="2", unit="箱",
        purpose="跨端共享用途", batch_code="BC-1", manufacturer_lot="",
    ))
    assert submitted.status_code == 200

    ctx = _ctx()
    same = internal_receive_impl(_mcp_args(
        doc_no="internal:CROSS-1", line_no="1", quantity=2, unit="箱",
        batch_code="BC-1", purpose="跨端共享用途",
    ), ctx=ctx)
    assert same["replayed"] is True and same["applied"] is False
    assert same["id"] == 1 and same["movement_id"] == 1
    assert same["created_by"] == 2 and same["channel"] == "web"
    assert same["before_quantity"] == 10.0 and same["after_quantity"] == 12.0
    assert same["manufacturer_lot"] == "unknown"

    preview = internal_receive_impl(_mcp_args(
        doc_no="internal:CROSS-1", line_no="1", quantity=2, unit="箱",
        batch_code="BC-1", purpose="跨端共享用途", preview=True,
    ), ctx=ctx)
    assert preview["preview"] is True and preview["replayed"] is True
    assert preview["applied"] is False and preview["id"] == 1
    assert preview["before_quantity"] == 10.0 and preview["after_quantity"] == 12.0

    settled = _state(path)
    conflicts = [
        {"quantity": 3},
        {"item_id": 2, "unit": "件"},
        {"unit": "个", "quantity": 24},
        {"batch_code": "BC-2"},
        {"purpose": "另一个用途"},
        {"manufacturer_lot": "LOT-X"},
    ]
    for change in conflicts:
        args = _mcp_args(
            doc_no="internal:CROSS-1", line_no="1", quantity=2, unit="箱",
            batch_code="BC-1", purpose="跨端共享用途",
        )
        args.update(change)
        with pytest.raises(WriteError) as exc:
            internal_receive_impl(args, ctx=ctx)
        assert exc.value.code == "document_conflict"
    assert _state(path) == settled

    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 12.0
    assert conn.execute("SELECT COUNT(*) FROM internal_receive_requests").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM stock_movements").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1
    conn.close()


def test_warehouse_isolation_and_authorization_scope_denials(env):
    ctx_both = _ctx(warehouses=(WH_A, WH_ISO))
    first = internal_receive_impl(_mcp_args(
        doc_no="internal:ISO-1", line_no="1", quantity=24,
    ), ctx=ctx_both)
    second = internal_receive_impl(_mcp_args(
        warehouse_code=WH_ISO, doc_no="internal:ISO-1", line_no="1", quantity=24,
    ), ctx=ctx_both)
    assert first["applied"] is True and second["applied"] is True
    assert first["id"] == second["id"] == 1
    for code in (WH_A, WH_ISO):
        conn = _db(env["paths"][code])
        assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 12.0
        assert conn.execute("SELECT COUNT(*) FROM internal_receive_requests").fetchone()[0] == 1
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
    managed_ok = internal_receive_impl(_mcp_args(
        doc_no="internal:MANAGED-1", line_no="1", preview=True,
    ), ctx=_ctx(permission_codes=frozenset({"stock.internal_receive"}), managed=True, writes=()))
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

    with pytest.raises(ForbiddenError) as exc:
        internal_receive_impl(_mcp_args(actor_id=4), ctx=_ctx())
    assert exc.value.message == "forbidden_operator"
    with pytest.raises(ValidationError) as exc:
        internal_receive_impl(_mcp_args(unit_cost=1), ctx=_ctx())
    assert exc.value.message == "unknown_field"
    with pytest.raises(ValidationError) as exc:
        internal_receive_impl(_mcp_args(extra="x"), ctx=_ctx())
    assert exc.value.message == "unknown_field"

    client = env["client"]
    _login(client, 2, 1)
    before = _state(env["paths"][WH_A])
    for payload in (
        _form(actor_id="2"),
        _form(price="1"),
        _form(warehouse_code=WH_B),
        _form(extra_field="x"),
    ):
        rejected = client.post("/internal-receive/submit", data=payload)
        assert rejected.status_code in (400, 403)
    assert _state(env["paths"][WH_A]) == before

    service_master = _db(env["master_path"])
    with pytest.raises(ForbiddenError):
        internal_service.receive_internal_for_web(
            service_master, warehouse_code=WH_B, actor_id=2, item_id=1, quantity=2,
            unit="箱", doc_no="internal:X", line_no="1", batch_code="B", purpose="P",
            preview=True, base_dir=env["paths"][WH_A].parents[0], db_dir=env["paths"][WH_A].parents[1],
        )
    with pytest.raises(ForbiddenError):
        internal_service.receive_internal_for_web(
            service_master, warehouse_code=WH_OTHER, actor_id=2, item_id=1, quantity=2,
            unit="箱", doc_no="internal:X", line_no="1", batch_code="B", purpose="P",
            preview=True, base_dir=env["paths"][WH_A].parents[0], db_dir=env["paths"][WH_A].parents[1],
        )
    service_master.close()

    _login(client, 5, 1)
    assert client.get("/internal-receive").status_code == 403
    assert client.post("/internal-receive/submit", data=_form()).status_code == 403
    _login(client, 1, 1)
    assert client.get("/internal-receive").status_code == 403
    assert client.post("/internal-receive/submit", data=_form()).status_code == 403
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
        (_form(doc_no=None), 400),
        (_form(doc_no=""), 400),
        (_form(line_no=None), 400),
        (_form(line_no=""), 400),
        (_form(batch_code=None), 400),
        (_form(batch_code=""), 400),
        (_form(purpose=None), 400),
        (_form(purpose=""), 400),
        (_form(unit=None), 400),
    ]
    for data, status in invalid_cases:
        response = client.post("/internal-receive/submit", data=data)
        assert response.status_code == status, (data, response.get_data(as_text=True))
    assert _state(path) == before

    ctx = _ctx()
    for args, error in (
        (_mcp_args(item_id=3), ValidationError),
        (_mcp_args(item_id=999), NotFoundError),
        (_mcp_args(quantity=0), ValidationError),
        (_mcp_args(unit="托"), ValidationError),
        (_mcp_args(unit=12), ValidationError),
        (_mcp_args(doc_no=""), ValidationError),
        (_mcp_args(line_no=""), ValidationError),
        (_mcp_args(batch_code=""), ValidationError),
        (_mcp_args(purpose=""), ValidationError),
        (_mcp_args(manufacturer_lot=123), ValidationError),
        (_mcp_args(preview="true"), ValidationError),
    ):
        with pytest.raises(error):
            internal_receive_impl(args, ctx=ctx)
    assert _state(path) == before


def test_concurrent_cross_channel_replay_is_single_increment(env):
    path = env["paths"][WH_A]
    args = _mcp_args(doc_no="internal:CONC-1", line_no="1", quantity=2, unit="箱")
    barrier = threading.Barrier(4)

    def call():
        barrier.wait()
        return internal_receive_impl(dict(args), ctx=_ctx())

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: call(), range(4)))
    assert sum(1 for row in results if row["applied"]) == 1
    assert sum(1 for row in results if row["replayed"]) == 3
    assert {row["id"] for row in results} == {1}
    assert {row["movement_id"] for row in results} == {1}
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 12.0
    for table in ("internal_receive_requests", "document_write_keys", "stock_movements"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='internal_receive.submit'"
    ).fetchone()[0] == 1
    conn.close()


def test_integrity_race_reconciles_and_busy_is_retry_safe(env, monkeypatch):
    path = env["paths"][WH_A]
    args = _mcp_args(doc_no="internal:RACE-1", line_no="1", quantity=2, unit="箱")
    first = internal_receive_impl(dict(args), ctx=_ctx())
    assert first["applied"] is True

    real_journal = documents.journal
    calls = {"count": 0}

    def race_journal(conn, direction, payload):
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_journal(conn, direction, payload)

    monkeypatch.setattr(documents, "journal", race_journal)
    raced = internal_receive_impl(dict(args), ctx=_ctx())
    assert raced["replayed"] is True and raced["applied"] is False
    assert raced["id"] == first["id"]
    assert calls["count"] == 2

    settled = _state(path)

    def locked_journal(conn, direction, payload):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(documents, "journal", locked_journal)
    with pytest.raises(WriteError) as exc:
        internal_receive_impl(_mcp_args(doc_no="internal:LOCKED", line_no="1"), ctx=_ctx())
    assert exc.value.code == "database_busy"
    assert exc.value.http_status == 503
    assert exc.value.details["retry_safe"] is True
    assert _state(path) == settled


def test_transaction_failure_rolls_back_all_rows_and_no_auto_backfill(env, monkeypatch):
    path = env["paths"][WH_A]
    before = _state(path)
    real_writer = internal_service._create_internal

    def fail_after_write(conn, *args, **kwargs):
        real_writer(conn, *args, **kwargs)
        raise RuntimeError("injected transaction failure")

    monkeypatch.setattr(internal_service, "_create_internal", fail_after_write)
    with pytest.raises(RuntimeError):
        internal_receive_impl(_mcp_args(doc_no="internal:ROLLBACK-1", line_no="1"), ctx=_ctx())
    assert _state(path) == before

    monkeypatch.setattr(internal_service, "_create_internal", real_writer)
    applied = internal_receive_impl(
        _mcp_args(doc_no="internal:ROLLBACK-1", line_no="1"), ctx=_ctx(),
    )
    assert applied["applied"] is True and applied["replayed"] is False
    assert applied["id"] == 1 and applied["movement_id"] == 1


def test_old_generic_restock_key_isolation_status_delete_and_history(env):
    path = env["paths"][WH_A]
    client = env["client"]
    _login(client, 2, 1)
    assert client.post("/internal-receive/submit", data=_form(
        doc_no="internal:OLD-1", line_no="1", quantity="2", unit="箱",
    )).status_code == 200

    admin = env["app"].test_client()
    _login(admin, 1, 1)
    assert admin.post("/restock/1/status", data={"status": "提交"}).status_code == 302
    assert admin.post("/restock/1/delete").status_code == 302
    after_old_routes = _state(path)
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 12.0
    assert conn.execute(
        "SELECT status FROM internal_receive_requests WHERE id=1"
    ).fetchone()[0] == "入库"
    conn.close()

    legacy_ctx = _ctx(actor=None)
    legacy = create_restock(
        1, 1.5, WH_A, legacy_ctx, "旧接口同键", doc_no="internal:OLD-2", line_no="1",
    )
    assert legacy["applied"] is True
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 13.5
    assert conn.execute(
        "SELECT COUNT(*) FROM document_write_keys WHERE direction='restock'"
    ).fetchone()[0] == 1
    conn.close()

    same_internal_key = internal_receive_impl(_mcp_args(
        doc_no="internal:OLD-2", line_no="1", quantity=1, unit="箱", purpose="内部独立键",
    ), ctx=_ctx())
    assert same_internal_key["applied"] is True
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 14.5
    assert conn.execute(
        "SELECT COUNT(*) FROM document_write_keys WHERE direction='internal_receive'"
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM document_write_keys WHERE direction='restock'"
    ).fetchone()[0] == 1
    conn.close()

    assert admin.post("/restock/1/delete").status_code == 302
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 13.0
    assert conn.execute("SELECT COUNT(*) FROM restock_requests").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM internal_receive_requests"
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM document_write_keys WHERE direction='internal_receive'"
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM stock_movements WHERE action='内部普通入库'"
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='internal_receive.submit'"
    ).fetchone()[0] == 2
    conn.close()
    settled = _state(path)
    replay = internal_receive_impl(_mcp_args(
        doc_no="internal:OLD-1", line_no="1", quantity=2, unit="箱",
        batch_code="BATCH-1", purpose="内部整理入库",
    ), ctx=_ctx())
    assert replay["replayed"] is True and replay["id"] == 1
    assert _state(path) == settled
    assert after_old_routes["internal_receive_requests"][0] == settled["internal_receive_requests"][0]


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
    assert 'action="/internal-receive/submit"' in body or "/internal-receive" in body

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
    assert client.post(
        "/internal-receive/preview", data=_form(doc_no="internal:NOAUTH"),
    ).status_code == 403
    assert client.post(
        "/internal-receive/submit", data=_form(doc_no="internal:NOAUTH"),
    ).status_code == 403

    _login(client, 1, 1)
    assert client.get("/internal-receive").status_code == 403
    for route in ("/dashboard", "/land"):
        html = client.get(route).get_data(as_text=True)
        assert 'href="/internal-receive"' not in html, route
        assert "内部普通入库" not in html
    assert client.post(
        "/internal-receive/submit", data=_form(doc_no="internal:ADMIN-NO"),
    ).status_code == 403


def test_replay_uses_original_snapshot_when_item_inactive_or_conversion_changes(env):
    path = env["paths"][WH_A]
    client = env["client"]
    _login(client, 2, 1)
    form = _form(
        doc_no="internal:REPLAY-1", line_no="1", quantity="24", unit="个",
        batch_code="BATCH-R1", purpose="重放原始快照",
    )
    submitted = client.post("/internal-receive/submit", data=form)
    assert submitted.status_code == 200
    conn = _db(path)
    receipt = conn.execute("SELECT * FROM internal_receive_requests").fetchone()
    original_factor = receipt["factor"]
    assert original_factor == "0.08333333333333333333333333333333333"
    conn.execute("UPDATE items SET is_active=0 WHERE id=1")
    conn.commit()
    conn.close()

    settled = _state(path)
    args = _mcp_args(
        doc_no="internal:REPLAY-1", line_no="1", quantity=24, unit="个",
        batch_code="BATCH-R1", purpose="重放原始快照",
    )

    for route in ("/internal-receive/preview", "/internal-receive/submit"):
        response = client.post(route, data=form)
        assert response.status_code == 200, route
        body = response.get_data(as_text=True)
        assert "replayed=True" in body
        assert "applied=False" in body
        assert _state(path) == settled

    replay = internal_receive_impl(dict(args), ctx=_ctx())
    assert replay["replayed"] is True and replay["applied"] is False
    assert replay["id"] == 1 and replay["movement_id"] == 1
    assert replay["factor"] == pytest.approx(float(original_factor))
    assert replay["before_quantity"] == 10.0 and replay["after_quantity"] == 12.0
    assert replay["manufacturer_lot"] == "unknown"
    assert _state(path) == settled

    preview = internal_receive_impl({**args, "preview": True}, ctx=_ctx())
    assert preview["preview"] is True and preview["replayed"] is True
    assert preview["applied"] is False and preview["id"] == 1
    assert _state(path) == settled

    conflict_args = {**args, "quantity": 12}
    with pytest.raises(WriteError) as exc:
        internal_receive_impl(conflict_args, ctx=_ctx())
    assert exc.value.code == "document_conflict"
    with pytest.raises(WriteError) as exc:
        internal_receive_impl({**conflict_args, "preview": True}, ctx=_ctx())
    assert exc.value.code == "document_conflict"
    for route in ("/internal-receive/preview", "/internal-receive/submit"):
        response = client.post(route, data={**form, "quantity": "12"})
        assert response.status_code == 409
    assert _state(path) == settled

    for ctx, message in (
        (_ctx(actor=5), "forbidden_actor_permission"),
        (_ctx(actor=1), "forbidden_admin_actor"),
        (_ctx(warehouses=(WH_ISO,)), "forbidden_warehouse"),
    ):
        with pytest.raises(ForbiddenError) as exc:
            internal_receive_impl(dict(args), ctx=ctx)
        assert exc.value.message == message
        with pytest.raises(ForbiddenError) as exc:
            internal_receive_impl({**args, "preview": True}, ctx=ctx)
        assert exc.value.message == message
    assert _state(path) == settled

    new_key = {**args, "doc_no": "internal:REPLAY-INACTIVE-NEW"}
    with pytest.raises(ValidationError) as exc:
        internal_receive_impl(new_key, ctx=_ctx())
    assert exc.value.message == "item_inactive"
    with pytest.raises(ValidationError) as exc:
        internal_receive_impl({**new_key, "preview": True}, ctx=_ctx())
    assert exc.value.message == "item_inactive"
    response = client.post("/internal-receive/preview", data={**form, "doc_no": "internal:REPLAY-INACTIVE-NEW"})
    assert response.status_code == 400
    assert _state(path) == settled

    conn = _db(path)
    conn.execute("UPDATE items SET is_active=1, aux_rate=24 WHERE id=1")
    conn.commit()
    conn.close()
    repriced_settled = _state(path)
    replay_rate = internal_receive_impl(dict(args), ctx=_ctx())
    assert replay_rate["replayed"] is True and replay_rate["id"] == 1
    assert replay_rate["factor"] == pytest.approx(float(original_factor))
    assert replay_rate["after_quantity"] == 12.0
    assert _state(path) == repriced_settled

    rate_form = {
        **form, "doc_no": "internal:REPLAY-RATE-NEW", "line_no": "1",
    }
    assert client.post("/internal-receive/submit", data=rate_form).status_code == 200
    conn = _db(path)
    assert conn.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 13.0
    rate_receipt = conn.execute(
        "SELECT * FROM internal_receive_requests ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert rate_receipt["doc_no"] == "internal:REPLAY-RATE-NEW"
    with localcontext() as context:
        context.prec = 34
        assert Decimal(rate_receipt["factor"]) == Decimal(1) / Decimal(24)
    assert rate_receipt["after_quantity"] == 13.0
    conn.execute("UPDATE items SET aux_unit='袋' WHERE id=1")
    conn.commit()
    conn.close()

    unit_changed_settled = _state(path)
    replay_unit = internal_receive_impl(dict(args), ctx=_ctx())
    assert replay_unit["replayed"] is True and replay_unit["id"] == 1
    assert replay_unit["factor"] == pytest.approx(float(original_factor))
    assert replay_unit["after_quantity"] == 12.0
    assert _state(path) == unit_changed_settled

    bad_unit = _mcp_args(
        doc_no="internal:REPLAY-BAD-UNIT", line_no="1", quantity=24, unit="个",
        batch_code="BATCH-R1", purpose="新单严查当前单位",
    )
    with pytest.raises(ValidationError) as exc:
        internal_receive_impl(bad_unit, ctx=_ctx())
    assert exc.value.message == "invalid_unit"
    response = client.post(
        "/internal-receive/submit",
        data={**form, "doc_no": "internal:REPLAY-BAD-UNIT"},
    )
    assert response.status_code == 400
    assert _state(path) == unit_changed_settled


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
        "doc_no": "internal:TOKEN-1", "line_no": "1", "batch_code": "BATCH-T1",
        "purpose": "受管凭证内部入库",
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
        assert preview_body["applied"] is False and preview_body["replayed"] is False
        assert _state(path) == initial

        submitted = await rpc("tools/call", {
            "name": "internal_receive", "arguments": args,
        }, 3)
        body = json.loads(submitted["result"]["content"][0]["text"])
        assert body["applied"] is True and body["replayed"] is False
        assert body["id"] == 1 and body["movement_id"] == 1
        assert body["channel"] == "mcp" and body["created_by"] == 4
        assert body["before_quantity"] == 10.0 and body["after_quantity"] == 12.0
        settled = _state(path)
        assert settled != initial

        for i, extra in enumerate(({}, {"preview": True}), start=4):
            replay = await rpc("tools/call", {
                "name": "internal_receive", "arguments": {**args, **extra},
            }, i)
            replay_body = json.loads(replay["result"]["content"][0]["text"])
            assert replay_body["replayed"] is True and replay_body["applied"] is False
            assert replay_body["id"] == 1 and replay_body["movement_id"] == 1
            assert replay_body["after_quantity"] == 12.0
            assert _state(path) == settled

        conflict = await rpc("tools/call", {
            "name": "internal_receive", "arguments": {**args, "quantity": 12},
        }, 6)
        conflict_body = json.loads(conflict["result"]["content"][0]["text"])
        assert conflict_body.get("error") == "document_conflict"
        assert _state(path) == settled

        spoof = await rpc("tools/call", {
            "name": "internal_receive", "arguments": {**args, "actor_id": 2},
        }, 7)
        spoof_body = json.loads(spoof["result"]["content"][0]["text"])
        assert spoof_body.get("message") == "forbidden_operator"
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


def test_warehouse_v9_v10_roundtrip_preserves_dedup_facts_and_replay(env):
    from db import warehouse_migrate as runner

    path = env["paths"][WH_A]
    args = _mcp_args(
        doc_no="internal:MIGRATE-1", line_no="1", quantity=2, unit="箱",
        batch_code="BATCH-MIG", purpose="迁移保留去重事实",
    )
    first = internal_receive_impl(dict(args), ctx=_ctx())
    assert first["applied"] is True and first["id"] == 1
    facts = _state(path)

    def version():
        conn = _db(path)
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()

    assert version() == 10
    runner.downgrade(path, 9)
    assert version() == 9
    assert _state(path) == facts
    conn = _db(path)
    assert conn.execute("SELECT * FROM internal_receive_requests").fetchone()["id"] == 1
    assert conn.execute(
        "SELECT direction FROM document_write_keys"
    ).fetchone()[0] == "internal_receive"
    conn.close()
    replay_v9 = internal_receive_impl(dict(args), ctx=_ctx())
    assert replay_v9["replayed"] is True and replay_v9["after_quantity"] == 12.0
    assert _state(path) == facts

    runner.upgrade(path)
    assert version() == 10
    assert _state(path) == facts
    replay_v10 = internal_receive_impl(dict(args), ctx=_ctx())
    assert replay_v10["replayed"] is True and replay_v10["id"] == 1
    assert _state(path) == facts

    runner.downgrade(path, 9)
    assert version() == 9
    assert _state(path) == facts
    runner.upgrade(path)
    assert version() == 10
    assert _state(path) == facts
    replay_final = internal_receive_impl(dict(args), ctx=_ctx())
    assert replay_final["replayed"] is True and replay_final["applied"] is False
    assert replay_final["movement_id"] == 1 and replay_final["after_quantity"] == 12.0
    assert _state(path) == facts

    with pytest.raises(WriteError) as exc:
        internal_receive_impl({**args, "batch_code": "BATCH-OTHER"}, ctx=_ctx())
    assert exc.value.code == "document_conflict"
    assert _state(path) == facts
    assert first["factor"] == replay_final["factor"] == 1
