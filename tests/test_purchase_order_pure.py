"""供应商采购单纯函数：草稿修订 / 提交 / 作废 / 成本权限。"""
from __future__ import annotations

import sqlite3

import pytest

from blueprints.purchase_order_pure import (
    PurchaseOrderError,
    create_purchase_order,
    ensure_supplier,
    revise_draft_purchase_order,
    submit_purchase_order,
    void_purchase_order,
)


def _master(tmp_path):
    path = tmp_path / "master.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE warehouses (
          id INTEGER PRIMARY KEY, code TEXT, name TEXT, tenant_id INTEGER, db_path TEXT
        );
        CREATE TABLE suppliers (
          id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER,
          warehouse_code TEXT NOT NULL, code TEXT, name TEXT,
          source_ref TEXT NOT NULL, is_active INTEGER, created_by INTEGER,
          created_at TEXT, updated_by INTEGER, updated_at TEXT,
          UNIQUE(tenant_id, warehouse_code, code)
        );
        CREATE TABLE purchase_orders (
          id INTEGER PRIMARY KEY AUTOINCREMENT, po_no TEXT UNIQUE, supplier_id INTEGER,
          warehouse_code TEXT, status TEXT, note TEXT, created_by INTEGER, created_at TEXT,
          updated_by INTEGER, updated_at TEXT, submitted_at TEXT, voided_at TEXT
        );
        CREATE TABLE purchase_order_lines (
          id INTEGER PRIMARY KEY AUTOINCREMENT, po_id INTEGER, line_no TEXT, item_id INTEGER,
          quantity REAL, unit TEXT, factor REAL, unit_cost REAL, note TEXT,
          UNIQUE(po_id, line_no)
        );
        INSERT INTO warehouses VALUES (1, 'dc_synth', 'DC', 1, 'x');
        """
    )
    return conn


def test_po_create_revise_submit_void(tmp_path):
    m = _master(tmp_path)
    supplier = ensure_supplier(
        m, tenant_id=1, warehouse_code="dc_synth", code="S1",
        name="供应商甲", now="2026-12-09 10:00:00",
    )
    order = create_purchase_order(
        m,
        tenant_id=1,
        warehouse_code="dc_synth",
        supplier_id=supplier["id"],
        actor_id=6,
        now="2026-12-09 10:01:00",
        lines=[{"item_id": 1, "quantity": 10, "unit": "件", "unit_cost": 3.5}],
        allow_unit_cost=True,
        po_no="PO-TEST-0001",
    )
    assert order["status"] == "draft"
    assert order["lines"][0]["unit_cost"] == 3.5

    revised = revise_draft_purchase_order(
        m,
        po_id=order["id"],
        actor_id=6,
        now="2026-12-09 10:02:00",
        lines=[{"item_id": 1, "quantity": 12, "unit": "件", "unit_cost": 3.5}],
        allow_unit_cost=True,
    )
    assert revised["lines"][0]["quantity"] == 12.0

    submitted = submit_purchase_order(
        m, po_id=order["id"], actor_id=6, now="2026-12-09 10:03:00",
    )
    assert submitted["status"] == "submitted"
    with pytest.raises(PurchaseOrderError) as exc:
        revise_draft_purchase_order(
            m, po_id=order["id"], actor_id=6, now="2026-12-09 10:04:00", lines=[],
        )
    assert exc.value.code == "po_not_editable"

    voided = void_purchase_order(
        m, po_id=order["id"], actor_id=6, now="2026-12-09 10:05:00",
    )
    assert voided["status"] == "void"
    m.close()


def test_unit_cost_rejected_without_permission(tmp_path):
    m = _master(tmp_path)
    supplier = ensure_supplier(
        m, tenant_id=1, warehouse_code="dc_synth", code="S1",
        name="甲", now="2026-12-09 10:00:00",
    )
    with pytest.raises(PurchaseOrderError) as exc:
        create_purchase_order(
            m,
            tenant_id=1,
            warehouse_code="dc_synth",
            supplier_id=supplier["id"],
            actor_id=6,
            now="2026-12-09 10:01:00",
            lines=[{"item_id": 1, "quantity": 1, "unit_cost": 9}],
            allow_unit_cost=False,
        )
    assert exc.value.code == "forbidden_unit_cost"
    m.close()
