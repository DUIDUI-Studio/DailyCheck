"""供应商采购单纯函数：draft 修订 / submit / void；不含审批与支付。

采购建议（/procurement/store）语义不变。unit_cost 写入须调用方已确认
具备采购成本读权（item.price.view）；本模块只在 allow_unit_cost=False 时拒写成本。
"""
from __future__ import annotations

from typing import Any

PO_STATUS_DRAFT = "draft"
PO_STATUS_SUBMITTED = "submitted"
PO_STATUS_VOID = "void"
_EDITABLE = frozenset({PO_STATUS_DRAFT})
_TERMINAL = frozenset({PO_STATUS_VOID})


class PurchaseOrderError(ValueError):
    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _norm_text(value: object, name: str, *, required: bool = True, limit: int = 200) -> str | None:
    if value is None:
        if required:
            raise PurchaseOrderError("missing_field", f"{name}_required")
        return None
    text = str(value).strip()
    if not text:
        if required:
            raise PurchaseOrderError("missing_field", f"{name}_required")
        return None
    if len(text) > limit:
        raise PurchaseOrderError("invalid_field", f"{name}_too_long")
    return text


def _norm_qty(value: object, name: str) -> float:
    try:
        qty = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise PurchaseOrderError("invalid_qty", f"invalid_{name}") from exc
    if qty != qty or qty in (float("inf"), float("-inf")) or qty <= 0:
        raise PurchaseOrderError("invalid_qty", f"invalid_{name}")
    return qty


def _norm_cost(value: object, *, allow: bool) -> float | None:
    if value is None or value == "":
        return None
    if not allow:
        raise PurchaseOrderError("forbidden_unit_cost", "unit_cost_requires_price_view")
    try:
        cost = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise PurchaseOrderError("invalid_unit_cost", "invalid_unit_cost") from exc
    if cost != cost or cost in (float("inf"), float("-inf")) or cost < 0:
        raise PurchaseOrderError("invalid_unit_cost", "invalid_unit_cost")
    return cost


def _row_header(row: Any) -> dict:
    return {
        "id": int(row["id"]),
        "po_no": row["po_no"],
        "supplier_id": int(row["supplier_id"]),
        "supplier_code": row["supplier_code"] if "supplier_code" in row.keys() else None,
        "supplier_name": row["supplier_name"] if "supplier_name" in row.keys() else None,
        "warehouse_code": row["warehouse_code"],
        "status": row["status"],
        "note": row["note"],
        "created_by": int(row["created_by"]) if row["created_by"] is not None else None,
        "created_at": row["created_at"],
        "updated_by": int(row["updated_by"]) if row["updated_by"] is not None else None,
        "updated_at": row["updated_at"],
        "submitted_at": row["submitted_at"],
        "voided_at": row["voided_at"],
    }


def _row_line(row: Any, *, include_cost: bool) -> dict:
    out = {
        "id": int(row["id"]),
        "po_id": int(row["po_id"]),
        "line_no": row["line_no"],
        "item_id": int(row["item_id"]),
        "quantity": float(row["quantity"]),
        "unit": row["unit"],
        "factor": float(row["factor"]),
        "note": row["note"],
    }
    if include_cost:
        out["unit_cost"] = None if row["unit_cost"] is None else float(row["unit_cost"])
    return out


def ensure_supplier(
    master,
    *,
    tenant_id: int,
    code: object,
    name: object,
    now: str,
) -> dict:
    """Insert or return an active supplier by tenant+code."""
    scode = _norm_text(code, "supplier_code", limit=64)
    sname = _norm_text(name, "supplier_name", limit=200)
    assert scode is not None and sname is not None
    existing = master.execute(
        "SELECT * FROM suppliers WHERE tenant_id=? AND code=?",
        (tenant_id, scode),
    ).fetchone()
    if existing is not None:
        if int(existing["is_active"]) != 1:
            raise PurchaseOrderError("supplier_inactive", "supplier_inactive")
        return {
            "id": int(existing["id"]),
            "code": existing["code"],
            "name": existing["name"],
            "tenant_id": int(existing["tenant_id"]),
        }
    master.execute(
        """INSERT INTO suppliers (tenant_id, code, name, is_active, created_at)
           VALUES (?, ?, ?, 1, ?)""",
        (tenant_id, scode, sname, now),
    )
    row = master.execute(
        "SELECT * FROM suppliers WHERE tenant_id=? AND code=?",
        (tenant_id, scode),
    ).fetchone()
    return {
        "id": int(row["id"]),
        "code": row["code"],
        "name": row["name"],
        "tenant_id": int(row["tenant_id"]),
    }


def list_suppliers(master, *, tenant_id: int, active_only: bool = True) -> list[dict]:
    if active_only:
        rows = master.execute(
            "SELECT * FROM suppliers WHERE tenant_id=? AND is_active=1 ORDER BY code",
            (tenant_id,),
        ).fetchall()
    else:
        rows = master.execute(
            "SELECT * FROM suppliers WHERE tenant_id=? ORDER BY code",
            (tenant_id,),
        ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "code": r["code"],
            "name": r["name"],
            "is_active": int(r["is_active"]),
        }
        for r in rows
    ]


def _next_po_no(master, *, now_date: str) -> str:
    prefix = f"PO-{now_date}-"
    row = master.execute(
        "SELECT po_no FROM purchase_orders WHERE po_no LIKE ? ORDER BY po_no DESC LIMIT 1",
        (prefix + "%",),
    ).fetchone()
    seq = 1
    if row is not None:
        tail = str(row["po_no"])[len(prefix):]
        try:
            seq = int(tail) + 1
        except ValueError:
            seq = 1
    return f"{prefix}{seq:04d}"


def create_purchase_order(
    master,
    *,
    tenant_id: int,
    warehouse_code: object,
    supplier_id: object,
    actor_id: int,
    now: str,
    note: object = None,
    lines: list[dict] | None = None,
    allow_unit_cost: bool = False,
    po_no: object = None,
) -> dict:
    wh = _norm_text(warehouse_code, "warehouse_code", limit=64)
    assert wh is not None
    wh_row = master.execute(
        "SELECT code, tenant_id FROM warehouses WHERE code=?", (wh,),
    ).fetchone()
    if wh_row is None or int(wh_row["tenant_id"]) != tenant_id:
        raise PurchaseOrderError("warehouse_not_found", "warehouse_not_found")
    try:
        sid = int(supplier_id)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise PurchaseOrderError("invalid_supplier", "invalid_supplier") from exc
    supplier = master.execute(
        "SELECT * FROM suppliers WHERE id=? AND tenant_id=?",
        (sid, tenant_id),
    ).fetchone()
    if supplier is None or int(supplier["is_active"]) != 1:
        raise PurchaseOrderError("supplier_not_found", "supplier_not_found")
    if actor_id <= 0:
        raise PurchaseOrderError("invalid_actor", "invalid_actor")

    if po_no is None or str(po_no).strip() == "":
        date_part = now[:10].replace("-", "")
        number = _next_po_no(master, now_date=date_part)
    else:
        number = _norm_text(po_no, "po_no", limit=64)
        assert number is not None
        clash = master.execute(
            "SELECT 1 FROM purchase_orders WHERE po_no=?", (number,),
        ).fetchone()
        if clash is not None:
            raise PurchaseOrderError("po_no_conflict", "po_no_conflict")

    note_text = _norm_text(note, "note", required=False, limit=500)
    master.execute(
        """INSERT INTO purchase_orders
           (po_no, supplier_id, warehouse_code, status, note,
            created_by, created_at, updated_by, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (number, sid, wh, PO_STATUS_DRAFT, note_text, actor_id, now, actor_id, now),
    )
    po_id = int(master.execute("SELECT last_insert_rowid()").fetchone()[0])
    written_lines = []
    for idx, raw in enumerate(lines or [], start=1):
        written_lines.append(
            _insert_line(
                master,
                po_id=po_id,
                line_no=raw.get("line_no") or f"{idx:02d}",
                item_id=raw.get("item_id"),
                quantity=raw.get("quantity"),
                unit=raw.get("unit") or "件",
                factor=raw.get("factor", 1),
                unit_cost=raw.get("unit_cost"),
                note=raw.get("note"),
                allow_unit_cost=allow_unit_cost,
            )
        )
    return get_purchase_order(master, po_id=po_id, include_cost=allow_unit_cost)


def _insert_line(
    master,
    *,
    po_id: int,
    line_no: object,
    item_id: object,
    quantity: object,
    unit: object,
    factor: object,
    unit_cost: object,
    note: object,
    allow_unit_cost: bool,
) -> dict:
    ln = _norm_text(line_no, "line_no", limit=32)
    assert ln is not None
    try:
        iid = int(item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise PurchaseOrderError("invalid_item_id", "invalid_item_id") from exc
    if iid <= 0:
        raise PurchaseOrderError("invalid_item_id", "invalid_item_id")
    qty = _norm_qty(quantity, "quantity")
    unit_text = _norm_text(unit, "unit", limit=32) or "件"
    fac = _norm_qty(factor, "factor")
    cost = _norm_cost(unit_cost, allow=allow_unit_cost)
    note_text = _norm_text(note, "note", required=False, limit=500)
    master.execute(
        """INSERT INTO purchase_order_lines
           (po_id, line_no, item_id, quantity, unit, factor, unit_cost, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (po_id, ln, iid, qty, unit_text, fac, cost, note_text),
    )
    row = master.execute(
        "SELECT * FROM purchase_order_lines WHERE po_id=? AND line_no=?",
        (po_id, ln),
    ).fetchone()
    return _row_line(row, include_cost=allow_unit_cost)


def get_purchase_order(
    master, *, po_id: int, include_cost: bool = False,
) -> dict:
    row = master.execute(
        """SELECT po.*, s.code AS supplier_code, s.name AS supplier_name
           FROM purchase_orders po
           JOIN suppliers s ON s.id = po.supplier_id
           WHERE po.id=?""",
        (po_id,),
    ).fetchone()
    if row is None:
        raise PurchaseOrderError("po_not_found", "po_not_found")
    lines = master.execute(
        "SELECT * FROM purchase_order_lines WHERE po_id=? ORDER BY line_no",
        (po_id,),
    ).fetchall()
    header = _row_header(row)
    header["lines"] = [_row_line(r, include_cost=include_cost) for r in lines]
    return header


def list_purchase_orders(
    master,
    *,
    warehouse_code: str | None = None,
    status: str | None = None,
    limit: int = 100,
    include_cost: bool = False,
) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    sql = """SELECT po.*, s.code AS supplier_code, s.name AS supplier_name
             FROM purchase_orders po
             JOIN suppliers s ON s.id = po.supplier_id
             WHERE 1=1"""
    args: list[object] = []
    if warehouse_code:
        sql += " AND po.warehouse_code=?"
        args.append(warehouse_code)
    if status:
        sql += " AND po.status=?"
        args.append(status)
    sql += " ORDER BY po.created_at DESC, po.id DESC LIMIT ?"
    args.append(limit)
    rows = master.execute(sql, args).fetchall()
    out = []
    for row in rows:
        header = _row_header(row)
        lines = master.execute(
            "SELECT * FROM purchase_order_lines WHERE po_id=? ORDER BY line_no",
            (int(row["id"]),),
        ).fetchall()
        header["lines"] = [_row_line(r, include_cost=include_cost) for r in lines]
        out.append(header)
    return out


def revise_draft_purchase_order(
    master,
    *,
    po_id: int,
    actor_id: int,
    now: str,
    note: object = None,
    lines: list[dict] | None = None,
    allow_unit_cost: bool = False,
) -> dict:
    row = master.execute("SELECT * FROM purchase_orders WHERE id=?", (po_id,)).fetchone()
    if row is None:
        raise PurchaseOrderError("po_not_found", "po_not_found")
    if row["status"] not in _EDITABLE:
        raise PurchaseOrderError("po_not_editable", "po_not_editable")
    note_text = (
        _norm_text(note, "note", required=False, limit=500)
        if note is not None
        else row["note"]
    )
    master.execute(
        """UPDATE purchase_orders
           SET note=?, updated_by=?, updated_at=?
           WHERE id=?""",
        (note_text, actor_id, now, po_id),
    )
    if lines is not None:
        master.execute("DELETE FROM purchase_order_lines WHERE po_id=?", (po_id,))
        for idx, raw in enumerate(lines, start=1):
            _insert_line(
                master,
                po_id=po_id,
                line_no=raw.get("line_no") or f"{idx:02d}",
                item_id=raw.get("item_id"),
                quantity=raw.get("quantity"),
                unit=raw.get("unit") or "件",
                factor=raw.get("factor", 1),
                unit_cost=raw.get("unit_cost"),
                note=raw.get("note"),
                allow_unit_cost=allow_unit_cost,
            )
    return get_purchase_order(master, po_id=po_id, include_cost=allow_unit_cost)


def submit_purchase_order(master, *, po_id: int, actor_id: int, now: str) -> dict:
    row = master.execute("SELECT * FROM purchase_orders WHERE id=?", (po_id,)).fetchone()
    if row is None:
        raise PurchaseOrderError("po_not_found", "po_not_found")
    if row["status"] != PO_STATUS_DRAFT:
        raise PurchaseOrderError("po_not_submittable", "po_not_submittable")
    line_count = master.execute(
        "SELECT COUNT(*) AS c FROM purchase_order_lines WHERE po_id=?", (po_id,),
    ).fetchone()["c"]
    if int(line_count) < 1:
        raise PurchaseOrderError("po_empty", "po_empty")
    master.execute(
        """UPDATE purchase_orders
           SET status=?, submitted_at=?, updated_by=?, updated_at=?
           WHERE id=?""",
        (PO_STATUS_SUBMITTED, now, actor_id, now, po_id),
    )
    return get_purchase_order(master, po_id=po_id, include_cost=True)


def void_purchase_order(master, *, po_id: int, actor_id: int, now: str) -> dict:
    row = master.execute("SELECT * FROM purchase_orders WHERE id=?", (po_id,)).fetchone()
    if row is None:
        raise PurchaseOrderError("po_not_found", "po_not_found")
    if row["status"] in _TERMINAL:
        raise PurchaseOrderError("po_already_void", "po_already_void")
    if row["status"] not in {PO_STATUS_DRAFT, PO_STATUS_SUBMITTED}:
        raise PurchaseOrderError("po_not_voidable", "po_not_voidable")
    master.execute(
        """UPDATE purchase_orders
           SET status=?, voided_at=?, updated_by=?, updated_at=?
           WHERE id=?""",
        (PO_STATUS_VOID, now, actor_id, now, po_id),
    )
    return get_purchase_order(master, po_id=po_id, include_cost=True)
