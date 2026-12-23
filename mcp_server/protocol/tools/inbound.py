"""Inbound MCP Tools."""
from __future__ import annotations

from mcp_server.infra.errors import ForbiddenError, ValidationError
from mcp_server.service.auth import check_path, check_warehouse, resolve_ctx
from mcp_server.service.inbound import create_restock as svc_create_restock
from mcp_server.service.inbound import list_restock as svc_list_restock
from mcp_server.service.internal_receive import receive_internal as svc_receive_internal
from mcp_server.service.purchase_receive import receive_purchase as svc_receive_purchase

PURCHASE_RECEIVE_PATH = "/api/v1/restock/receive"
INTERNAL_RECEIVE_PATH = "/api/v1/internal-receive"
_INTERNAL_RECEIVE_FIELDS = frozenset({
    "warehouse_code", "item_id", "quantity", "unit", "doc_no", "line_no",
    "batch_code", "purpose", "manufacturer_lot", "preview",
})
_INTERNAL_OPERATOR_FIELDS = frozenset({
    "actor_id", "actor", "operator", "operator_id", "created_by", "user_id", "user",
})


def _get_ctx():
    """Return the AuthContext for this call.

    Request-scoped when the token arrived over HTTP (published by
    AuthMiddleware); falls back to the process env token for stdio.
    """
    return resolve_ctx()


def _check_write_path(ctx, path: str) -> bool:
    return check_path(ctx, "POST", path) or check_path(ctx, "POST", path + "/")


def restock_create_impl(args: dict, *, ctx=None) -> dict:
    item_id: int = args["item_id"]
    quantity: float = args["quantity"]
    warehouse_code: str = args["warehouse_code"]
    reason: str | None = args.get("reason")
    ctx = ctx if ctx is not None else _get_ctx()
    if not check_path(ctx, "POST", "/api/v1/restock"):
        raise ForbiddenError("forbidden_path")
    if not check_warehouse(ctx, warehouse_code):
        raise ForbiddenError("forbidden_warehouse")
    return svc_create_restock(
        item_id, quantity, warehouse_code, ctx, reason,
        **{name: args[name] for name in ("doc_no", "line_no", "factor") if name in args},
    )


def purchase_receive_impl(args: dict, *, ctx=None) -> dict:
    """Gene purchase arrival: source doc/line + batch + bound operator required."""
    ctx = ctx if ctx is not None else _get_ctx()
    if not _check_write_path(ctx, PURCHASE_RECEIVE_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_receive_purchase(
        ctx,
        warehouse_code=args.get("warehouse_code"),
        item_id=args.get("item_id"),
        quantity=args.get("quantity"),
        doc_no=args.get("doc_no"),
        line_no=args.get("line_no"),
        batch_code=args.get("batch_code"),
        actor_id=args.get("actor_id"),
        reason=args.get("reason"),
        factor=args.get("factor", 1),
    )


def internal_receive_impl(args: dict, *, ctx=None) -> dict:
    """Internal ordinary receipt: independent path, tool and permission."""
    ctx = ctx if ctx is not None else _get_ctx()
    if not check_path(ctx, "POST", INTERNAL_RECEIVE_PATH):
        raise ForbiddenError("forbidden_path")
    if not isinstance(args, dict):
        raise ValidationError("invalid_arguments")
    for name in args:
        if name in _INTERNAL_OPERATOR_FIELDS:
            raise ForbiddenError("forbidden_operator")
        if name not in _INTERNAL_RECEIVE_FIELDS:
            raise ValidationError("unknown_field")
    return svc_receive_internal(
        ctx,
        warehouse_code=args.get("warehouse_code"),
        item_id=args.get("item_id"),
        quantity=args.get("quantity"),
        unit=args.get("unit"),
        doc_no=args.get("doc_no"),
        line_no=args.get("line_no"),
        batch_code=args.get("batch_code"),
        purpose=args.get("purpose"),
        manufacturer_lot=args.get("manufacturer_lot"),
        preview=args.get("preview", False),
    )


def restock_list_impl(args: dict, *, ctx=None) -> dict:
    warehouse_code: str = args["warehouse_code"]
    ctx = ctx if ctx is not None else _get_ctx()
    if not check_path(ctx, "GET", "/api/v1/restock"):
        raise ForbiddenError("forbidden_path")
    if not check_warehouse(ctx, warehouse_code):
        raise ForbiddenError("forbidden_warehouse")
    return svc_list_restock(
        warehouse_code,
        ctx,
        limit=args.get("limit", 100),
        offset=args.get("offset", 0),
    )
