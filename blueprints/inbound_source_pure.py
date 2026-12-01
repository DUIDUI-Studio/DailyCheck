"""采购到货来源登记纯函数：external_mirror 受控写入与冲突规则。

不做采购审批流。正式登记仅允许 source_kind=external_mirror。
重复键：载荷完全一致 → 幂等；不一致且非更正 → 冲突拒写。
"""
from __future__ import annotations

from typing import Any


class InboundSourceError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _norm_text(value: object, name: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise InboundSourceError("missing_field", f"{name}_required")
        return None
    text = str(value).strip()
    if not text:
        if required:
            raise InboundSourceError("missing_field", f"{name}_required")
        return None
    return text


def _norm_item_id(value: object) -> int:
    try:
        iid = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise InboundSourceError("invalid_item_id", "invalid_item_id") from exc
    if iid <= 0:
        raise InboundSourceError("invalid_item_id", "invalid_item_id")
    return iid


def _norm_qty(value: object, name: str, *, required: bool) -> float | None:
    if value is None or value == "":
        if required:
            raise InboundSourceError("missing_field", f"{name}_required")
        return None
    try:
        qty = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise InboundSourceError("invalid_qty", f"invalid_{name}") from exc
    if qty != qty or qty in (float("inf"), float("-inf")) or qty <= 0:
        raise InboundSourceError("invalid_qty", f"invalid_{name}")
    return qty


def _row_payload(row: Any) -> dict:
    return {
        "doc_no": row["doc_no"],
        "line_no": row["line_no"],
        "warehouse_code": row["warehouse_code"],
        "item_id": int(row["item_id"]),
        "source_kind": row["source_kind"],
        "expected_qty": None if row["expected_qty"] is None else float(row["expected_qty"]),
        "source_qty": None if row["source_qty"] is None else float(row["source_qty"]),
        "source_unit": row["source_unit"],
        "source_ref": row["source_ref"],
        "note": row["note"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def _same_business(existing: dict, candidate: dict) -> bool:
    keys = (
        "warehouse_code", "item_id", "source_kind", "expected_qty",
        "source_qty", "source_unit", "source_ref",
    )
    for key in keys:
        left, right = existing.get(key), candidate.get(key)
        if key in {"expected_qty", "source_qty"}:
            if left is None and right is None:
                continue
            if left is None or right is None:
                return False
            if float(left) != float(right):
                return False
            continue
        if (left or None) != (right or None):
            return False
    return True


def register_external_mirror(
    master,
    *,
    doc_no: object,
    line_no: object,
    warehouse_code: object,
    item_id: object,
    actor_id: int,
    now: str,
    expected_qty: object = None,
    source_qty: object = None,
    source_unit: object = None,
    source_ref: object = None,
    note: object = None,
    correct: bool = False,
    correction_reason: object = None,
) -> dict:
    """Insert or idempotent-replay an external_mirror row; optional audited correct."""
    doc = _norm_text(doc_no, "doc_no")
    line = _norm_text(line_no, "line_no")
    wh = _norm_text(warehouse_code, "warehouse_code")
    iid = _norm_item_id(item_id)
    exp = _norm_qty(expected_qty, "expected_qty", required=False)
    sq = _norm_qty(source_qty, "source_qty", required=False)
    unit = _norm_text(source_unit, "source_unit", required=False)
    ref = _norm_text(source_ref, "source_ref", required=False)
    note_text = _norm_text(note, "note", required=False)
    if actor_id <= 0:
        raise InboundSourceError("invalid_actor", "invalid_actor")

    wh_row = master.execute(
        "SELECT code, tenant_id FROM warehouses WHERE code=?", (wh,),
    ).fetchone()
    if wh_row is None:
        raise InboundSourceError("warehouse_not_found", "warehouse_not_found")

    candidate = {
        "doc_no": doc,
        "line_no": line,
        "warehouse_code": wh,
        "item_id": iid,
        "source_kind": "external_mirror",
        "expected_qty": exp,
        "source_qty": sq,
        "source_unit": unit,
        "source_ref": ref,
        "note": note_text,
    }

    existing = master.execute(
        "SELECT * FROM inbound_source_lines WHERE doc_no=? AND line_no=?",
        (doc, line),
    ).fetchone()
    if existing is None:
        master.execute(
            """INSERT INTO inbound_source_lines
               (doc_no, line_no, warehouse_code, item_id, source_kind,
                expected_qty, source_qty, source_unit, source_ref, note,
                created_by, created_at, updated_by, updated_at)
               VALUES (?, ?, ?, ?, 'external_mirror', ?, ?, ?, ?, ?, ?, ?, NULL, NULL)""",
            (doc, line, wh, iid, exp, sq, unit, ref, note_text, actor_id, now),
        )
        row = master.execute(
            "SELECT * FROM inbound_source_lines WHERE doc_no=? AND line_no=?",
            (doc, line),
        ).fetchone()
        return {"applied": True, "replayed": False, "corrected": False, "row": _row_payload(row)}

    prev = _row_payload(existing)
    if prev["source_kind"] != "external_mirror":
        raise InboundSourceError(
            "source_kind_conflict",
            "existing_row_is_not_external_mirror",
        )
    if _same_business(prev, candidate):
        return {"applied": False, "replayed": True, "corrected": False, "row": prev}

    if not correct:
        raise InboundSourceError(
            "source_register_conflict",
            "inbound_source_line_payload_mismatch",
        )
    reason = _norm_text(correction_reason, "correction_reason")
    master.execute(
        """UPDATE inbound_source_lines
           SET warehouse_code=?, item_id=?, expected_qty=?, source_qty=?,
               source_unit=?, source_ref=?, note=?,
               updated_by=?, updated_at=?
           WHERE doc_no=? AND line_no=?""",
        (wh, iid, exp, sq, unit, ref, note_text, actor_id, now, doc, line),
    )
    row = master.execute(
        "SELECT * FROM inbound_source_lines WHERE doc_no=? AND line_no=?",
        (doc, line),
    ).fetchone()
    out = _row_payload(row)
    out["correction_reason"] = reason
    out["previous"] = prev
    return {"applied": True, "replayed": False, "corrected": True, "row": out}


def list_external_mirrors(master, *, warehouse_code: str | None = None, limit: int = 100) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    if warehouse_code:
        rows = master.execute(
            """SELECT * FROM inbound_source_lines
               WHERE source_kind='external_mirror' AND warehouse_code=?
               ORDER BY created_at DESC, doc_no, line_no LIMIT ?""",
            (warehouse_code, limit),
        ).fetchall()
    else:
        rows = master.execute(
            """SELECT * FROM inbound_source_lines
               WHERE source_kind='external_mirror'
               ORDER BY created_at DESC, doc_no, line_no LIMIT ?""",
            (limit,),
        ).fetchall()
    return [_row_payload(r) for r in rows]
