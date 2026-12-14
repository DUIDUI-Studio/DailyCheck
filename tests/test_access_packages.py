"""Scoped package administration against a synthetic master and real Web views."""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

import access_packages as access
import db
from migrations.access_packages import registered_down, registered_up


@pytest.fixture
def setup(logged_client):
    client, wh_path = logged_client
    conn = sqlite3.connect(db.MASTER_DB)
    conn.row_factory = sqlite3.Row
    with closing(conn), conn:
        conn.execute("UPDATE warehouses SET warehouse_type='rd' WHERE id=1")
        conn.execute(
            """INSERT INTO users (id,username,password_hash,created_at,is_admin)
               VALUES (2,'synthetic_carl','x','fixture',0), (3,'other_admin','x','fixture',1)"""
        )
    return client, wh_path


@pytest.mark.parametrize("query", ["发货导出", "store_order_shipment_export"])
def test_directory_finds_shipment_export_without_making_it_assignable(setup, query):
    client, _ = setup
    page = client.get("/admin/access/", query_string={"q": query})
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "发货导出（原件）" in html
    assert "<code>store_order_shipment_export</code>" in html
    assert 'name="codes" value="order.ship"' not in html

    catalog = client.get("/admin/access/?format=json").json
    shipment = next(row for row in catalog["mcp"] if row["tool"] == "store_order_shipment_export")
    assert shipment["codes"] == ["order.ship"]
    assert catalog["permissions"]["order.ship"]["configurable_channels"] == []

    _login(client, 2)
    assert client.get("/admin/access/", query_string={"q": query}).status_code == 403


def _conn():
    conn = sqlite3.connect(db.MASTER_DB)
    conn.row_factory = sqlite3.Row
    return conn


def _submit(client, operation, payload, request_id, reference=None):
    with closing(_conn()) as conn:
        expected = access.preview(conn, 1, operation, payload)
    form = {
        "request_id": request_id, "action": operation,
        "payload": json.dumps(payload), "expected": json.dumps(expected),
    }
    if reference is not None:
        form["reference"] = reference
    return client.post("/admin/access/change", data=form)


def _login(client, user_id):
    with client.session_transaction() as session:
        session["user_id"] = user_id
        session["warehouse_id"] = 1


def _role(name, *codes):
    return {"tenant_id": 1, "code": f"custom_{name}", "name": name, "codes": list(codes)}


def _bind(role_id, *, channel="web", starts="2025-01-01T00:00:00Z",
          expires="2039-01-01T00:00:00Z"):
    return {"role_id": role_id, "version": 1, "subject_id": 2, "kind": "user",
            "warehouse_id": 1, "channel": channel, "starts_at": starts, "expires_at": expires}


def test_home_to_admin_web_only_binding_and_withdrawal(setup):
    client, _ = setup
    assert b"/admin/access/" in client.get("/").data
    page = client.get("/admin/access/?q=recipe.rd.edit")
    assert page.status_code == 200 and b"recipe.rd.edit" in page.data
    draft = client.post("/admin/access/preview", data={
        "action": "create", "name": "RD", "tenant_id": 1,
        "code": "custom_rd", "codes": "recipe.rd.edit",
    })
    assert draft.status_code == 200 and b"recipe.rd.edit" in draft.data
    assert _submit(client, "create", _role("rd", "recipe.rd.edit"), "create-web-role").status_code == 200
    with closing(_conn()) as conn:
        role_id = conn.execute("SELECT role_id FROM access_packages").fetchone()[0]
    assert _submit(client, "bind", _bind(role_id), "bind-web-role").status_code == 200
    _login(client, 2)
    assert client.get("/recipe-cost/recipes").status_code == 200
    assert client.get("/recipe-cost/recipes/new").status_code == 200
    assert client.get("/procurement/orders").status_code == 403
    assert client.get("/summary").status_code == 403
    assert client.get("/admin/access/").status_code == 403
    with closing(_conn()) as conn:
        assert access.actor_codes(conn, 2, 1, "wh_test") == set()
        binding = conn.execute("SELECT id,version FROM access_bindings").fetchone()
    _login(client, 1)
    assert _submit(client, "withdraw", dict(zip(("binding_id", "version"), binding, strict=True)),
                   "withdraw-web-role").status_code == 200
    _login(client, 2)
    denied = client.get("/recipe-cost/recipes/new")
    assert denied.status_code == 302 and "/select-warehouse" in denied.location


def test_access_preview_post_rejects_non_platform_admin(setup):
    client, _ = setup
    _login(client, 2)
    response = client.post("/admin/access/preview", data={
        "action": "create", "tenant_id": 1, "code": "custom_rd",
        "name": "RD", "codes": "recipe.rd.edit",
    })
    assert response.status_code == 403


def test_access_change_post_rejects_non_platform_admin(setup):
    client, _ = setup
    _login(client, 2)
    response = _submit(client, "create", _role("rd", "recipe.rd.edit"), "denied-web-role")
    assert response.status_code == 403
    with closing(_conn()) as conn:
        assert conn.execute("SELECT count(*) FROM access_packages").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM access_changes").fetchone()[0] == 0


def test_direct_binding_and_price_permission_edit_are_audited(setup):
    client, _ = setup
    with closing(_conn()) as conn, conn:
        conn.execute("UPDATE warehouses SET warehouse_type='distribution_center' WHERE id=1")
    role = _role("purchase", "procurement.po.manage")
    assert _submit(client, "create", role, "create-po-role").status_code == 200
    with closing(_conn()) as conn:
        role_id = conn.execute("SELECT role_id FROM access_packages").fetchone()[0]
    bound = _submit(client, "bind", _bind(role_id), "bind-po-role")
    assert bound.status_code == 200 and b"applied" in bound.data
    _login(client, 2)
    assert client.get("/procurement/orders").status_code == 200
    assert b'name="unit_cost"' not in client.get("/procurement/orders/new").data

    _login(client, 1)
    edit = {"role_id": role_id, "version": 1, "name": role["name"],
            "codes": [*role["codes"], "procurement.cost.view"]}
    applied = _submit(client, "edit", edit, "edit-po-role", "scope verified")
    assert applied.status_code == 200 and b"applied" in applied.data
    _login(client, 2)
    assert b'name="unit_cost"' in client.get("/procurement/orders/new").data
    with closing(_conn()) as conn:
        rows = conn.execute(
            """SELECT actor_id, request_ref, status, decided_by, decided_at, preview, result
               FROM access_changes WHERE action IN ('bind','edit') ORDER BY rowid""",
        ).fetchall()
        assert [tuple(row)[:4] for row in rows] == [
            (1, "", "applied", 1), (1, "scope verified", "applied", 1),
        ]
        assert all(row["decided_at"] and row["preview"] for row in rows)
        assert json.loads(rows[0]["result"])["binding_id"]
        assert json.loads(rows[1]["result"])["role_id"] == role_id
        assert conn.execute("SELECT count(*) FROM owner_approvals").fetchone()[0] == 0


def test_legacy_pending_can_only_be_cancelled_or_replaced_with_a_fresh_change(setup):
    client, _ = setup
    assert _submit(client, "create", _role("purchase", "procurement.po.manage"),
                   "create-po-role").status_code == 200
    request_id = "legacy-bind-po"
    with closing(_conn()) as conn, conn:
        conn.execute("UPDATE warehouses SET warehouse_type='distribution_center' WHERE id=1")
        conn.execute("INSERT INTO owner_approvals (pr_number,status,created_at) VALUES (42,'approved','fixture')")
        role_id = conn.execute("SELECT role_id FROM access_packages").fetchone()[0]
        payload = _bind(role_id)
        state = access.preview(conn, 1, "bind", payload)
        conn.execute(
            """INSERT INTO access_changes
               (request_id,actor_id,request_ref,action,payload,preview,status,created_at)
               VALUES (?,1,'PR-42','bind',?,?,'pending','2025-01-01T00:00:00Z')""",
            (request_id, access._encoded(payload), access._encoded(state)),
        )
        conn.executemany(
            """INSERT INTO access_changes
               (request_id,actor_id,request_ref,action,payload,preview,status,created_at)
               VALUES (?,1,'','edit','{}','{}','applied','2026-12-14T00:00:00Z')""",
            [(f"recent-change-{index}",) for index in range(100)],
        )
    assert b"legacy-bind-po" in client.get("/admin/access/").data
    retry = _submit(client, "bind", payload, request_id, "PR-42")
    assert retry.status_code == 200 and b"pending" in retry.data
    assert client.post("/admin/access/change", data={
        "request_id": request_id, "decision": "approve",
    }).status_code == 400
    with closing(_conn()) as conn, conn:
        assert access.user_codes(conn, 2, 1, 1) == set()
        conn.execute("UPDATE users SET is_active=0 WHERE id=2")
    fresh_form = {
        "request_id": "rechecked-po-bind", "action": "bind",
        "payload": json.dumps(payload), "expected": json.dumps(state),
    }
    assert client.post("/admin/access/change", data=fresh_form).status_code == 400
    with closing(_conn()) as conn, conn:
        assert conn.execute("SELECT count(*) FROM access_bindings").fetchone()[0] == 0
        conn.execute("UPDATE users SET is_active=1 WHERE id=2")
    fresh = _submit(client, "bind", payload, "rechecked-po-bind")
    assert fresh.status_code == 200 and b"applied" in fresh.data
    with closing(_conn()) as conn:
        assert conn.execute("SELECT status FROM access_changes WHERE request_id=?",
                            (request_id,)).fetchone()[0] == "pending"
        assert access.user_codes(conn, 2, 1, 1) == {"procurement.po.manage"}
    _login(client, 3)
    response = client.post("/admin/access/change", data={
        "request_id": request_id, "decision": "cancel",
    })
    assert response.status_code == 200 and b"cancelled" in response.data
    with closing(_conn()) as conn:
        legacy = conn.execute(
            "SELECT * FROM access_changes WHERE request_id=?", (request_id,),
        ).fetchone()
        assert (legacy["status"], legacy["actor_id"], legacy["decided_by"]) == ("cancelled", 1, 3)
        assert legacy["decided_at"] and json.loads(legacy["payload"]) == payload
        assert conn.execute("SELECT count(*) FROM access_bindings").fetchone()[0] == 1
        assert conn.execute("SELECT status FROM owner_approvals").fetchone()[0] == "approved"


def test_audit_failure_rolls_back_the_change(setup):
    client, _ = setup
    role = _role("rd", "recipe.rd.approve")
    with closing(_conn()) as conn, conn:
        conn.execute(
            """CREATE TRIGGER reject_access_audit BEFORE INSERT ON access_changes
               BEGIN SELECT RAISE(ABORT, 'synthetic audit failure'); END""",
        )
    assert _submit(client, "create", role, "audit-retry-role").status_code == 409
    with closing(_conn()) as conn, conn:
        assert conn.execute("SELECT count(*) FROM access_packages").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM roles WHERE code=?", (role["code"],)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM access_changes").fetchone()[0] == 0
        conn.execute("DROP TRIGGER reject_access_audit")
    assert _submit(client, "create", role, "audit-retry-role").status_code == 200


def test_concurrent_idempotency_and_stale_package_edit(setup):
    payload = _role("rd", "recipe.rd.edit")

    def create():
        with closing(_conn()) as conn:
            return access.change(
                conn, issuer=1, request_id="concurrent-create", reference="fixture",
                action="create", payload=payload,
                expected={"before": None, "after": ["recipe.rd.edit"], "affected": []},
            )[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: create(), range(2))
    assert first == second
    role_id = first["role_id"]
    edit = {"role_id": role_id, "version": 1, "name": "Updated", "codes": payload["codes"]}
    with closing(_conn()) as conn:
        state = access.preview(conn, 1, "edit", edit)
    with closing(_conn()) as conn:
        access.change(conn, issuer=1, request_id="first-role-edit", reference="fixture",
                      action="edit", payload=edit, expected=state)
        with pytest.raises(access.AccessConflict):
            access.change(conn, issuer=1, request_id="stale-role-edit", reference="fixture",
                          action="edit", payload=edit, expected=state)
        assert conn.execute("SELECT version FROM access_packages").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM access_changes").fetchone()[0] == 2


def test_bad_brand_and_unknown_field_fail_closed(setup):
    client, _ = setup
    assert _submit(client, "create", _role("rd", "recipe.rd.edit"), "create-rd-role").status_code == 200
    with closing(_conn()) as conn:
        role_id = conn.execute("SELECT role_id FROM access_packages").fetchone()[0]
        with pytest.raises(ValueError, match="品牌"):
            access.preview(conn, 1, "bind", {**_bind(role_id), "brand": "fixture"})
        with pytest.raises(ValueError, match="缺少依赖"):
            access.preview(conn, 1, "create", _role("price", "item.lifecycle.store_supply.edit"))
    permissions = client.get("/admin/access/?format=json").json["permissions"]
    assert permissions["item.lifecycle.store_supply.edit"]["configurable_channels"] == ["mcp", "actor"]
    assert all("risk" not in meta for meta in permissions.values())


def test_expiry_next_web_request_and_no_rollback_resurrection(setup, monkeypatch):
    client, _ = setup
    _submit(client, "create", _role("rd", "recipe.rd.edit"), "create-expiry-role")
    with closing(_conn()) as conn:
        role_id = conn.execute("SELECT role_id FROM access_packages").fetchone()[0]
    _submit(client, "bind", _bind(role_id), "apply-expiry-role")
    _login(client, 2)
    assert client.get("/recipe-cost/recipes/new").status_code == 200
    monkeypatch.setattr(access, "utc_now", lambda: "2040-01-01T00:00:00Z")
    assert client.get("/recipe-cost/recipes/new").status_code == 302
    with closing(_conn()) as conn, conn:
        registered_down(conn)
        registered_up(conn)
        assert conn.execute("SELECT withdrawn_at,version FROM access_bindings").fetchone()[1] == 2
        assert conn.execute("SELECT count(*) FROM access_packages").fetchone()[0] == 1
    monkeypatch.setattr(access, "utc_now", lambda: "2030-01-01T00:00:00Z")
    _login(client, 2)
    assert client.get("/recipe-cost/recipes/new").status_code == 302
