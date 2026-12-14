"""Gene 订单写工具合成矩阵（隔离环境，无生产副作用）。

覆盖：token↔非管理员 bound_actor 绑定、审核/发货/调货创建的仓 ACL、
无绑定/不一致/缺权拒绝、状态限制、只读/未限定仓写拒绝、发货 op_no 幂等、
状态历史与 shipped_by 审计。MCP 发货只认 order.ship（无 staff 阶梯兜底）。
变更申请成功路径依赖报价快照，本文件只钉路径/仓拒绝与工具登记；
正式接受不在本授权范围。
"""
from __future__ import annotations

import sqlite3

import pytest

from blueprints import store_ordering_pure as sop
from db import init_master_db, init_warehouse_db
from mcp_server.infra.errors import ForbiddenError, NotFoundError, WriteError
from mcp_server.protocol.tools.store_order import (
    store_order_create_impl,
    store_order_review_impl,
    store_order_ship_impl,
)
from mcp_server.service.auth import AuthContext, set_current_auth
from permissions_manifest import BUILTIN_PACKAGE_SIZES, ROLE_PACKAGES

TS = "2026-11-30 12:00:00"
DC = "dc_test"
STORE = "store_test"
OTHER = "other_dc"


@pytest.fixture
def write_env(tmp_path, monkeypatch):
    import config as config_module
    import db as db_module
    import mcp_server.data.unit_of_work as uow

    master_path = tmp_path / "master.db"
    wh_dir = tmp_path / "warehouses"
    wh_dir.mkdir()
    dc_path = wh_dir / "dc_test.db"
    store_path = wh_dir / "store_test.db"
    other_path = wh_dir / "other_dc.db"

    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(uow, "MASTER_DB", str(master_path))
    monkeypatch.setattr(config_module, "ORDER_CHANGES_ENABLED", True)
    monkeypatch.setattr(sop, "multi_warehouse_enabled", lambda: False)

    init_master_db()
    for path in (dc_path, store_path, other_path):
        init_warehouse_db(path)

    m = sqlite3.connect(str(master_path))
    m.row_factory = sqlite3.Row
    for uid, name, admin in (
        (1, "admin", 1),
        (2, "store_staff", 0),
        (6, "gene_ops", 0),
        (7, "outsider", 0),
    ):
        m.execute(
            "INSERT INTO users (id, username, password_hash, is_admin, is_active, tenant_id, created_at) "
            "VALUES (?, ?, 'x', ?, 1, 1, ?)",
            (uid, name, admin, TS),
        )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (1, ?, 'DC', ?, 'distribution_center', 1, ?)",
        (DC, str(dc_path), TS),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (2, ?, 'Store', ?, 'storefront', 1, ?)",
        (STORE, str(store_path), TS),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (3, ?, 'OtherDC', ?, 'distribution_center', 1, ?)",
        (OTHER, str(other_path), TS),
    )
    # Gene uses order_ops on DC + store; outsider has no binding; staff on DC only.
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (6, 1, 'order_ops')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (6, 2, 'order_ops')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (2, 1, 'staff')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (2, 2, 'staff')")
    m.execute(
        "INSERT INTO canonical_categories (code, name, description, created_at, updated_at) "
        "VALUES ('PACKAGING', '包材', '', ?, ?)",
        (TS, TS),
    )
    m.execute(
        """INSERT INTO canonical_items
           (id, canonical_sku, name, category_code, unit, gram_per_unit, aux_unit, aux_rate,
            status, created_from, created_at, updated_at)
           VALUES (101, 'IC-000101', '测试包材A', 'PACKAGING', '件', 0, NULL, 0, 'active', 'rd_manual', ?, ?)""",
        (TS, TS),
    )
    m.commit()

    for path, sku, qty, cid in (
        (dc_path, "DC-A", 100.0, 101),
        (other_path, "OT-A", 100.0, 101),
        (store_path, "ST-A", 0.0, 101),
    ):
        wh = sqlite3.connect(str(path))
        cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
        wh.execute(
            "INSERT INTO items (sku, name, category_id, quantity, unit, canonical_id, is_orderable, updated_at) "
            "VALUES (?, '测试包材A', ?, ?, '件', ?, 1, ?)",
            (sku, cat, qty, cid, TS),
        )
        wh.commit()
        wh.close()

    m.execute(
        """INSERT INTO store_orders
           (id, order_no, store_warehouse_code, dc_warehouse_code, flow_type, status,
            requested_by, created_at, updated_at)
           VALUES (1, 'SO-1', ?, ?, 'store_order', 'pending', 2, ?, ?)""",
        (STORE, DC, TS, TS),
    )
    m.execute(
        """INSERT INTO store_order_items
           (id, order_id, canonical_id, quantity, unit, source_warehouse_code,
            dc_item_id, shipped_quantity, fulfilled_quantity, status, created_at)
           VALUES (11, 1, 101, 4.0, '件', ?, 1, 0, 0, 'pending', ?)""",
        (DC, TS),
    )
    m.execute(
        """INSERT INTO store_orders
           (id, order_no, store_warehouse_code, dc_warehouse_code, flow_type, status,
            requested_by, created_at, updated_at)
           VALUES (2, 'SO-2', ?, ?, 'store_order', 'approved', 2, ?, ?)""",
        (STORE, DC, TS, TS),
    )
    m.execute(
        """INSERT INTO store_order_items
           (id, order_id, canonical_id, quantity, unit, source_warehouse_code,
            dc_item_id, shipped_quantity, fulfilled_quantity, status, created_at)
           VALUES (21, 2, 101, 3.0, '件', ?, 1, 0, 0, 'pending', ?)""",
        (DC, TS),
    )
    m.commit()

    yield {"master": m, "master_path": master_path, "dc_path": dc_path}
    m.close()
    set_current_auth(None)


def _write_ctx(warehouses, *, writes=None, reads=None, bound_actor_id=6):
    return AuthContext(
        token_id=99,
        allowed_read_paths=list(reads or ["/api/v1/store-orders", "/api/v1/store-orders/*"]),
        allowed_write_paths=list(writes or [
            "/api/v1/store-orders",
            "/api/v1/store-orders/*",
        ]),
        allowed_warehouses=warehouses,
        read_only=False,
        bound_actor_id=bound_actor_id,
    )


def test_order_ops_package_has_no_stock_or_canonical_writes():
    perms = ROLE_PACKAGES["order_ops"]
    assert perms == frozenset({
        "order.create", "order.approve", "order.ship", "transfer.create",
    })
    assert BUILTIN_PACKAGE_SIZES["order_ops"] == 4
    assert "order.receive" not in perms
    assert "stock.restock" not in perms
    assert "stock.purchase_receive" not in perms
    assert not (perms & {
        "stock.adjust", "stock.outbound", "item.edit",
        "item.create", "admin.user.manage", "admin.canonical.manage",
    })


def test_bound_actor_required_and_mismatch_rejected(write_env):
    # Unbound write token rejected
    set_current_auth(_write_ctx([STORE, DC], bound_actor_id=None))
    with pytest.raises(ForbiddenError):
        store_order_review_impl({
            "order_id": 1, "decision": "approved", "actor_id": 6, "note": "x",
        })

    # Bound gene, but caller presents another id → mismatch
    set_current_auth(_write_ctx([STORE, DC], bound_actor_id=6))
    with pytest.raises(ForbiddenError):
        store_order_review_impl({
            "order_id": 1, "decision": "approved", "actor_id": 7, "note": "spoof",
        })

    # Admin cannot be the bound write operator
    set_current_auth(_write_ctx([STORE, DC], bound_actor_id=1))
    with pytest.raises(ForbiddenError):
        store_order_review_impl({
            "order_id": 1, "decision": "approved", "actor_id": 1, "note": "admin",
        })


def test_review_matrix(write_env):
    set_current_auth(_write_ctx([STORE, DC], bound_actor_id=6))
    # Bound outsider (no warehouse perms) rejected on permission
    set_current_auth(_write_ctx([STORE, DC], bound_actor_id=7))
    with pytest.raises(ForbiddenError):
        store_order_review_impl({
            "order_id": 1, "decision": "approved", "actor_id": 7, "note": "outsider",
        })

    set_current_auth(_write_ctx([STORE, DC], bound_actor_id=6))
    ok = store_order_review_impl({
        "order_id": 1, "decision": "approved", "actor_id": 6, "note": "gene-ok",
    })
    assert ok["applied"] is True
    assert ok["order"]["status"] == "approved"
    hist = write_env["master"].execute(
        "SELECT to_status, actor_id FROM store_order_status_history WHERE order_id=1 "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert hist["to_status"] == "approved" and hist["actor_id"] == 6

    # Omit actor_id → uses bound subject
    write_env["master"].execute(
        "UPDATE store_orders SET status='pending', approved_by=NULL, approved_at=NULL WHERE id=1"
    )
    write_env["master"].commit()
    ok2 = store_order_review_impl({
        "order_id": 1, "decision": "approved", "note": "bound-default",
    })
    assert ok2["applied"] is True
    hist2 = write_env["master"].execute(
        "SELECT actor_id FROM store_order_status_history WHERE order_id=1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert hist2["actor_id"] == 6

    # Wrong status
    with pytest.raises(WriteError):
        store_order_review_impl({"order_id": 1, "decision": "approved", "actor_id": 6})

    # Missing participant warehouse on token
    set_current_auth(_write_ctx([STORE], bound_actor_id=6))
    write_env["master"].execute(
        "UPDATE store_orders SET status='pending', approved_by=NULL, approved_at=NULL WHERE id=1"
    )
    write_env["master"].commit()
    with pytest.raises(ForbiddenError):
        store_order_review_impl({"order_id": 1, "decision": "approved", "actor_id": 6})

    # Other warehouse only → not found (no existence leak)
    set_current_auth(_write_ctx([OTHER], bound_actor_id=6))
    with pytest.raises(NotFoundError):
        store_order_review_impl({"order_id": 1, "decision": "approved", "actor_id": 6})

    # No write path
    set_current_auth(_write_ctx([STORE, DC], writes=["/api/v1/outbound"], bound_actor_id=6))
    with pytest.raises(ForbiddenError):
        store_order_review_impl({"order_id": 1, "decision": "approved", "actor_id": 6})

    # Read-only token rejected
    set_current_auth(AuthContext(
        token_id=2, allowed_read_paths=["/api/v1/store-orders"],
        allowed_write_paths=["/api/v1/store-orders/*"],
        allowed_warehouses=[STORE, DC], read_only=True, bound_actor_id=6,
    ))
    with pytest.raises(ForbiddenError):
        store_order_review_impl({"order_id": 1, "decision": "approved", "actor_id": 6})


def test_ship_matrix(write_env):
    set_current_auth(_write_ctx([STORE, DC], bound_actor_id=6))
    first = store_order_ship_impl({
        "order_id": 2,
        "actor_id": 6,
        "operator_warehouse_code": DC,
        "op_no": "ship-key-1",
        "line_qty": {"21": 3},
    })
    assert first["applied"] is True and first["replayed"] is False
    assert first["order"]["status"] == "shipped"
    assert write_env["master"].execute(
        "SELECT shipped_by FROM store_orders WHERE id=2"
    ).fetchone()["shipped_by"] == 6

    replay = store_order_ship_impl({
        "order_id": 2,
        "actor_id": 6,
        "operator_warehouse_code": DC,
        "op_no": "ship-key-1",
        "line_qty": {"21": 3},
    })
    assert replay["replayed"] is True and replay["applied"] is False

    # Operator warehouse outside token scope
    with pytest.raises(ForbiddenError):
        store_order_ship_impl({
            "order_id": 2,
            "actor_id": 6,
            "operator_warehouse_code": OTHER,
            "op_no": "ship-key-2",
            "line_qty": {"21": 1},
        })

    # Operator warehouse in token but actor lacks ship right there
    set_current_auth(_write_ctx([STORE, DC, OTHER], bound_actor_id=6))
    write_env["master"].execute(
        "UPDATE store_orders SET status='approved', shipped_at=NULL, shipped_by=NULL WHERE id=2"
    )
    write_env["master"].execute(
        "UPDATE store_order_items SET shipped_quantity=0, status='pending' WHERE id=21"
    )
    write_env["master"].commit()
    with pytest.raises(ForbiddenError):
        store_order_ship_impl({
            "order_id": 2,
            "actor_id": 6,
            "operator_warehouse_code": OTHER,
            "op_no": "ship-key-3",
            "line_qty": {"21": 1},
        })

    # Bind actor to OTHER as order_ops, still blocked: lines belong to DC
    write_env["master"].execute(
        "INSERT OR IGNORE INTO warehouse_users (user_id, warehouse_id, role) VALUES (6, 3, 'order_ops')"
    )
    write_env["master"].commit()
    with pytest.raises(WriteError):
        store_order_ship_impl({
            "order_id": 2,
            "actor_id": 6,
            "operator_warehouse_code": OTHER,
            "op_no": "ship-key-4",
            "line_qty": {"21": 1},
        })

    # MCP does not accept Web staff ladder without order.ship
    set_current_auth(_write_ctx([STORE, DC], bound_actor_id=2))
    write_env["master"].execute(
        "UPDATE store_orders SET status='approved', shipped_at=NULL, shipped_by=NULL WHERE id=2"
    )
    write_env["master"].execute(
        "UPDATE store_order_items SET shipped_quantity=0, status='pending' WHERE id=21"
    )
    write_env["master"].commit()
    with pytest.raises(ForbiddenError):
        store_order_ship_impl({
            "order_id": 2,
            "actor_id": 2,
            "operator_warehouse_code": DC,
            "op_no": "ship-key-staff",
            "line_qty": {"21": 1},
        })


def test_create_matrix(write_env):
    set_current_auth(_write_ctx([STORE, DC, OTHER], bound_actor_id=7))
    # Bound outsider without transfer.create
    with pytest.raises(ForbiddenError):
        store_order_create_impl({
            "flow_type": "dc_transfer",
            "actor_id": 7,
            "from_warehouse_code": DC,
            "to_warehouse_code": STORE,
            "items": [{"canonical_id": 101, "quantity": 1}],
        })

    set_current_auth(_write_ctx([STORE, DC, OTHER], bound_actor_id=6))
    transfer = store_order_create_impl({
        "flow_type": "dc_transfer",
        "actor_id": 6,
        "from_warehouse_code": DC,
        "to_warehouse_code": STORE,
        "items": [{"canonical_id": 101, "quantity": 2}],
        "note": "gene-transfer",
    })
    assert transfer["applied"] is True
    assert transfer["order"]["flow_type"] == "dc_transfer"
    assert transfer["order"]["status"] == "approved"
    assert transfer["order"]["requested_by"] == 6

    # Foreign warehouse blocked
    set_current_auth(_write_ctx([STORE], bound_actor_id=6))
    with pytest.raises(ForbiddenError):
        store_order_create_impl({
            "flow_type": "dc_transfer",
            "actor_id": 6,
            "from_warehouse_code": DC,
            "to_warehouse_code": STORE,
            "items": [{"canonical_id": 101, "quantity": 1}],
        })

    # Unscoped write rejected
    set_current_auth(AuthContext(
        token_id=1, allowed_read_paths=["*"], allowed_write_paths=["*"],
        allowed_warehouses=None, read_only=False, bound_actor_id=6,
    ))
    with pytest.raises(ForbiddenError):
        store_order_create_impl({
            "flow_type": "dc_transfer",
            "actor_id": 6,
            "from_warehouse_code": DC,
            "to_warehouse_code": STORE,
            "items": [{"canonical_id": 101, "quantity": 1}],
        })


def test_change_submit_matrix(write_env):
    """变更申请依赖 Web 联合审批权；此处先保证路径/仓拒绝与工具登记可达。"""
    from mcp_server.protocol.tools import get_tools

    names = {t.name for t in get_tools()}
    assert {
        "store_order_review", "store_order_ship",
        "store_order_create", "store_order_change_submit",
    } <= names

    set_current_auth(_write_ctx([STORE], bound_actor_id=6))
    with pytest.raises(ForbiddenError):
        from mcp_server.protocol.tools.store_order import store_order_change_submit_impl
        store_order_change_submit_impl({
            "order_id": 1,
            "actor_id": 6,
            "current_warehouse_code": DC,
            "request_key": "chg-1",
            "intent": {"reason": "x", "base_change_revision": 0, "lines": []},
        })


def test_credential_codes_and_resolved_order_scope_before_cart_mutation(write_env, monkeypatch):
    from dataclasses import replace

    transfer = {
        "flow_type": "dc_transfer", "actor_id": 6, "from_warehouse_code": DC,
        "to_warehouse_code": STORE, "items": [{"canonical_id": 101, "quantity": 1}],
    }
    order = {
        "flow_type": "store_order", "actor_id": 6, "store_warehouse_code": STORE,
        "items": [{"canonical_id": 101, "quantity": 1}],
    }
    order_ctx = replace(_write_ctx([STORE, DC]), permission_codes=frozenset({"order.create"}))
    transfer_ctx = replace(order_ctx, permission_codes=frozenset({"transfer.create"}))
    for args, ctx in ((transfer, order_ctx), (order, transfer_ctx)):
        with pytest.raises(ForbiddenError, match="forbidden_permission"):
            store_order_create_impl(args, ctx=ctx)
    monkeypatch.setattr(sop, "multi_warehouse_enabled", lambda: True)
    with write_env["master"] as conn:
        conn.execute(
            """INSERT INTO item_routing (tenant_id,canonical_id,fulfillment_warehouse_code,updated_at)
               VALUES (1,101,?,?)""", (DC, TS),
        )
    before = write_env["master"].execute("SELECT count(*) FROM store_order_carts").fetchone()[0]
    with pytest.raises(ForbiddenError, match="forbidden_warehouse"):
        store_order_create_impl(order, ctx=replace(order_ctx, allowed_warehouses=[STORE]))
    after = write_env["master"].execute("SELECT count(*) FROM store_order_carts").fetchone()[0]
    assert before == after
    created = store_order_create_impl(order, ctx=order_ctx)
    assert created["applied"] and created["order"]["flow_type"] == "store_order"
    assert {item["source_warehouse_code"] for item in created["items"]} == {DC}
