"""Cost tracing and version-state checks independent of Flask."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from blueprints.publish_recipe_pure import (
    approve_version,
    get_version,
    publish_version,
    upsert_draft_version,
)
from blueprints.recipe_cost_pure import traced_recipe_cost
from db import MASTER_SCHEMA
from tests.rd_recipe_helpers import submit_draft


def _base(lines, output=800):
    return {
        "recipe_type": "ic_recipe", "recipe_id": 1,
        "head": {"output_qty": output, "output_unit": "g", "name": "synthetic"},
        "lines": lines, "referenced_ic_snapshots": {},
    }


def _ingredient(**values):
    return {
        "qty_per_unit": 500, "unit_cost": 40, "selling_price": 56,
        "gram_per_unit": 1000, "sku": "X", "canonical_id": 1, **values,
    }


def test_incomplete_cost_propagates_known_subtotals_through_base_reference():
    base = _base([_ingredient(), _ingredient(unit_cost=None, selling_price=0, price_state={"selling_price": "configured_zero"})])
    outer = {
        "head": {"output_qty": 400, "output_unit": "g"},
        "lines": [{"source_type": "ic_recipe", "ic_recipe_id": 1, "qty_per_unit": 400}],
        "referenced_ic_snapshots": {"1": base},
    }

    traced = traced_recipe_cost(outer)
    assert traced["known_subtotal_purchase"] == 10
    assert traced["batch_cost_purchase"] is None
    assert traced["unit_cost_per_kg_purchase"] is None
    assert traced["batch_cost_supply"] == 14
    assert traced["unit_cost_per_kg_supply"] == 35
    assert traced["missing"] == ["missing_purchase_price"]
    base["head"]["output_qty"] = 0
    no_yield = traced_recipe_cost(outer)
    assert no_yield["batch_cost_supply"] is None
    assert "zero_yield" in no_yield["missing"]


def _draft(path):
    snapshot = _base([_ingredient()])
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(MASTER_SCHEMA)
        conn.executemany(
            "INSERT INTO warehouses (code, name, db_path, warehouse_type, created_at) "
            "VALUES (?, ?, 'unused.db', 'storefront', '2000-01-01')",
            [(code, code) for code in ("A", "B", "C")],
        )
        version = upsert_draft_version(conn, "ic_recipe", 1, "rd", snapshot, user_id=1)
        token = submit_draft(conn, version, snapshot)
    return version, snapshot, token


def test_concurrent_approval_has_one_winner(tmp_path):
    path = tmp_path / "master.db"
    version, snapshot, token = _draft(path)
    barrier = Barrier(2)

    def approve(actor):
        with closing(sqlite3.connect(path)) as conn, conn:
            barrier.wait(timeout=5)
            try:
                approve_version(conn, version, expected_token=token,
                                snapshot=snapshot, user_id=actor)
                return actor
            except ValueError:
                return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        winners = [result for result in workers.map(approve, (2, 3)) if result is not None]
    assert len(winners) == 1
    with closing(sqlite3.connect(path)) as conn:
        assert get_version(conn, version)["status"] == "approved"


def test_interrupted_publish_keeps_original_scope(tmp_path):
    path = tmp_path / "master.db"
    version, snapshot, token = _draft(path)
    attempted = []

    def interrupted(_conn, code, _snapshot):
        attempted.append(code)
        if code == "B":
            raise KeyboardInterrupt

    with closing(sqlite3.connect(path)) as conn, conn:
        approve_version(conn, version, expected_token=token,
                        snapshot=snapshot, user_id=2)

    with (
        pytest.raises(KeyboardInterrupt),
        closing(sqlite3.connect(path)) as conn,
        conn,
    ):
        publish_version(conn, version, ["A", "B"], user_id=2, summary=None,
                        apply_func=interrupted)
    assert attempted == ["A", "B"]
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT status FROM recipe_publish_events").fetchone()[0] == "pending"
        with pytest.raises(ValueError, match="原目标门店"):
            publish_version(conn, version, ["A", "C"], user_id=2, summary=None,
                            apply_func=interrupted)
        resumed = publish_version(conn, version, ["A", "B"], user_id=2, summary=None,
                                  apply_func=lambda *_: None)
        assert resumed["status"] == "complete"
        assert conn.execute("SELECT COUNT(*) FROM recipe_publish_events").fetchone()[0] == 1
