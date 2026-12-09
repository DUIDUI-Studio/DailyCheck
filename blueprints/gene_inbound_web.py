"""Web 日常采购入库：复用来源核对与 document_writes，不经 MCP token ACL。

Flask 侧已由 stock.purchase_receive 守卫；此处强制非管理员操作者、仓/品一致、
来源行命中与单据键幂等。不开放 stock.restock 通用补货。
"""
from __future__ import annotations

from pathlib import Path

from mcp_server.data.unit_of_work import warehouse_connection
from mcp_server.data.warehouse import create_restock as _create_restock
from mcp_server.infra.errors import ForbiddenError, ValidationError, WriteError
from mcp_server.service import document_writes as documents
from mcp_server.service.purchase_source import require_source_line
from warehouse_paths import resolve_warehouse_path


def receive_purchase_for_web(
    master,
    *,
    warehouse_code: str,
    item_id: object,
    quantity: object,
    doc_no: object,
    line_no: object,
    batch_code: object,
    actor_id: int,
    reason: str | None = None,
    factor: object = 1,
    base_dir: Path,
    db_dir: Path,
    allow_admin_actor: bool = False,
) -> dict:
    if actor_id <= 0:
        raise ValidationError("invalid_created_by")
    user = master.execute(
        "SELECT id, is_admin, is_active FROM users WHERE id=?", (actor_id,),
    ).fetchone()
    if user is None or not user["is_active"]:
        raise ForbiddenError("forbidden_actor")
    if bool(user["is_admin"]) and not allow_admin_actor:
        raise ForbiddenError("forbidden_admin_actor")

    code = str(warehouse_code or "").strip()
    if not code:
        raise ValidationError("warehouse_code_required")
    try:
        iid = int(item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValidationError("invalid_item_id") from None
    if batch_code is None or str(batch_code).strip() == "":
        raise ValidationError("invalid_batch_code")

    wh_row = master.execute(
        "SELECT code, db_path, tenant_id FROM warehouses WHERE code=?", (code,),
    ).fetchone()
    if wh_row is None:
        raise ForbiddenError("forbidden_warehouse")

    source = require_source_line(
        master,
        doc_no=doc_no,
        line_no=line_no,
        warehouse_code=code,
        item_id=iid,
    )
    payload = documents.validate(
        iid,
        quantity,
        reason,
        doc_no,
        line_no,
        factor if factor is not None else 1,
        batch_code=str(batch_code).strip(),
        created_by=int(actor_id),
    )
    if source.get("expected_qty") is not None and float(payload.effective) > float(source["expected_qty"]):
        raise WriteError(
            "source_qty_exceeded",
            "receive quantity exceeds registered expected_qty",
        )

    wh_path = resolve_warehouse_path(wh_row["db_path"], base_dir, db_dir=db_dir)
    wh = {"code": code, "db_path": str(wh_path)}
    return documents.create(
        "restock",
        payload,
        code,
        wh,
        reason,
        warehouse_connection,
        _create_restock,
    )
