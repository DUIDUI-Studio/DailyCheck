"""门店订单 MCP 工具（读 + 写）。

读路径 ACL（token ``allowed_read_paths``）：
  - ``GET /api/v1/store-orders``
  - ``GET /api/v1/store-orders/<id>``
  - ``GET /api/v1/store-orders/<id>/deliveries/<batch_id>/export``
  - ``GET /api/v1/store-orders/<id>/changes/preview``
  - ``GET /api/v1/store-orders/<id>/changes/<proposal_id>``

写路径 ACL（token ``allowed_write_paths``）：
  - ``POST /api/v1/store-orders``                         —— 创建
  - ``POST /api/v1/store-orders/<id>/review``             —— 审核
  - ``POST /api/v1/store-orders/<id>/ship``               —— 发货
  - ``POST /api/v1/store-orders/<id>/receive``            —— 收货入账
  - ``POST /api/v1/store-orders/<id>/changes``            —— 提交变更申请
  - ``POST /api/v1/store-orders/<id>/changes/<proposal_id>/withdraw``

仓库级：读 = 任一参与仓可见全单；写按动作收紧（全参与仓审批、行来源仓发货、
收货仓收货等）。发货批次导出另需发货仓在范围且绑定主体持有显式 order.ship。
不开放取消、变更接受；写服务拒绝未限定仓库白名单的 token。
"""
from __future__ import annotations

from mcp_server.infra.errors import ForbiddenError, ValidationError
from mcp_server.service.auth import check_path, resolve_ctx
from mcp_server.service.store_order import DEFAULT_LIMIT
from mcp_server.service.store_order import (
    export_store_order_shipment as svc_export_store_order_shipment,
)
from mcp_server.service.store_order import (
    get_store_order_detail as svc_get_store_order_detail,
)
from mcp_server.service.store_order import (
    list_store_orders as svc_list_store_orders,
)
from mcp_server.service.store_order_writes import (
    create_store_order as svc_create_store_order,
)
from mcp_server.service.store_order_writes import (
    get_store_order_change as svc_get_store_order_change,
)
from mcp_server.service.store_order_writes import (
    preview_store_order_change as svc_preview_store_order_change,
)
from mcp_server.service.store_order_writes import (
    receive_store_order as svc_receive_store_order,
)
from mcp_server.service.store_order_writes import (
    review_store_order as svc_review_store_order,
)
from mcp_server.service.store_order_writes import (
    ship_store_order as svc_ship_store_order,
)
from mcp_server.service.store_order_writes import (
    submit_store_order_change as svc_submit_store_order_change,
)
from mcp_server.service.store_order_writes import (
    withdraw_store_order_change as svc_withdraw_store_order_change,
)

LIST_PATH = "/api/v1/store-orders"
DETAIL_PATH = "/api/v1/store-orders/<id>"
EXPORT_PATH = "/api/v1/store-orders/<id>/deliveries/<batch_id>/export"
CREATE_PATH = "/api/v1/store-orders"
REVIEW_PATH = "/api/v1/store-orders/<id>/review"
SHIP_PATH = "/api/v1/store-orders/<id>/ship"
RECEIVE_PATH = "/api/v1/store-orders/<id>/receive"
CHANGE_PATH = "/api/v1/store-orders/<id>/changes"
CHANGE_PREVIEW_PATH = CHANGE_PATH + "/preview"
CHANGE_DETAIL_PATH = CHANGE_PATH + "/<proposal_id>"
CHANGE_WITHDRAW_PATH = CHANGE_DETAIL_PATH + "/withdraw"


def _ctx():
    """Return the AuthContext for this call."""
    return resolve_ctx()


def _check_read_path(ctx, path: str) -> bool:
    """读路径 ACL：精确路径或同子树通配（含 path+/ 探测）。"""
    return check_path(ctx, "GET", path) or check_path(ctx, "GET", path + "/")


def _check_write_path(ctx, path: str) -> bool:
    return check_path(ctx, "POST", path) or check_path(ctx, "POST", path + "/")


def store_order_list_impl(args: dict, *, ctx=None) -> dict:
    """列门店订单。可选 warehouse_code / status / limit / offset 过滤。"""
    ctx = ctx if ctx is not None else _ctx()
    if not _check_read_path(ctx, LIST_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_list_store_orders(
        ctx,
        warehouse_code=args.get("warehouse_code"),
        status=args.get("status"),
        limit=args.get("limit", DEFAULT_LIMIT),
        offset=args.get("offset", 0),
    )


def store_order_detail_impl(args: dict, *, ctx=None) -> dict:
    """单个门店订单详情：头 + items + deliveries + receipts + status_history。"""
    ctx = ctx if ctx is not None else _ctx()
    if not _check_read_path(ctx, DETAIL_PATH):
        raise ForbiddenError("forbidden_path")
    order_id = args.get("order_id")
    if order_id is None:
        raise ValidationError("order_id required")
    return svc_get_store_order_detail(ctx, order_id)


def store_order_shipment_export_impl(args: dict, *, ctx=None) -> dict:
    """取得已发批次的系统订货单 XLSX（base64）；与 Web 同源渲染。"""
    ctx = ctx if ctx is not None else _ctx()
    if not _check_read_path(ctx, EXPORT_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_export_store_order_shipment(
        ctx,
        order_id=args.get("order_id"),
        batch_id=args.get("batch_id"),
        operator_warehouse_code=args.get("operator_warehouse_code"),
        actor_id=args.get("actor_id"),
    )


def store_order_review_impl(args: dict, *, ctx=None) -> dict:
    """审核门店订单（批准或拒绝）。须覆盖全部参与仓。"""
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write_path(ctx, REVIEW_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_review_store_order(
        ctx,
        order_id=args.get("order_id"),
        decision=args.get("decision"),
        actor_id=args.get("actor_id"),
        note=args.get("note"),
    )


def store_order_ship_impl(args: dict, *, ctx=None) -> dict:
    """按行来源仓发货；op_no 幂等。"""
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write_path(ctx, SHIP_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_ship_store_order(
        ctx,
        order_id=args.get("order_id"),
        actor_id=args.get("actor_id"),
        operator_warehouse_code=args.get("operator_warehouse_code"),
        op_no=args.get("op_no"),
        line_qty=args.get("line_qty"),
        tracking_note=args.get("tracking_note"),
    )


def store_order_receive_impl(args: dict, *, ctx=None) -> dict:
    """按行收货入账；收货仓须持 order.receive；op_no 幂等。"""
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write_path(ctx, RECEIVE_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_receive_store_order(
        ctx,
        order_id=args.get("order_id"),
        actor_id=args.get("actor_id"),
        op_no=args.get("op_no"),
        item_qty=args.get("item_qty"),
        note=args.get("note"),
    )


def store_order_create_impl(args: dict, *, ctx=None) -> dict:
    """创建门店订货单或总仓调货单。"""
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write_path(ctx, CREATE_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_create_store_order(
        ctx,
        flow_type=args.get("flow_type"),
        actor_id=args.get("actor_id"),
        items=args.get("items"),
        store_warehouse_code=args.get("store_warehouse_code"),
        dc_warehouse_code=args.get("dc_warehouse_code"),
        from_warehouse_code=args.get("from_warehouse_code"),
        to_warehouse_code=args.get("to_warehouse_code"),
        expected_delivery_date=args.get("expected_delivery_date"),
        note=args.get("note"),
        confirm_price_change=bool(args.get("confirm_price_change", False)),
    )


def store_order_change_submit_impl(args: dict, *, ctx=None) -> dict:
    """提交订单变更申请（不接受）。申请与正式接受分离。"""
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write_path(ctx, CHANGE_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_submit_store_order_change(
        ctx,
        order_id=args.get("order_id"),
        actor_id=args.get("actor_id"),
        current_warehouse_code=args.get("current_warehouse_code"),
        request_key=args.get("request_key"),
        intent=args.get("intent"),
        seen_digest=args.get("seen_digest"),
    )


def store_order_change_preview_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_read_path(ctx, CHANGE_PREVIEW_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_preview_store_order_change(
        ctx,
        order_id=args.get("order_id"),
        actor_id=args.get("actor_id"),
        current_warehouse_code=args.get("current_warehouse_code"),
        intent=args.get("intent"),
    )


def store_order_change_detail_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_read_path(ctx, CHANGE_DETAIL_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_get_store_order_change(
        ctx, order_id=args.get("order_id"), proposal_id=args.get("proposal_id"),
    )


def store_order_change_withdraw_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write_path(ctx, CHANGE_WITHDRAW_PATH):
        raise ForbiddenError("forbidden_path")
    return svc_withdraw_store_order_change(
        ctx,
        order_id=args.get("order_id"),
        proposal_id=args.get("proposal_id"),
        actor_id=args.get("actor_id"),
        current_warehouse_code=args.get("current_warehouse_code"),
        request_key=args.get("request_key"),
        note=args.get("note"),
    )
