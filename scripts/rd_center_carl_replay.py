"""Run the RD P0 acceptance scenarios on isolated synthetic SQLite databases."""

import csv
import io
import json
import re
import sqlite3
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

TS = "2000-01-01 00:00:00"
STORES = ("mock_a", "mock_b", "mock_c")


@contextmanager
def database(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.row_factory = sqlite3.Row
        yield conn


def field(response, name):
    assert response.status_code == 200
    match = re.search(fr'name="{name}" value="([^"]+)"', response.get_data(as_text=True))
    assert match, name
    return match[1]


def make_replay(root, override):
    import config
    import db
    from blueprints import forecast, procurement_digest

    master = root / "master.db"
    paths = {code: root / f"{code}.db" for code in ("mock_rd", *STORES, "mock_other_rd")}
    for module in (config, db):
        override(module, "MASTER_DB", master)
        override(module, "WAREHOUSE_DB_DIR", root)
    override(config, "DB_DIR", root)
    override(tempfile, "tempdir", str(root))
    override(forecast, "_start_scheduler", lambda: None)
    override(procurement_digest, "start_scheduler", lambda: None)
    db.init_master_db()
    for path in paths.values():
        db.init_warehouse_db(path)

    with database(master) as conn:
        conn.executemany(
            "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(idx, code, code, str(path), "rd" if code.endswith("rd") else "storefront", TS)
             for idx, (code, path) in enumerate(paths.items(), 1)],
        )
        conn.executemany(
            "INSERT INTO users (id, username, password_hash, is_admin, created_at) "
            "VALUES (?, ?, 'unused', ?, ?)",
            [(1, "mock_editor", 0, TS), (2, "mock_reader", 0, TS),
             (3, "mock_approver", 0, TS), (4, "mock_cost_reader", 0, TS),
             (5, "mock_platform", 1, TS), (6, "mock_other_editor", 0, TS)],
        )
        conn.executemany(
            "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, ?)",
            [(1, 1, "rd_research"), (1, 2, "viewer"), (1, 3, "viewer"),
             (2, 1, "staff"), (3, 1, "rd_approver"), (4, 1, "finance"),
             (6, 1, "rd_research"), (6, 5, "rd_research")],
        )
        canonical_id = conn.execute(
            "INSERT INTO canonical_items "
            "(canonical_sku, name, unit, status, created_from, created_at, updated_at) "
            "VALUES ('MOCK', 'Mock ingredient', 'kg', 'active', 'rd_manual', ?, ?)",
            (TS, TS),
        ).lastrowid
        conn.execute("UPDATE canonical_items SET selling_price=0 WHERE id=?", (canonical_id,))

    # Historical zeroes without source evidence are retained byte-for-byte.
    with database(paths[STORES[1]]) as conn:
        conn.execute(
            "INSERT INTO items (sku, name, category_id, unit, gram_per_unit, canonical_id, updated_at) "
            "VALUES ('MOCK', 'Mock ingredient', 1, 'kg', 1000, ?, ?)", (canonical_id, TS),
        )

    with database(paths["mock_rd"]) as conn:
        ingredient = conn.execute(
            "INSERT INTO items (sku, name, category_id, unit, gram_per_unit, "
            "unit_cost, selling_price, canonical_id, updated_at) "
            "VALUES ('MOCK', 'Mock ingredient', 1, 'kg', 1000, 40, 56, ?, ?)",
            (canonical_id, TS),
        ).lastrowid
    # app.py initializes a default app on import. Set all overrides first.
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True

    def client_for(user_id):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["warehouse_id"] = 1
        return client

    return app, master, paths, ingredient, [client_for(idx) for idx in range(1, 7)]


def run_replay(root, override):
    app, master, paths, ingredient, clients = make_replay(root, override)
    editor, reader, approver, cost_reader, platform, other_editor = clients
    form = {
        "name": "Mock recipe", "sale_price": "90", "bom_row_id": [""],
        "bom_item_id": [str(ingredient)], "bom_qty": ["1000"],
    }
    assert editor.post("/recipe-cost/ic-recipes/new", data=form).status_code == 302
    with database(paths["mock_rd"]) as conn:
        recipe_id = conn.execute("SELECT id FROM ic_recipes").fetchone()[0]
        line_id = conn.execute("SELECT id FROM ic_recipe_items").fetchone()[0]
    prefix = f"/recipe-cost/ic_recipe/{recipe_id}"
    history = f"{prefix}/versions"
    cost = f"/recipe-cost/api/cost/ic_recipe/{recipe_id}"
    edit = f"/recipe-cost/ic-recipes/{recipe_id}/edit"
    publish = f"/recipe-cost/ic-recipes/{recipe_id}/publish"

    def latest(table):
        with database(master) as conn:
            return conn.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 1").fetchone()

    def readback():
        response = platform.get(
            f"{prefix}/store-versions",
            query_string=[("warehouse_codes", code) for code in STORES]
            + [("format", "json")],
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data["business_adoption"] == "unverified"
        return [row["version"] for row in data["stores"]]

    def store_boms():
        with ExitStack() as stack:
            connections = [stack.enter_context(database(paths[code])) for code in STORES]
            return [conn.execute("SELECT qty_per_unit FROM ic_recipe_items").fetchone()[0]
                    for conn in connections]

    def receipt_counts():
        with ExitStack() as stack:
            connections = [stack.enter_context(database(paths[code])) for code in STORES]
            return [conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action='recipe_cost.store_apply'",
            ).fetchone()[0] for conn in connections]

    def submit(version, *, yield_g="800", client=editor):
        return client.post(f"{history}/{version}/submit", data={
            "draft_token": field(client.get(history), "draft_token"), "usable_yield_g": yield_g,
        })

    def approve(version, *, token=None, client=approver):
        data = {"draft_token": token or field(client.get(history), "draft_token")}
        return client.post(f"{history}/{version}/approve", data=data)

    def csv_row(response):
        assert response.status_code == 200
        return next(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))

    version1 = latest("recipe_versions")["id"]
    token = field(editor.get(history), "draft_token")
    # The same guarded POST routes reject an absent CSRF token when enabled.
    app.config["WTF_CSRF_FORCE_ENABLED"] = True
    try:
        assert approver.post(f"{history}/{version1}/approve",
                             data={"draft_token": token}).status_code == 400
        assert latest("recipe_versions")["status"] == "draft"
    finally:
        app.config["WTF_CSRF_FORCE_ENABLED"] = False
    staff_html = reader.get("/recipe-cost/ic-recipes").get_data(as_text=True)
    assert "Mock ingredient" in staff_html
    assert all(label not in staff_html for label in ("采购毛利", "rc-price-val", "export.csv"))
    assert reader.get(history).status_code == 200
    assert reader.get("/recipe-cost/overview").status_code == 403
    assert reader.get(cost).status_code == 403
    assert reader.post(edit, data=form).status_code == 403
    assert reader.post(f"{history}/{version1}/approve", data={"draft_token": token}).status_code == 403
    assert reader.post(publish, data={"version_id": version1}).status_code == 403
    assert cost_reader.get("/recipe-cost/overview").status_code == 200
    assert cost_reader.post(edit, data=form).status_code == 403
    assert editor.get(edit).status_code == 200
    assert b"data-selling-price" not in editor.get(edit).data
    assert editor.get(cost).status_code == 403
    assert approver.get(cost).status_code == 403
    assert editor.get(edit, query_string={"historical": 1}).status_code == 200
    assert b"data-selling-price" not in editor.get(edit, query_string={"historical": 1}).data
    assert approver.post(edit, data=form).status_code == 403
    assert editor.post(publish, data={"version_id": version1,
                                     "warehouse_codes": list(STORES)}).status_code == 403
    assert platform.post(publish, data={"version_id": version1,
                                       "warehouse_codes": list(STORES)}).status_code == 409
    assert latest("recipe_publish_events") is None

    assert approve(version1, token=token).status_code == 409
    assert submit(version1).status_code == 302
    assert "可用出成 800.0" in editor.get(history).get_data(as_text=True)
    token = field(approver.get(history), "draft_token")
    assert approve(version1, token=token, client=editor).status_code == 403
    # Give the same durable editor account both powers in this synthetic case.
    with database(master) as conn:
        conn.execute("UPDATE users SET is_admin=1 WHERE id=1")
    denied = approve(version1, token=token, client=editor)
    assert denied.status_code == 409 and "编辑者" in denied.get_json()["error"]
    with database(master) as conn:
        conn.execute("UPDATE users SET is_admin=0 WHERE id=1")
    with other_editor.session_transaction() as session:
        session["warehouse_id"] = 5
    assert other_editor.post(f"{history}/{version1}/submit", data={"draft_token": token}).status_code == 404
    assert other_editor.get(f"{history}/{version1}/preview",
                            query_string={"warehouse_codes": STORES[0]}).status_code == 404
    assert approve(version1).status_code == 302
    row = latest("recipe_versions")
    assert row["status"] == "approved"
    evidence = json.loads(row["snapshot_json"])["cost_freeze"]
    assert evidence == {"at": evidence["at"], "by": 3, "editor_id": 1,
                        "edited_at": row["created_at"], "version_id": version1}
    assert evidence["at"] and evidence["edited_at"]
    with database(paths["mock_rd"]) as conn:
        audit = conn.execute(
            "SELECT detail FROM audit_log WHERE action='recipe_cost.recipe_approve'",
        ).fetchone()
        assert json.loads(audit["detail"]) == evidence
    assert latest("recipe_publish_events") is None
    assert approve(version1, token=token).status_code == 409
    frozen = cost_reader.get(cost, query_string={"version_id": version1}).get_json()
    assert frozen["price_fields"] == {"purchase": "unit_cost", "supply": "selling_price"}
    assert frozen["batch_cost_purchase"] == 40
    assert frozen["unit_cost_per_kg_purchase"] == 50
    assert frozen["unit_cost_per_kg_supply"] == 70
    assert frozen["batch_cost_supply"] == 56
    with database(paths["mock_rd"]) as conn:
        conn.execute("UPDATE items SET unit_cost=80, selling_price=96 WHERE id=?", (ingredient,))
    assert cost_reader.get(cost).get_json() == frozen
    assert cost_reader.get(cost, query_string={"live": 1}).get_json()["batch_cost_purchase"] == 80

    card = cost_reader.get("/recipe-cost/ic-recipes").get_data(as_text=True)
    assert f"冻结取价 {frozen['price_at']}" in card
    assert "V1" in card and "¥40.00" in card and "¥70.00" in card and "¥80.00" not in card
    bom = f"/recipe-cost/ic-recipes/{recipe_id}/export.csv"
    exported = csv_row(cost_reader.get(bom))
    assert exported["version_id"] == str(version1)
    assert exported["price_at"] == frozen["price_at"]
    assert exported["completeness"] == "complete"
    assert float(exported["cost_purchase"]) == frozen["batch_cost_purchase"]
    assert float(exported["unit_cost_per_kg_supply"]) == frozen["unit_cost_per_kg_supply"]
    overview = csv_row(cost_reader.get("/recipe-cost/overview/export.csv"))
    assert overview["版本ID"] == exported["version_id"] and overview["取价时间"] == exported["price_at"]
    assert float(overview["采购成本"]) == frozen["batch_cost_purchase"]
    assert editor.get(bom).status_code == 403

    assert platform.post(publish, data={"version_id": version1,
                                       "warehouse_codes": list(STORES)}).status_code == 302
    assert readback() == [1, 1, 1]
    from mcp_server.data.warehouse import get_inventory_turnover

    with database(paths[STORES[0]]) as conn:
        assert get_inventory_turnover(conn, 1)["cogs_value"] is None
        prices = conn.execute("SELECT unit_cost, selling_price, canonical_synced_json FROM items").fetchone()
        assert tuple(prices[:2]) == ("", 0)
        assert json.loads(prices[2]) == {"selling_price": 0}
    with database(paths[STORES[1]]) as conn:
        assert tuple(conn.execute("SELECT unit_cost, selling_price FROM items").fetchone()) == (0, 0)
    stores = platform.get(f"{prefix}/store-versions", query_string=[
        ("warehouse_codes", code) for code in STORES
    ] + [("format", "json")]).get_json()["stores"]
    new_price_state, old_price_state = [store["item_price_states"][0] for store in stores[:2]]
    assert (new_price_state["unit_cost"], new_price_state["selling_price"]) == ("pending", "configured_zero")
    assert (old_price_state["unit_cost"], old_price_state["selling_price"]) == ("unknown", "unknown")
    edit_token = field(editor.get(edit), "edit_token")
    new_data = {**form, "edit_token": edit_token,
                "bom_row_id": [str(line_id)], "bom_qty": ["1100"]}
    assert editor.post(edit, data=new_data).status_code == 302
    version2 = latest("recipe_versions")["id"]
    assert submit(version2).status_code == 302
    old_approval_token = field(approver.get(history), "draft_token")
    assert editor.post(edit, data=new_data).status_code == 409
    new_data["edit_token"] = field(editor.get(edit), "edit_token")
    new_data["bom_qty"] = ["1200"]
    assert editor.post(edit, data=new_data).status_code == 302
    assert approve(version2, token=old_approval_token).status_code == 409
    assert submit(version2).status_code == 302
    assert approve(version2).status_code == 302

    preview = editor.get(f"{history}/{version2}/preview", query_string=[
        ("warehouse_codes", code) for code in STORES[:2]
    ])
    assert preview.status_code == 200
    html = preview.get_data(as_text=True)
    assert all(f'>{code}<' in html for code in STORES[:2])
    assert f'>{STORES[2]}<' not in html
    assert "BOM 有变化" in html
    assert "确认发布" not in html
    assert editor.get(f"{history}/{version2}/preview",
                      query_string={"warehouse_codes": STORES[2]}).status_code == 403
    assert reader.get(f"{history}/{version2}/preview",
                      query_string={"warehouse_codes": STORES[0]}).status_code == 403
    assert receipt_counts() == [1, 1, 1]

    with database(paths[STORES[1]]) as conn:
        conn.execute(
            "CREATE TRIGGER mock_failure BEFORE UPDATE ON ic_recipes "
            "BEGIN SELECT RAISE(ABORT, 'synthetic store write failure'); END",
        )
    app.config["DRY_RUN"] = True
    try:
        assert platform.post(publish, data={"version_id": version2,
                                         "warehouse_codes": list(STORES[:2])}).status_code == 409
        assert receipt_counts() == [1, 1, 1]
    finally:
        app.config["DRY_RUN"] = False
    assert platform.post(publish, data={"version_id": version2,
                                     "warehouse_codes": list(STORES[:2])}).status_code == 302
    event = latest("recipe_publish_events")
    assert event["status"] == "partial"
    assert readback() == [2, 1, 1]
    assert store_boms() == [1200, 1000, 1000]
    with database(master) as conn:
        statuses = conn.execute(
            "SELECT warehouse_code, status FROM recipe_publish_event_warehouses "
            "WHERE publish_event_id=? ORDER BY warehouse_code", (event["id"],),
        ).fetchall()
    assert [tuple(row) for row in statuses] == [(STORES[0], "success"), (STORES[1], "failed")]
    with database(paths[STORES[1]]) as conn:
        conn.execute("DROP TRIGGER mock_failure")
    action = f"{prefix}/events/{event['id']}"
    assert reader.post(f"{action}/retry").status_code == 403
    assert platform.post(f"{action}/retry").status_code == 302
    assert platform.post(f"{action}/retry").status_code == 409
    assert readback() == [2, 2, 1]
    assert receipt_counts() == [2, 2, 1]
    assert reader.post(f"{action}/revoke").status_code == 403
    assert platform.post(f"{action}/revoke").status_code == 302
    assert latest("recipe_publish_events")["status"] == "revoked"
    assert readback() == [1, 1, 1]
    assert store_boms() == [1000, 1000, 1000]
    assert receipt_counts() == [3, 3, 1]

    with database(paths["mock_rd"]) as conn:
        conn.execute("UPDATE items SET unit_cost='', selling_price=0, selling_price_updated_at='2000-01-01' WHERE id=?", (ingredient,))
    missing = cost_reader.get(cost, query_string={"live": 1}).get_json()
    assert missing["missing"] == ["missing_purchase_price"]
    assert missing["batch_cost_purchase"] is None
    assert missing["known_subtotal_purchase"] == 0
    assert missing["batch_cost_supply"] == 0
    missing_export = csv_row(cost_reader.get(bom, query_string={"live": 1}))
    assert missing_export["cost_purchase"] == "" and float(missing_export["cost_selling"]) == 0
    assert missing_export["completeness"] == "incomplete"
    assert "missing_purchase_price" not in staff_html
    with database(paths["mock_rd"]) as conn:
        conn.execute("UPDATE items SET gram_per_unit=0 WHERE id=?", (ingredient,))
    no_conversion = cost_reader.get(cost, query_string={"live": 1}).get_json()
    assert "missing_conversion" in no_conversion["missing"]
    assert no_conversion["unit_cost_per_kg_supply"] is None
    with database(paths["mock_rd"]) as conn:
        conn.execute("UPDATE items SET gram_per_unit=1000, unit_cost=40 WHERE id=?", (ingredient,))
    assert editor.post(edit, data={**new_data, "edit_token": field(editor.get(edit), "edit_token")}
                       ).status_code == 302
    version3 = latest("recipe_versions")["id"]
    assert submit(version3, yield_g="0").status_code == 302
    assert approve(version3).status_code == 302
    zero_yield = cost_reader.get(cost, query_string={"version_id": version3}).get_json()
    assert zero_yield["missing"] == ["zero_yield"]
    assert zero_yield["batch_cost_purchase"] == 48
    assert zero_yield["unit_cost_per_kg_purchase"] is None
    assert cost_reader.get(cost, query_string={"version_id": version1}).get_json() == frozen
    with database(paths[STORES[0]]) as conn:
        conn.execute("UPDATE ic_recipe_items SET qty_per_unit=999")
    drift = platform.get(
        f"{prefix}/store-versions",
        query_string={"warehouse_codes": STORES[0], "format": "json"},
    ).get_json()["stores"][0]
    assert drift["status"] == "changed_locally"
    assert "version_id" not in drift
    # The serving recipe uses the same traced path for a frozen base-reference BOM.
    assert editor.get("/recipe-cost/recipes/new").status_code == 200
    assert editor.post("/recipe-cost/recipes/new", data={
        "name": "Mock serving", "bom_row_id": [""], "bom_source_type": ["ic_recipe"],
        "bom_item_id": [""], "bom_ic_recipe_id": [str(recipe_id)], "bom_qty": ["300"],
    }).status_code == 302
    serving = latest("recipe_versions")
    serving_id, serving_version = serving["recipe_id"], serving["id"]
    serving_root = f"/recipe-cost/recipe/{serving_id}/versions"
    for action, actor in (("submit", editor), ("approve", approver)):
        assert actor.post(f"{serving_root}/{serving_version}/{action}", data={
            "draft_token": field(actor.get(serving_root), "draft_token"),
        }).status_code == 302
    serving_api = f"/recipe-cost/api/cost/recipe/{serving_id}"
    serving_cost = cost_reader.get(serving_api).get_json()
    assert serving_cost["batch_cost_purchase"] == 12
    assert serving_cost["batch_cost_supply"] == 0
    with database(paths["mock_rd"]) as conn:
        conn.execute("UPDATE items SET unit_cost=99 WHERE id=?", (ingredient,))
    serving_csv = csv_row(cost_reader.get(f"/recipe-cost/recipes/{serving_id}/export.csv"))
    assert serving_csv["source_type"] == "ic_recipe"
    assert serving_csv["version_id"] == str(serving_version)
    assert float(serving_csv["cost_purchase"]) == serving_cost["batch_cost_purchase"]
    assert serving_csv["price_at"] == serving_cost["price_at"]
    serving_card = cost_reader.get("/recipe-cost/recipes").get_data(as_text=True)
    assert "Mock serving" in serving_card and "¥12.00" in serving_card
    return {
        "C1": {"limited_editor_save_history_submit_preview": True, "staff_read": 200,
               "cost_export_publish_denied_to_editor": 403, "preview_out_of_grant": 403,
               "cross_rd_version": 404, "self_approve_with_both_grants": 409,
               "independent_approve": 302, "durable_approval_audit": True,
               "stale_edit_and_approve": 409, "second_approve": 409, "missing_csrf": 400},
        "C2": {"batch_purchase": 40, "batch_supply": 56, "yield_kg": 0.8,
               "purchase_per_kg": 50, "supply_per_kg": 70, "live_purchase_after_change": 80,
               "missing_purchase": None, "true_zero_supply": 0,
               "missing_conversion": True, "zero_yield_unit_cost": None,
               "cards_bom_overview_api_frozen_alignment": True,
               "serving_base_reference_frozen_purchase": 12,
               "new_store_purchase": "pending", "new_store_supply": "configured_zero",
               "preexisting_legacy_store_zeroes": "unknown"},
        "C3": {"preview": ["A", "B"], "after_publish": [2, 1, 1],
               "after_retry": [2, 2, 1], "after_revoke": [1, 1, 1],
               "store_drift": "changed_locally", "business_adoption": "unverified"},
    }


def main():
    if not __debug__:
        raise SystemExit("Run the replay with Python assertions enabled.")
    with TemporaryDirectory(prefix="dailycheck-carl-replay-") as directory, ExitStack() as stack:
        result = run_replay(
            Path(directory),
            lambda module, name, value: stack.enter_context(patch.object(module, name, value)),
        )
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
