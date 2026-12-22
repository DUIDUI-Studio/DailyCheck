"""按仓按渠道内部普通入库：权限、身份、换算、幂等、冲突、回滚和旧流程隔离。"""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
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
