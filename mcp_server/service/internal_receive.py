"""按仓按渠道的内部普通入库。

复用既有普通入库事务（restock_requests / items / stock_movements），
独立权限与 Web/MCP 入口，不引入单据行号、跨端防重或新表。
身份由登录会话或 token 绑定主体服务端解析；预览只读无副作用。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
from functools import partial
from pathlib import Path

from access_packages import user_codes
from blueprints import order_changes_pure as ocp
from mcp_server.data.master import resolve_warehouse
from mcp_server.data.unit_of_work import master_connection, warehouse_connection
from mcp_server.data.warehouse import create_restock as _create_restock
from mcp_server.infra.errors import ForbiddenError, NotFoundError, ValidationError
from mcp_server.service import document_writes as documents
from mcp_server.service.auth import AuthContext, check_warehouse
from mcp_server.service.store_order_writes import (
    _require_actor_permission,
    _require_write_scope,
    _resolve_write_actor,
)
from warehouse_paths import resolve_warehouse_path

PERMISSION = "stock.internal_receive"


def _positive_decimal(value, name):
    if type(value) not in (int, float, Decimal):
        raise ValidationError(f"invalid_{name}")
    try:
        number = Decimal(str(value))
    except (ValueError, InvalidOperation):
        raise ValidationError(f"invalid_{name}") from None
    if not number.is_finite() or number <= 0:
        raise ValidationError(f"invalid_{name}")
    return number


def _text(value, name, limit, byte_limit):
    if not isinstance(value, str) or value.strip() == "":
        raise ValidationError(f"invalid_{name}")
    return documents.identity(value, name, limit, byte_limit)


def _item_metadata(conn, item_id: int) -> dict:
    item = conn.execute(
        "SELECT id, quantity, unit, aux_unit, aux_rate, is_active FROM items WHERE id=?",
        (item_id,),
    ).fetchone()
    if item is None:
        raise NotFoundError("item_not_found")
    if not item["is_active"]:
        raise ValidationError("item_inactive")
    base_unit = documents.identity(item["unit"], "base_unit", 32, 128)
    return {
        "unit": base_unit,
        "base_unit": base_unit,
        "aux_unit": item["aux_unit"],
        "aux_rate": item["aux_rate"],
        "quantity": float(item["quantity"]),
    }


def _raw_request(*, item_id, quantity, unit, batch_code, purpose):
    if type(item_id) is not int or item_id <= 0:
        raise ValidationError("invalid_item_id")
    qty = _positive_decimal(quantity, "quantity")
    qty_number = quantity if type(quantity) is int else float(qty)
    return {
        "item_id": item_id,
        "quantity": qty_number,
        "unit": _text(unit, "unit", 32, 128),
        "batch_code": _text(batch_code, "batch_code", 128, 512),
        "purpose": _text(purpose, "purpose", 255, 1024),
    }


def _unit_factor(meta, source_unit):
    if source_unit == meta["base_unit"]:
        return 1, Decimal(1)
    if not meta["aux_unit"] or source_unit != meta["aux_unit"]:
        raise ValidationError("invalid_unit")
    try:
        rate = Decimal(str(meta["aux_rate"])) if meta["aux_rate"] else Decimal(0)
    except InvalidOperation:
        rate = Decimal(0)
    if not rate.is_finite() or rate <= 0:
        raise ValidationError("invalid_aux_unit")
    with localcontext() as context:
        context.prec = 34
        factor = Decimal(1) / rate
    return float(factor), factor


def _prepare(conn, raw, actor_id):
    meta = _item_metadata(conn, raw["item_id"])
    factor_number, factor_decimal = _unit_factor(meta, raw["unit"])
    payload = documents.validate(
        raw["item_id"], raw["quantity"], raw["purpose"],
        documents.OMITTED, documents.OMITTED,
        factor_number, batch_code=raw["batch_code"], created_by=actor_id,
    )
    return payload, {
        "unit": raw["unit"],
        "base_unit": meta["base_unit"],
        "purpose": raw["purpose"],
        "factor": factor_decimal,
        "quantity": meta["quantity"],
    }


def _shape(
    payload, expected, warehouse_code, *, channel, actor_id, state=None, written=False,
):
    if not written:
        return {
            "id": None,
            "item_id": payload.item_id,
            "quantity": payload.quantity,
            "warehouse_code": warehouse_code,
            "input_quantity": documents.json_number(payload.input_quantity),
            "factor": documents.json_number(payload.factor),
            "unit": expected["unit"],
            "base_unit": expected["base_unit"],
            "batch_code": payload.batch_code,
            "purpose": expected["purpose"],
            "channel": channel,
            "created_by": actor_id,
            "movement_id": None,
            "before_quantity": state["before_quantity"],
            "after_quantity": state["after_quantity"],
            "created_at": None,
            "status": "预览",
            "applied": False,
            "preview": True,
        }
    row = state["row"]
    return {
        "id": row["id"],
        "item_id": row["item_id"],
        "quantity": float(row["requested_quantity"]),
        "warehouse_code": warehouse_code,
        "input_quantity": documents.json_number(row["input_quantity"]),
        "factor": documents.json_number(row["factor"]),
        "unit": expected["unit"],
        "base_unit": expected["base_unit"],
        "batch_code": row["batch_code"],
        "purpose": row["reason"],
        "channel": channel,
        "created_by": row["created_by"],
        "movement_id": state["movement_id"],
        "before_quantity": state["before_quantity"],
        "after_quantity": state["after_quantity"],
        "created_at": state["created_at"],
        "status": row["status"],
        "applied": True,
        "preview": False,
    }


def _preview(wh, code, *, raw, channel, actor_id, base_dir):
    with warehouse_connection(wh["db_path"], read_only=True, base_dir=base_dir) as conn:
        payload, expected = _prepare(conn, raw, actor_id)
    before = expected["quantity"]
    after = before + payload.quantity
    return _shape(
        payload, expected, code, channel=channel, actor_id=actor_id,
        state={"before_quantity": before, "after_quantity": after},
    )


def _write(connection, wh, code, *, raw, channel, actor_id, base_dir):
    with warehouse_connection(wh["db_path"], read_only=True, base_dir=base_dir) as conn:
        initial, expected = _prepare(conn, raw, actor_id)
    state: dict = {}

    def writer(conn, item_id, quantity, reason, **kwargs):
        current, current_expected = _prepare(conn, raw, actor_id)
        if current.snapshot != initial.snapshot:
            raise ValidationError("item_state_changed")
        before = current_expected["quantity"]
        created = _create_restock(
            conn, item_id, quantity, reason,
            doc_no=kwargs["doc_no"],
            line_no=kwargs["line_no"],
            input_quantity=kwargs["input_quantity"],
            factor=kwargs["factor"],
            batch_code=kwargs.get("batch_code"),
            created_by=kwargs.get("created_by", actor_id),
        )
        row = conn.execute(
            "SELECT * FROM restock_requests WHERE id=?", (created["id"],),
        ).fetchone()
        state.update(
            row=row,
            movement_id=created["movement_id"],
            before_quantity=before,
            after_quantity=before + quantity,
            created_at=row["created_at"],
        )
        return created

    documents.create(
        "restock", initial, code, wh, raw["purpose"], connection, writer,
    )
    return _shape(
        initial, expected, code, channel=channel, actor_id=actor_id,
        state=state, written=True,
    )


def receive_internal(
    ctx: AuthContext,
    *,
    warehouse_code: object,
    item_id: object,
    quantity: object,
    unit: object,
    batch_code: object,
    purpose: object,
    preview: bool = False,
) -> dict:
    """MCP entry: bound non-admin actor and exact write scope required."""
    _require_write_scope(ctx)
    if type(preview) is not bool:
        raise ValidationError("invalid_preview")
    code = str(warehouse_code or "").strip()
    if not code:
        raise ValidationError("warehouse_code_required")
    if not check_warehouse(ctx, code):
        raise ForbiddenError("forbidden_warehouse")
    if type(item_id) is not int or item_id <= 0:
        raise ValidationError("invalid_item_id")
    with master_connection(read_only=True) as master:
        actor, tenant_id = _resolve_write_actor(ctx, master, None)
        _require_actor_permission(
            master, actor, tenant_id, [code], PERMISSION, managed=True,
        )
        wh_row = master.execute(
            "SELECT tenant_id FROM warehouses WHERE code=?", (code,),
        ).fetchone()
        if wh_row is None or int(wh_row["tenant_id"]) != tenant_id:
            raise ForbiddenError("forbidden_warehouse")
    wh = documents.resolve(code, ctx, resolve_warehouse)
    raw = _raw_request(
        item_id=item_id, quantity=quantity, unit=unit,
        batch_code=batch_code, purpose=purpose,
    )
    base_dir = ctx.warehouse_base_dir
    if preview:
        return _preview(
            wh, code, raw=raw, channel="mcp", actor_id=actor, base_dir=base_dir,
        )
    connection = (
        partial(warehouse_connection, base_dir=base_dir)
        if base_dir is not None else warehouse_connection
    )
    return _write(
        connection, wh, code, raw=raw, channel="mcp", actor_id=actor,
        base_dir=base_dir,
    )


def receive_internal_for_web(
    master,
    *,
    warehouse_code: object,
    actor_id: object,
    item_id: object,
    quantity: object,
    unit: object,
    batch_code: object,
    purpose: object,
    preview: bool = False,
    base_dir: Path,
    db_dir: Path,
) -> dict:
    """Web entry: actor and warehouse come from the authenticated session."""
    if type(preview) is not bool:
        raise ValidationError("invalid_preview")
    if type(actor_id) is not int or actor_id <= 0:
        raise ValidationError("invalid_created_by")
    actor = master.execute(
        "SELECT id, username, is_active, is_admin, tenant_id FROM users WHERE id=?",
        (actor_id,),
    ).fetchone()
    if actor is None or not actor["is_active"]:
        raise ForbiddenError("forbidden_actor")
    if bool(actor["is_admin"]):
        raise ForbiddenError("forbidden_admin_actor")
    code = str(warehouse_code or "").strip()
    if not code:
        raise ValidationError("warehouse_code_required")
    wh_row = master.execute(
        "SELECT code, db_path, id, tenant_id FROM warehouses WHERE code=?", (code,),
    ).fetchone()
    if wh_row is None or int(wh_row["tenant_id"]) != int(actor["tenant_id"]):
        raise ForbiddenError("forbidden_warehouse")
    tenant_id = int(actor["tenant_id"])
    dynamic = user_codes(master, actor_id, tenant_id, int(wh_row["id"]), channel="web")
    if PERMISSION not in dynamic and not ocp._has_permission(
        master, actor_id, code, PERMISSION, tenant_id,
    ):
        raise ForbiddenError("forbidden_actor_permission")
    if type(item_id) is not int or item_id <= 0:
        raise ValidationError("invalid_item_id")
    path = resolve_warehouse_path(wh_row["db_path"], base_dir, db_dir=db_dir)
    wh = {"code": code, "db_path": str(path)}
    raw = _raw_request(
        item_id=item_id, quantity=quantity, unit=unit,
        batch_code=batch_code, purpose=purpose,
    )
    if preview:
        return _preview(
            wh, code, raw=raw, channel="web", actor_id=actor_id, base_dir=None,
        )
    return _write(
        warehouse_connection, wh, code, raw=raw, channel="web",
        actor_id=actor_id, base_dir=None,
    )
