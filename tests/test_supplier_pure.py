"""按仓供应商登记/启停：缺字段、跨仓、停用拒绝。"""
from __future__ import annotations

import sqlite3

import pytest

from blueprints.purchase_order_pure import PurchaseOrderError, create_purchase_order
from blueprints.supplier_pure import list_suppliers, register_supplier, set_supplier_active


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
        INSERT INTO warehouses VALUES (1, 'dc_a', 'A', 1, 'x');
        INSERT INTO warehouses VALUES (2, 'dc_b', 'B', 1, 'y');
        """
    )
    return conn


def test_register_list_and_idempotent(tmp_path):
    m = _master(tmp_path)
    first = register_supplier(
        m, tenant_id=1, warehouse_code="dc_a", code="S1", name="甲",
        source_ref="decision:242", actor_id=1, now="2026-12-09 12:00:00",
    )
    assert first["applied"] is True
    assert first["row"]["source_ref"] == "decision:242"
    replay = register_supplier(
        m, tenant_id=1, warehouse_code="dc_a", code="S1", name="甲",
        source_ref="decision:242", actor_id=1, now="2026-12-09 12:01:00",
    )
    assert replay["replayed"] is True
    assert list_suppliers(m, tenant_id=1, warehouse_code="dc_a")[0]["code"] == "S1"
    assert list_suppliers(m, tenant_id=1, warehouse_code="dc_b") == []
    m.close()


def test_missing_fields_and_name_conflict(tmp_path):
    m = _master(tmp_path)
    with pytest.raises(PurchaseOrderError) as exc:
        register_supplier(
            m, tenant_id=1, warehouse_code="", code="S1", name="甲",
            source_ref="decision:242", actor_id=1, now="2026-12-09 12:00:00",
        )
    assert exc.value.code == "missing_field"
    with pytest.raises(PurchaseOrderError) as missing_ref:
        register_supplier(
            m, tenant_id=1, warehouse_code="dc_a", code="S1", name="甲",
            source_ref="", actor_id=1, now="2026-12-09 12:00:00",
        )
    assert missing_ref.value.code == "missing_field"
    register_supplier(
        m, tenant_id=1, warehouse_code="dc_a", code="S1", name="甲",
        source_ref="decision:242", actor_id=1, now="2026-12-09 12:00:00",
    )
    with pytest.raises(PurchaseOrderError) as conflict:
        register_supplier(
            m, tenant_id=1, warehouse_code="dc_a", code="S1", name="乙",
            source_ref="decision:242", actor_id=1, now="2026-12-09 12:01:00",
        )
    assert conflict.value.code == "supplier_register_conflict"
    m.close()


def test_cross_warehouse_activate_and_po_denied(tmp_path):
    m = _master(tmp_path)
    row = register_supplier(
        m, tenant_id=1, warehouse_code="dc_a", code="S1", name="甲",
        source_ref="decision:242", actor_id=1, now="2026-12-09 12:00:00",
    )["row"]
    with pytest.raises(PurchaseOrderError) as mismatch:
        set_supplier_active(
            m, tenant_id=1, supplier_id=row["id"], warehouse_code="dc_b",
            is_active=False, actor_id=1, now="2026-12-09 12:02:00",
        )
    assert mismatch.value.code == "supplier_warehouse_mismatch"
    with pytest.raises(PurchaseOrderError) as po_exc:
        create_purchase_order(
            m, tenant_id=1, warehouse_code="dc_b", supplier_id=row["id"],
            actor_id=6, now="2026-12-09 12:03:00",
            lines=[{"item_id": 1, "quantity": 1, "unit": "件"}],
        )
    assert po_exc.value.code == "supplier_not_found"
    set_supplier_active(
        m, tenant_id=1, supplier_id=row["id"], warehouse_code="dc_a",
        is_active=False, actor_id=1, now="2026-12-09 12:04:00",
    )
    with pytest.raises(PurchaseOrderError) as inactive:
        create_purchase_order(
            m, tenant_id=1, warehouse_code="dc_a", supplier_id=row["id"],
            actor_id=6, now="2026-12-09 12:05:00",
            lines=[{"item_id": 1, "quantity": 1, "unit": "件"}],
        )
    assert inactive.value.code == "supplier_not_found"
    m.close()
