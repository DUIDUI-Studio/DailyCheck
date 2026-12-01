"""Summary metrics must tolerate recipe items with pending (blank) unit_cost."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from blueprints.core import _compute_summary_metrics
from db import init_warehouse_db


def test_compute_summary_metrics_skips_blank_unit_cost(tmp_path):
    wh_path = Path(tmp_path) / "wh.db"
    init_warehouse_db(wh_path)
    conn = sqlite3.connect(wh_path)
    conn.row_factory = sqlite3.Row
    cat_id = conn.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # Pending publish stores blank TEXT in NOT NULL REAL columns (see publish_recipe_pure).
    conn.execute(
        "INSERT INTO items (sku, name, category_id, quantity, safety_stock, unit_cost, "
        "unit, gram_per_unit, updated_at) VALUES ('PEND', 'pending-cost', ?, 10, 0, '', "
        "'件', 0, ?)",
        (cat_id, ts),
    )
    conn.execute(
        "INSERT INTO items (sku, name, category_id, quantity, safety_stock, unit_cost, "
        "unit, gram_per_unit, updated_at) VALUES ('PRICED', 'priced', ?, 4, 0, 5, "
        "'件', 0, ?)",
        (cat_id, ts),
    )
    conn.execute(
        "INSERT INTO stock_movements (item_id, action, delta, created_at) "
        "SELECT id, 'adjust', 2, ? FROM items WHERE sku='PEND'",
        (ts,),
    )
    conn.commit()

    metrics = _compute_summary_metrics(conn, "7d")
    conn.close()
    assert metrics["total_stock_value"] is not None
    # Blank-cost item excluded from start_value; priced 4 * 5 remains.
    assert metrics["start_value"] == 20.0
    assert metrics["end_value"] is not None
