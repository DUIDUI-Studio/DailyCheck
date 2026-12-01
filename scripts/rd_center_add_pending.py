"""Add independent pending recipe versions without resetting published V1/V2 samples.

Creates:
  - one submitted draft (for engineering page-approve verification), then
  - after --spare, a second submitted draft left pending for Carl final review.

Does not print passwords. Reads credentials only from the private envelope path.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def field(response, name: str) -> str:
    assert response.status_code == 200, response.status_code
    match = re.search(fr'name="{name}" value="([^"]+)"', response.get_data(as_text=True))
    assert match, name
    return match[1]


def database(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def latest_version(master_db: Path):
    with closing(database(master_db)) as conn:
        return conn.execute(
            "SELECT * FROM recipe_versions ORDER BY id DESC LIMIT 1"
        ).fetchone()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-dir", type=Path, required=True)
    parser.add_argument("--envelope", type=Path, required=True)
    parser.add_argument("--recipe-id", type=int, default=1)
    parser.add_argument("--bom-qty", default="1300")
    parser.add_argument("--spare-qty", default="1400")
    parser.add_argument(
        "--spare", action="store_true",
        help="Also create a second submitted pending version for final review",
    )
    parser.add_argument(
        "--approve-first", action="store_true",
        help="Approve the first pending via test client (prefer browser for Carl path)",
    )
    args = parser.parse_args(argv)

    db_dir = args.db_dir.resolve()
    os.environ["DAILYCHECK_DB_DIR"] = str(db_dir)
    for mod in ("config", "db", "app"):
        sys.modules.pop(mod, None)

    if not args.envelope.is_file():
        raise SystemExit(f"missing envelope: {args.envelope}")
    # User ids come from DB; envelope path kept as operator gate (no password use).
    master_db = db_dir / "master.db"
    with closing(database(master_db)) as master:
        ids = {r["username"]: r["id"] for r in master.execute("SELECT id, username FROM users")}
        wh = {r["code"]: r["id"] for r in master.execute("SELECT id, code FROM warehouses")}
        line = None
    with closing(database(db_dir / "warehouses" / "mock_rd.db")) as wh_db:
        line = wh_db.execute("SELECT id FROM ic_recipe_items WHERE ic_recipe_id=?",
                             (args.recipe_id,)).fetchone()
        assert line, "missing bom line"
        line_id = line["id"]
        name = wh_db.execute(
            "SELECT name FROM ic_recipes WHERE id=?", (args.recipe_id,),
        ).fetchone()["name"]

    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    def client_for(user_id, warehouse_id=None):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["warehouse_id"] = warehouse_id or wh["mock_rd"]
        return client

    editor = client_for(ids["carl_rd_editor"])
    history = f"/recipe-cost/ic_recipe/{args.recipe_id}/versions"
    edit = f"/recipe-cost/ic-recipes/{args.recipe_id}/edit"

    def create_submitted(qty: str) -> int:
        before = latest_version(master_db)["id"]
        edit_token = field(editor.get(edit), "edit_token")
        resp = editor.post(
            edit,
            data={
                "name": name,
                "sale_price": "90",
                "edit_token": edit_token,
                "bom_row_id": [str(line_id)],
                "bom_item_id": [""],
                "bom_qty": [qty],
            },
        )
        assert resp.status_code == 302, resp.status_code
        version = latest_version(master_db)
        assert version["id"] > before
        assert version["status"] == "draft"
        draft_token = field(editor.get(history), "draft_token")
        submit = editor.post(
            f"{history}/{version['id']}/submit",
            data={"draft_token": draft_token, "usable_yield_g": "800"},
        )
        assert submit.status_code == 302, submit.status_code
        refreshed = latest_version(master_db)
        assert refreshed["id"] == version["id"]
        snap = json.loads(refreshed["snapshot_json"])
        assert snap.get("submission"), "expected submitted draft"
        return int(version["id"])

    first_id = create_submitted(args.bom_qty)
    result = {
        "ok": True,
        "recipe_id": args.recipe_id,
        "pending_for_eng_approve": first_id,
        "v1_v2_preserved": True,
    }

    if args.approve_first:
        approver = client_for(ids["carl_rd_approver"])
        token = field(approver.get(history), "draft_token")
        assert approver.post(
            f"{history}/{first_id}/approve",
            data={"draft_token": token},
        ).status_code == 302
        with closing(database(master_db)) as conn:
            row = conn.execute(
                "SELECT id, version, status FROM recipe_versions WHERE id=?",
                (first_id,),
            ).fetchone()
            snap = json.loads(
                conn.execute(
                    "SELECT snapshot_json FROM recipe_versions WHERE id=?",
                    (first_id,),
                ).fetchone()[0]
            )
        result["approved"] = {
            "id": row["id"], "version": row["version"], "status": row["status"],
            "approver_user_id": snap.get("cost_freeze", {}).get("by"),
        }

    if args.spare:
        spare_id = create_submitted(args.spare_qty)
        result["pending_for_carl_review"] = spare_id

    # Confirm published/superseded samples still present.
    with closing(database(master_db)) as conn:
        statuses = {
            r["version"]: r["status"]
            for r in conn.execute(
                "SELECT version, status FROM recipe_versions WHERE recipe_id=? ORDER BY version",
                (args.recipe_id,),
            )
        }
    result["version_statuses"] = statuses
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
