"""Gene 采购到货与调拨收货 MCP 写矩阵（隔离合成库，无生产副作用）。"""
from __future__ import annotations

import asyncio
import sqlite3

import pytest

from blueprints import store_ordering_pure as sop
from db import init_master_db, init_warehouse_db
from mcp_server.infra.errors import ForbiddenError, NotFoundError, WriteError
from mcp_server.protocol.tools.inbound import purchase_receive_impl
from mcp_server.protocol.tools.store_order import (
    store_order_receive_impl,
    store_order_ship_impl,
)
from mcp_server.service.auth import AuthContext, set_current_auth
from permissions_manifest import BUILTIN_PACKAGE_SIZES, ROLE_PACKAGES

TS = "2026-12-01 08:00:00"
DC = "dc_test"
STORE = "store_test"
OTHER = "other_store"


@pytest.fixture
def inbound_env(tmp_path, monkeypatch):
    import config as config_module
    import db as db_module
    import mcp_server.data.unit_of_work as uow

    master_path = tmp_path / "master.db"
    wh_dir = tmp_path / "warehouses"
    wh_dir.mkdir()
    dc_path = wh_dir / "dc_test.db"
    store_path = wh_dir / "store_test.db"
    other_path = wh_dir / "other_store.db"

    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(uow, "MASTER_DB", str(master_path))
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
        "VALUES (3, ?, 'OtherStore', ?, 'storefront', 1, ?)",
        (OTHER, str(other_path), TS),
    )
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (6, 1, 'gene_ops')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (6, 2, 'gene_ops')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (2, 2, 'staff')")
    # order-only subject: same warehouses, must NOT gain purchase/receive via this change
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (8, 'order_only', 'x', 0, 1, 1, ?)",
        (TS,),
    )
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (8, 1, 'order_ops')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (8, 2, 'order_ops')")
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
        (store_path, "ST-A", 0.0, 101),
        (other_path, "OT-A", 0.0, 101),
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
           VALUES (1, 'TR-1', ?, ?, 'dc_transfer', 'approved', 6, ?, ?)""",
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
        """INSERT INTO inbound_source_lines
           (doc_no, line_no, warehouse_code, item_id, source_kind, expected_qty, note, created_at)
           VALUES
           ('po:SYN-100', '01', ?, 1, 'synthetic', 10, 'seed', ?),
           ('po:SYN-200', '1', ?, 1, 'synthetic', 1, 'other-wh', ?),
           ('po:SYN-201', '1', ?, 1, 'synthetic', 1, 'no-perm', ?),
           ('po:SYN-202', '1', ?, 1, 'synthetic', 1, 'no-path', ?),
           ('po:SYN-MISS', '1', ?, 1, 'synthetic', 1, 'item-mismatch-base', ?),
           ('po:SYN-WH', '1', ?, 1, 'synthetic', 1, 'wh-mismatch-base', ?)""",
        (DC, TS, STORE, TS, DC, TS, DC, TS, DC, TS, STORE, TS),
    )
    m.commit()

    yield {
        "master": m,
        "master_path": master_path,
        "dc_path": dc_path,
        "store_path": store_path,
        "wh_dir": wh_dir,
    }
    m.close()
    set_current_auth(None)


def _ctx(warehouses, *, writes=None, reads=None, bound_actor_id=6):
    return AuthContext(
        token_id=99,
        allowed_read_paths=list(reads or [
            "/api/v1/store-orders", "/api/v1/store-orders/*",
            "/api/v1/restock", "/api/v1/restock/*",
        ]),
        allowed_write_paths=list(writes or [
            "/api/v1/store-orders", "/api/v1/store-orders/*",
            "/api/v1/restock/receive", "/api/v1/restock/receive/*",
        ]),
        allowed_warehouses=warehouses,
        read_only=False,
        bound_actor_id=bound_actor_id,
    )


def test_order_ops_stays_order_only_and_gene_ops_has_exclusive_receive():
    order_perms = ROLE_PACKAGES["order_ops"]
    gene_perms = ROLE_PACKAGES["gene_ops"]
    assert order_perms == frozenset({
        "order.create", "order.approve", "order.ship", "transfer.create",
    })
    assert BUILTIN_PACKAGE_SIZES["order_ops"] == 4
    assert gene_perms == frozenset({
        "order.create", "order.approve", "order.ship", "transfer.create",
        "order.receive", "stock.purchase_receive",
    })
    assert BUILTIN_PACKAGE_SIZES["gene_ops"] == 6
    assert "procurement.po.manage" not in gene_perms
    assert "stock.restock" not in order_perms
    assert "stock.restock" not in gene_perms
    assert not (gene_perms & {
        "stock.adjust", "stock.outbound", "item.edit", "item.create",
        "admin.user.manage", "admin.canonical.manage",
    })


def test_purchase_receive_matrix(inbound_env):
    set_current_auth(_ctx([DC, STORE], bound_actor_id=6))

    with pytest.raises(WriteError):
        purchase_receive_impl({
            "warehouse_code": DC,
            "item_id": 1,
            "quantity": 1,
            "doc_no": "po:MISSING",
            "line_no": "1",
            "batch_code": "LOT-X",
            "actor_id": 6,
        })

    with pytest.raises(WriteError):
        purchase_receive_impl({
            "warehouse_code": DC,
            "item_id": 1,
            "quantity": 1,
            "doc_no": "po:SYN-WH",
            "line_no": "1",
            "batch_code": "LOT-X",
            "actor_id": 6,
        })

    with pytest.raises(WriteError):
        purchase_receive_impl({
            "warehouse_code": DC,
            "item_id": 2,
            "quantity": 1,
            "doc_no": "po:SYN-MISS",
            "line_no": "1",
            "batch_code": "LOT-X",
            "actor_id": 6,
        })

    first = purchase_receive_impl({
        "warehouse_code": DC,
        "item_id": 1,
        "quantity": 2,
        "factor": 1.5,
        "doc_no": "po:SYN-100",
        "line_no": "01",
        "batch_code": "LOT-A",
        "actor_id": 6,
        "reason": "gene-purchase",
    })
    assert first["applied"] is True and first["replayed"] is False
    assert first["quantity"] == 3.0
    assert first["input_quantity"] == 2
    assert first["factor"] == 1.5
    assert first["batch_code"] == "LOT-A"
    assert first["created_by"] == 6
    assert first["doc_no"] == "po:SYN-100"

    dc = sqlite3.connect(str(inbound_env["dc_path"]))
    qty = dc.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0]
    assert qty == 103.0
    note = dc.execute(
        "SELECT note FROM stock_movements WHERE action='补货入库' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert "LOT-A" in note and "by=6" in note
    dc.close()

    replay = purchase_receive_impl({
        "warehouse_code": DC,
        "item_id": 1,
        "quantity": 2,
        "factor": 1.5,
        "doc_no": "po:SYN-100",
        "line_no": "01",
        "batch_code": "LOT-A",
        "actor_id": 6,
    })
    assert replay["replayed"] is True and replay["applied"] is False
    dc = sqlite3.connect(str(inbound_env["dc_path"]))
    assert dc.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 103.0
    dc.close()

    with pytest.raises(WriteError):
        purchase_receive_impl({
            "warehouse_code": DC,
            "item_id": 1,
            "quantity": 2,
            "factor": 1.5,
            "doc_no": "po:SYN-100",
            "line_no": "01",
            "batch_code": "LOT-B",
            "actor_id": 6,
        })

    set_current_auth(_ctx([STORE], bound_actor_id=6))
    with pytest.raises(ForbiddenError):
        purchase_receive_impl({
            "warehouse_code": DC,
            "item_id": 1,
            "quantity": 1,
            "doc_no": "po:SYN-200",
            "line_no": "1",
            "batch_code": "LOT-C",
            "actor_id": 6,
        })

    set_current_auth(_ctx([DC, STORE], bound_actor_id=7))
    with pytest.raises(ForbiddenError):
        purchase_receive_impl({
            "warehouse_code": DC,
            "item_id": 1,
            "quantity": 1,
            "doc_no": "po:SYN-201",
            "line_no": "1",
            "batch_code": "LOT-D",
            "actor_id": 7,
        })

    # 既有仅订单角色不得随本单获得采购到货写权
    set_current_auth(_ctx([DC, STORE], bound_actor_id=8))
    with pytest.raises(ForbiddenError):
        purchase_receive_impl({
            "warehouse_code": DC,
            "item_id": 1,
            "quantity": 1,
            "doc_no": "po:SYN-100",
            "line_no": "01",
            "batch_code": "LOT-ORDER-ONLY",
            "actor_id": 8,
        })

    set_current_auth(_ctx(
        [DC, STORE],
        writes=["/api/v1/store-orders/*"],
        bound_actor_id=6,
    ))
    with pytest.raises(ForbiddenError):
        purchase_receive_impl({
            "warehouse_code": DC,
            "item_id": 1,
            "quantity": 1,
            "doc_no": "po:SYN-202",
            "line_no": "1",
            "batch_code": "LOT-E",
            "actor_id": 6,
        })


def test_transfer_receive_matrix(inbound_env):
    set_current_auth(_ctx([DC, STORE], bound_actor_id=6))

    ship = store_order_ship_impl({
        "order_id": 1,
        "actor_id": 6,
        "operator_warehouse_code": DC,
        "op_no": "ship-tr-1",
        "line_qty": {"11": 4},
    })
    assert ship["applied"] is True

    partial = store_order_receive_impl({
        "order_id": 1,
        "actor_id": 6,
        "op_no": "recv-tr-1",
        "item_qty": {"11": 2},
    })
    assert partial["applied"] is True and partial["replayed"] is False
    assert partial["receiving_warehouse_code"] == STORE
    assert partial["order"]["status"] in {"approved", "shipped"}
    assert partial["receive"]["is_fully_received"] is False

    store = sqlite3.connect(str(inbound_env["store_path"]))
    assert store.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 2.0
    store.close()

    replay = store_order_receive_impl({
        "order_id": 1,
        "actor_id": 6,
        "op_no": "recv-tr-1",
        "item_qty": {"11": 2},
    })
    assert replay["replayed"] is True and replay["applied"] is False

    with pytest.raises(WriteError):
        store_order_receive_impl({
            "order_id": 1,
            "actor_id": 6,
            "op_no": "recv-tr-over",
            "item_qty": {"11": 99},
        })

    done = store_order_receive_impl({
        "order_id": 1,
        "actor_id": 6,
        "op_no": "recv-tr-2",
        "item_qty": {"11": 2},
    })
    assert done["applied"] is True
    assert done["receive"]["is_fully_received"] is True
    assert done["order"]["status"] == "delivered"

    store = sqlite3.connect(str(inbound_env["store_path"]))
    assert store.execute("SELECT quantity FROM items WHERE id=1").fetchone()[0] == 4.0
    store.close()

    set_current_auth(_ctx([DC], bound_actor_id=6))
    with pytest.raises(ForbiddenError):
        store_order_receive_impl({
            "order_id": 1,
            "actor_id": 6,
            "op_no": "recv-tr-scope",
            "item_qty": {"11": 1},
        })

    set_current_auth(_ctx([OTHER], bound_actor_id=6))
    with pytest.raises(NotFoundError):
        store_order_receive_impl({
            "order_id": 1,
            "actor_id": 6,
            "op_no": "recv-tr-miss",
            "item_qty": {"11": 1},
        })


def test_managed_receipt_intersects_credential_actor_and_warehouse(inbound_env, monkeypatch):
    asyncio.run(_exercise_managed_receipt(inbound_env, monkeypatch))


async def _exercise_managed_receipt(inbound_env, monkeypatch):
    import json

    import httpx

    import access_packages as access
    from mcp_server import main
    from mcp_server.infra import access_log
    from mcp_server.service.auth import authenticate

    monkeypatch.setattr(access_log, "_ACCESS_LOG_PATH", inbound_env["master_path"].parent / "access.log")
    monkeypatch.delenv("DAILYCHECK_MCP_TOKEN", raising=False)
    master = inbound_env["master"]
    actor_id = 7
    args = {
        "warehouse_code": DC, "item_id": 1, "quantity": 1,
        "doc_no": "po:SYN-100", "line_no": "01", "batch_code": "MANAGED-LOT",
        "actor_id": actor_id,
    }
    def configure(action, payload, request_id):
        return access.change(
            master, issuer=1, request_id=request_id, action=action, payload=payload,
            expected=access.preview(master, 1, action, payload),
        )

    package, _ = configure("create", {
        "code": "custom_receipt", "name": "Synthetic receipt", "tenant_id": 1,
        "codes": ["stock.purchase_receive"],
    }, "create-receipt-package")
    receipt, raw = configure("issue", {"actor_id": actor_id, "name": "fixture"},
                             "synthetic-managed-token")
    assert raw and authenticate(f"Bearer {raw}") is None
    scope = {
        "role_id": package["role_id"], "version": 1, "warehouse_id": 1,
        "starts_at": "2025-01-01T00:00:00Z", "expires_at": "2039-01-01T00:00:00Z",
    }
    credential, _ = configure("bind", {
        **scope, "kind": "agent", "subject_id": receipt["token_id"], "channel": "mcp",
    }, "bind-receipt-credential")
    credential_binding = credential["binding_id"]
    ctx = authenticate(f"Bearer {raw}")
    assert ctx is not None and ctx.managed_access and ctx.allowed_warehouses == [DC]
    with pytest.raises(ForbiddenError, match="forbidden_actor_permission"):
        purchase_receive_impl(args, ctx=ctx)
    with pytest.raises(ForbiddenError, match="forbidden_warehouse"):
        purchase_receive_impl({**args, "warehouse_code": STORE}, ctx=ctx)
    actor, _ = configure("bind", {
        **scope, "kind": "user", "subject_id": actor_id, "channel": "actor",
    }, "bind-receipt-actor")
    actor_binding = actor["binding_id"]
    assert access.user_warehouses(master, actor_id, 1) == []
    app = main._build_app()
    headers = {"Authorization": f"Bearer {raw}", "Accept": "application/json, text/event-stream"}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=app), headers=headers,
    ) as client:
        async def rpc(method, params, request_id):
            result = await client.post("/api/mcp/", json={
                "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
            })
            assert result.status_code == 200
            return result.json()

        tools = (await rpc("tools/list", {}, 1))["result"]["tools"]
        names = {tool["name"] for tool in tools}
        assert "purchase_receive" in names and "procurement_po_list" not in names
        assert "recipe_versions_list" not in names
        for i, name in enumerate(("procurement_po_list", "recipe_versions_list"), 2):
            denied = await rpc("tools/call", {"name": name, "arguments": {}}, i)
            assert denied.get("error") or denied["result"]["isError"]
        for i, field in enumerate(("applied", "replayed"), 4):
            received = await rpc("tools/call", {"name": "purchase_receive", "arguments": args}, i)
            assert json.loads(received["result"]["content"][0]["text"])[field]
        for binding_id, key in ((actor_binding, "withdraw-actor-receipt"),
                                (credential_binding, "withdraw-credential-receipt")):
            payload = {"binding_id": binding_id, "version": 1}
            access.change(
                master, issuer=1, request_id=key, reference="fixture",
                action="withdraw", payload=payload,
                expected=access.preview(master, 1, "withdraw", payload),
            )
            if binding_id == actor_binding:
                stopped = await rpc("tools/call", {"name": "purchase_receive", "arguments": args}, 6)
                body = json.loads(stopped["result"]["content"][0]["text"])
                assert body["message"] == "forbidden_actor_permission"
        denied = await client.post("/api/mcp/", json={
            "jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {},
        })
        assert denied.status_code == 401
    assert raw not in " ".join(row[0] for row in master.execute("SELECT payload FROM access_changes"))


def test_access_migration_forward_down_forward_preserves_history(inbound_env, tmp_path):
    import access_packages as access
    from migrations import MIGRATIONS
    from migrations_runner import migrate_down, migrate_up

    master = inbound_env["master"]
    db_path = inbound_env["master_path"]
    with master:
        master.execute("PRAGMA user_version=11")
        master.executemany(
            """INSERT INTO agent_tokens (name,token_hash,created_by,created_at,permission_codes_json)
               VALUES (?, ?, 1, 'fixture', ?)""",
            [("pure-path fixture", "fixture-path-only", None),
             ("pr92 fixture", "fixture-code-array", '["inventory.view"]')],
        )
    assert migrate_up(db_path, MIGRATIONS[:12], tmp_path / "backups") == [12]
    payload = {"actor_id": 7, "name": "unbound synthetic token"}
    issue, _raw = access.change(
        master, issuer=1, request_id="rollback-token", reference="fixture", action="issue",
        payload=payload, expected=access.preview(master, 1, "issue", payload),
    )
    with master:
        role_id = master.execute(
            """INSERT INTO roles (code,tenant_id,name,created_at)
               VALUES ('custom_rollback',1,'Rollback fixture','fixture')""",
        ).lastrowid
        master.execute("INSERT INTO access_packages VALUES (?,1)", (role_id,))
        master.executemany(
            """INSERT INTO access_bindings
               (role_id,subject_kind,subject_id,warehouse_id,channel,starts_at,expires_at)
               VALUES (?,'user',7,1,?,'2025-01-01T00:00:00Z','2039-01-01T00:00:00Z')""",
            [(role_id, "web"), (role_id, "actor")],
        )
    assert migrate_down(db_path, 11, MIGRATIONS[:12], tmp_path / "backups") == [12]
    assert migrate_up(db_path, MIGRATIONS[:12], tmp_path / "backups") == [12]
    assert master.execute("PRAGMA user_version").fetchone()[0] == 12
    assert [tuple(row) for row in master.execute(
        """SELECT name, revoked_at IS NOT NULL FROM agent_tokens
           WHERE name IN ('pure-path fixture','pr92 fixture') ORDER BY name""",
    )] == [("pr92 fixture", 1), ("pure-path fixture", 0)]
    assert master.execute(
        "SELECT revoked_at FROM agent_tokens WHERE id=?", (issue["token_id"],),
    ).fetchone()[0]
    assert [tuple(row) for row in master.execute(
        "SELECT channel, version, withdrawn_at IS NOT NULL FROM access_bindings ORDER BY id",
    )] == [("web", 2, 1), ("actor", 2, 1)]
    assert master.execute(
        "SELECT status FROM access_changes WHERE request_id='rollback-token'",
    ).fetchone()[0] == "applied"
