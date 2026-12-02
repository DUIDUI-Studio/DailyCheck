"""Subprocess probe for P1 synth seed + HTTP surfaces (no shared pytest pollution)."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from scripts.rd_p1_synth_seed import seed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-dir", type=Path, required=True)
    parser.add_argument("--envelope", type=Path, required=True)
    args = parser.parse_args(argv)

    db_dir = args.db_dir.resolve()
    envelope = args.envelope.resolve()
    public = seed(db_dir, envelope)
    assert public["adoption_abc"] == {
        "mock_a": "adopted",
        "mock_b": "pending_ack",
        "mock_c": "not_in_scope",
    }
    assert public["trial_unit_cost_per_kg"] == 50
    meta = json.loads(envelope.read_text(encoding="utf-8"))
    assert meta["passwords"]
    assert meta["click_paths"]["adoptions_v2"]

    import blueprints.forecast as forecast
    import blueprints.procurement_digest as procurement_digest
    import config
    from app import create_app

    assert Path(config.MASTER_DB) == db_dir / "master.db"
    with patch.object(forecast, "_start_scheduler", lambda: None), patch.object(
        procurement_digest, "start_scheduler", lambda: None,
    ):
        app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    with closing(sqlite3.connect(config.MASTER_DB)) as conn:
        conn.row_factory = sqlite3.Row
        users = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
        wh = {r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM warehouses")}
        v2 = meta["version_ids"]["v2"]
        gap = meta["version_ids"]["gap"]
        recipe_id = meta["recipe_id"]
        gap_recipe_id = meta["gap_recipe_id"]

    def client_for(username, warehouse_code):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = users[username]
            session["warehouse_id"] = wh[warehouse_code]
        return client

    editor = client_for("carl_rd_editor", "mock_rd")
    store_b = client_for("carl_store_b", "mock_b")
    store_c = client_for("carl_store_c", "mock_c")

    adopt = editor.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/adoptions",
        query_string=[("warehouse_codes", c) for c in ("mock_a", "mock_b", "mock_c")]
        + [("format", "json")],
    )
    assert adopt.status_code == 200
    body = adopt.get_json()
    by_code = {row["warehouse_code"]: row for row in body["stores"]}
    assert by_code["mock_a"]["business_adoption"] == "adopted"
    assert by_code["mock_b"]["business_adoption"] == "pending_ack"
    assert by_code["mock_c"]["business_adoption"] == "not_in_scope"
    assert body["business_adoption_aggregate"] != "adopted"

    html = store_b.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/adoptions",
        query_string={"warehouse_codes": "mock_b"},
    )
    assert html.status_code == 200
    text = html.get_data(as_text=True)
    assert "pending_ack" in text
    assert "business_adoption</strong>：adopted" not in text

    denied = store_c.post(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/adoptions",
        data={"action": "ack", "warehouse_code": "mock_a", "training_completed": "1"},
    )
    assert denied.status_code == 403

    gap_json = editor.get(
        f"/recipe-cost/ic_recipe/{gap_recipe_id}/versions/{gap}/adoptions",
        query_string=[("warehouse_codes", "mock_a"), ("format", "json")],
    ).get_json()
    assert gap_json["stores"][0]["business_adoption"] == "pending_confirm"
    assert gap_json["stores"][0]["pending_reasons"]

    hist = editor.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/history-packet",
        query_string={"format": "json"},
    )
    assert hist.status_code == 200
    packet = hist.get_json()
    assert packet["sop"]["sop_version"] == 2
    assert packet["trials"]
    assert packet["version"]["status"] == "superseded"

    store_a = client_for("carl_store_a", "mock_a")
    v3 = meta["version_ids"]["v3"]
    assert meta["expected"]["v3_published"] is True
    assert meta["effective_times"]["v3_published_at"]
    assert meta["effective_times"]["v2_retired_at"]

    a_insp = store_a.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/inspections",
        query_string={"format": "json"},
    )
    assert a_insp.status_code == 200
    a_body = a_insp.get_json()
    assert a_body["access"] == "ok"
    assert a_body["inspections"]
    assert all(row["warehouse_code"] == "mock_a" for row in a_body["inspections"])
    assert a_body["inspections"][0]["resulting_business_version"] == "V3"
    assert "mock_b" not in json.dumps(a_body["history"]["adoptions"])

    b_insp = store_b.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/inspections",
        query_string={"format": "json"},
    )
    assert b_insp.status_code == 200
    b_body = b_insp.get_json()
    assert b_body["access"] == "ok"
    assert b_body["inspections"] == []
    assert "口感偏淡" not in json.dumps(b_body, ensure_ascii=False)

    c_insp = store_c.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v2}/inspections",
        query_string={"format": "json"},
    )
    assert c_insp.status_code == 403
    c_body = c_insp.get_json()
    assert c_body["access"] == "out_of_scope"
    assert "越范围" in c_body["message"]
    assert c_body.get("inspections") == []

    handoff = editor.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/gene-handoff",
        query_string=[("warehouse_codes", c) for c in ("mock_a", "mock_b", "mock_c")]
        + [("format", "json")],
    )
    assert handoff.status_code == 200
    h = handoff.get_json()
    assert h["primary_item_id"] == recipe_id
    assert h["business_version"] == 3
    assert h["business_version_label"] == "V3"
    assert h["published_at"]
    assert "unit_cost" not in json.dumps(h)
    assert "不表示已上架" in h["note"]
    store_a_row = next(s for s in h["stores"] if s["warehouse_code"] == "mock_a")
    assert store_a_row["effective_at"]

    assert store_b.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/gene-handoff",
    ).status_code == 403

    a_adopt_html = store_a.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/adoptions",
        query_string={"warehouse_codes": "mock_a"},
    )
    assert a_adopt_html.status_code == 200
    a_adopt_text = a_adopt_html.get_data(as_text=True)
    assert "SOP / 食安 · 当前版本只读材料" in a_adopt_text
    assert f"/versions/{v3}/history-packet" in a_adopt_text
    assert "SOP / 食安 · 研发编辑" not in a_adopt_text
    assert f"/versions/{v3}/sop" not in a_adopt_text

    a_packet = store_a.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/history-packet",
        query_string={"format": "json"},
    )
    assert a_packet.status_code == 200
    a_packet_body = a_packet.get_json()
    assert a_packet_body["sop"]["sop_code"] == "SOP-SYN-V3"
    assert a_packet_body["sop"]["food_safety_signed_by"]
    assert a_packet_body["sop"]["food_safety_signed_at"]

    c_packet = store_c.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/history-packet",
        query_string={"format": "json"},
    )
    assert c_packet.status_code == 403
    assert c_packet.get_json()["access"] == "out_of_scope"

    assert editor.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/sop",
    ).status_code == 200
    editor_adopt = editor.get(
        f"/recipe-cost/ic_recipe/{recipe_id}/versions/{v3}/adoptions",
    )
    assert editor_adopt.status_code == 200
    editor_text = editor_adopt.get_data(as_text=True)
    assert "SOP / 食安 · 研发编辑" in editor_text
    assert f"/versions/{v3}/sop" in editor_text

    print(json.dumps({"ok": True}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
