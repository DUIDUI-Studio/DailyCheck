"""按仓按渠道的内部普通入库 Web 入口。

身份/仓库只取登录会话；独立权限 stock.internal_receive 默认关闭；
预览无副作用；提交复用 MCP 的同一事务服务与隔离业务键域。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from flask import Blueprint, abort, g, render_template, request

import config
from db import get_master_db, get_warehouse_db
from mcp_server.infra.errors import ForbiddenError, McpError, ValidationError
from mcp_server.service.internal_receive import receive_internal_for_web
from permissions import require_permission

bp = Blueprint("internal_receive", __name__)

_FORM_FIELDS = frozenset({
    "csrf_token", "warehouse_code", "item_id", "quantity", "unit", "doc_no",
    "line_no", "batch_code", "purpose", "manufacturer_lot",
})
_FORBIDDEN_FIELDS = frozenset({
    "actor_id", "actor", "operator", "operator_id", "created_by", "user_id",
    "user", "username", "cost", "unit_cost", "price", "unit_price", "amount",
    "total_amount", "fee",
})


def _require_non_admin() -> None:
    user = g.get("user")
    if user is not None and bool(user["is_admin"]):
        abort(403)


def _form_payload() -> dict:
    for name in request.form:
        if name in _FORBIDDEN_FIELDS:
            raise ForbiddenError("forbidden_field")
        if name not in _FORM_FIELDS:
            raise ValidationError("unknown_field")
    selected = g.get("warehouse")
    code = selected["code"] if selected is not None else None
    if not code:
        raise ValidationError("warehouse_code_required")
    presented = request.form.get("warehouse_code")
    if presented is not None and presented != code:
        raise ForbiddenError("forbidden_warehouse")
    raw_item = request.form.get("item_id", "").strip()
    try:
        item_id = int(raw_item)
    except ValueError:
        raise ValidationError("invalid_item_id") from None
    raw_quantity = request.form.get("quantity", "").strip()
    try:
        quantity = Decimal(raw_quantity)
    except InvalidOperation:
        raise ValidationError("invalid_quantity") from None
    if not quantity.is_finite() or quantity <= 0:
        raise ValidationError("invalid_quantity")
    lot = request.form.get("manufacturer_lot")
    if lot is not None and lot.strip() == "":
        lot = None
    return {
        "warehouse_code": code,
        "item_id": item_id,
        "quantity": quantity,
        "unit": request.form.get("unit"),
        "doc_no": request.form.get("doc_no"),
        "line_no": request.form.get("line_no"),
        "batch_code": request.form.get("batch_code"),
        "purpose": request.form.get("purpose"),
        "manufacturer_lot": lot,
    }


def _items() -> list:
    return get_warehouse_db().execute(
        """SELECT id, sku, name, quantity, unit, aux_unit, aux_rate
           FROM items WHERE is_active=1 ORDER BY id"""
    ).fetchall()


def _handle(*, preview: bool):
    try:
        payload = _form_payload()
        result = receive_internal_for_web(
            get_master_db(),
            actor_id=int(g.user["id"]),
            preview=preview,
            base_dir=config.BASE_DIR,
            db_dir=config.DB_DIR,
            **payload,
        )
    except McpError as exc:
        return render_template(
            "internal_receive.html", items=_items(), result=None, error=exc.to_dict(),
        ), exc.http_status
    return render_template(
        "internal_receive.html", items=_items(), result=result, error=None,
    )


@bp.route("/internal-receive", methods=["GET"])
@require_permission("stock.internal_receive")
def form():
    _require_non_admin()
    return render_template("internal_receive.html", items=_items(), result=None, error=None)


@bp.route("/internal-receive/preview", methods=["POST"])
@require_permission("stock.internal_receive")
def preview():
    _require_non_admin()
    return _handle(preview=True)


@bp.route("/internal-receive/submit", methods=["POST"])
@require_permission("stock.internal_receive")
def submit():
    _require_non_admin()
    return _handle(preview=False)
