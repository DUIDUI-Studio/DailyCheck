"""按仓按渠道的内部普通入库：独立权限、工具与单据键域。

复用 document_writes 的单事务/重放/并发契约；不读取采购来源行，不改写
旧通用补货/状态/删除语义。身份由登录会话或 token 绑定主体服务端解析。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from access_packages import user_codes
from blueprints import order_changes_pure as ocp
from mcp_server.data.master import resolve_warehouse
from mcp_server.data.unit_of_work import master_connection, warehouse_connection
from mcp_server.data.warehouse import create_internal_receive as _create_internal
from mcp_server.infra.errors import (
    ForbiddenError,
    NotFoundError,
    ValidationError,
    WriteError,
)
from mcp_server.service import document_writes as documents
from mcp_server.service.auth import AuthContext, check_warehouse
from mcp_server.service.store_order_writes import (
    _require_actor_permission,
    _require_write_scope,
    _resolve_write_actor,
)
from warehouse_paths import resolve_warehouse_path

PERMISSION = "stock.internal_receive"
DIRECTION = "internal_receive"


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


def _text(value, name, limit, byte_limit, *, required=True, optional=None):
    if value is None or (isinstance(value, str) and value.strip() == ""):
        if required:
            raise ValidationError(f"invalid_{name}")
        return optional
    if not isinstance(value, str):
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
    base_unit = _text(item["unit"], "base_unit", 32, 128)
    return {
        "unit": base_unit,
        "base_unit": base_unit,
        "aux_unit": item["aux_unit"],
        "aux_rate": item["aux_rate"],
        "quantity": float(item["quantity"]),
    }


def _raw_request(
    *, item_id, quantity, unit, doc_no, line_no, batch_code, purpose,
    manufacturer_lot,
):
    if type(item_id) is not int or item_id <= 0:
        raise ValidationError("invalid_item_id")
    qty = _positive_decimal(quantity, "quantity")
    return {
        "item_id": item_id,
        "quantity": qty,
        "input_quantity": documents.canonical(qty),
        "unit": _text(unit, "unit", 32, 128),
        "doc_no": documents.identity(doc_no, "doc_no", 128, 512),
        "line_no": documents.identity(line_no, "line_no", 64, 256),
        "batch_code": _text(batch_code, "batch_code", 128, 512),
        "purpose": _text(purpose, "purpose", 255, 1024),
        "manufacturer_lot": _text(
            manufacturer_lot, "manufacturer_lot", 128, 512,
            required=False, optional="unknown",
        ),
    }


def _payload(raw, meta):
    source_unit = raw["unit"]
    base_unit = meta["base_unit"]
    aux_rate_snapshot = None
    if source_unit == base_unit:
        factor = Decimal(1)
    else:
        aux_unit = meta["aux_unit"]
        rate = meta["aux_rate"]
        if not aux_unit or source_unit != aux_unit:
            raise ValidationError("invalid_unit")
        try:
            rate_decimal = Decimal(str(rate)) if rate else Decimal(0)
        except InvalidOperation:
            rate_decimal = Decimal(0)
        if not rate_decimal.is_finite() or rate_decimal <= 0:
            raise ValidationError("invalid_aux_unit")
        aux_rate_snapshot = str(rate_decimal)
        with localcontext() as context:
            context.prec = 34
            factor = Decimal(1) / rate_decimal
    payload = documents.validate(
        raw["item_id"], raw["quantity"], raw["purpose"], raw["doc_no"], raw["line_no"],
        factor, batch_code=raw["batch_code"], created_by=documents.OMITTED,
    )
    return payload, {
        "unit": source_unit,
        "base_unit": base_unit,
        "manufacturer_lot": raw["manufacturer_lot"],
        "purpose": raw["purpose"],
        "batch_code": raw["batch_code"],
        "aux_rate_snapshot": aux_rate_snapshot,
    }


def _journal_key(conn, raw):
    return documents.journal(
        conn, DIRECTION,
        SimpleNamespace(doc_no=raw["doc_no"], line_no=raw["line_no"]),
    )


def _replay_payload(conn, raw, key):
    row = conn.execute(
        "SELECT * FROM internal_receive_requests WHERE id=?", (key["request_id"],),
    ).fetchone()
    if row is None:
        raise WriteError(
            "document_line_deleted", "document_line_deleted",
            request_id=key["request_id"], committed=True,
        )
    if (
        key["item_id"] != raw["item_id"]
        or key["input_quantity"] != raw["input_quantity"]
        or key["reason"] != raw["purpose"]
        or row["item_id"] != raw["item_id"]
        or row["input_quantity"] != raw["input_quantity"]
        or row["unit"] != raw["unit"]
        or row["reason"] != raw["purpose"]
        or row["batch_code"] != raw["batch_code"]
        or row["manufacturer_lot"] != raw["manufacturer_lot"]
    ):
        raise WriteError("document_conflict", "document_line_payload_mismatch")
    try:
        factor = Decimal(row["factor"])
    except InvalidOperation:
        raise WriteError(
            "document_line_state_conflict", "document_line_state_conflict",
        ) from None
    payload = documents.validate(
        raw["item_id"], raw["quantity"], raw["purpose"], raw["doc_no"], raw["line_no"],
        factor, batch_code=raw["batch_code"], created_by=documents.OMITTED,
    )
    documents.replay(conn, DIRECTION, payload, key)
    return payload, row


def _extra_check(expected):
    def check(row):
        if (
            row["unit"] != expected["unit"]
            or row["base_unit"] != expected["base_unit"]
            or row["manufacturer_lot"] != expected["manufacturer_lot"]
            or row["reason"] != expected["purpose"]
            or row["batch_code"] != expected["batch_code"]
        ):
            raise WriteError("document_conflict", "document_line_payload_mismatch")

    return check


def _raw_extra_check(raw):
    def check(row):
        if (
            row["item_id"] != raw["item_id"]
            or row["unit"] != raw["unit"]
            or row["reason"] != raw["purpose"]
            or row["batch_code"] != raw["batch_code"]
            or row["manufacturer_lot"] != raw["manufacturer_lot"]
        ):
            raise WriteError("document_conflict", "document_line_payload_mismatch")

    return check


def _shape_row(row, warehouse_code: str, *, replayed: bool, preview: bool) -> dict:
    return {
        "id": row["id"],
        "item_id": row["item_id"],
        "quantity": float(row["requested_quantity"]),
        "warehouse_code": warehouse_code,
        "doc_no": row["doc_no"],
        "line_no": row["line_no"],
        "input_quantity": documents.json_number(row["input_quantity"]),
        "factor": documents.json_number(row["factor"]),
        "unit": row["unit"],
        "base_unit": row["base_unit"],
        "batch_code": row["batch_code"],
        "manufacturer_lot": row["manufacturer_lot"],
        "purpose": row["reason"],
        "channel": row["channel"],
        "created_by": row["created_by"],
        "movement_id": row["movement_id"],
        "before_quantity": float(row["before_quantity"]),
        "after_quantity": float(row["after_quantity"]),
        "created_at": row["created_at"],
        "status": row["status"],
        "rolled_back": None,
        "replayed": replayed,
        "applied": not replayed and not preview,
        "preview": preview,
    }


def _extra_fields(row, _direction, _warehouse_code, _replayed):
    return {
        "unit": row["unit"],
        "base_unit": row["base_unit"],
        "manufacturer_lot": row["manufacturer_lot"],
        "purpose": row["reason"],
        "channel": row["channel"],
        "movement_id": row["movement_id"],
        "before_quantity": float(row["before_quantity"]),
        "after_quantity": float(row["after_quantity"]),
        "created_at": row["created_at"],
        "preview": False,
    }


def _preview(
    wh, code, *, item_id, quantity, unit, doc_no, line_no, batch_code, purpose,
    manufacturer_lot, base_dir,
):
    raw = _raw_request(
        item_id=item_id, quantity=quantity, unit=unit, doc_no=doc_no,
        line_no=line_no, batch_code=batch_code, purpose=purpose,
        manufacturer_lot=manufacturer_lot,
    )
    with warehouse_connection(wh["db_path"], read_only=True, base_dir=base_dir) as conn:
        key = _journal_key(conn, raw)
        if key is not None:
            _, row = _replay_payload(conn, raw, key)
            return _shape_row(row, code, replayed=True, preview=True)
        meta = _item_metadata(conn, raw["item_id"])
        payload, expected = _payload(raw, meta)
        key = documents.journal(conn, DIRECTION, payload)
        if key is not None:
            _, row = _replay_payload(conn, raw, key)
            return _shape_row(row, code, replayed=True, preview=True)
        after = meta["quantity"] + payload.quantity
        return {
            "id": None,
            "item_id": payload.item_id,
            "quantity": payload.quantity,
            "warehouse_code": code,
            "doc_no": payload.doc_no,
            "line_no": payload.line_no,
            "input_quantity": documents.json_number(payload.input_quantity),
            "factor": documents.json_number(payload.factor),
            "unit": expected["unit"],
            "base_unit": expected["base_unit"],
            "batch_code": payload.batch_code,
            "manufacturer_lot": expected["manufacturer_lot"],
            "purpose": expected["purpose"],
            "channel": None,
            "created_by": None,
            "movement_id": None,
            "before_quantity": meta["quantity"],
            "after_quantity": after,
            "created_at": None,
            "status": "预览",
            "rolled_back": None,
            "replayed": False,
            "applied": False,
            "preview": True,
        }


def _write(
    connection, wh, code, *, channel, actor_id, actor_username, item_id, quantity,
    unit, doc_no, line_no, batch_code, purpose, manufacturer_lot, base_dir,
):
    raw = _raw_request(
        item_id=item_id, quantity=quantity, unit=unit, doc_no=doc_no,
        line_no=line_no, batch_code=batch_code, purpose=purpose,
        manufacturer_lot=manufacturer_lot,
    )
    state: dict = {}

    def writer(conn, item_id, quantity, reason, **kwargs):
        expected = state["expected"]
        return _create_internal(
            conn, item_id, quantity, reason,
            doc_no=kwargs["doc_no"],
            line_no=kwargs["line_no"],
            input_quantity=kwargs["input_quantity"],
            factor=kwargs["factor"],
            batch_code=kwargs["batch_code"],
            manufacturer_lot=expected["manufacturer_lot"],
            created_by=actor_id,
            actor_username=actor_username or "",
            channel=channel,
            unit=expected["unit"],
            base_unit=expected["base_unit"],
            aux_rate_snapshot=expected["aux_rate_snapshot"],
        )

    def resolver(conn):
        key = _journal_key(conn, raw)
        if key is not None:
            payload, _ = _replay_payload(conn, raw, key)
            return payload
        meta = _item_metadata(conn, raw["item_id"])
        payload, expected = _payload(raw, meta)
        state["expected"] = expected
        return payload

    def extra_check(row):
        if "expected" in state:
            _extra_check(state["expected"])(row)
        else:
            _raw_extra_check(raw)(row)

    return documents.create(
        DIRECTION, None, code, wh, raw["purpose"], connection, writer,
        extra_check=extra_check, extra_fields=_extra_fields,
        resolver=resolver, retry_safe_key=True,
    )


def receive_internal(
    ctx: AuthContext,
    *,
    warehouse_code: object,
    item_id: object,
    quantity: object,
    unit: object,
    doc_no: object,
    line_no: object,
    batch_code: object,
    purpose: object,
    manufacturer_lot: object = None,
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
        username_row = master.execute(
            "SELECT username FROM users WHERE id=?", (actor,),
        ).fetchone()
        username = username_row["username"] if username_row else ""
    wh = documents.resolve(code, ctx, resolve_warehouse)
    base_dir = ctx.warehouse_base_dir
    if preview:
        return _preview(
            wh, code, item_id=item_id, quantity=quantity, unit=unit, doc_no=doc_no,
            line_no=line_no, batch_code=batch_code, purpose=purpose,
            manufacturer_lot=manufacturer_lot, base_dir=base_dir,
        )
    connection = (
        partial(warehouse_connection, base_dir=base_dir)
        if base_dir is not None else warehouse_connection
    )
    return _write(
        connection, wh, code, channel="mcp", actor_id=actor, actor_username=username,
        item_id=item_id, quantity=quantity, unit=unit, doc_no=doc_no,
        line_no=line_no, batch_code=batch_code, purpose=purpose,
        manufacturer_lot=manufacturer_lot, base_dir=base_dir,
    )


def receive_internal_for_web(
    master,
    *,
    warehouse_code: object,
    actor_id: object,
    item_id: object,
    quantity: object,
    unit: object,
    doc_no: object,
    line_no: object,
    batch_code: object,
    purpose: object,
    manufacturer_lot: object = None,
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
    if preview:
        return _preview(
            wh, code, item_id=item_id, quantity=quantity, unit=unit, doc_no=doc_no,
            line_no=line_no, batch_code=batch_code, purpose=purpose,
            manufacturer_lot=manufacturer_lot, base_dir=None,
        )
    return _write(
        warehouse_connection, wh, code, channel="web", actor_id=actor_id,
        actor_username=actor["username"], item_id=item_id, quantity=quantity,
        unit=unit, doc_no=doc_no, line_no=line_no, batch_code=batch_code,
        purpose=purpose, manufacturer_lot=manufacturer_lot, base_dir=None,
    )
