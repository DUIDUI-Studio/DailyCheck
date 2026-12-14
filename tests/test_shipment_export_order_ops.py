"""Issue #87: order_ops can fetch committed shipment XLSX on Web and MCP."""
from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime
from io import BytesIO
from urllib.parse import unquote
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

from db import init_master_db, init_warehouse_db
from mcp_server.infra.errors import ForbiddenError, McpError, NotFoundError
from mcp_server.protocol.tools.store_order import store_order_shipment_export_impl
from mcp_server.service.auth import AuthContext, set_current_auth

TS = "2026-12-08 10:00:00"
DC = "dc_test"
DC2 = "dc2_test"
STORE = "store_test"


@pytest.fixture
def export_env(tmp_path, monkeypatch):
    import config as config_module
    import db as db_module
    import mcp_server.data.unit_of_work as uow
    from blueprints import store_ordering_pure as sop

    master_path = tmp_path / "master.db"
    wh_dir = tmp_path / "warehouses"
    wh_dir.mkdir()
    dc_path = wh_dir / "dc_test.db"
    dc2_path = wh_dir / "dc2_test.db"
    store_path = wh_dir / "store_test.db"

    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(uow, "MASTER_DB", str(master_path))
    monkeypatch.setattr(sop, "multi_warehouse_enabled", lambda: False)

    profile = tmp_path / "shipment-profile.json"
    profile.write_text(json.dumps({
        DC: {
            "stores": {
                STORE: {
                    "code": "STORE-001", "brand": "测试品牌",
                    "recipient": "示例收货人", "phone": "01234567890",
                    "address": "示例地址",
                },
            },
            "items": {
                "IC-000101": {
                    "code": "ITEM-001", "spec": "2 件/箱", "unit": "箱",
                    "base_unit": "件", "base_units_per_order_unit": "2",
                },
            },
        },
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(config_module, "SHIPMENT_EXPORT_PROFILE_PATH", str(profile))

    init_master_db()
    for path in (dc_path, dc2_path, store_path):
        init_warehouse_db(path)

    m = sqlite3.connect(str(master_path))
    m.row_factory = sqlite3.Row
    for uid, name, admin in (
        (1, "store_staff", 0),
        (2, "dc_mgr", 0),
        (3, "dc_staff", 0),
        (4, "dc2_mgr", 0),
        (5, "admin", 1),
        (6, "order_ops", 0),
        (7, "outsider", 0),
    ):
        m.execute(
            "INSERT INTO users (id, username, password_hash, is_admin, is_active, tenant_id, created_at) "
            "VALUES (?, ?, 'x', ?, 1, 1, ?)",
            (uid, name, admin, TS),
        )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (1, ?, '测试配送中心', ?, 'distribution_center', 1, ?)",
        (DC, str(dc_path), TS),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (4, ?, '测试配送中心2', ?, 'distribution_center', 1, ?)",
        (DC2, str(dc2_path), TS),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES (2, ?, '测试门店', ?, 'storefront', 1, ?)",
        (STORE, str(store_path), TS),
    )
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (1, 2, 'staff')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (2, 1, 'manager')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (3, 1, 'staff')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (4, 4, 'manager')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (6, 1, 'order_ops')")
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

    for path, sku, qty in ((dc_path, "DC-A", 100.0), (dc2_path, "DC2-A", 100.0), (store_path, "ST-A", 0.0)):
        wh = sqlite3.connect(str(path))
        cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
        wh.execute(
            "INSERT INTO items (sku, name, category_id, quantity, unit, canonical_id, is_orderable, updated_at) "
            "VALUES (?, '测试包材A', ?, ?, '件', 101, 1, ?)",
            (sku, cat, qty, TS),
        )
        wh.commit()
        wh.close()

    from app import create_app
    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["warehouse_id"] = 2
    client.post(
        "/store-ordering/cart/add",
        data={"dc": DC, "canonical_id": 101, "quantity": "4", "unit": "件"},
    )
    client.post(
        "/store-ordering/cart/submit",
        data={"expected_delivery_date": datetime.now().strftime("%Y-%m-%d"), "note": ""},
    )
    order_id = m.execute("SELECT id FROM store_orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
    item_id = m.execute(
        "SELECT id FROM store_order_items WHERE order_id=?", (order_id,),
    ).fetchone()["id"]

    yield {
        "client": client,
        "master": m,
        "master_path": master_path,
        "order_id": order_id,
        "item_id": item_id,
        "profile": profile,
    }
    set_current_auth(None)
    m.close()


def _login_as(client, user_id, warehouse_id):
    with client.session_transaction() as s:
        s["user_id"] = user_id
        s["warehouse_id"] = warehouse_id


def _approve_and_ship(client, order_id, item_id):
    _login_as(client, 2, 1)
    assert client.post(
        f"/store-ordering/orders/{order_id}/review",
        data={"decision": "approved"},
    ).status_code == 302
    _login_as(client, 3, 1)
    assert client.post(
        f"/store-ordering/orders/{order_id}/ship",
        data={"op_no": "export-batch-1", f"shipped_items[{item_id}]": "4"},
    ).status_code == 302


def _mcp_ctx(warehouses, *, reads=None, bound_actor_id=6):
    return AuthContext(
        token_id=87,
        allowed_read_paths=list(reads or ["/api/v1/store-orders", "/api/v1/store-orders/*"]),
        allowed_write_paths=["/api/v1/store-orders", "/api/v1/store-orders/*"],
        allowed_warehouses=warehouses,
        read_only=False,
        bound_actor_id=bound_actor_id,
    )


def _assert_same_workbook(left, right):
    # Generated ZIP entry timestamps belong to the container, not the XLSX
    # members. Compare archive structure and every member payload.
    with ZipFile(BytesIO(left)) as first, ZipFile(BytesIO(right)) as second:
        assert first.namelist() == second.namelist()
        for name in first.namelist():
            lhs, rhs = first.read(name), second.read(name)
            if name == "docProps/core.xml":
                normalized = []
                for raw in (lhs, rhs):
                    root = ElementTree.fromstring(raw)
                    for tag in ("created", "modified"):
                        node = root.find(f"{{http://purl.org/dc/terms/}}{tag}")
                        assert node is not None and node.text
                        datetime.fromisoformat(node.text.replace("Z", "+00:00"))
                        node.text = ""
                    normalized.append(ElementTree.tostring(root))
                lhs, rhs = normalized
            assert lhs == rhs, name


def test_order_ops_web_download_same_workbook_as_staff(export_env):
    client = export_env["client"]
    order_id = export_env["order_id"]
    item_id = export_env["item_id"]
    detail = f"/store-ordering/orders/{order_id}"
    label = "下载订货单 Excel".encode()

    _approve_and_ship(client, order_id, item_id)
    batch_id = export_env["master"].execute(
        "SELECT id FROM store_order_deliveries WHERE order_id=?", (order_id,),
    ).fetchone()[0]
    url = f"{detail}/deliveries/{batch_id}/export.xlsx"

    _login_as(client, 3, 1)
    staff = client.get(url)
    assert staff.status_code == 200
    assert label in client.get(detail).data

    _login_as(client, 6, 1)
    ops = client.get(url)
    assert ops.status_code == 200
    _assert_same_workbook(ops.data, staff.data)
    assert "attachment" in ops.headers["Content-Disposition"]
    assert "资料待补" not in unquote(ops.headers["Content-Disposition"])
    assert label in client.get(detail).data
    sheet = load_workbook(BytesIO(ops.data)).active
    assert sheet["L2"].value == "ITEM-001"
    assert sheet["O2"].value == 2

    # Cross-DC / store identity / inactive order_ops
    _login_as(client, 4, 4)
    assert client.get(url).status_code == 404
    assert label not in client.get(detail).data
    _login_as(client, 1, 2)
    assert client.get(url).status_code == 403
    assert label not in client.get(detail).data
    export_env["master"].execute("UPDATE users SET is_active=0 WHERE id=6")
    export_env["master"].commit()
    _login_as(client, 6, 1)
    assert client.get(url).status_code == 403
    assert label not in client.get(detail).data


def test_mcp_shipment_export_allow_deny_and_filename(export_env, monkeypatch):
    import config as config_module

    client = export_env["client"]
    order_id = export_env["order_id"]
    item_id = export_env["item_id"]
    _approve_and_ship(client, order_id, item_id)
    batch_id = export_env["master"].execute(
        "SELECT id FROM store_order_deliveries WHERE order_id=?", (order_id,),
    ).fetchone()[0]
    args = {
        "order_id": order_id,
        "batch_id": batch_id,
        "operator_warehouse_code": DC,
        "actor_id": 6,
    }

    set_current_auth(_mcp_ctx([STORE, DC], bound_actor_id=6))
    result = store_order_shipment_export_impl(args)
    assert result["encoding"] == "base64"
    assert result["complete"] is True
    assert result["filename"].endswith(".xlsx")
    assert "资料待补" not in result["filename"]
    payload = base64.b64decode(result["content_base64"])
    sheet = load_workbook(BytesIO(payload)).active
    assert sheet["E2"].value == "STORE-001"
    assert sheet["L2"].value == "ITEM-001"

    # staff ladder alone is not enough on MCP
    set_current_auth(_mcp_ctx([STORE, DC], bound_actor_id=3))
    with pytest.raises(ForbiddenError):
        store_order_shipment_export_impl({**args, "actor_id": 3})

    set_current_auth(_mcp_ctx([STORE], bound_actor_id=6))
    with pytest.raises(ForbiddenError):
        store_order_shipment_export_impl(args)

    set_current_auth(_mcp_ctx([STORE, DC], bound_actor_id=7))
    with pytest.raises(ForbiddenError):
        store_order_shipment_export_impl({**args, "actor_id": 7})

    set_current_auth(_mcp_ctx([STORE, DC], reads=["/api/v1/items"], bound_actor_id=6))
    with pytest.raises(ForbiddenError):
        store_order_shipment_export_impl(args)

    set_current_auth(_mcp_ctx([STORE, DC], bound_actor_id=6))
    with pytest.raises(NotFoundError):
        store_order_shipment_export_impl({**args, "batch_id": batch_id + 99})

    monkeypatch.setattr(config_module, "SHIPMENT_EXPORT_PROFILE_PATH", None)
    incomplete = store_order_shipment_export_impl(args)
    assert incomplete["complete"] is False
    assert "资料待补" in incomplete["filename"]

    bad = export_env["profile"]
    bad.write_text("{", encoding="utf-8")
    monkeypatch.setattr(config_module, "SHIPMENT_EXPORT_PROFILE_PATH", str(bad))
    with pytest.raises(McpError) as exc:
        store_order_shipment_export_impl(args)
    assert exc.value.code == "export_unavailable"
    assert exc.value.http_status == 503
