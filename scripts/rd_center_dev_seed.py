"""Seed durable synthetic DBs for RD P0 Carl UI acceptance on wdg-systemd.

Writes under --db-dir (default: $DAILYCHECK_DB_DIR or ./db). Leaves a private
credential envelope at --envelope (chmod 600). Does not print password values.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from werkzeug.security import generate_password_hash

TS = "2026-11-30 00:00:00"
STORES = ("mock_a", "mock_b", "mock_c")


def database(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def field(response, name):
    import re

    assert response.status_code == 200, response.status_code
    match = re.search(fr'name="{name}" value="([^"]+)"', response.get_data(as_text=True))
    assert match, name
    return match[1]


def prepare_paths(db_dir: Path) -> dict[str, Path]:
    wh_dir = db_dir / "warehouses"
    db_dir.mkdir(parents=True, exist_ok=True)
    wh_dir.mkdir(parents=True, exist_ok=True)
    for path in [db_dir / "master.db", *wh_dir.glob("mock_*.db")]:
        path.unlink(missing_ok=True)
    return {
        "mock_rd": wh_dir / "mock_rd.db",
        **{code: wh_dir / f"{code}.db" for code in STORES},
    }


def seed(db_dir: Path, envelope: Path) -> dict:
    os.environ["DAILYCHECK_DB_DIR"] = str(db_dir.resolve())
    # Ensure config/db pick up the env before create_app.
    if "config" in sys.modules:
        del sys.modules["config"]
    if "db" in sys.modules:
        del sys.modules["db"]
    import config
    import db

    assert Path(config.MASTER_DB) == db_dir / "master.db"
    paths = prepare_paths(db_dir)
    db.init_master_db()
    with closing(database(config.MASTER_DB)) as master, master:
        db.reseed_builtin_roles(master)

    for path in paths.values():
        db.init_warehouse_db(path)

    passwords = {name: secrets.token_urlsafe(14) for name in (
        "carl_rd_editor", "carl_rd_approver", "carl_cost_viewer", "carl_platform",
    )}

    # Persist container-visible paths when seeding for wdg-systemd (/opt/dailycheck).
    container_db = Path("/opt/dailycheck/db")
    def db_path_for(code: str) -> str:
        host = str(paths[code])
        if str(db_dir).endswith("/db") or db_dir.name == "db":
            return str(container_db / "warehouses" / f"{code}.db")
        return host

    with closing(database(config.MASTER_DB)) as master, master:
        master.executemany(
            "INSERT INTO warehouses (code, name, db_path, warehouse_type, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                ("mock_rd", "合成研发仓", db_path_for("mock_rd"), "rd", TS),
                ("mock_a", "模拟门店 A", db_path_for("mock_a"), "storefront", TS),
                ("mock_b", "模拟门店 B", db_path_for("mock_b"), "storefront", TS),
                ("mock_c", "模拟门店 C", db_path_for("mock_c"), "storefront", TS),
            ],
        )
        for username, is_admin in (
            ("carl_rd_editor", 0),
            ("carl_rd_approver", 0),
            ("carl_cost_viewer", 0),
            ("carl_platform", 1),
        ):
            master.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at) "
                "VALUES (?, ?, ?, ?)",
                (username, generate_password_hash(passwords[username]), is_admin, TS),
            )
        ids = {r["username"]: r["id"] for r in master.execute("SELECT id, username FROM users")}
        wh = {r["code"]: r["id"] for r in master.execute("SELECT id, code FROM warehouses")}
        master.executemany(
            "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, ?)",
            [
                (ids["carl_rd_editor"], wh["mock_rd"], "rd_research"),
                (ids["carl_rd_editor"], wh["mock_a"], "viewer"),
                (ids["carl_rd_editor"], wh["mock_b"], "viewer"),
                (ids["carl_rd_editor"], wh["mock_c"], "viewer"),
                (ids["carl_rd_approver"], wh["mock_rd"], "rd_approver"),
                (ids["carl_cost_viewer"], wh["mock_rd"], "finance"),
            ],
        )
        canonical_id = master.execute(
            "INSERT INTO canonical_items "
            "(canonical_sku, name, unit, status, selling_price, created_from, "
            "created_at, updated_at) "
            "VALUES ('SYN-MILK', '合成全脂奶', 'kg', 'active', 0, 'rd_manual', ?, ?)",
            (TS, TS),
        ).lastrowid

    with closing(database(paths["mock_b"])) as conn, conn:
        conn.execute(
            "INSERT INTO items (sku, name, category_id, unit, gram_per_unit, "
            "canonical_id, updated_at) "
            "VALUES ('SYN-MILK', '合成全脂奶', 1, 'kg', 1000, ?, ?)",
            (canonical_id, TS),
        )

    with closing(database(paths["mock_rd"])) as conn, conn:
        ingredient = conn.execute(
            "INSERT INTO items (sku, name, category_id, unit, gram_per_unit, "
            "unit_cost, selling_price, canonical_id, updated_at) "
            "VALUES ('SYN-MILK', '合成全脂奶', 1, 'kg', 1000, 40, 56, ?, ?)",
            (canonical_id, TS),
        ).lastrowid

    from unittest.mock import patch

    import blueprints.forecast as forecast
    import blueprints.procurement_digest as procurement_digest
    from app import create_app

    with patch.object(forecast, "_start_scheduler", lambda: None), patch.object(
        procurement_digest, "start_scheduler", lambda: None,
    ):
        app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    def client_for(user_id, warehouse_id=1):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["warehouse_id"] = warehouse_id
        return client

    editor = client_for(ids["carl_rd_editor"])
    approver = client_for(ids["carl_rd_approver"])
    platform = client_for(ids["carl_platform"])
    cost = client_for(ids["carl_cost_viewer"])

    form = {
        "name": "合成基料验收样例",
        "sale_price": "90",
        "bom_row_id": [""],
        "bom_item_id": [str(ingredient)],
        "bom_qty": ["1000"],
    }
    assert editor.post("/recipe-cost/ic-recipes/new", data=form).status_code == 302
    with closing(database(paths["mock_rd"])) as conn:
        recipe_id = conn.execute("SELECT id FROM ic_recipes").fetchone()[0]
        line_id = conn.execute("SELECT id FROM ic_recipe_items").fetchone()[0]

    history = f"/recipe-cost/ic_recipe/{recipe_id}/versions"
    publish = f"/recipe-cost/ic-recipes/{recipe_id}/publish"
    edit = f"/recipe-cost/ic-recipes/{recipe_id}/edit"

    def latest(table):
        with closing(database(config.MASTER_DB)) as conn:
            return conn.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 1").fetchone()

    def submit(version_id, client=editor, yield_g="800"):
        return client.post(
            f"{history}/{version_id}/submit",
            data={
                "draft_token": field(client.get(history), "draft_token"),
                "usable_yield_g": yield_g,
            },
        )

    def approve(version_id, client=approver):
        return client.post(
            f"{history}/{version_id}/approve",
            data={"draft_token": field(client.get(history), "draft_token")},
        )

    v1 = latest("recipe_versions")["id"]
    assert submit(v1).status_code == 302
    assert approve(v1).status_code == 302
    frozen = cost.get(
        f"/recipe-cost/api/cost/ic_recipe/{recipe_id}",
        query_string={"version_id": v1},
    ).get_json()
    assert frozen["unit_cost_per_kg_purchase"] == 50
    assert frozen["unit_cost_per_kg_supply"] == 70
    assert platform.post(
        publish, data={"version_id": v1, "warehouse_codes": list(STORES)},
    ).status_code == 302

    # Create approved V2 (1200g) and publish to A/B only; C stays on V1 for Carl demo.
    edit_token = field(editor.get(edit), "edit_token")
    assert editor.post(
        edit,
        data={
            **form,
            "edit_token": edit_token,
            "bom_row_id": [str(line_id)],
            "bom_qty": ["1200"],
        },
    ).status_code == 302
    v2 = latest("recipe_versions")["id"]
    assert submit(v2).status_code == 302
    assert approve(v2).status_code == 302
    assert platform.post(
        publish, data={"version_id": v2, "warehouse_codes": ["mock_a", "mock_b"]},
    ).status_code == 302

    store_versions = platform.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/store-versions",
        query_string=[("warehouse_codes", c) for c in STORES] + [("format", "json")],
    ).get_json()
    assert [row["version"] for row in store_versions["stores"]] == [2, 2, 1]

    meta = {
        "url": "http://localhost:8080",
        "select_warehouse": "合成研发仓 (mock_rd)",
        "recipe": "合成基料验收样例",
        "expected": {
            "purchase_per_kg": 50,
            "supply_per_kg": 70,
            "store_versions_abc": [2, 2, 1],
            "business_adoption": "unverified",
        },
        "usernames": {
            "editor": "carl_rd_editor",
            "approver": "carl_rd_approver",
            "cost": "carl_cost_viewer",
            "platform": "carl_platform",
        },
        "passwords": passwords,
        "roles": {
            "carl_rd_editor": "rd_research@mock_rd; viewer@mock_a/b（无成本、无批准、无发布）",
            "carl_rd_approver": "rd_approver@mock_rd（禁自审）",
            "carl_cost_viewer": "finance@mock_rd（report.cost.view）",
            "carl_platform": "平台管理员（仅工程发布/重试/撤回演示；Carl 业务验收可不使用）",
        },
        "db_dir": str(db_dir.resolve()),
        "recipe_id": recipe_id,
        "version_ids": {"v1": v1, "v2": v2},
        "seeded_at": datetime.now(timezone.utc).isoformat(),
        "note": "Synthetic ONLY. Deliver passwords via approved private channel; never paste into public chat.",
    }
    envelope.parent.mkdir(parents=True, exist_ok=True)
    envelope.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(envelope, 0o600)
    except OSError:
        pass

    public = {
        "ok": True,
        "db_dir": str(db_dir.resolve()),
        "envelope": str(envelope),
        "usernames": list(passwords),
        "recipe_id": recipe_id,
        "store_versions_abc": [2, 2, 1],
        "unit_costs": {"purchase": 50, "supply": 70},
    }
    print(json.dumps(public, ensure_ascii=False))
    return public


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-dir", type=Path, required=True)
    parser.add_argument("--envelope", type=Path, required=True)
    args = parser.parse_args(argv)
    seed(args.db_dir.resolve(), args.envelope.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
