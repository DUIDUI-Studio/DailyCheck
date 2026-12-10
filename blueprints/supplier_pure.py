"""按仓供应商登记/启停纯函数：管理员维护；Gene 建单只读已启用行。

不含虚构默认供应商。纸单仍是交易凭据，不替代供应商主档。
"""
from __future__ import annotations

from typing import Any

from blueprints.purchase_order_pure import PurchaseOrderError, _norm_text


def _row(row: Any) -> dict:
    return {
        "id": int(row["id"]),
        "tenant_id": int(row["tenant_id"]),
        "warehouse_code": row["warehouse_code"],
        "code": row["code"],
        "name": row["name"],
        "source_ref": row["source_ref"] if "source_ref" in row.keys() else None,
        "is_active": int(row["is_active"]),
        "created_by": None if row["created_by"] is None else int(row["created_by"]),
        "created_at": row["created_at"],
        "updated_by": None if row["updated_by"] is None else int(row["updated_by"]),
        "updated_at": row["updated_at"],
    }


def register_supplier(
    master,
    *,
    tenant_id: int,
    warehouse_code: object,
    code: object,
    name: object,
    source_ref: object,
    actor_id: int,
    now: str,
) -> dict:
    """Register or idempotent-replay an active supplier for one warehouse."""
    wh = _norm_text(warehouse_code, "warehouse_code", limit=64)
    scode = _norm_text(code, "supplier_code", limit=64)
    sname = _norm_text(name, "supplier_name", limit=200)
    sref = _norm_text(source_ref, "source_ref", limit=200)
    assert wh is not None and scode is not None and sname is not None and sref is not None
    if actor_id <= 0:
        raise PurchaseOrderError("invalid_actor", "invalid_actor")
    wh_row = master.execute(
        "SELECT code, tenant_id FROM warehouses WHERE code=?", (wh,),
    ).fetchone()
    if wh_row is None or int(wh_row["tenant_id"]) != int(tenant_id):
        raise PurchaseOrderError("warehouse_not_found", "warehouse_not_found")

    existing = master.execute(
        "SELECT * FROM suppliers WHERE tenant_id=? AND warehouse_code=? AND code=?",
        (tenant_id, wh, scode),
    ).fetchone()
    if existing is not None:
        prev = _row(existing)
        if prev["name"] != sname:
            raise PurchaseOrderError("supplier_register_conflict", "supplier_name_mismatch")
        if (prev.get("source_ref") or "") != sref:
            raise PurchaseOrderError("supplier_register_conflict", "supplier_source_ref_mismatch")
        if prev["is_active"] != 1:
            raise PurchaseOrderError("supplier_inactive", "supplier_inactive")
        return {"applied": False, "replayed": True, "row": prev}

    master.execute(
        """INSERT INTO suppliers
           (tenant_id, warehouse_code, code, name, source_ref, is_active,
            created_by, created_at, updated_by, updated_at)
           VALUES (?, ?, ?, ?, ?, 1, ?, ?, NULL, NULL)""",
        (tenant_id, wh, scode, sname, sref, actor_id, now),
    )
    row = master.execute(
        "SELECT * FROM suppliers WHERE tenant_id=? AND warehouse_code=? AND code=?",
        (tenant_id, wh, scode),
    ).fetchone()
    return {"applied": True, "replayed": False, "row": _row(row)}


def set_supplier_active(
    master,
    *,
    tenant_id: int,
    supplier_id: object,
    warehouse_code: object,
    is_active: bool,
    actor_id: int,
    now: str,
) -> dict:
    """Enable/disable a supplier; warehouse_code must match the row (anti cross-wh)."""
    wh = _norm_text(warehouse_code, "warehouse_code", limit=64)
    assert wh is not None
    try:
        sid = int(supplier_id)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise PurchaseOrderError("invalid_supplier", "invalid_supplier") from exc
    if actor_id <= 0:
        raise PurchaseOrderError("invalid_actor", "invalid_actor")
    row = master.execute(
        "SELECT * FROM suppliers WHERE id=? AND tenant_id=?",
        (sid, tenant_id),
    ).fetchone()
    if row is None:
        raise PurchaseOrderError("supplier_not_found", "supplier_not_found")
    if row["warehouse_code"] != wh:
        raise PurchaseOrderError("supplier_warehouse_mismatch", "supplier_warehouse_mismatch")
    flag = 1 if is_active else 0
    if int(row["is_active"]) == flag:
        return {"applied": False, "replayed": True, "row": _row(row)}
    master.execute(
        "UPDATE suppliers SET is_active=?, updated_by=?, updated_at=? WHERE id=?",
        (flag, actor_id, now, sid),
    )
    refreshed = master.execute("SELECT * FROM suppliers WHERE id=?", (sid,)).fetchone()
    return {"applied": True, "replayed": False, "row": _row(refreshed)}


def list_suppliers(
    master,
    *,
    tenant_id: int,
    warehouse_code: object | None = None,
    active_only: bool = True,
) -> list[dict]:
    wh = None
    if warehouse_code is not None and str(warehouse_code).strip() != "":
        wh = _norm_text(warehouse_code, "warehouse_code", limit=64)
    if wh is not None:
        if active_only:
            rows = master.execute(
                "SELECT * FROM suppliers WHERE tenant_id=? AND warehouse_code=? "
                "AND is_active=1 ORDER BY code",
                (tenant_id, wh),
            ).fetchall()
        else:
            rows = master.execute(
                "SELECT * FROM suppliers WHERE tenant_id=? AND warehouse_code=? "
                "ORDER BY code",
                (tenant_id, wh),
            ).fetchall()
    elif active_only:
        rows = master.execute(
            "SELECT * FROM suppliers WHERE tenant_id=? AND is_active=1 "
            "ORDER BY warehouse_code, code",
            (tenant_id,),
        ).fetchall()
    else:
        rows = master.execute(
            "SELECT * FROM suppliers WHERE tenant_id=? ORDER BY warehouse_code, code",
            (tenant_id,),
        ).fetchall()
    return [_row(r) for r in rows]
