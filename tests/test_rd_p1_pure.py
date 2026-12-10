"""P1 RD pure: adoption / SOP / trial / inspection."""

from __future__ import annotations

import json
import sqlite3

import pytest

from blueprints import rd_p1_pure as p1


@pytest.fixture()
def conn(tmp_path):
    path = tmp_path / "master.db"
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute(
        """CREATE TABLE recipe_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_type TEXT NOT NULL,
            recipe_id INTEGER NOT NULL,
            source_warehouse_code TEXT NOT NULL,
            version INTEGER NOT NULL,
            status TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            notes TEXT,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            published_at TEXT
        )"""
    )
    p1.ensure_p1_tables(db)
    snap = {
        "head": {"name": "合成基料", "usable_yield_g": 800},
        "lines": [],
        "referenced_ic_snapshots": {},
        "submission": {"by": 1, "at": "2026-12-01 00:00:00", "usable_yield_g": 800},
        "cost_freeze": {
            "at": "2026-12-01 00:01:00",
            "by": 2,
            "editor_id": 1,
            "edited_at": "2026-12-01 00:00:00",
            "version_id": 1,
        },
        "editor_ids": [1],
    }
    db.execute(
        """INSERT INTO recipe_versions
           (recipe_type, recipe_id, source_warehouse_code, version, status,
            snapshot_json, created_by, created_at, published_at)
           VALUES ('ic_recipe', 7, 'mock_rd', 2, 'published', ?, 1, '2026-12-01 00:00:00',
                   '2026-12-01 00:02:00')""",
        (json.dumps(snap),),
    )
    db.commit()
    yield db
    db.close()


def test_a_adopted_b_pending_c_unauthorized(conn):
    vid = 1
    p1.bind_sop(conn, vid, sop_code="SOP-V2", sop_version=2, allergens=["牛奶"])
    p1.sign_food_safety(conn, vid, user_id=2, editor_id=1)
    p1.configure_store_adoption(conn, vid, "mock_a", user_id=9)
    p1.configure_store_adoption(conn, vid, "mock_b", user_id=9)
    p1.acknowledge_store_adoption(conn, vid, "mock_a", user_id=11)
    a = p1.store_adoption_status(conn, vid, "mock_a")
    b = p1.store_adoption_status(conn, vid, "mock_b")
    c = p1.store_adoption_status(conn, vid, "mock_c")
    assert a["business_adoption"] == "adopted"
    assert b["business_adoption"] == "pending_ack"
    assert b["business_adoption"] != "adopted"
    assert c["business_adoption"] == "not_in_scope"
    assert c["adoption_status"] == "unauthorized"


def test_wrong_sop_or_missing_food_safety_pending_confirm(conn):
    vid = 1
    p1.bind_sop(conn, vid, sop_code="SOP-BAD", sop_version=9, allergens=["牛奶"])
    reasons = p1.pending_reasons_for_version(conn, vid)
    assert any("不一致" in r or "错配" in r for r in reasons)
    assert any("食安" in r for r in reasons)
    p1.configure_store_adoption(conn, vid, "mock_a", user_id=9)
    status = p1.store_adoption_status(conn, vid, "mock_a")
    assert status["business_adoption"] == "pending_confirm"
    with pytest.raises(ValueError, match="待确认"):
        p1.acknowledge_store_adoption(conn, vid, "mock_a", user_id=11)


def test_trial_recomputes_50_per_kg(conn):
    vid = 1
    batch = p1.create_trial_batch(
        conn,
        vid,
        batch_code="TB-1",
        ingredients=[{"name": "奶", "qty": 1, "unit": "kg"}],
        target_yield_kg=0.8,
        actual_yield_kg=0.8,
        purchase_batch_cost=40,
        blind_score=4.0,
        deviation_note="ok",
        disposition="proceed",
        change_reason="synth",
        user_id=1,
    )
    cost = p1.freeze_cost_from_trial(
        purchase_batch_cost=batch["purchase_batch_cost"],
        actual_yield_kg=batch["actual_yield_kg"],
    )
    assert cost["unit_cost_per_kg_purchase"] == 50
    assert cost["basis"]


def _approved_snapshot(*, version_id: int, editor_id: int = 1, approver_id: int = 2):
    return {
        "head": {"name": "合成基料", "usable_yield_g": 800},
        "lines": [],
        "referenced_ic_snapshots": {},
        "submission": {
            "by": editor_id, "at": "2026-12-01 01:00:00", "usable_yield_g": 800,
        },
        "cost_freeze": {
            "at": "2026-12-01 01:01:00",
            "by": approver_id,
            "editor_id": editor_id,
            "edited_at": "2026-12-01 01:00:00",
            "version_id": version_id,
        },
        "editor_ids": [editor_id],
    }


def test_inspection_triggers_revision_and_keeps_v2_history(conn):
    vid = 1
    p1.bind_sop(conn, vid, sop_code="SOP-V2", sop_version=2, allergens=["牛奶"])
    p1.sign_food_safety(conn, vid, user_id=2, editor_id=1)
    p1.configure_store_adoption(conn, vid, "mock_a", user_id=9)
    p1.acknowledge_store_adoption(conn, vid, "mock_a", user_id=11)
    p1.create_trial_batch(
        conn, vid, batch_code="TB-1",
        ingredients=[{"name": "奶", "qty": 1, "unit": "kg"}],
        target_yield_kg=0.8, actual_yield_kg=0.8, purchase_batch_cost=40, user_id=1,
    )
    fb = p1.file_inspection_feedback(
        conn, vid, warehouse_code="mock_a", finding="偏淡", user_id=11,
    )
    # Create V3 on same chain with independent approval evidence.
    conn.execute(
        """INSERT INTO recipe_versions
           (recipe_type, recipe_id, source_warehouse_code, version, status,
            snapshot_json, created_by, created_at)
           VALUES ('ic_recipe', 7, 'mock_rd', 3, 'approved', ?, 1, '2026-12-01 01:00:00')""",
        (json.dumps(_approved_snapshot(version_id=0)),),
    )
    v3 = conn.execute("SELECT id FROM recipe_versions WHERE version=3").fetchone()["id"]
    conn.execute(
        "UPDATE recipe_versions SET snapshot_json=? WHERE id=?",
        (json.dumps(_approved_snapshot(version_id=v3)), v3),
    )
    # Wrong chain / premature retire must fail.
    conn.execute(
        """INSERT INTO recipe_versions
           (recipe_type, recipe_id, source_warehouse_code, version, status,
            snapshot_json, created_by, created_at)
           VALUES ('ic_recipe', 99, 'other_rd', 1, 'approved', ?, 1, '2026-12-01 01:00:00')""",
        (json.dumps(_approved_snapshot(version_id=0)),),
    )
    other = conn.execute(
        "SELECT id FROM recipe_versions WHERE recipe_id=99",
    ).fetchone()["id"]
    conn.execute(
        "UPDATE recipe_versions SET snapshot_json=? WHERE id=?",
        (json.dumps(_approved_snapshot(version_id=other)), other),
    )
    with pytest.raises(ValueError, match="同一来源仓与配方链"):
        p1.link_inspection_to_revision(
            conn, fb["id"], other, origin_version_id=vid,
        )
    p1.link_inspection_to_revision(
        conn, fb["id"], v3, origin_version_id=vid,
    )
    with pytest.raises(ValueError, match="尚未在目标店生效"):
        p1.retire_version_after_successor_effective(conn, vid, feedback_id=fb["id"])
    # Publish + adopt V3 at inspecting store, then retire is allowed.
    conn.execute(
        "UPDATE recipe_versions SET status='published', published_at=? WHERE id=?",
        ("2026-12-01 02:00:00", v3),
    )
    p1.bind_sop(conn, v3, sop_code="SOP-V3", sop_version=3, allergens=["牛奶"])
    p1.sign_food_safety(conn, v3, user_id=2, editor_id=1)
    p1.configure_store_adoption(conn, v3, "mock_a", user_id=9)
    p1.acknowledge_store_adoption(conn, v3, "mock_a", user_id=11)
    retired = p1.retire_version_after_successor_effective(conn, vid, feedback_id=fb["id"])
    assert retired["origin"]["status"] == "superseded"
    packet = p1.historical_version_packet(conn, vid)
    assert packet["sop"]["sop_code"] == "SOP-V2"
    assert packet["approval"]["by"] == 2
    assert packet["trials"]
    assert packet["adoptions"][0]["business_adoption"] == "adopted"
    assert packet["inspections"][0]["resulting_version_id"] == v3
    assert packet["inspections"][0]["resulting_business_version"] == "V3"


def test_inspections_filtered_by_store_scope(conn):
    vid = 1
    p1.bind_sop(conn, vid, sop_code="SOP-V2", sop_version=2, allergens=["牛奶"])
    p1.sign_food_safety(conn, vid, user_id=2, editor_id=1)
    p1.configure_store_adoption(conn, vid, "mock_a", user_id=9)
    p1.configure_store_adoption(conn, vid, "mock_b", user_id=9)
    p1.acknowledge_store_adoption(conn, vid, "mock_a", user_id=11)
    p1.file_inspection_feedback(
        conn, vid, warehouse_code="mock_a", finding="A店偏淡", user_id=11,
    )
    only_a = p1.list_inspections(conn, vid, warehouse_codes=["mock_a"])
    only_b = p1.list_inspections(conn, vid, warehouse_codes=["mock_b"])
    assert len(only_a) == 1 and only_a[0]["warehouse_code"] == "mock_a"
    assert only_b == []
    scoped = p1.historical_version_packet(
        conn, vid, allowed_warehouse_codes=["mock_b"],
    )
    assert scoped["inspections"] == []
    assert all(row["warehouse_code"] == "mock_b" for row in scoped["adoptions"])
    c_scope = p1.inspection_scope_status(
        conn, vid, allowed_warehouse_codes={"mock_c"}, is_rd_viewer=False,
    )
    assert c_scope["access"] == "out_of_scope"
    assert "越范围" in c_scope["message"]


def test_gene_handoff_excludes_shelf_state(conn):
    vid = 1
    p1.bind_sop(conn, vid, sop_code="SOP-V2", sop_version=2, allergens=["无"])
    p1.sign_food_safety(conn, vid, user_id=2, editor_id=1)
    p1.configure_store_adoption(conn, vid, "mock_a", user_id=9)
    conn.execute(
        "UPDATE recipe_versions SET published_at=?, status='published' WHERE id=?",
        ("2026-12-01 02:00:00", vid),
    )
    handoff = p1.gene_handoff_fields(conn, vid, ["mock_a"])
    assert handoff["primary_item_id"] == 7
    assert handoff["business_version"] == 2
    assert handoff["business_version_label"] == "V2"
    assert handoff["published_at"] == "2026-12-01 02:00:00"
    assert handoff["stores"][0]["effective_at"] == "2026-12-01 02:00:00"
    blob = json.dumps(handoff)
    assert "orderable" not in blob.lower()
    assert "unit_cost" not in blob
    assert "lines" not in handoff
    assert "不表示已上架" in handoff["note"]
