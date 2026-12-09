"""Stem-aligned coverage for blueprints/gene_inbound_web.py (CI select_affected)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from blueprints.gene_inbound_web import receive_purchase_for_web
from mcp_server.infra.errors import ForbiddenError, WriteError


def _env(tmp_path, monkeypatch):
    db_dir = tmp_path / "db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True)
    master = db_dir / "master.db"
    dc = wh_dir / "dc.db"
    monkeypatch.setenv("DAILYCHECK_DB_DIR", str(db_dir))
    import config as config_module
    import db as db_module
    from db import init_master_db, init_warehouse_db

    config_module.MASTER_DB = master
    config_module.WAREHOUSE_DB_DIR = wh_dir
    config_module.DB_DIR = db_dir
    db_module.MASTER_DB = master
    db_module.WAREHOUSE_DB_DIR = wh_dir
    init_master_db()
    init_warehouse_db(dc)
    ts = "2026-12-09 12:00:00"
    m = sqlite3.connect(str(master))
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('gene', 'x', 0, 1, 1, ?)", (ts,),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('boss', 'x', 1, 1, 1, ?)", (ts,),
    )
    m.execute(
        "INSERT INTO warehouses (code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES ('dc', 'DC', ?, 'distribution_center', 1, ?)",
        (str(dc), ts),
    )
    gene_id = m.execute("SELECT id FROM users WHERE username='gene'").fetchone()[0]
    admin_id = m.execute("SELECT id FROM users WHERE username='boss'").fetchone()[0]
    m.execute(
        """INSERT INTO inbound_source_lines
           (doc_no, line_no, warehouse_code, item_id, source_kind, expected_qty, note, created_at)
           VALUES ('po:WEB-1', '01', 'dc', 1, 'external_mirror', 5, '', ?)""",
        (ts,),
    )
    m.commit()
    m.close()
    wh = sqlite3.connect(str(dc))
    cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    wh.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
        "VALUES ('A', 'a', ?, 1, '件', ?)",
        (cat, ts),
    )
    wh.commit()
    item_id = wh.execute("SELECT id FROM items").fetchone()[0]
    wh.close()
    return {
        "master": master,
        "dc": dc,
        "gene_id": gene_id,
        "admin_id": admin_id,
        "item_id": item_id,
        "base": Path(config_module.BASE_DIR),
        "db_dir": db_dir,
    }


def test_receive_purchase_for_web_idempotent_and_rejects_admin(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch)
    m = sqlite3.connect(str(env["master"]))
    m.row_factory = sqlite3.Row
    with pytest.raises(ForbiddenError):
        receive_purchase_for_web(
            m,
            warehouse_code="dc",
            item_id=env["item_id"],
            quantity=1,
            doc_no="po:WEB-1",
            line_no="01",
            batch_code="L1",
            actor_id=env["admin_id"],
            base_dir=env["base"],
            db_dir=env["db_dir"],
        )
    first = receive_purchase_for_web(
        m,
        warehouse_code="dc",
        item_id=env["item_id"],
        quantity=2,
        doc_no="po:WEB-1",
        line_no="01",
        batch_code="L1",
        actor_id=env["gene_id"],
        base_dir=env["base"],
        db_dir=env["db_dir"],
    )
    assert first["applied"] is True
    replay = receive_purchase_for_web(
        m,
        warehouse_code="dc",
        item_id=env["item_id"],
        quantity=2,
        doc_no="po:WEB-1",
        line_no="01",
        batch_code="L1",
        actor_id=env["gene_id"],
        base_dir=env["base"],
        db_dir=env["db_dir"],
    )
    assert replay["replayed"] is True
    with pytest.raises(WriteError) as exc:
        receive_purchase_for_web(
            m,
            warehouse_code="dc",
            item_id=env["item_id"],
            quantity=9,
            doc_no="po:WEB-1",
            line_no="01",
            batch_code="L2",
            actor_id=env["gene_id"],
            base_dir=env["base"],
            db_dir=env["db_dir"],
        )
    assert exc.value.code == "source_qty_exceeded"
    m.close()
