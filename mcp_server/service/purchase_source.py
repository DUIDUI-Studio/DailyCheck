"""采购到货来源核对：只读登记表，不做采购审批或编造流程。

本系统无自建采购单。可读取的外部入向单据是 WMS（朴宇）入库单行；
运营可将已核对的外部行登记为 inbound_source_lines（external_mirror），
隔离合成环境则登记 synthetic 行。purchase_receive 必须命中且仓/品项一致。
"""
from __future__ import annotations

from mcp_server.infra.errors import ValidationError, WriteError


def require_source_line(
    master,
    *,
    doc_no: object,
    line_no: object,
    warehouse_code: str,
    item_id: int,
) -> dict:
    """Return the registered source row or raise without posting stock."""
    doc = str(doc_no).strip() if doc_no is not None else ""
    line = str(line_no).strip() if line_no is not None else ""
    if not doc or not line:
        raise ValidationError("doc_no_and_line_no_required_together")

    row = master.execute(
        """SELECT doc_no, line_no, warehouse_code, item_id, source_kind,
                  expected_qty, note
           FROM inbound_source_lines
           WHERE doc_no=? AND line_no=?""",
        (doc, line),
    ).fetchone()
    if row is None:
        raise WriteError("source_line_not_found", "inbound source line is not registered")

    if str(row["warehouse_code"]) != warehouse_code:
        raise WriteError(
            "source_warehouse_mismatch",
            "inbound source line warehouse does not match receive warehouse",
        )
    if int(row["item_id"]) != int(item_id):
        raise WriteError(
            "source_item_mismatch",
            "inbound source line item does not match receive item",
        )

    kind = str(row["source_kind"] or "").strip()
    if kind not in {"external_mirror", "synthetic"}:
        raise WriteError("source_kind_invalid", "inbound source_kind is not allowed")

    return {
        "doc_no": row["doc_no"],
        "line_no": row["line_no"],
        "warehouse_code": row["warehouse_code"],
        "item_id": int(row["item_id"]),
        "source_kind": kind,
        "expected_qty": (
            None if row["expected_qty"] is None else float(row["expected_qty"])
        ),
        "note": row["note"],
    }
