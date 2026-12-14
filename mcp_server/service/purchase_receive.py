"""Gene 采购到货入账：复用 document_writes，强制源单行/批次/操作者与仓权限。"""
from __future__ import annotations

from functools import partial

from mcp_server.data.master import resolve_warehouse
from mcp_server.data.unit_of_work import master_connection, warehouse_connection
from mcp_server.data.warehouse import create_restock as _create_restock
from mcp_server.infra.errors import ForbiddenError, ValidationError, WriteError
from mcp_server.service import document_writes as documents
from mcp_server.service.auth import AuthContext, check_warehouse
from mcp_server.service.purchase_source import require_source_line
from mcp_server.service.store_order_writes import (
    _require_actor_permission,
    _require_write_scope,
    _resolve_write_actor,
)


def receive_purchase(
    ctx: AuthContext,
    *,
    warehouse_code: object,
    item_id: object,
    quantity: object,
    doc_no: object,
    line_no: object,
    batch_code: object,
    actor_id: object = None,
    reason: str | None = None,
    factor: object = 1,
) -> dict:
    """Post one purchase-arrival restock line under a document key."""
    _require_write_scope(ctx)
    code = str(warehouse_code or "").strip()
    if not code:
        raise ValidationError("warehouse_code_required")
    if not check_warehouse(ctx, code):
        raise ForbiddenError("forbidden_warehouse")
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        raise ValidationError("invalid_item_id") from None
    if doc_no is None or line_no is None:
        raise ValidationError("doc_no_and_line_no_required_together")
    if batch_code is None or str(batch_code).strip() == "":
        raise ValidationError("invalid_batch_code")

    with master_connection(read_only=True) as master:
        actor, tenant_id = _resolve_write_actor(ctx, master, actor_id)
        _require_actor_permission(
            master, actor, tenant_id, [code], "stock.purchase_receive", managed=ctx.managed_access,
        )
        wh_row = master.execute(
            "SELECT tenant_id FROM warehouses WHERE code=?", (code,),
        ).fetchone()
        if wh_row is None or int(wh_row["tenant_id"]) != tenant_id:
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
        batch_code=str(batch_code),
        created_by=actor,
    )
    if source.get("expected_qty") is not None and float(payload.effective) > float(source["expected_qty"]):
        raise WriteError(
            "source_qty_exceeded",
            "receive quantity exceeds registered expected_qty",
        )
    wh = documents.resolve(code, ctx, resolve_warehouse)
    connection = (
        partial(warehouse_connection, base_dir=ctx.warehouse_base_dir)
        if ctx.warehouse_base_dir is not None
        else warehouse_connection
    )
    return documents.create(
        "restock",
        payload,
        code,
        wh,
        reason,
        connection,
        _create_restock,
    )
