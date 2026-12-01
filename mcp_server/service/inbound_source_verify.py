"""核实采购来源：生产读 WMS；隔离用合成夹具。不扩大 Gene token 读权。"""
from __future__ import annotations

import json
import os
from pathlib import Path

from mcp_server.infra.errors import McpError


class SourceVerifyError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _synthetic_rows() -> list[dict]:
    path = (os.environ.get("DAILYCHECK_INBOUND_SOURCE_FIXTURE") or "").strip()
    if not path:
        raise SourceVerifyError(
            "source_fixture_missing",
            "synthetic verify requires DAILYCHECK_INBOUND_SOURCE_FIXTURE",
        )
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise SourceVerifyError("source_fixture_invalid", "fixture must be a JSON array")
    return data


def _match_synthetic(doc_no: str, line_no: str) -> dict:
    for row in _synthetic_rows():
        if str(row.get("doc_no", "")).strip() == doc_no and str(row.get("line_no", "")).strip() == line_no:
            return row
    raise SourceVerifyError("source_not_found", "external source line not found in fixture")


def _match_wms(doc_no: str, line_no: str) -> dict:
    from mcp_server.service import wms, wms_web
    from mcp_server.service.policy import PUYU_COLD_STORAGE_WAREHOUSE_ID

    cfg = wms.load_config(strict_customer=True)
    rows = wms_web.document_lines_by_number(
        cfg,
        wms_web.Direction("in"),
        doc_no,
        warehouse_id=PUYU_COLD_STORAGE_WAREHOUSE_ID,
        owner_code="RTS012",
    )
    if not rows:
        raise SourceVerifyError("source_not_found", "wms document not found")
    if rows[0].get("owner_verified") != 1:
        raise SourceVerifyError("source_owner_unconfirmed", "wms owner not confirmed")
    if rows[0].get("match_count") != 1:
        raise SourceVerifyError("source_ambiguous", "wms document match is not unique")
    for row in rows:
        lid = row.get("line_id")
        if lid is None:
            continue
        if str(lid).strip() == line_no or str(row.get("line_no", "")).strip() == line_no:
            return {
                "doc_no": doc_no,
                "line_no": line_no,
                "goods_code": row.get("goods_code"),
                "qty": row.get("qty"),
                "unit": row.get("unit"),
                "source_ref": f"wms:in:{doc_no}:{lid}",
            }
    raise SourceVerifyError("source_line_not_found", "wms line not found on document")


def verify_inbound_source_line(
    *,
    doc_no: str,
    line_no: str,
    warehouse_code: str,
    item_id: int,
    item_sku: str | None,
) -> dict:
    """Return verified external facts; raise SourceVerifyError on mismatch/missing."""
    mode = (os.environ.get("DAILYCHECK_INBOUND_SOURCE_VERIFY") or "wms").strip().lower()
    try:
        if mode == "synthetic":
            raw = _match_synthetic(doc_no, line_no)
        elif mode == "wms":
            raw = _match_wms(doc_no, line_no)
        else:
            raise SourceVerifyError("verify_mode_invalid", f"unknown verify mode: {mode}")
    except McpError as exc:
        raise SourceVerifyError(exc.code, exc.message) from exc

    goods = str(raw.get("goods_code") or "").strip()
    if item_sku and goods and goods != item_sku:
        raise SourceVerifyError(
            "source_item_mismatch",
            "external goods_code does not match warehouse item sku",
        )
    fixture_wh = str(raw.get("warehouse_code") or "").strip()
    if fixture_wh and fixture_wh != warehouse_code:
        raise SourceVerifyError(
            "source_warehouse_mismatch",
            "external warehouse does not match receive warehouse",
        )
    qty = raw.get("qty")
    try:
        source_qty = float(qty) if qty is not None else None
    except (TypeError, ValueError) as exc:
        raise SourceVerifyError("invalid_source_qty", "external qty invalid") from exc
    return {
        "doc_no": doc_no,
        "line_no": line_no,
        "goods_code": goods or None,
        "source_qty": source_qty,
        "source_unit": (str(raw.get("unit")).strip() if raw.get("unit") is not None else None),
        "source_ref": raw.get("source_ref") or f"{mode}:{doc_no}:{line_no}",
        "verify_mode": mode,
    }
