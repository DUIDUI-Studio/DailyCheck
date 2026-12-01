"""Route tests for storefront store-ordering flows."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta

import pytest

from db import init_master_db, init_warehouse_db


@pytest.fixture
def store_env(tmp_path, monkeypatch):
    """Logged-in store staff + DC + storefront environment."""
    import config as config_module
    import db as db_module

    master_path = tmp_path / "master.db"
    wh_dir = tmp_path / "warehouses"
    wh_dir.mkdir()
    dc_path = wh_dir / "dc_test.db"
    store_path = wh_dir / "store_test.db"

    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)

    init_master_db()
    init_warehouse_db(dc_path)
    init_warehouse_db(store_path)

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    m = sqlite3.connect(str(master_path))
    m.row_factory = sqlite3.Row
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (1, 'store_staff', 'x', 0, ?)",
        (ts,),
    )
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (2, 'dc_mgr', 'x', 0, ?)",
        (ts,),
    )
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (3, 'store_other', 'x', 0, ?)",
        (ts,),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, created_at) VALUES (1, 'dc_test', '测试配送中心', ?, 'distribution_center', ?)",
        (str(dc_path), ts),
    )
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, created_at) VALUES (2, 'store_test', '测试门店', ?, 'storefront', ?)",
        (str(store_path), ts),
    )
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (1, 2, 'staff')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (2, 1, 'manager')")
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (3, 2, 'staff')")
    m.execute(
        "INSERT INTO canonical_categories (code, name, description, created_at, updated_at) VALUES ('PACKAGING', '包材', '', ?, ?)",
        (ts, ts),
    )
    m.execute(
        """INSERT INTO canonical_items
           (id, canonical_sku, name, category_code, unit, gram_per_unit, aux_unit, aux_rate,
            status, created_from, created_at, updated_at)
           VALUES (101, 'IC-000101', '测试包材A', 'PACKAGING', '件', 0, NULL, 0, 'active', 'rd_manual', ?, ?)""",
        (ts, ts),
    )
    m.execute(
        """INSERT INTO canonical_items
           (id, canonical_sku, name, category_code, unit, gram_per_unit, aux_unit, aux_rate,
            status, created_from, created_at, updated_at)
           VALUES (102, 'IC-000102', '测试包材B', 'PACKAGING', '件', 0, NULL, 0, 'active', 'rd_manual', ?, ?)""",
        (ts, ts),
    )
    m.commit()
    m.close()

    dc = sqlite3.connect(str(dc_path))
    dc.row_factory = sqlite3.Row
    cat_id = dc.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()["id"]
    dc.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, canonical_id, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("DC-A", "测试包材A", cat_id, 100.0, "件", 101, ts),
    )
    dc.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, canonical_id, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("DC-B", "测试包材B", cat_id, 5.0, "件", 102, ts),
    )
    dc.commit()
    dc.close()

    store = sqlite3.connect(str(store_path))
    store.row_factory = sqlite3.Row
    cat_id = store.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()["id"]
    store.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, canonical_id, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("ST-A", "测试包材A", cat_id, 7.0, "件", 101, ts),
    )
    # item 102 intentionally unbound
    store.commit()
    store.close()

    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["warehouse_id"] = 2

    yield {
        "app": app,
        "client": client,
        "master_path": master_path,
        "dc_path": dc_path,
        "store_path": store_path,
    }


def test_catalog_selector(store_env):
    resp = store_env["client"].get("/store-ordering/catalog")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "dc_test" in body
    assert "选择配送中心" in body


def test_catalog_with_dc(store_env):
    resp = store_env["client"].get("/store-ordering/catalog?dc=dc_test")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "测试包材A" in body
    assert "加入购物车" in body


def test_catalog_hides_aux_unit_pill_and_shows_base_hint(store_env):
    """Issue #144/#69: catalog must not offer aux as an orderable unit."""
    master = sqlite3.connect(str(store_env["master_path"]))
    master.execute(
        "UPDATE canonical_items SET aux_unit=?, aux_rate=? WHERE id=?",
        ("盒", 12, 101),
    )
    master.commit()
    master.close()

    resp = store_env["client"].get("/store-ordering/catalog?dc=dc_test")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert 'data-aux-unit="盒"' in body
    assert 'data-aux-rate="12' in body or 'data-aux-rate="12.0"' in body
    # aux pill stays hidden; only base-unit ordering is offered
    assert 'id="cm-pill-aux" style="display:none" hidden' in body
    assert "订货按「" in body and "参考 1 " in body
    assert "数量（基础单位）" in body


def test_cart_rejects_aux_unit_name(store_env):
    """Aux unit names are rejected at add-time with a conversion hint."""
    master = sqlite3.connect(str(store_env["master_path"]))
    master.execute(
        "UPDATE canonical_items SET aux_unit=?, aux_rate=? WHERE id=?",
        ("盒", 12, 101),
    )
    # Ensure DC row is orderable for cart routing checks when multi is off.
    master.commit()
    master.close()
    resp = store_env["client"].post(
        "/store-ordering/cart/add-batch",
        data={
            "dc": "dc_test",
            "selected[]": ["101"],
            "qty[]": ["1"],
            "unit[]": ["盒"],
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "单位不符" in body
    assert "门店订货仅支持基础单位" in body
    assert "1 盒 = 12 件" in body or "1 盒 = 12.0 件" in body


def test_catalog_displays_store_stock_not_dc_stock(store_env):
    """Issue #67 + #69: store stock on cards; unbound SKUs stay out of catalog."""
    resp = store_env["client"].get("/store-ordering/catalog?dc=dc_test")
    assert resp.status_code == 200
    body = resp.data.decode()

    assert "门店库存" in body
    assert "DC 库存" not in body
    assert "配送中心库存" not in body

    card_101 = re.search(
        r'data-canonical-id="101"(?:(?!data-canonical-id=).)*?data-stock="([^"]+)"',
        body,
        re.DOTALL,
    )
    card_102 = re.search(
        r'data-canonical-id="102"(?:(?!data-canonical-id=).)*?data-stock="([^"]+)"',
        body,
        re.DOTALL,
    )
    assert card_101 and card_101.group(1) == "7"
    # #69: fixture leaves 102 unbound at the store — must not appear in catalog.
    assert card_102 is None
    assert "测试包材B" not in body
    assert re.search(
        r'<span class="metric-label">门店库存</span>\s*'
        r'<span class="metric-value small">7 件</span>',
        body,
    )
    assert re.search(
        r"cmStock\.textContent = '门店库存 ' \+ \(stock \|\| '0'\) \+ ' ' \+ unit",
        body,
    )


def test_catalog_sums_duplicate_store_bindings(store_env):
    """Issue #67 reviewer regression: all store rows for a canonical id count."""
    store = sqlite3.connect(str(store_env["store_path"]))
    store.row_factory = sqlite3.Row
    cat_id = store.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()["id"]
    store.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, canonical_id, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("ST-A-2", "测试包材A-分装", cat_id, 3.0, "件", 101, "2026-10-27 15:00:00"),
    )
    store_rows = store.execute(
        "SELECT quantity FROM items WHERE canonical_id=101 ORDER BY id"
    ).fetchall()
    store.commit()
    store.close()

    dc = sqlite3.connect(str(store_env["dc_path"]))
    dc_qty = dc.execute("SELECT quantity FROM items WHERE canonical_id=101").fetchone()[0]
    dc.close()

    first_store_qty = float(store_rows[0]["quantity"])
    summed_store_qty = sum(float(row["quantity"]) for row in store_rows)
    assert len(store_rows) >= 2
    assert summed_store_qty not in {first_store_qty, float(dc_qty)}

    resp = store_env["client"].get("/store-ordering/catalog?dc=dc_test")
    assert resp.status_code == 200
    body = resp.data.decode()
    card_101 = re.search(
        r'data-canonical-id="101"(?:(?!data-canonical-id=).)*?data-stock="([^"]+)"',
        body,
        re.DOTALL,
    )
    assert card_101 and card_101.group(1) == "10"
    assert re.search(
        r'<span class="metric-label">门店库存</span>\s*'
        r'<span class="metric-value small">10 件</span>',
        body,
    )
    assert re.search(
        r"cmStock\.textContent = '门店库存 ' \+ \(stock \|\| '0'\) \+ ' ' \+ unit",
        body,
    )


def test_catalog_draft_scope_is_user_and_dc(store_env):
    """Catalog persists un-submitted selections under a per-user/DC scope.

    Regression: category chips do a full page reload, so the draft key must be
    scoped by user id + delivery centre to restore (and never cross-contaminate)
    the selections.
    """
    resp = store_env["client"].get("/store-ordering/catalog?dc=dc_test")
    assert resp.status_code == 200
    body = resp.data.decode()

    assert 'id="catalog-draft-bar"' in body
    assert "dc.catalogDraft.v1:" in body

    m = re.search(r"var DRAFT_SCOPE = (\"[^\"]*\");", body)
    assert m, "catalog.html 未注入 DRAFT_SCOPE"
    assert json.loads(m.group(1)) == "1:dc_test"


def test_catalog_draft_scope_without_dc(store_env):
    """DC selector page renders the same script; scope must stay well-formed."""
    resp = store_env["client"].get("/store-ordering/catalog")
    assert resp.status_code == 200
    body = resp.data.decode()
    m = re.search(r"var DRAFT_SCOPE = (\"[^\"]*\");", body)
    assert m
    assert json.loads(m.group(1)) == "1:"


def test_cart_page_clears_catalog_draft(store_env):
    """Landing on the cart means the draft was consumed; the page must clear it."""
    client = store_env["client"]
    with client.session_transaction() as s:
        s["store_ordering_dc"] = "dc_test"
    resp = client.get("/store-ordering/cart")
    assert resp.status_code == 200
    body = resp.data.decode()
    m = re.search(r"'dc\.catalogDraft\.v1:'\s*\+\s*(\"[^\"]*\")", body)
    assert m, "cart.html 未渲染草稿清理脚本"
    assert json.loads(m.group(1)) == "1:dc_test"


def test_add_to_cart_and_cart_view(store_env):
    client = store_env["client"]
    resp = client.post(
        "/store-ordering/cart/add",
        data={"dc": "dc_test", "canonical_id": 101, "quantity": "5", "unit": "件"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "测试包材A" in body
    assert "5" in body


def test_submit_order_success(store_env):
    client = store_env["client"]
    client.post(
        "/store-ordering/cart/add",
        data={"dc": "dc_test", "canonical_id": 101, "quantity": "5", "unit": "件"},
    )
    tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
    resp = client.post(
        "/store-ordering/cart/submit",
        data={"expected_delivery_date": tomorrow, "note": "急需"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "订单" in body
    assert "pending" in body or "待审批" in body


def test_submit_order_shortage_allowed(store_env):
    """v3 A7: DC 库存不足不再阻止下单——门店不感知 DC 库存。

    canonical 101 已绑定，DC=100；订 200 件 > DC 库存。
    v3 不再拦截，订单成功提交为 pending。
    """
    client = store_env["client"]
    # Deplete DC stock to 0 so the order is clearly over-stock.
    dc = sqlite3.connect(str(store_env["dc_path"]))
    dc.execute("UPDATE items SET quantity=? WHERE canonical_id=?", (0.0, 101))
    dc.commit()
    dc.close()
    client.post(
        "/store-ordering/cart/add",
        data={"dc": "dc_test", "canonical_id": 101, "quantity": "200", "unit": "件"},
    )
    tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
    resp = client.post(
        "/store-ordering/cart/submit",
        data={"expected_delivery_date": tomorrow, "note": ""},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.data.decode()
    # 不应再出现「库存不足」flash。
    assert "库存不足" not in body
    # 应提交成功：看到订单号 + pending 状态。
    assert "提交成功" in body
    assert "SO-" in body
    # DB 状态确认 pending。
    master = sqlite3.connect(str(store_env["master_path"]))
    master.row_factory = sqlite3.Row
    row = master.execute("SELECT status FROM store_orders ORDER BY id DESC LIMIT 1").fetchone()
    master.close()
    assert row["status"] == "pending"


def test_submit_order_unbound_blocked(store_env):
    client = store_env["client"]
    # canonical 102 has store binding intentionally missing
    client.post(
        "/store-ordering/cart/add",
        data={"dc": "dc_test", "canonical_id": 102, "quantity": "1", "unit": "件"},
    )
    tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
    resp = client.post(
        "/store-ordering/cart/submit",
        data={"expected_delivery_date": tomorrow, "note": ""},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "未绑定" in body or "未在门店绑定" in body


def test_store_orders_list(store_env):
    client = store_env["client"]
    client.post(
        "/store-ordering/cart/add",
        data={"dc": "dc_test", "canonical_id": 101, "quantity": "2", "unit": "件"},
    )
    tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
    client.post(
        "/store-ordering/cart/submit",
        data={"expected_delivery_date": tomorrow, "note": ""},
    )
    resp = client.get("/store-ordering/orders")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "SO-" in body


def test_order_detail(store_env):
    client = store_env["client"]
    client.post(
        "/store-ordering/cart/add",
        data={"dc": "dc_test", "canonical_id": 101, "quantity": "3", "unit": "件"},
    )
    tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
    client.post(
        "/store-ordering/cart/submit",
        data={"expected_delivery_date": tomorrow, "note": ""},
    )
    master = sqlite3.connect(str(store_env["master_path"]))
    master.row_factory = sqlite3.Row
    order_id = master.execute("SELECT id FROM store_orders ORDER BY id DESC LIMIT 1").fetchone()[
        "id"
    ]
    master.close()
    resp = client.get(f"/store-ordering/orders/{order_id}")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "测试包材A" in body


def _login_as(client, user_id, warehouse_id):
    with client.session_transaction() as s:
        s["user_id"] = user_id
        s["warehouse_id"] = warehouse_id


def test_other_user_cannot_modify_my_cart_item(store_env):
    """User 3 must not update or remove cart items belonging to user 1."""
    client = store_env["client"]
    client.post(
        "/store-ordering/cart/add",
        data={"dc": "dc_test", "canonical_id": 101, "quantity": "5", "unit": "件"},
    )
    master = sqlite3.connect(str(store_env["master_path"]))
    master.row_factory = sqlite3.Row
    cart_item_id = master.execute(
        "SELECT id FROM store_order_cart_items ORDER BY id DESC LIMIT 1"
    ).fetchone()["id"]
    master.close()

    _login_as(client, 3, 2)
    resp = client.post(
        f"/store-ordering/cart/update/{cart_item_id}",
        data={"quantity": "99"},
    )
    assert resp.status_code == 403

    resp = client.post(
        f"/store-ordering/cart/remove/{cart_item_id}",
        data={},
    )
    assert resp.status_code == 403


# —— 收货幂等键（多仓履约 Task 6）—— #
# 收货路由要求门店 manager/admin。本文件 fixture 的 user 1 是 staff，
# 因此测试前仅调整 setup（改角色），不改任何语义断言。


def _promote_user1_to_store_manager(env):
    master = sqlite3.connect(str(env["master_path"]))
    master.execute(
        "UPDATE warehouse_users SET role='manager' WHERE user_id=1 AND warehouse_id=2"
    )
    master.commit()
    master.close()


def _build_shipped_order(env, qty=10.0):
    """下单 → DC 审批 → DC 发货；返回 (order_id, order_item_id)。"""
    client = env["client"]
    _login_as(client, 1, 2)
    client.post(
        "/store-ordering/cart/add",
        data={"dc": "dc_test", "canonical_id": 101, "quantity": str(qty), "unit": "件"},
    )
    client.post(
        "/store-ordering/cart/submit",
        data={"expected_delivery_date": datetime.now().strftime("%Y-%m-%d"), "note": ""},
    )
    master = sqlite3.connect(str(env["master_path"]))
    master.row_factory = sqlite3.Row
    order_id = master.execute(
        "SELECT id FROM store_orders ORDER BY id DESC LIMIT 1"
    ).fetchone()["id"]
    master.close()
    _login_as(client, 2, 1)
    client.post(
        f"/store-ordering/orders/{order_id}/review",
        data={"decision": "approved", "note": "ok"},
    )
    client.post(f"/store-ordering/orders/{order_id}/ship", data={"tracking_note": ""})
    master = sqlite3.connect(str(env["master_path"]))
    master.row_factory = sqlite3.Row
    order_item_id = master.execute(
        "SELECT id FROM store_order_items WHERE order_id=?", (order_id,)
    ).fetchone()["id"]
    master.close()
    return order_id, order_item_id


def _store_qty(env, canonical_id=101):
    store = sqlite3.connect(str(env["store_path"]))
    store.row_factory = sqlite3.Row
    row = store.execute(
        "SELECT quantity FROM items WHERE canonical_id=?", (canonical_id,)
    ).fetchone()
    store.close()
    return row["quantity"]


def test_order_detail_receive_form_carries_fresh_op_no(store_env):
    """详情页下发的收货 op_no 非空，且每次渲染换新键。"""
    order_id, _ = _build_shipped_order(store_env)
    _promote_user1_to_store_manager(store_env)
    _login_as(store_env["client"], 1, 2)

    body1 = store_env["client"].get(f"/store-ordering/orders/{order_id}").data.decode()
    body2 = store_env["client"].get(f"/store-ordering/orders/{order_id}").data.decode()
    values1 = re.findall(r'name="op_no" value="([^"]+)"', body1)
    values2 = re.findall(r'name="op_no" value="([^"]+)"', body2)
    assert values1 and all(v.strip() for v in values1)
    assert values2 and all(v.strip() for v in values2)
    assert set(values1).isdisjoint(values2)


def test_receive_route_uses_submitted_op_no(store_env):
    """路由回传的 op_no 落成行级键 op_no:order_item_id，库存只加一次。"""
    order_id, order_item_id = _build_shipped_order(store_env)
    _promote_user1_to_store_manager(store_env)
    _login_as(store_env["client"], 1, 2)
    assert _store_qty(store_env) == 7.0  # fixture 初始库存

    resp = store_env["client"].post(
        f"/store-ordering/orders/{order_id}/receive",
        data={
            "op_no": "client-key-1",
            "order_item_id": order_item_id,
            "quantity": "2",
            "note": "",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert _store_qty(store_env) == 9.0

    master = sqlite3.connect(str(store_env["master_path"]))
    master.row_factory = sqlite3.Row
    op_nos = [
        r["op_no"]
        for r in master.execute(
            "SELECT op_no FROM store_order_receipts WHERE order_id=?", (order_id,)
        )
    ]
    master.close()
    assert op_nos == [f"client-key-1:{order_item_id}"]


def test_receive_route_same_op_no_does_not_double_add(store_env):
    """同 op_no + 同数量重放：库存不再增加、不重复落 receipt；
    同 op_no 换数量：拒绝（幂等键不可复用），库存不变。"""
    order_id, order_item_id = _build_shipped_order(store_env)
    _promote_user1_to_store_manager(store_env)
    _login_as(store_env["client"], 1, 2)
    amount = "3"

    first = store_env["client"].post(
        f"/store-ordering/orders/{order_id}/receive",
        data={
            "op_no": "retry-key",
            "order_item_id": order_item_id,
            "quantity": amount,
            "note": "",
        },
        follow_redirects=True,
    )
    assert first.status_code == 200
    assert _store_qty(store_env) == 10.0

    replay = store_env["client"].post(
        f"/store-ordering/orders/{order_id}/receive",
        data={
            "op_no": "retry-key",
            "order_item_id": order_item_id,
            "quantity": amount,
            "note": "",
        },
        follow_redirects=True,
    )
    assert replay.status_code == 200
    assert "重复提交未重复入库" in replay.data.decode()
    assert _store_qty(store_env) == 10.0

    conflicting = store_env["client"].post(
        f"/store-ordering/orders/{order_id}/receive",
        data={
            "op_no": "retry-key",
            "order_item_id": order_item_id,
            "quantity": "5",
            "note": "",
        },
        follow_redirects=True,
    )
    assert conflicting.status_code == 200
    assert "不同数量" in conflicting.data.decode()
    assert _store_qty(store_env) == 10.0

    master = sqlite3.connect(str(store_env["master_path"]))
    master.row_factory = sqlite3.Row
    count = master.execute(
        "SELECT COUNT(*) AS c FROM store_order_receipts WHERE order_id=?", (order_id,)
    ).fetchone()["c"]
    master.close()
    assert count == 1


# —— 多仓履约 Task 7：开关开时去 DC / 废弃 session 键 —— #


def _enable_multi_warehouse(monkeypatch):
    import config as config_module

    monkeypatch.setattr(config_module, "MULTI_WAREHOUSE_FULFILLMENT", True, raising=False)


def _seed_routing(master_path, canonical_id, dc_code="dc_test"):
    master = sqlite3.connect(str(master_path))
    master.execute(
        "INSERT OR REPLACE INTO item_routing "
        "(tenant_id, canonical_id, fulfillment_warehouse_code, updated_at, updated_by) "
        "VALUES (1, ?, ?, ?, NULL)",
        (canonical_id, dc_code, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    master.commit()
    master.close()


def test_multi_warehouse_catalog_ignores_legacy_session_dc(store_env, monkeypatch):
    _enable_multi_warehouse(monkeypatch)
    _seed_routing(store_env["master_path"], 101)
    client = store_env["client"]
    with client.session_transaction() as s:
        s["store_ordering_dc"] = "dc_test"

    body = client.get("/store-ordering/catalog").data.decode()
    assert "选择配送中心" not in body
    assert "测试包材A" in body
    with client.session_transaction() as s:
        assert "store_ordering_dc" not in s


def test_multi_warehouse_cart_writes_null_dc(store_env, monkeypatch):
    _enable_multi_warehouse(monkeypatch)
    _seed_routing(store_env["master_path"], 101)
    client = store_env["client"]
    client.post(
        "/store-ordering/cart/add",
        data={"canonical_id": 101, "quantity": "3", "unit": "件"},
    )
    body = client.get("/store-ordering/cart").data.decode()
    assert "配送中心：" not in body
    assert "测试包材A" in body

    master = sqlite3.connect(str(store_env["master_path"]))
    master.row_factory = sqlite3.Row
    row = master.execute("SELECT dc_warehouse_code FROM store_order_carts").fetchone()
    master.close()
    assert row["dc_warehouse_code"] is None


def test_multi_warehouse_submit_needs_no_session_dc(store_env, monkeypatch):
    _enable_multi_warehouse(monkeypatch)
    _seed_routing(store_env["master_path"], 101)
    client = store_env["client"]
    client.post(
        "/store-ordering/cart/add",
        data={"canonical_id": 101, "quantity": "2", "unit": "件"},
    )
    tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
    resp = client.post(
        "/store-ordering/cart/submit",
        data={"expected_delivery_date": tomorrow, "note": ""},
        follow_redirects=True,
    )
    assert "提交成功" in resp.data.decode()

    master = sqlite3.connect(str(store_env["master_path"]))
    master.row_factory = sqlite3.Row
    order = master.execute("SELECT * FROM store_orders ORDER BY id DESC LIMIT 1").fetchone()
    line = master.execute(
        "SELECT * FROM store_order_items WHERE order_id=?", (order["id"],)
    ).fetchone()
    master.close()
    assert order["dc_warehouse_code"] == "dc_test"
    assert line["source_warehouse_code"] == "dc_test"
