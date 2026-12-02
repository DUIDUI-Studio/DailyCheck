"""Seed an *isolated* P1 synth DB (not the shared wdg-systemd mount).

Creates RD / approver / store A·B·C accounts, V2 with SOP+food-safety,
A adopted, B pending_ack, C unauthorized, trial 40/0.8→50, inspection→V3,
plus a deliberate gap sample for pending_confirm reasons.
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

TS = "2026-12-01 00:00:00"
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
    for mod in ("config", "db"):
        sys.modules.pop(mod, None)
    import config
    import db

    assert Path(config.MASTER_DB) == db_dir / "master.db"
    paths = prepare_paths(db_dir)
    db.init_master_db()
    with closing(database(config.MASTER_DB)) as master, master:
        db.reseed_builtin_roles(master)

    for path in paths.values():
        db.init_warehouse_db(path)

    passwords = {
        name: secrets.token_urlsafe(14)
        for name in (
            "carl_rd_editor",
            "carl_rd_approver",
            "carl_cost_viewer",
            "carl_platform",
            "carl_store_a",
            "carl_store_b",
            "carl_store_c",
        )
    }

    with closing(database(config.MASTER_DB)) as master, master:
        master.executemany(
            "INSERT INTO warehouses (code, name, db_path, warehouse_type, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                ("mock_rd", "合成研发仓", str(paths["mock_rd"]), "rd", TS),
                ("mock_a", "模拟门店 A", str(paths["mock_a"]), "storefront", TS),
                ("mock_b", "模拟门店 B", str(paths["mock_b"]), "storefront", TS),
                ("mock_c", "模拟门店 C", str(paths["mock_c"]), "storefront", TS),
            ],
        )
        for username, is_admin in (
            ("carl_rd_editor", 0),
            ("carl_rd_approver", 0),
            ("carl_cost_viewer", 0),
            ("carl_platform", 1),
            ("carl_store_a", 0),
            ("carl_store_b", 0),
            ("carl_store_c", 0),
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
                (ids["carl_rd_approver"], wh["mock_rd"], "rd_approver"),
                (ids["carl_cost_viewer"], wh["mock_rd"], "finance"),
                (ids["carl_store_a"], wh["mock_a"], "manager"),
                (ids["carl_store_b"], wh["mock_b"], "manager"),
                (ids["carl_store_c"], wh["mock_c"], "manager"),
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
    from blueprints import rd_p1_pure as p1

    with patch.object(forecast, "_start_scheduler", lambda: None), patch.object(
        procurement_digest, "start_scheduler", lambda: None,
    ):
        app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    def client_for(user_id, warehouse_id):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["warehouse_id"] = warehouse_id
        return client

    editor = client_for(ids["carl_rd_editor"], wh["mock_rd"])
    approver = client_for(ids["carl_rd_approver"], wh["mock_rd"])
    platform = client_for(ids["carl_platform"], wh["mock_rd"])
    store_a = client_for(ids["carl_store_a"], wh["mock_a"])

    form = {
        "name": "合成基料P1验收样例",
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

    def approve(version_id, client=approver, history_url=None):
        hist = history_url or history
        return client.post(
            f"{hist}/{version_id}/approve",
            data={"draft_token": field(client.get(hist), "draft_token")},
        )

    v1 = latest("recipe_versions")["id"]
    assert submit(v1).status_code == 302
    assert approve(v1).status_code == 302
    assert platform.post(
        publish, data={"version_id": v1, "warehouse_codes": list(STORES)},
    ).status_code == 302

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

    # Trial on V2 (1 kg feed / 0.8 kg yield / 40 → 50).
    assert editor.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/trials",
        data={
            "batch_code": "TB-P1-001",
            "ing_name": ["合成全脂奶"],
            "ing_qty": ["1"],
            "ing_unit": ["kg"],
            "target_yield_kg": "0.8",
            "actual_yield_kg": "0.8",
            "purchase_batch_cost": "40",
            "blind_score": "4.5",
            "deviation_note": "出成达标",
            "disposition": "proceed",
            "change_reason": "P1 合成正例",
        },
    ).status_code == 302

    # SOP + food safety on V2.
    assert editor.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/sop",
        data={
            "sop_code": "SOP-SYN-V2",
            "sop_version": "2",
            "allergens": "牛奶",
            "content_summary": "同版 SOP V2",
        },
    ).status_code == 302
    assert approver.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/food-safety",
        data={},
    ).status_code == 302

    # Configure A/B; ack A only.
    for code in ("mock_a", "mock_b"):
        assert editor.post(
            f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/adoptions",
            data={"action": "configure", "warehouse_code": code},
        ).status_code == 302
    assert store_a.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/adoptions",
        data={"action": "ack", "warehouse_code": "mock_a", "training_completed": "1"},
    ).status_code == 302

    # Gap sample recipe: wrong SOP version + missing food safety → pending_confirm.
    gap_form = {
        "name": "合成缺陷演示基料",
        "sale_price": "90",
        "bom_row_id": [""],
        "bom_item_id": [str(ingredient)],
        "bom_qty": ["1000"],
    }
    assert editor.post("/recipe-cost/ic-recipes/new", data=gap_form).status_code == 302
    with closing(database(paths["mock_rd"])) as conn:
        gap_recipe_id = conn.execute(
            "SELECT id FROM ic_recipes WHERE name=?", ("合成缺陷演示基料",),
        ).fetchone()[0]
    gap_history = f"/recipe-cost/ic_recipe/{gap_recipe_id}/versions"
    gap_v = latest("recipe_versions")["id"]
    assert editor.post(
        f"{gap_history}/{gap_v}/submit",
        data={
            "draft_token": field(editor.get(gap_history), "draft_token"),
            "usable_yield_g": "800",
        },
    ).status_code == 302
    assert approve(gap_v, history_url=gap_history).status_code == 302
    # Intentionally bind SOP V1 onto recipe V1 is ok; create V2-like mismatch by
    # binding sop_version=9 on this version 1 after bumping — bind wrong version number.
    with closing(database(config.MASTER_DB)) as master, master:
        p1.ensure_p1_tables(master)
        # Force version number display mismatch: bind sop_version=2 while recipe is V1.
        p1.bind_sop(
            master, gap_v,
            sop_code="SOP-GAP",
            sop_version=2,
            allergens=["牛奶"],
            content_summary="故意错版绑定",
        )
        # No food safety sign.
        p1.configure_store_adoption(master, gap_v, "mock_a", user_id=ids["carl_rd_editor"])

    # Inspection on adopted A → new V3 → retire V2.
    assert store_a.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/inspections",
        data={
            "action": "file",
            "warehouse_code": "mock_a",
            "finding": "口感偏淡，建议微调乳脂",
        },
    ).status_code == 302
    edit_token = field(editor.get(edit), "edit_token")
    assert editor.post(
        edit,
        data={
            **form,
            "edit_token": edit_token,
            "bom_row_id": [str(line_id)],
            "bom_qty": ["1100"],
        },
    ).status_code == 302
    v3 = latest("recipe_versions")["id"]
    assert submit(v3).status_code == 302
    assert approve(v3).status_code == 302
    with closing(database(config.MASTER_DB)) as master:
        fb = master.execute(
            "SELECT id FROM store_inspection_feedback WHERE recipe_version_id=? ORDER BY id DESC LIMIT 1",
            (v2,),
        ).fetchone()[0]
    # Link on same chain only; old V2 must NOT retire until V3 is effective at mock_a.
    assert editor.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/inspections",
        data={
            "action": "revise",
            "feedback_id": str(fb),
            "resulting_version_id": str(v3),
        },
    ).status_code == 302
    with closing(database(config.MASTER_DB)) as master:
        assert master.execute(
            "SELECT status FROM recipe_versions WHERE id=?", (v2,),
        ).fetchone()[0] != "superseded"

    # Bind SOP/food-safety on V3, publish, configure+ack at inspecting store, then retire.
    assert editor.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/sop",
        data={
            "sop_code": "SOP-SYN-V3",
            "sop_version": "3",
            "allergens": "牛奶",
            "content_summary": "抽检改版后 SOP",
        },
    ).status_code == 302
    assert approver.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/food-safety",
        data={},
    ).status_code == 302
    assert platform.post(
        publish,
        data={
            "version_id": str(v3),
            "warehouse_codes": ["mock_a"],
            "summary": "V3 写入获准门店配方库（非 Gene 上架）",
        },
    ).status_code == 302
    assert editor.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/adoptions",
        data={"action": "configure", "warehouse_code": "mock_a"},
    ).status_code == 302
    assert store_a.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/adoptions",
        data={"action": "ack", "warehouse_code": "mock_a", "training_completed": "1"},
    ).status_code == 302
    assert editor.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/inspections",
        data={"action": "retire", "feedback_id": str(fb)},
    ).status_code == 302

    with closing(database(config.MASTER_DB)) as master:
        p1.ensure_p1_tables(master)
        a = p1.store_adoption_status(master, v2, "mock_a")
        b = p1.store_adoption_status(master, v2, "mock_b")
        c = p1.store_adoption_status(master, v2, "mock_c")
        gap = p1.store_adoption_status(master, gap_v, "mock_a")
        trial = p1.list_trial_batches(master, v2)[0]
        cost = p1.freeze_cost_from_trial(
            purchase_batch_cost=float(trial["purchase_batch_cost"]),
            actual_yield_kg=float(trial["actual_yield_kg"]),
        )
        hist = p1.historical_version_packet(master, v2)
        v2_row = master.execute(
            "SELECT status, published_at, snapshot_json FROM recipe_versions WHERE id=?",
            (v2,),
        ).fetchone()
        v3_row = master.execute(
            "SELECT status, published_at, version FROM recipe_versions WHERE id=?",
            (v3,),
        ).fetchone()
        v2_retired = (json.loads(v2_row["snapshot_json"] or "{}").get("retired") or {}).get("at")
        handoff_v3 = p1.gene_handoff_fields(master, v3, ["mock_a", "mock_b", "mock_c"])
        insp = p1.list_inspections(master, v2)

    assert a["business_adoption"] == "adopted"
    assert b["business_adoption"] == "pending_ack"
    assert c["business_adoption"] == "not_in_scope"
    assert gap["business_adoption"] == "pending_confirm"
    assert cost["unit_cost_per_kg_purchase"] == 50
    assert hist["sop"] and hist["trials"] and hist["adoptions"] and hist["approval"]
    assert v2_row["status"] == "superseded"
    assert v2_retired
    assert v3_row["status"] == "published"
    assert v3_row["published_at"]
    assert v3_row["version"] == 3
    assert handoff_v3["business_version"] == 3
    assert handoff_v3["published_at"]
    assert insp and insp[0]["resulting_business_version"] == "V3"

    # Open walkthrough sample: published, configured for A, unfinished submits for Carl.
    walk_form = {
        "name": "合成待办样例P1",
        "sale_price": "88",
        "bom_row_id": [""],
        "bom_item_id": [str(ingredient)],
        "bom_qty": ["1000"],
    }
    assert editor.post("/recipe-cost/ic-recipes/new", data=walk_form).status_code == 302
    with closing(database(paths["mock_rd"])) as conn:
        walk_recipe_id = conn.execute(
            "SELECT id FROM ic_recipes WHERE name=?", ("合成待办样例P1",),
        ).fetchone()[0]
    walk_history = f"/recipe-cost/ic_recipe/{walk_recipe_id}/versions"
    walk_edit = f"/recipe-cost/ic-recipes/{walk_recipe_id}/edit"
    walk_v = latest("recipe_versions")["id"]
    assert editor.post(
        f"{walk_history}/{walk_v}/submit",
        data={
            "draft_token": field(editor.get(walk_history), "draft_token"),
            "usable_yield_g": "800",
        },
    ).status_code == 302
    assert approve(walk_v, history_url=walk_history).status_code == 302
    assert platform.post(
        f"/recipe-cost/ic-recipes/{walk_recipe_id}/publish",
        data={
            "version_id": str(walk_v),
            "warehouse_codes": ["mock_a"],
            "summary": "待办样例写入 mock_a",
        },
    ).status_code == 302
    assert editor.post(
        f"/recipe-cost/ic_recipe/{walk_recipe_id}/versions/{walk_v}/adoptions",
        data={"action": "configure", "warehouse_code": "mock_a"},
    ).status_code == 302
    # Intentionally leave: no SOP/food-safety, no trial, no store ack, no inspection.

    port = int(os.environ.get("RD_P1_SYNTH_PORT", "5108"))
    meta = {
        "url": f"http://127.0.0.1:{port}",
        "port": port,
        "db_dir": str(db_dir.resolve()),
        "select_warehouse": "合成研发仓 (mock_rd)",
        "recipe": "合成基料P1验收样例",
        "recipe_id": recipe_id,
        "gap_recipe_id": gap_recipe_id,
        "walkthrough_recipe_id": walk_recipe_id,
        "walkthrough_version_id": walk_v,
        "version_ids": {
            "v1": v1, "v2": v2, "v3": v3, "gap": gap_v, "walk": walk_v,
        },
        "business_versions": {"v2": 2, "v3": 3},
        "effective_times": {
            "v3_published_at": v3_row["published_at"],
            "v2_retired_at": v2_retired,
        },
        "expected": {
            "adoption_abc": {
                "mock_a": "adopted",
                "mock_b": "pending_ack",
                "mock_c": "not_in_scope",
            },
            "gap_pending_confirm": True,
            "trial_unit_cost_per_kg": 50,
            "v2_history_readable_after_v3": True,
            "v3_published": True,
            "inspection_resulting_business_version": "V3",
            "walkthrough_pending": True,
        },
        "usernames": {
            "editor": "carl_rd_editor",
            "approver": "carl_rd_approver",
            "cost": "carl_cost_viewer",
            "platform": "carl_platform",
            "store_a": "carl_store_a",
            "store_b": "carl_store_b",
            "store_c": "carl_store_c",
        },
        "passwords": passwords,
        "roles": {
            "carl_rd_editor": "rd_research@mock_rd",
            "carl_rd_approver": "rd_approver@mock_rd（独立批准+食安）",
            "carl_store_a": "manager@mock_a（已采用签收）",
            "carl_store_b": "manager@mock_b（待签）",
            "carl_store_c": "manager@mock_c（对照无权采用）",
        },
        "click_paths": {
            "adoptions_v2": f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/adoptions",
            "adoptions_v3": f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/adoptions",
            "gap_adoptions": f"/recipe-cost/ic_recipe/{gap_recipe_id}/versions/{gap_v}/adoptions",
            "trials_v2": f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/trials",
            "history_v2": f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/history-packet",
            "inspections_v2": f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/inspections",
            "gene_handoff_v3": f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/gene-handoff",
            "gene_handoff_v2": f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/gene-handoff",
            "walk_trials": f"/recipe-cost/ic_recipe/{walk_recipe_id}/versions/{walk_v}/trials",
            "walk_sop": f"/recipe-cost/ic_recipe/{walk_recipe_id}/versions/{walk_v}/sop",
            "walk_adoptions": (
                f"/recipe-cost/ic_recipe/{walk_recipe_id}/versions/{walk_v}/adoptions"
            ),
            "walk_inspections": (
                f"/recipe-cost/ic_recipe/{walk_recipe_id}/versions/{walk_v}/inspections"
            ),
            "walk_edit": walk_edit,
            "walk_history": walk_history,
        },
        "seeded_at": datetime.now(timezone.utc).isoformat(),
        "note": "Isolated synth ONLY. Not shared wdg-systemd mount. No prod deploy.",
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
        "port": port,
        "recipe_id": recipe_id,
        "version_ids": meta["version_ids"],
        "adoption_abc": meta["expected"]["adoption_abc"],
        "trial_unit_cost_per_kg": 50,
        "click_paths": meta["click_paths"],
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
