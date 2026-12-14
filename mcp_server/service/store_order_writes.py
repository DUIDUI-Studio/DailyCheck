"""门店订单 MCP 写服务：复用 Web 纯函数，仅补 token ACL 与操作者校验。

收货经 ``receive_store_order`` 开放（显式 ``order.receive``，不走 Web manager
阶梯）；仍不开放取消、变更接受；不授予库存调整 / 主数据 / 平台管理路径。
写操作要求 token 显式仓库白名单（``allowed_warehouses is None`` 拒绝写入），
并要求经典 token 绑定非管理员 ``bound_actor_id``；调用方 ``actor_id`` 须与之
一致（可省略则用绑定主体）。MCP 发货只认显式 ``order.ship``，不走 Web staff 阶梯。
"""
from __future__ import annotations

import json
from contextlib import contextmanager

import blueprints.dc_transfer_pure as dtp
import blueprints.order_changes_pure as ocp
import blueprints.store_ordering_pure as sop
from mcp_server.data.unit_of_work import master_connection
from mcp_server.infra.errors import ForbiddenError, NotFoundError, ValidationError, WriteError
from mcp_server.service.auth import AuthContext, check_warehouse
from mcp_server.service.store_order import (
    _is_visible,
    _public_header,
    _shape_delivery,
    _shape_item,
)

_REVIEW_DECISIONS = frozenset({sop.ORDER_STATUS_APPROVED, sop.ORDER_STATUS_REJECTED})
_CREATE_FLOWS = frozenset({"store_order", "dc_transfer"})


def _require_write_scope(ctx: AuthContext) -> list[str]:
    if ctx.read_only:
        raise ForbiddenError("forbidden_read_only")
    codes = ctx.allowed_warehouses
    if codes is None:
        raise ForbiddenError("forbidden_unscoped_write")
    if not codes:
        raise ForbiddenError("forbidden_warehouse")
    return list(codes)


def _resolve_write_actor(ctx: AuthContext, conn, actor_id: object) -> tuple[int, int]:
    """Return ``(actor_id, tenant_id)`` for the token-bound non-admin operator.

    Binding missing / inactive / admin / mismatch with presented ``actor_id``
    all reject the write. When ``actor_id`` is omitted, the bound subject is used.
    """
    bound = ctx.bound_actor_id
    if bound is None:
        raise ForbiddenError("forbidden_unbound_actor")
    try:
        bound_id = int(bound)
    except (TypeError, ValueError):
        raise ForbiddenError("forbidden_unbound_actor") from None
    if bound_id <= 0:
        raise ForbiddenError("forbidden_unbound_actor")

    if actor_id is not None and str(actor_id).strip() != "":
        try:
            presented = int(actor_id)
        except (TypeError, ValueError):
            raise ValidationError("actor_id required") from None
        if presented != bound_id:
            raise ForbiddenError("forbidden_actor_mismatch")

    row = conn.execute(
        "SELECT id, is_active, tenant_id, is_admin FROM users WHERE id=?",
        (bound_id,),
    ).fetchone()
    if row is None or not row["is_active"]:
        raise ForbiddenError("forbidden_actor")
    if bool(row["is_admin"]):
        raise ForbiddenError("forbidden_admin_actor")
    return int(row["id"]), int(row["tenant_id"])


def _require_actor_permission(
    conn, actor_id: int, tenant_id: int,
    warehouses: list[str], permission: str, *, managed=False,
) -> None:
    """Bound non-admin actor must hold ``permission`` on every listed warehouse."""
    if not warehouses:
        raise ForbiddenError("forbidden_actor_permission")
    for code in warehouses:
        wh = conn.execute(
            "SELECT tenant_id FROM warehouses WHERE code=?", (code,),
        ).fetchone()
        if wh is None or int(wh["tenant_id"]) != tenant_id:
            raise ForbiddenError("forbidden_actor_permission")
        if managed:
            from access_packages import actor_codes

            if permission in actor_codes(conn, actor_id, tenant_id, code):
                continue
        if not ocp._has_permission(conn, actor_id, code, permission, tenant_id):
            raise ForbiddenError("forbidden_actor_permission")


def _assert_mcp_ship_permission(
    conn, order: dict, actor_id: int, tenant_id: int, source: str,
) -> None:
    """MCP ship gate: explicit ``order.ship`` only (no Web staff/manager ladder)."""
    row = conn.execute(
        """SELECT w.tenant_id, w.warehouse_type
           FROM warehouses w WHERE w.code=?""",
        (source,),
    ).fetchone()
    if row is None or row["warehouse_type"] != "distribution_center":
        raise ForbiddenError("forbidden_actor_permission")
    if int(row["tenant_id"]) != tenant_id:
        raise ForbiddenError("forbidden_actor_permission")
    if not ocp._has_permission(conn, actor_id, source, "order.ship", tenant_id):
        raise ForbiddenError("forbidden_actor_permission")
    target = conn.execute(
        "SELECT tenant_id FROM warehouses WHERE code=?",
        (order["store_warehouse_code"],),
    ).fetchone()
    if target is None or int(target["tenant_id"]) != tenant_id:
        raise ForbiddenError("forbidden_actor_permission")


def _require_warehouses(ctx: AuthContext, *codes: str) -> None:
    for code in codes:
        if not code or not check_warehouse(ctx, code):
            raise ForbiddenError("forbidden_warehouse")


def _participants(conn, order_id: int) -> list[str]:
    return list(sop.order_participants(conn, order_id))


def _require_all_participants(ctx: AuthContext, participants: list[str]) -> None:
    if not participants:
        raise ForbiddenError("forbidden_order_scope")
    missing = [code for code in participants if not check_warehouse(ctx, code)]
    if missing:
        raise ForbiddenError("forbidden_order_scope")


def _shape_write_detail(detail: dict) -> dict:
    header = _public_header(detail)
    return {
        "order": header,
        "items": [_shape_item(r) for r in detail.get("order_items", [])],
        "deliveries": [_shape_delivery(r) for r in detail.get("deliveries", [])],
        "receipts": detail.get("receipts", []),
        "status_history": detail.get("status_history", []),
    }


def review_store_order(
    ctx: AuthContext,
    *,
    order_id: object,
    decision: object,
    actor_id: object,
    note: str | None = None,
) -> dict:
    """Approve or reject a pending order. Requires token coverage of ALL participants."""
    _require_write_scope(ctx)
    if decision not in _REVIEW_DECISIONS:
        raise ValidationError("decision must be approved or rejected")
    try:
        oid = int(order_id)
    except (TypeError, ValueError):
        raise ValidationError("order_id required") from None

    with master_connection(read_only=False) as conn:
        actor, tenant_id = _resolve_write_actor(ctx, conn, actor_id)
        if not _is_visible(conn, oid, ctx.allowed_warehouses):
            raise NotFoundError("not_found")
        participants = _participants(conn, oid)
        _require_all_participants(ctx, participants)
        _require_actor_permission(
            conn, actor, tenant_id, participants, "order.approve",
        )
        try:
            detail = sop.review_order(conn, oid, str(decision), actor, note)
        except ValueError as exc:
            raise WriteError("review_rejected", str(exc)) from exc
    return {"applied": True, "replayed": False, **_shape_write_detail(detail)}


def ship_store_order(
    ctx: AuthContext,
    *,
    order_id: object,
    actor_id: object,
    operator_warehouse_code: object,
    op_no: object,
    line_qty: object,
    tracking_note: str | None = None,
) -> dict:
    """Ship one source warehouse's outstanding lines under an idempotent op_no."""
    _require_write_scope(ctx)
    try:
        oid = int(order_id)
    except (TypeError, ValueError):
        raise ValidationError("order_id required") from None
    source = str(operator_warehouse_code or "").strip()
    if not source:
        raise ValidationError("operator_warehouse_code required")
    key = str(op_no or "").strip()
    if not key:
        raise ValidationError("op_no required")
    if not isinstance(line_qty, dict) or not line_qty:
        raise ValidationError("line_qty required")
    parsed: dict[int, float] = {}
    for raw_id, raw_qty in line_qty.items():
        try:
            item_id = int(raw_id)
            qty = float(raw_qty)
        except (TypeError, ValueError):
            raise ValidationError("invalid line_qty") from None
        if qty <= 0:
            raise ValidationError("line quantities must be positive")
        if item_id in parsed:
            raise ValidationError("duplicate line_qty")
        parsed[item_id] = qty
    _require_warehouses(ctx, source)

    with master_connection(read_only=False) as conn:
        actor, tenant_id = _resolve_write_actor(ctx, conn, actor_id)
        if not _is_visible(conn, oid, ctx.allowed_warehouses):
            raise NotFoundError("not_found")
        order = sop.get_order_detail(conn, oid)
        if order is None:
            raise NotFoundError("not_found")
        # MCP boundary: explicit order.ship only; Web ladder stays in assert_ship_permission.
        _assert_mcp_ship_permission(conn, order, actor, tenant_id, source)
        before = ocp.get_claim(conn, key)
        try:
            detail = sop.ship_partial(
                conn,
                sop.open_warehouse_db,
                order_id=oid,
                operator_dc_code=source,
                op_no=key,
                line_qty=parsed,
                shipped_by=actor,
                tracking_note=tracking_note,
                request_mode="explicit",
            )
        except (ValueError, PermissionError) as exc:
            raise WriteError("ship_rejected", str(exc)) from exc
        after = ocp.get_claim(conn, key)
    replayed = before is not None and after is not None and before.get("id") == after.get("id")
    return {
        "applied": not replayed,
        "replayed": bool(replayed),
        "op_no": key,
        "operator_warehouse_code": source,
        **_shape_write_detail(detail),
    }


def create_store_order(
    ctx: AuthContext,
    *,
    flow_type: object,
    actor_id: object,
    items: object,
    store_warehouse_code: object = None,
    dc_warehouse_code: object = None,
    from_warehouse_code: object = None,
    to_warehouse_code: object = None,
    expected_delivery_date: str | None = None,
    note: str | None = None,
    confirm_price_change: bool = False,
) -> dict:
    """Create a store_order (via cart submit) or dc_transfer document."""
    _require_write_scope(ctx)
    flow = str(flow_type or "").strip()
    if flow not in _CREATE_FLOWS:
        raise ValidationError("flow_type must be store_order or dc_transfer")
    permission = "transfer.create" if flow == "dc_transfer" else "order.create"
    if ctx.permission_codes is not None and permission not in ctx.permission_codes:
        raise ForbiddenError(f"forbidden_permission:{permission}")
    if not isinstance(items, list) or not items:
        raise ValidationError("items required")

    with master_connection(read_only=False) as conn:
        actor, tenant_id = _resolve_write_actor(ctx, conn, actor_id)
        if flow == "dc_transfer":
            source = str(from_warehouse_code or "").strip()
            target = str(to_warehouse_code or "").strip()
            if not source or not target:
                raise ValidationError("from_warehouse_code and to_warehouse_code required")
            _require_warehouses(ctx, source, target)
            _require_scope_tenant(conn, tenant_id, source, target)
            _require_actor_permission(
                conn, actor, tenant_id, [source], "transfer.create",
            )
            try:
                detail = dtp.create_transfer_order(
                    conn,
                    from_warehouse_code=source,
                    to_warehouse_code=target,
                    items=items,
                    actor_id=actor,
                    note=note,
                    expected_delivery_date=expected_delivery_date,
                )
            except ValueError as exc:
                raise WriteError("create_rejected", str(exc)) from exc
            return {"applied": True, "replayed": False, **_shape_write_detail(detail)}

        store = str(store_warehouse_code or "").strip()
        if not store:
            raise ValidationError("store_warehouse_code required")
        _require_warehouses(ctx, store)
        _require_actor_permission(
            conn, actor, tenant_id, [store], "order.create",
        )
        dc = str(dc_warehouse_code or "").strip() or None
        parsed_items = _parse_create_items(items)
        # Resolve all warehouse sources under the same write lock as cart/order
        # changes. No cart rows are created or cleared on an authorization error.
        conn.execute("BEGIN IMMEDIATE")
        sources = {sop.get_routing(conn, item[0]) for item in parsed_items} \
            if sop.multi_warehouse_enabled() else {dc}
        if None in sources:
            raise WriteError("create_rejected", "fulfillment warehouse is required for each item")
        if dc:
            sources.add(dc)
        _require_warehouses(ctx, *sources)
        _require_scope_tenant(conn, tenant_id, *sources)
        cart = sop.get_or_create_cart(conn, actor, store, dc, commit=False)
        sop.clear_cart(conn, cart["id"], commit=False)
        try:
            for canonical_id, quantity, unit in parsed_items:
                sop.add_cart_item(conn, cart["id"], canonical_id, quantity, unit, commit=False)
            result = sop.submit_order(
                conn,
                cart["id"],
                actor,
                expected_delivery_date,
                note,
                confirm_price_change=bool(confirm_price_change),
            )
        except ValueError as exc:
            raise WriteError("create_rejected", str(exc)) from exc
        if isinstance(result, dict) and result.get("price_changed"):
            return {
                "applied": False,
                "replayed": False,
                "price_changed": result["price_changed"],
                "order": None,
                "items": [],
                "deliveries": [],
                "receipts": [],
                "status_history": [],
            }
        return {"applied": True, "replayed": False, **_shape_write_detail(result)}


def _parse_create_items(items):
    parsed = []
    for raw in items:
        if not isinstance(raw, dict):
            raise ValidationError("invalid items")
        try:
            parsed.append((int(raw["canonical_id"]), float(raw["quantity"]),
                           str(raw.get("unit") or "件")))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("invalid items") from exc
    return parsed


def _require_scope_tenant(conn, tenant_id, *codes):
    for code in codes:
        row = conn.execute(
            "SELECT tenant_id FROM warehouses WHERE code=?", (code,),
        ).fetchone()
        if row is None or row[0] != tenant_id:
            raise ForbiddenError("forbidden_warehouse")


def receive_store_order(
    ctx: AuthContext,
    *,
    order_id: object,
    actor_id: object,
    op_no: object,
    item_qty: object,
    note: str | None = None,
) -> dict:
    """Receive shipped quantities into the order's destination warehouse."""
    _require_write_scope(ctx)
    try:
        oid = int(order_id)
    except (TypeError, ValueError):
        raise ValidationError("order_id required") from None
    key = str(op_no or "").strip()
    if not key:
        raise ValidationError("op_no required")
    if not isinstance(item_qty, dict) or not item_qty:
        raise ValidationError("item_qty required")
    parsed: dict[int, float] = {}
    for raw_id, raw_qty in item_qty.items():
        try:
            item_id = int(raw_id)
            qty = float(raw_qty)
        except (TypeError, ValueError):
            raise ValidationError("invalid item_qty") from None
        if qty <= 0:
            raise ValidationError("line quantities must be positive")
        if item_id in parsed:
            raise ValidationError("duplicate item_qty")
        parsed[item_id] = qty

    with master_connection(read_only=False) as conn:
        actor, tenant_id = _resolve_write_actor(ctx, conn, actor_id)
        if not _is_visible(conn, oid, ctx.allowed_warehouses):
            raise NotFoundError("not_found")
        order = sop.get_order_detail(conn, oid)
        if order is None:
            raise NotFoundError("not_found")
        store = str(order["store_warehouse_code"] or "").strip()
        if not store:
            raise ValidationError("receiving warehouse missing")
        _require_warehouses(ctx, store)
        _require_actor_permission(conn, actor, tenant_id, [store], "order.receive")
        try:
            result = sop.receive_partial(
                conn,
                sop.open_warehouse_db,
                order_id=oid,
                op_no=key,
                item_qty=parsed,
                received_by=actor,
                note=note,
            )
        except (ValueError, PermissionError) as exc:
            raise WriteError("receive_rejected", str(exc)) from exc
        detail = sop.get_order_detail(conn, oid)
    replayed = bool(result.get("idempotent"))
    return {
        "applied": not replayed,
        "replayed": replayed,
        "op_no": key,
        "receiving_warehouse_code": store,
        "receive": {
            "receipts": result.get("receipts", []),
            "new_order_status": result.get("new_order_status"),
            "is_fully_received": result.get("is_fully_received"),
            "transitioned_to_delivered": result.get("transitioned_to_delivered"),
        },
        **_shape_write_detail(detail or {}),
    }


def _change_id(value: object, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{name} required") from None


def _change_warehouse(ctx: AuthContext, code: object) -> str:
    warehouse = str(code or "").strip()
    if not warehouse:
        raise ValidationError("current_warehouse_code required")
    _require_warehouses(ctx, warehouse)
    return warehouse


def _change_key(value: object) -> str:
    key = str(value or "").strip()
    if not key:
        raise ValidationError("request_key required")
    return key


def _require_order_visible(ctx: AuthContext, conn, order_id: int) -> None:
    if not _is_visible(conn, order_id, ctx.allowed_warehouses):
        raise NotFoundError("not_found")


def _authorize_change_scope(
    ctx: AuthContext, conn, order_id: int, actor_id: int, required: list[str],
) -> None:
    # The write command calls this inside its master transaction, including replays.
    actor, tenant = _resolve_write_actor(ctx, conn, actor_id)
    _require_order_visible(ctx, conn, order_id)
    sources = sorted(set(_participants(conn, order_id)) | set(required))
    _require_all_participants(ctx, sources)
    _require_actor_permission(conn, actor, tenant, sources, "order.approve")


def _read_change_proposal(ctx: AuthContext, conn, order_id: int, proposal_id: int) -> dict:
    _require_order_visible(ctx, conn, order_id)
    proposal = ocp.proposal_detail(conn, order_id, proposal_id)
    if proposal is None:
        raise NotFoundError("not_found")
    return proposal


@contextmanager
def _change_errors():
    try:
        yield
    except LookupError as exc:
        raise NotFoundError("not_found") from exc
    except PermissionError as exc:
        raise ForbiddenError(str(exc) or "forbidden_change") from exc
    except ValueError as exc:
        raise WriteError("change_rejected", str(exc)) from exc


def _change_operation(operation: dict, replacement: dict | None) -> dict:
    replacement_fields = (
        "canonical_id", "source_warehouse_code", "unit", "quantity",
        "order_multiple", "unit_price_snapshot", "product",
    )
    return {
        **{key: operation[key] for key in ("order_item_id", "operation", "base_line_revision")},
        **{key: ocp.quantity(operation[key]) for key in (
            "baseline_quantity", "baseline_shipped", "remove_quantity",
        )},
        "replacement": (
            {key: replacement[key] for key in replacement_fields} if replacement else None
        ),
    }


def _change_totals(side: dict) -> dict:
    fields = (
        "order_item_id", "canonical_id", "source_warehouse_code", "quantity",
        "unit", "line_amount", "product", "replaces_order_item_id",
        "unit_price_snapshot", "shipped_quantity", "fulfilled_quantity",
    )
    return {
        **{key: side[key] for key in ("goods_amount", "shipping_fee", "total_amount")},
        "lines": [{key: line[key] for key in fields if key in line} for line in side["lines"]],
    }


def preview_store_order_change(
    ctx: AuthContext, *, order_id: object, actor_id: object,
    current_warehouse_code: object, intent: object,
) -> dict:
    """Calculate a proposal using read-only master and catalogue handles."""
    if ctx.allowed_warehouses is None:
        raise ForbiddenError("forbidden_unscoped_preview")
    oid = _change_id(order_id, "order_id")
    warehouse = _change_warehouse(ctx, current_warehouse_code)
    if not isinstance(intent, dict):
        raise ValidationError("intent required")
    with master_connection(read_only=True) as conn:
        conn.execute("BEGIN")
        actor, _ = _resolve_write_actor(ctx, conn, actor_id)
        _require_order_visible(ctx, conn, oid)
        _require_all_participants(ctx, _participants(conn, oid))
        with _change_errors():
            preview = ocp.preview_proposal(
                conn,
                order_id=oid,
                actor_id=actor,
                current_warehouse_code=warehouse,
                intent=intent,
            )
        snapshot = preview["snapshot"]
        _require_all_participants(ctx, snapshot["required_warehouses"])
    return {
        "order_id": oid, "base_change_revision": snapshot["base_change_revision"],
        "digest": preview["digest"], "required_warehouses": snapshot["required_warehouses"],
        "before": _change_totals(snapshot["before"]), "after": _change_totals(snapshot["after"]),
        "delta": snapshot["delta"], "fee_basis": snapshot["fee_basis"],
        "operations": [
            _change_operation(line, line["replacement"]) for line in snapshot["operations"]
        ],
    }


def get_store_order_change(ctx: AuthContext, *, order_id: object, proposal_id: object) -> dict:
    oid = _change_id(order_id, "order_id")
    pid = _change_id(proposal_id, "proposal_id")
    with master_connection(read_only=True) as conn:
        conn.execute("BEGIN")
        proposal = _read_change_proposal(ctx, conn, oid, pid)
    fields = (
        "order_id", "sequence", "status", "proposed_by", "reason", "created_at",
        "decided_by", "decided_at", "decision_note", "stale_reason",
    )
    return {
        **{key: proposal[key] for key in fields},
        "proposal_id": pid, "base_change_revision": proposal["base_order_change_revision"],
        "required_warehouses": json.loads(proposal["required_warehouses_json"]),
        "lines": [
            _change_operation(line, json.loads(line["replacement_snapshot"] or "null"))
            for line in proposal["lines"]
        ],
    }


def submit_store_order_change(
    ctx: AuthContext, *, order_id: object, actor_id: object,
    current_warehouse_code: object, request_key: object, intent: object,
    seen_digest: str | None = None,
) -> dict:
    """Publish against the supplied preview or calculate one for a legacy call."""
    _require_write_scope(ctx)
    oid = _change_id(order_id, "order_id")
    warehouse = _change_warehouse(ctx, current_warehouse_code)
    key = _change_key(request_key)
    if not isinstance(intent, dict):
        raise ValidationError("intent required")
    with master_connection(read_only=False) as conn:
        actor, _ = _resolve_write_actor(ctx, conn, actor_id)
        _require_order_visible(ctx, conn, oid)
        _require_all_participants(ctx, _participants(conn, oid))
        with _change_errors():
            result = ocp.create_proposal(
                conn,
                order_id=oid,
                actor_id=actor,
                current_warehouse_code=warehouse,
                request_key=key,
                intent=intent,
                seen_digest=seen_digest,
                authorize_scope=lambda required: _authorize_change_scope(
                    ctx, conn, oid, actor, required,
                ),
            )
        detail = sop.get_order_detail(conn, oid)
    replayed = result["replayed"]
    return {
        "applied": not replayed,
        "replayed": replayed,
        "request_key": key,
        "proposal_id": result.get("proposal_id"),
        "status": result.get("status"),
        "snapshot_digest": result.get("snapshot_digest"),
        "order": _public_header(detail) if detail else None,
    }


def withdraw_store_order_change(
    ctx: AuthContext, *, order_id: object, proposal_id: object, actor_id: object,
    current_warehouse_code: object, request_key: object, note: str | None,
) -> dict:
    _require_write_scope(ctx)
    oid = _change_id(order_id, "order_id")
    pid = _change_id(proposal_id, "proposal_id")
    warehouse = _change_warehouse(ctx, current_warehouse_code)
    key = _change_key(request_key)
    with master_connection(read_only=False) as conn:
        actor, _ = _resolve_write_actor(ctx, conn, actor_id)
        _read_change_proposal(ctx, conn, oid, pid)
        with _change_errors():
            result = ocp.withdraw_proposal(
                conn, order_id=oid, proposal_id=pid, actor_id=actor,
                current_warehouse_code=warehouse, request_key=key, note=str(note or "").strip(),
                authorize_scope=lambda required: _authorize_change_scope(
                    ctx, conn, oid, actor, required,
                ),
            )
    return {**result, "request_key": key}
