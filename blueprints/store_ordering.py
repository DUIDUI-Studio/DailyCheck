"""Store ordering blueprint: storefront catalog/cart/orders + DC review/ship.

Spec: docs/2026-10-04-store-ordering-design.md §3.3 / §4 / §6.
"""
from __future__ import annotations

import functools
import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from flask import (
    Blueprint,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

import config as config_module
from blueprints import dc_transfer_pure as dtp
from blueprints import inulin_fulfillment_correction as inulin_correction
from blueprints import order_changes_pure as ocp
from blueprints import payment_proofs_pure as ppp
from blueprints import shipment_export
from blueprints import store_ordering_pure as sop
from blueprints import wecom_notify_pure as wecom_notify
from blueprints._helpers import parse_qty
from db import get_master_db
from permissions import (
    has_permission,
    require_any_permission,
    require_login,
    require_permission,
    require_role,
    require_warehouse_type,
)

bp = Blueprint("store_ordering", __name__, url_prefix="/store-ordering")

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers / decorators
# ---------------------------------------------------------------------------

def _current_warehouse_code() -> str | None:
    wh = g.get("warehouse")
    return wh["code"] if wh else None


def _current_warehouse_type() -> str | None:
    wh = g.get("warehouse")
    return wh["warehouse_type"] if wh else None


def _is_admin() -> bool:
    return bool(g.user and g.user["is_admin"])


def _list_dcs(master_conn: sqlite3.Connection) -> list[dict[str, Any]]:
    master_conn.row_factory = sqlite3.Row
    rows = master_conn.execute(
        "SELECT code, name FROM warehouses WHERE warehouse_type=? ORDER BY code",
        (sop.WAREHOUSE_TYPE_DC,),
    ).fetchall()
    return [dict(r) for r in rows]


def _list_stores(master_conn: sqlite3.Connection) -> list[dict[str, Any]]:
    master_conn.row_factory = sqlite3.Row
    rows = master_conn.execute(
        "SELECT code, name FROM warehouses WHERE warehouse_type=? ORDER BY code",
        ("storefront",),
    ).fetchall()
    return [dict(r) for r in rows]


def _today() -> date:
    return date.today()


def _tomorrow() -> date:
    return date.today() + timedelta(days=1)


def _date_input(d: date | None) -> str:
    return d.strftime("%Y-%m-%d") if d else ""


def _parse_date_input(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _storefront_or_admin(view: Callable) -> Callable:
    """Decorator: storefront routes. DC users are redirected to DC review page."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if _is_admin():
            return view(*args, **kwargs)
        wh_type = _current_warehouse_type()
        if wh_type == sop.WAREHOUSE_TYPE_DC:
            return redirect(url_for("store_ordering.review_list"))
        if wh_type != "storefront":
            flash("门店订货仅对门店或管理员开放")
            return redirect(url_for("core.dashboard"))
        return view(*args, **kwargs)
    return wrapped


def _storefront_or_transfer_receiver(view: Callable) -> Callable:
    """Bypass the legacy storefront gate only for a DC transfer route.

    Ordinary orders (including unknown IDs) keep their existing redirects and
    platform-admin behavior; the transfer handler enforces destination ownership.
    """
    storefront_view = _storefront_or_admin(view)

    @functools.wraps(view)
    def wrapped(order_id: int, *args, **kwargs):
        if _current_warehouse_type() == sop.WAREHOUSE_TYPE_DC:
            row = get_master_db().execute(
                "SELECT flow_type FROM store_orders WHERE id=?", (order_id,),
            ).fetchone()
            if row is not None and row["flow_type"] == sop.FLOW_DC_TRANSFER:
                return view(order_id, *args, **kwargs)
        return storefront_view(order_id, *args, **kwargs)

    return wrapped


def _order_viewable(master: sqlite3.Connection, order: dict[str, Any]) -> bool:
    """Order can be viewed by the current store, any participating DC, or admin.

    多仓履约（Task 8 / spec §10）：可见性收敛到「参与仓」——订单明细行的
    来源仓（历史 NULL 行回落头仓）任一命中即可见。没有任何明细行的存量脏数据
    回落到头仓，与订单板口径一致。
    """
    if _is_admin():
        return True
    wh = g.get("warehouse")
    if wh is None:
        return False
    code = wh["code"]
    if order["store_warehouse_code"] == code:
        return True
    participants = sop.order_participants(master, int(order["id"]))
    if participants:
        return code in participants
    return order["dc_warehouse_code"] == code


def _is_receiving_warehouse(order: dict[str, Any]) -> bool:
    """Transfers require the destination session, including for admins.

    Ordinary storefront orders keep their existing visibility/admin bypass;
    only dc_transfer extends receiving to DCs.
    """
    if order.get("flow_type") != sop.FLOW_DC_TRANSFER:
        return _current_warehouse_type() == "storefront"
    return (
        _current_warehouse_code() == order["store_warehouse_code"]
        and _current_warehouse_type() in dtp.TRANSFER_RECEIVER_TYPES
    )


def _assert_order_belongs_to_current_dc(master: sqlite3.Connection, order_id: int) -> None:
    """403 unless the session warehouse is a participant of the order (admin bypass)."""
    if _is_admin():
        return
    current = _current_warehouse_code()
    head_dc = sop.get_order_dc_code(master, order_id)
    if head_dc is None:
        abort(404)
    participants = sop.order_participants(master, order_id)
    if participants:
        if current not in participants:
            abort(403)
        return
    # 历史无明细行的单据只有头仓可用（与订单板兜底一致）。
    if head_dc != current:
        abort(403)


def _can_download_shipment(master: sqlite3.Connection, order, dc_code: str) -> bool:
    try:
        ocp.assert_ship_permission(master, order, int(g.user['id']), dc_code)
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------------------
# Storefront catalog / cart
# ---------------------------------------------------------------------------

@bp.route("/catalog")
@require_login
def catalog() -> str:
    """Show DC selector or item catalog for the selected DC.

    多仓开关开时不出现选择器：目录按 item_routing 合并各来源仓
    （``_catalog_multi_warehouse``）。
    """
    # DC users and admins in a DC warehouse go straight to the review queue.
    if _current_warehouse_type() == sop.WAREHOUSE_TYPE_DC:
        return redirect(url_for("store_ordering.review_list"))
    if _current_warehouse_type() != "storefront":
        flash("门店订货仅对门店或管理员开放")
        return redirect(url_for("core.dashboard"))

    master = get_master_db()
    if sop.multi_warehouse_enabled():
        return _catalog_multi_warehouse(master)

    dc_code = request.args.get("dc") or session.get("store_ordering_dc")
    dcs = _list_dcs(master)

    if dc_code is None:
        return render_template(
            "store_ordering/catalog.html",
            dcs=dcs,
            items=None,
            selected_dc=None,
            cart_summary=None,
            multi_warehouse=False,
            draft_store_code=None,
            valid_draft_items={},
        )

    # Validate DC exists.
    if not any(d["code"] == dc_code for d in dcs):
        flash("请选择有效的配送中心")
        session.pop("store_ordering_dc", None)
        return redirect(url_for("store_ordering.catalog"))

    session["store_ordering_dc"] = dc_code
    store_code = _current_warehouse_code()
    # Admin without a storefront warehouse can still browse as admin, but
    # cannot create a cart. Treat admin in non-storefront as read-only.
    cart_summary = None
    if store_code:
        cart = sop.get_or_create_cart(master, g.user["id"], store_code, dc_code)
        cart_items = sop.list_cart_items(master, cart["id"])
        cart_summary = {
            "count": len(cart_items),
            "total_qty": sum(i["quantity"] for i in cart_items),
        }

    category_code = request.args.get("cat", "").strip() or None
    keyword = request.args.get("q", "").strip() or None
    items = sop.list_available_dc_items(
        master, dc_code, category_code, keyword,
        store_warehouse_code=store_code or None,
    )
    # P1-5: 订货量建议（仅当前门店有真实仓库时才计算，admin 无门店跳过）
    suggestions: dict[int, int] = {}
    if store_code and not _is_admin():
        try:
            from db import get_warehouse_db
            store_conn = get_warehouse_db()
            suggestions = sop.compute_suggested_order_qty(
                store_conn, master, store_code,
            )
        except Exception:
            suggestions = {}
    # Build (code, display_name) tuples for chips, deduped by code while keeping
    # the Chinese display name (display = canonical_categories.name).
    code_name_pairs: list[tuple[str, str]] = []
    seen_codes: set[str] = set()
    for it in items:
        code = it.get("category_code") or ""
        if not code or code in seen_codes:
            continue
        seen_codes.add(code)
        name = it.get("category_name") or code
        code_name_pairs.append((code, str(name)))
    category_names = sorted(code_name_pairs, key=lambda x: x[1])

    return render_template(
        "store_ordering/catalog.html",
        dcs=dcs,
        selected_dc=dc_code,
        items=items,
        suggestions=suggestions,
        categories=[c for c, _ in category_names],
        category_names=category_names,
        current_cat=category_code or "",
        keyword=keyword or "",
        cart_summary=cart_summary,
        multi_warehouse=False,
        draft_store_code=None,
        valid_draft_items={},
    )


def _catalog_multi_warehouse(master: sqlite3.Connection) -> str:
    """One catalogue for the storefront: no DC selector, routing decides source.

    The session key ``store_ordering_dc`` is deprecated — multi-warehouse mode
    never reads or writes it, and any leftover value is dropped so a stale
    single-DC choice cannot leak into the new flow.
    """
    session.pop("store_ordering_dc", None)
    store_code = _current_warehouse_code()
    if not store_code:
        flash("当前未绑定门店仓库")
        return redirect(url_for("core.dashboard"))

    category_code = request.args.get("cat", "").strip() or None
    keyword = request.args.get("q", "").strip() or None

    cart = sop.get_or_create_cart(master, g.user["id"], store_code, None)
    cart_items = sop.list_cart_items(master, cart["id"])
    cart_summary = {
        "count": len(cart_items),
        "total_qty": sum(i["quantity"] for i in cart_items),
    }

    items = sop.list_available_routed_items(master, store_code, category_code, keyword)
    # Unfiltered set drives draft restore: an item hidden by the current chip
    # or search stays in the draft, while a genuinely invalid one is dropped.
    valid_items = sop.list_available_routed_items(master, store_code)
    valid_draft_items = {
        str(it["canonical_id"]): it.get("canonical_name") for it in valid_items
    }

    suggestions: dict[int, int] = {}
    if not _is_admin():
        try:
            from db import get_warehouse_db
            suggestions = sop.compute_suggested_order_qty(
                get_warehouse_db(), master, store_code,
            )
        except Exception:
            suggestions = {}

    code_name_pairs: list[tuple[str, str]] = []
    seen_codes: set[str] = set()
    for it in items:
        code = it.get("category_code") or ""
        if not code or code in seen_codes:
            continue
        seen_codes.add(code)
        code_name_pairs.append((code, str(it.get("category_name") or code)))
    category_names = sorted(code_name_pairs, key=lambda pair: pair[1])

    return render_template(
        "store_ordering/catalog.html",
        dcs=[],
        selected_dc=None,
        items=items,
        suggestions=suggestions,
        categories=[code for code, _ in category_names],
        category_names=category_names,
        current_cat=category_code or "",
        keyword=keyword or "",
        cart_summary=cart_summary,
        multi_warehouse=True,
        draft_store_code=store_code,
        valid_draft_items=valid_draft_items,
    )


@bp.route("/cart/add", methods=["POST"])
@require_permission("order.create")
@_storefront_or_admin
def add_to_cart() -> str:
    """DEPRECATED single-item form submit; catalog.html uses /cart/add-batch now.

    Kept for backward compatibility (e.g. legacy links, future "quick +1"
    affordances). The catalog page renders an inline modal-driven batch form
    pointing at /cart/add-batch.
    """
    multi = sop.multi_warehouse_enabled()
    dc_code = request.form.get("dc") or (None if multi else session.get("store_ordering_dc"))
    if not multi and not dc_code:
        flash("请先选择配送中心")
        return redirect(url_for("store_ordering.catalog"))
    if not multi:
        session["store_ordering_dc"] = dc_code

    def _catalog_redirect() -> Any:
        if multi:
            return redirect(url_for("store_ordering.catalog"))
        return redirect(url_for("store_ordering.catalog", dc=dc_code))

    canonical_id = request.form.get("canonical_id", type=int)
    quantity = parse_qty(request.form.get("quantity", "0"))
    unit = (request.form.get("unit") or "件").strip() or "件"
    if canonical_id is None or quantity <= 0:
        flash("请选择品项并填写有效数量")
        return _catalog_redirect()

    master = get_master_db()
    store_code = _current_warehouse_code()
    if not store_code:
        flash("当前未绑定门店仓库")
        return _catalog_redirect()
    cart = sop.get_or_create_cart(master, g.user["id"], store_code, dc_code)
    try:
        sop.add_cart_item(master, cart["id"], canonical_id, quantity, unit)
    except ValueError as e:
        flash(str(e))
        return _catalog_redirect()
    flash("已加入购物车")
    return _catalog_redirect()


@bp.route("/cart/add-batch", methods=["POST"])
@require_permission("order.create")
@_storefront_or_admin
def cart_add_batch() -> str:
    """Batch add items from the catalog modal.

    Form contract (catalog.html):
        selected[]: canonical_id (one per card)
        qty[]:      number (may be empty = skipped)
        unit[]:     base unit name, or legacy 'base' (aux / 辅单位名会被拒绝)

    Items with empty qty are skipped. After processing, redirect to /cart.
    Store ordering is base-unit only (Issue #144); catalog no longer offers aux pills.
    """
    multi = sop.multi_warehouse_enabled()
    dc_code = request.form.get("dc") or (None if multi else session.get("store_ordering_dc"))
    if not multi and not dc_code:
        flash("请先选择配送中心")
        return redirect(url_for("store_ordering.catalog"))
    if not multi:
        session["store_ordering_dc"] = dc_code

    def _catalog_redirect() -> Any:
        if multi:
            return redirect(url_for("store_ordering.catalog"))
        return redirect(url_for("store_ordering.catalog", dc=dc_code))

    selected_list = request.form.getlist("selected[]")
    qty_list = request.form.getlist("qty[]")
    unit_list = request.form.getlist("unit[]")
    if len(selected_list) != len(qty_list) or len(selected_list) != len(unit_list):
        flash("表单字段不一致，请重试")
        return _catalog_redirect()

    store_code = _current_warehouse_code()
    if not store_code:
        flash("当前未绑定门店仓库")
        return _catalog_redirect()

    master = get_master_db()
    cart = sop.get_or_create_cart(master, g.user["id"], store_code, dc_code)

    added = 0
    skipped = 0
    multiple_rejected: list[str] = []
    unit_rejected: list[str] = []
    routing_errors: list[str] = []
    for cid_raw, qty_raw, unit_raw in zip(selected_list, qty_list, unit_list, strict=False):
        qty = parse_qty(qty_raw)
        if qty <= 0:
            skipped += 1
            continue
        try:
            cid = int(cid_raw)
        except (TypeError, ValueError):
            skipped += 1
            continue
        unit = (unit_raw or "base").strip() or "base"
        try:
            sop.add_cart_item(master, cart["id"], cid, qty, unit)
        except sop.CartRoutingError as e:
            routing_errors.append(str(e))
            continue
        except sop.CartUnitError as e:
            unit_rejected.append(str(e))
            continue
        except sop.OrderMultipleError as e:
            # 起订倍数不符：不再静默吞掉，逐项告诉门店要改成什么数量。
            multiple_rejected.append(
                f"{e.name} 需为 {sop.fmt_multiple(e.multiple)} 的整数倍"
                f"（填了 {parse_qty(e.quantity)}，建议 {sop.fmt_multiple(sop.next_valid_quantity(e.quantity, e.multiple))}）"
            )
            continue
        except ValueError:
            skipped += 1
            continue
        added += 1
    if added:
        flash(f"已加入购物车 {added} 项")
    if multiple_rejected:
        flash("以下品项未加入（数量不符合起订倍数）：" + "；".join(multiple_rejected))
    if unit_rejected:
        flash("以下品项未加入（单位不符）：" + "；".join(unit_rejected))
    if routing_errors:
        flash("；".join(routing_errors))
    if not added and not multiple_rejected and not unit_rejected and not routing_errors:
        flash("没有可加入购物车的品项（请先在卡片弹窗中填写数量）")
    return redirect(url_for("store_ordering.cart_view"))


@bp.route("/cart")
@require_login
@_storefront_or_admin
def cart_view() -> str:
    """Show cart."""
    multi = sop.multi_warehouse_enabled()
    dc_code = None if multi else session.get("store_ordering_dc")
    store_code = _current_warehouse_code()
    if (not multi and not dc_code) or not store_code:
        flash("购物车为空")
        return redirect(url_for("store_ordering.catalog"))
    master = get_master_db()
    cart = sop.get_or_create_cart(master, g.user["id"], store_code, dc_code)
    items = sop.list_cart_items(master, cart["id"])
    cart_total = sum(parse_qty(i.get("line_subtotal") or 0) for i in items)
    return render_template(
        "store_ordering/cart.html",
        cart=cart,
        items=items,
        dc_code=dc_code,
        cart_total=cart_total,
        multi_warehouse=multi,
        draft_store_code=store_code,
    )


def _assert_cart_item_owner(master: sqlite3.Connection, cart_item_id: int) -> None:
    owner_id = sop.get_cart_item_user_id(master, cart_item_id)
    if owner_id is None:
        abort(404)
    if owner_id != g.user["id"]:
        abort(403)


@bp.route("/cart/update/<int:cart_item_id>", methods=["POST"])
@require_permission("order.create")
@_storefront_or_admin
def update_cart_item(cart_item_id: int) -> str:
    """Update cart item quantity."""
    quantity = parse_qty(request.form.get("quantity", "0"))
    master = get_master_db()
    _assert_cart_item_owner(master, cart_item_id)
    try:
        sop.update_cart_item_quantity(master, cart_item_id, quantity)
        flash("数量已更新")
    except ValueError as e:
        flash(str(e))
    return redirect(url_for("store_ordering.cart_view"))


@bp.route("/cart/remove/<int:cart_item_id>", methods=["POST"])
@require_permission("order.create")
@_storefront_or_admin
def remove_cart_item_route(cart_item_id: int) -> str:
    """Remove item from cart."""
    master = get_master_db()
    _assert_cart_item_owner(master, cart_item_id)
    sop.remove_cart_item(master, cart_item_id)
    flash("已删除")
    return redirect(url_for("store_ordering.cart_view"))


@bp.route("/cart/clear", methods=["POST"])
@require_permission("order.create")
@_storefront_or_admin
def clear_cart_route() -> str:
    """Clear cart."""
    multi = sop.multi_warehouse_enabled()
    dc_code = None if multi else session.get("store_ordering_dc")
    store_code = _current_warehouse_code()
    if (multi or dc_code) and store_code:
        master = get_master_db()
        cart = sop.get_or_create_cart(master, g.user["id"], store_code, dc_code)
        sop.clear_cart(master, cart["id"])
    flash("购物车已清空")
    return redirect(url_for("store_ordering.catalog"))


def _notify_wecom_new_order(order: dict[str, Any] | None) -> None:
    """新单提交 → 企微工作群。

    契约：**绝不影响下单事务**。企微不可达 / 未配置 / 内部异常都在这里
    吞掉，最多留一条 WARNING；订单已经落库，通知失败不回滚、不报错。
    计数取订单行项目（详情查询已带回），拿不到就让模板省略「品项」行。
    """
    try:
        if not isinstance(order, dict) or not order:
            return
        item_count, total_qty = wecom_notify.order_item_counts(order)
        wecom_notify.notify_store_order_submitted(
            order, item_count=item_count, total_qty=total_qty,
        )
    except Exception:  # 兜底：外部通知异常不得冒泡到视图
        order_no = order.get("order_no", "") if isinstance(order, dict) else ""
        logger.warning("wecom_notify_hook_failed: order_no=%s", order_no, exc_info=True)


# ---------------------------------------------------------------------------
# 付款凭证（Issue #135）
# ---------------------------------------------------------------------------

def _collect_payment_proofs() -> list[Any]:
    """取表单里实际选了文件的字段，空 input 会被浏览器提交成空 filename。"""
    return [f for f in request.files.getlist("payment_proofs") if f and f.filename]


def _validate_payment_proofs(files: list[Any]) -> str | None:
    """提交前静态校验，返回首个错误；不通过就不建单（避免留下无凭证的单）。"""
    if not files:
        return None
    if len(files) > ppp.MAX_FILES_PER_ORDER:
        return f"付款凭证最多上传 {ppp.MAX_FILES_PER_ORDER} 个文件"
    for f in files:
        declared = getattr(f, "content_length", None) or 0
        # 浏览器不一定传 content_length：缺失时先只校验扩展名（传 1 占位），
        # 真实大小在落盘后兜底（见 _save_payment_proofs）。
        err = ppp.validate_upload(f.filename, declared or 1)
        if err:
            return f"{f.filename}：{err}"
    return None


def _save_payment_proofs(master: sqlite3.Connection, order_id: int, files: list[Any]) -> None:
    """写盘 + 落库。单文件失败只记日志，不回滚已成立的订单。"""
    if not files:
        return
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    skipped = 0
    for f in files:
        try:
            meta = ppp.store_upload(f.stream, f.filename, config_module.PAYMENT_PROOF_DIR, order_id)
            if meta["size_bytes"] > ppp.MAX_FILE_BYTES:
                ppp.proof_path(
                    config_module.PAYMENT_PROOF_DIR, order_id, meta["stored_name"],
                ).unlink(missing_ok=True)
                skipped += 1
                continue
            ppp.insert_proof(master, order_id, meta, g.user["id"], ts)
        except Exception:
            logger.warning(
                "payment_proof_save_failed order_id=%s file=%s",
                order_id, getattr(f, "filename", "?"), exc_info=True,
            )
            skipped += 1
    master.commit()
    if skipped:
        flash(f"有 {skipped} 个付款凭证未能保存，请在订单详情页核对后重新提交")


def _snapshot_dicts(form) -> tuple[dict[int, float], dict[int, float]]:
    """Read the cart-page price/multiple snapshot carried by the submit form."""
    prices: dict[int, float] = {}
    multiples: dict[int, float] = {}
    for key in form:
        try:
            if key.startswith("snapshot_price_"):
                prices[int(key[len("snapshot_price_"):])] = float(form[key] or 0)
            elif key.startswith("snapshot_multiple_"):
                multiples[int(key[len("snapshot_multiple_"):])] = float(form[key] or 0)
        except (TypeError, ValueError):
            continue
    return prices, multiples


@bp.route("/cart/submit", methods=["GET", "POST"])
@require_permission("order.create")
@_storefront_or_admin
def submit_order_route() -> str:
    """Submit cart as order."""
    multi = sop.multi_warehouse_enabled()
    dc_code = None if multi else session.get("store_ordering_dc")
    store_code = _current_warehouse_code()
    if (not multi and not dc_code) or not store_code:
        flash("请先选择配送中心并添加商品")
        return redirect(url_for("store_ordering.catalog"))

    master = get_master_db()
    cart = sop.get_or_create_cart(master, g.user["id"], store_code, dc_code)
    items = sop.list_cart_items(master, cart["id"])
    cart_total = sum(parse_qty(it.get("line_subtotal") or 0) for it in items)
    if not items:
        flash("购物车为空")
        return redirect(url_for("store_ordering.cart_view"))

    # v3.1 + #69: 来源仓可订 + 门店绑定/门店可订（下架只改 is_orderable）
    cart_canonicals = [int(it["canonical_id"]) for it in items if it.get("canonical_id")]
    if multi:
        unorderable = sop.list_unorderable_routed_canonicals(master, cart_canonicals)
    else:
        unorderable = sop.list_unorderable_cart_canonicals(master, dc_code, cart_canonicals)
    store_blocked = sop.list_store_blocked_cart_canonicals(
        master, store_code, cart_canonicals,
    )
    if store_blocked:
        seen = {int(u["canonical_id"]) for u in unorderable}
        for row in store_blocked:
            if int(row["canonical_id"]) not in seen:
                unorderable.append(row)
                seen.add(int(row["canonical_id"]))

    paused_ids = sop.paused_canonical_ids(master)
    stockouts = [it["name"] for it in items if it["canonical_id"] in paused_ids]

    expected_date = _tomorrow()
    note = ""
    errors: dict[str, Any] = {
        "shortages": [], "unbound": [], "unorderable": unorderable,
        "multiples": [], "price_changed": [],
    }

    if request.method == "POST":
        expected_date = _parse_date_input(request.form.get("expected_delivery_date")) or _tomorrow()
        note = (request.form.get("note") or "").strip()
        uploads = _collect_payment_proofs()
        proof_error = _validate_payment_proofs(uploads)
        price_snapshot, multiple_snapshot = _snapshot_dicts(request.form)
        confirm_price_change = request.form.get("confirm_price_change") == "1"
        if expected_date < _today():
            flash("期望到货日期不能早于今天")
        elif stockouts:
            flash("以下品项缺货停订，请移除后再提交：" + "、".join(stockouts))
        elif unorderable:
            flash("以下品项已被下架，请移除后再提交：" + "、".join(
                u["canonical_name"] for u in unorderable
            ))
        elif proof_error:
            flash(proof_error)
        else:
            validation = sop.validate_cart_for_submit(master, cart)
            if not validation["ok"]:
                errors.update(validation)
                if validation.get("multiples"):
                    flash("提交失败：部分品项数量不符合起订倍数，请先调整数量")
                else:
                    flash("提交失败，请检查门店绑定")
            else:
                order: dict[str, Any] | None = None
                try:
                    result = sop.submit_order(
                        master, cart["id"], g.user["id"],
                        _date_input(expected_date), note or None,
                        price_snapshot=price_snapshot or None,
                        multiple_snapshot=multiple_snapshot or None,
                        confirm_price_change=confirm_price_change,
                    )
                except ValueError as exc:
                    # 缺路由 / 专属品 / 履约行无法解析：整单退回并列明品项。
                    flash(str(exc))
                    result = None
                if result is not None:
                    if result.get("price_changed"):
                        errors["price_changed"] = result["price_changed"]
                        flash("以下品项的价格/起订倍数已变化，请确认后重新提交")
                    else:
                        order = result
                if order is not None:
                    # 凭证在订单落库后写：需要 order_id 才能建目录。
                    # 单个文件失败只记日志，不回滚订单 —— 单已经下了，
                    # 凭证缺失可让门店在补传入口补（本期先提示重传）。
                    _save_payment_proofs(master, order["id"], uploads)
                    sop.notify_order_event(master, sop.EVENT_ORDER_SUBMITTED, order, g.user["id"])
                    # 站内通知之后补一条对外通道（企微群）；后台线程发送，
                    # 失败不影响本次提交 —— 见 _notify_wecom_new_order。
                    _notify_wecom_new_order(order)
                    session.pop("store_ordering_dc", None)
                    flash(f"订单 {order['order_no']} 提交成功")
                    return redirect(url_for("store_ordering.order_detail", order_id=order["id"]))

    validation = sop.validate_cart_for_submit(master, cart)
    if not validation["ok"]:
        errors.update(validation)

    return render_template(
        "store_ordering/submit.html",
        cart=cart,
        items=items,
        cart_total=cart_total,
        shipping_fee=sop.compute_shipping_fee(
            cart_total, sop.get_active_shipping_rule(master),
        ),
        expected_date=_date_input(expected_date),
        note=note,
        errors=errors,
        today=_date_input(_today()),
        multi_warehouse=multi,
        price_changes=errors.get("price_changed") or [],
    )



@bp.after_request
def order_change_no_store(response):
    if '/changes' in request.path:
        response.headers['Cache-Control'] = 'no-store'
    return response


def _change_order(order_id, proposal_id=None):
    master = get_master_db()
    order = sop.get_order_detail(master, order_id)
    proposal = ocp.proposal_detail(master, order_id, proposal_id) if proposal_id is not None else None
    if order is None or (proposal_id is not None and proposal is None):
        abort(404)
    if not _order_viewable(master, order):
        abort(403)
    return master, order, proposal


def _change_intent(order):
    lines, prices = [], {}
    for item in order['order_items']:
        key = str(item['id'])
        operation = request.form.get('operation_' + key, '')
        if operation:
            lines.append({'order_item_id': item['id'], 'operation': operation,
                'remove_quantity': request.form.get('remove_' + key),
                'replacement_canonical_id': request.form.get('replacement_' + key),
                'replacement_quantity': request.form.get('replacement_qty_' + key)})
        price = request.form.get('historical_price_' + key, '').strip()
        if price:
            prices[key] = {'price': price, 'reference': request.form.get('reference_' + key, ''),
                           'note': request.form.get('evidence_' + key, '')}
    return {'base_change_revision': request.form.get('base_change_revision'),
        'reason': request.form.get('reason', ''), 'lines': lines, 'historical_prices': prices,
        'after_fee': request.form.get('after_fee'), 'fee_reference': request.form.get('fee_reference', ''),
        'fee_note': request.form.get('fee_note', '')}


def _change_form(master, order, *, preview=None, error=None, status=200):
    for item in order['order_items']:
        item['display_product'] = json.loads(item['product_snapshot']) if item['product_snapshot'] else {}
    return render_template('store_ordering/order_change_form.html', order=order,
        candidates=ocp.list_replacement_candidates(master, order), preview=preview, error=error,
        values=request.form, request_key=request.form.get('request_key') or sop.generate_op_no()), status


@bp.route('/orders/<int:order_id>/changes/new')
@require_login
def new_order_change(order_id: int):
    master, order, _ = _change_order(order_id)
    if not config_module.ORDER_CHANGES_ENABLED:
        abort(409, description='订单变更入口尚未启用')
    if not ocp.can_propose(master, order, int(g.user['id']), _current_warehouse_code()):
        abort(403)
    if order['status'] not in ('pending', 'approved'):
        abort(409, description='仅待审批或已审批的普通订货单可提变更')
    return _change_form(master, order)


@bp.route('/orders/<int:order_id>/changes', methods=['POST'])
@require_login
def create_order_change(order_id: int):
    master, order, _ = _change_order(order_id)
    try:
        ocp._enabled()
        intent = _change_intent(order)
        if request.form.get('action') == 'publish':
            result = ocp.create_proposal(master, order_id=order_id, actor_id=int(g.user['id']),
                current_warehouse_code=_current_warehouse_code(), request_key=request.form.get('request_key', ''),
                intent=intent, seen_digest=request.form.get('seen_digest', ''))
            flash('整份方案已发布，等待订货方明确决定')
            return redirect(url_for('store_ordering.order_change_detail', order_id=order_id, proposal_id=result['proposal_id']))
        preview = ocp.preview_proposal(master, order_id=order_id, actor_id=int(g.user['id']),
            current_warehouse_code=_current_warehouse_code(), intent=intent)
        return _change_form(master, order, preview=preview)
    except PermissionError:
        abort(403)
    except LookupError:
        abort(404)
    except ValueError as exc:
        if request.headers.get('X-Requested-With') == 'fetch' or request.accept_mimetypes.best == 'application/json':
            flash(str(exc), 'error')
            return redirect(url_for('store_ordering.new_order_change', order_id=order_id))
        return _change_form(master, order, error=str(exc), status=409 if request.form.get('action') == 'publish' else 422)


@bp.route('/orders/<int:order_id>/changes/<int:proposal_id>/accept', methods=['POST'])
@require_login
def accept_order_change(order_id: int, proposal_id: int):
    return _decide_order_change(order_id, proposal_id, 'accept')


@bp.route('/orders/<int:order_id>/changes/<int:proposal_id>/reject', methods=['POST'])
@require_login
def reject_order_change(order_id: int, proposal_id: int):
    return _decide_order_change(order_id, proposal_id, 'reject')


def _decide_order_change(order_id, proposal_id, action):
    master, _, _ = _change_order(order_id, proposal_id)
    try:
        kwargs = dict(order_id=order_id, proposal_id=proposal_id, actor_id=int(g.user['id']),
            current_warehouse_code=_current_warehouse_code(), request_key=request.form.get('request_key', ''),
            seen_digest=request.form.get('seen_digest', ''), note=request.form.get('note', ''))
        if action == 'accept':
            if any(key.startswith(('line', 'subset', 'quantity', 'price')) for key in request.form):
                raise ValueError('仅可同意整份方案，不能提交子集或改价')
            result = ocp.accept_proposal(master, agree=request.form.get('agree') == '1', **kwargs)
        else:
            result = ocp.reject_proposal(master, **kwargs)
        if result.get('conflict'):
            raise ValueError(result['conflict'])
    except PermissionError:
        abort(403)
    except LookupError:
        abort(404)
    except ValueError as exc:
        if request.headers.get('X-Requested-With') == 'fetch' or request.accept_mimetypes.best == 'application/json':
            flash(str(exc), 'error')
        else:
            abort(409, description=str(exc))
    else:
        flash('整份方案已同意' if action == 'accept' else '整份方案已拒绝并留言')
    return redirect(url_for('store_ordering.order_change_detail', order_id=order_id, proposal_id=proposal_id))


@bp.route('/orders/<int:order_id>/changes/<int:proposal_id>')
@require_login
def order_change_detail(order_id: int, proposal_id: int) -> str:
    """Compatibility read/withdraw surface is independent of rollout flags."""
    master, order, proposal = _change_order(order_id, proposal_id)
    enabled = config_module.ORDER_CHANGES_ENABLED
    actor = int(g.user['id'])
    current = _current_warehouse_code()
    return render_template('store_ordering/order_change_detail.html', order=order,
        proposal=proposal, withdraw_request_key=sop.generate_op_no(),
        accept_request_key=sop.generate_op_no(), reject_request_key=sop.generate_op_no(),
        snapshot_digest=ocp.payload_hash(proposal['snapshot']),
        can_decide=enabled and proposal['status']=='pending' and ocp.can_decide(master, order, proposal, actor, current),
        can_repropose=enabled and proposal['status']!='pending' and order['status'] in ('pending','approved') and ocp.can_propose(master, order, actor, current),
        stale_hint='商业版本已变化，请重新提议' if proposal['status']=='pending' and proposal['base_order_change_revision']!=order['change_revision'] else None,
        can_withdraw=ocp.can_withdraw(master, order, proposal, actor, current))


@bp.route('/orders/<int:order_id>/changes/<int:proposal_id>/withdraw', methods=['POST'])
@require_login
def withdraw_order_change(order_id: int, proposal_id: int) -> str:
    master = get_master_db()
    order = sop.get_order_detail(master, order_id)
    if order is None:
        abort(404)
    if not _order_viewable(master, order):
        abort(403)
    try:
        ocp.withdraw_proposal(master, order_id=order_id, proposal_id=proposal_id,
            actor_id=int(g.user['id']), current_warehouse_code=_current_warehouse_code(),
            request_key=(request.form.get('request_key') or '').strip(),
            note=(request.form.get('note') or '').strip())
    except PermissionError:
        abort(403)
    except ValueError as exc:
        flash(str(exc), 'error')
    else:
        flash('变更方案已撤回，受影响行恢复按订单状态发货')
    return redirect(url_for('store_ordering.order_change_detail', order_id=order_id, proposal_id=proposal_id))


# ---------------------------------------------------------------------------
# Storefront orders
# ---------------------------------------------------------------------------

@bp.route("/orders")
@require_login
@_storefront_or_admin
def store_orders_list() -> str:
    """List orders for current store."""
    store_code = _current_warehouse_code()
    if not store_code:
        flash("当前未绑定门店仓库")
        return redirect(url_for("core.dashboard"))
    master = get_master_db()
    status = request.args.get("status", "").strip() or None
    start_date = request.args.get("start_date", "").strip() or None
    end_date = request.args.get("end_date", "").strip() or None
    orders = sop.list_orders(
        master,
        store_warehouse_code=store_code,
        status=status,
        start_date=start_date,
        end_date=end_date,
    )
    # 调货单对门店就是一张「待收货的订单」，与订货单同列在本店订单里，
    # 不另开入口。这里补上按收货进度派生的状态（待发货/待收货/部分收货/
    # 已收货），主状态在分批发货期间停在 approved，直接展示会显示成
    # 「已审批」，门店看不懂。
    orders = dtp.enrich_transfers(master, orders)
    return render_template(
        "store_ordering/orders.html",
        orders=orders,
        status=status or "",
        start_date=start_date or "",
        end_date=end_date or "",
        is_admin_view=False,
    )


def _run_inulin_operation(operation, frozen_gate):
    if not _is_admin() or _current_warehouse_code() != inulin_correction.SOURCE:
        abort(403)
    if request.method == "POST" and (request.form or request.get_data()):
        abort(400)
    gate = frozen_gate if request.method == "POST" else None
    try:
        return operation(get_master_db(), operator_id=int(g.user["id"]), gate=gate)
    except PermissionError:
        abort(403)
    except ValueError as exc:
        return {"status": "blocked", "reason": str(exc)}, 409


@bp.route("/admin/fulfillment-corrections/w2-261202-41bd7dea", methods=["GET", "POST"])
@require_login
def correct_inulin_fulfillment():
    return _run_inulin_operation(inulin_correction.correct, inulin_correction.FROZEN_APPROVAL_GATE)


@bp.route("/admin/fulfillment-corrections/w2-261202-41bd7dea/receipt-release", methods=["GET", "POST"])
@require_login
def release_inulin_receipt():
    return _run_inulin_operation(
        inulin_correction.release_receipt, inulin_correction.FROZEN_RECEIPT_RELEASE_GATE,
    )


@bp.route("/orders/<int:order_id>")
@require_login
def order_detail(order_id: int) -> str:
    """Order detail view shared by store, DC and admin.

    v3 A4: 计算订单总金额 Σ(quantity × unit_price)。
    v3 A6: 收集 DC 仓库当前库存（发货已禁止超库存，故不再产生负值；
            历史遗留负库存行仍原样展示、红色高亮）。
    """
    master = get_master_db()
    order = sop.get_order_detail(master, order_id)
    if order is None:
        abort(404)
    if not _order_viewable(master, order):
        abort(403)
    role = g.role["role"] if g.role else None
    wh_type = _current_warehouse_type()
    is_admin = _is_admin()

    # v3 A6: 收集 DC 仓当前库存（每个明细：name / dc_available / unit_price /
    # category_name）。同时把 unit_price / dc_available 写回 item，模板直接
    # 用 item.unit_price / item.dc_available 取值，避免模板侧再二次查询。
    dc_items_info = sop.get_dc_items_for_order_detail(master, order_id)
    for item in order["order_items"]:
        info = dc_items_info.get(int(item["id"]), {})
        item['reference_unit_price'] = info.get('unit_price') if item.get('price_state') == 'unknown' else None
        item["dc_available"] = info.get("dc_available", 0.0)
        item["receipt_on_hold"] = inulin_correction.receipt_on_hold(item)
        item["receivable_qty"] = sop.order_item_receivable_qty(order["status"], item)

    # v3 A4: 订单总金额 = Σ(item.quantity × item.unit_price)，2dp 量化。
    total_amount = Decimal(order['goods_amount']) if order.get('goods_amount') is not None else None
    # v3.1: 订单含 shipping_fee（submit 时锁定）。order dict 已含 shipping_fee 字段。
    if "shipping_fee" not in order:
        order["shipping_fee"] = 0.0

    is_receiving = _is_receiving_warehouse(order)
    is_dc_receiver = wh_type == sop.WAREHOUSE_TYPE_DC and is_receiving
    is_dc_view = wh_type == sop.WAREHOUSE_TYPE_DC and not is_dc_receiver
    current_wh_code = _current_warehouse_code()
    # Web ship form stays staff-ladder; export link uses assert_ship_permission
    # so order_ops (explicit order.ship) can download without gaining Web ship UI.
    can_ship = is_dc_view and (is_admin or role in ("staff", "manager", "admin"))
    exportable_batches = (
        shipment_export.exportable_batch_ids(master, order_id, current_wh_code)
        if (is_dc_view and current_wh_code and order['deliveries']
            and _can_download_shipment(master, order, current_wh_code)) else set()
    )

    # 多仓履约（Task 8 / D4）：审批按钮按「全部参与仓 order.approve」展示；
    # 缺权时把缺失仓清单显示在页面上，而不是只给一个无信息的 403。
    review_allowed = False
    review_missing: list[str] = []
    if is_dc_view:
        review_allowed, review_missing = sop.can_act_on_order(
            int(g.user["id"]), order_id, perm="order.approve",
        )

    # 跨仓进度徽标：本仓 x/y 待发 · 全单 m/n（按行数，不按数量）。
    own_lines = [
        item for item in order["order_items"]
        if item.get("effective_source_warehouse_code") == current_wh_code
    ]
    ship_progress = {
        "is_multi": bool(order.get("is_multi_warehouse")),
        "own_pending": sum(
            1 for item in own_lines
            if parse_qty(item["quantity"]) - parse_qty(item.get("shipped_quantity") or 0) > 0
        ),
        "own_total": len(own_lines),
        "all_pending": sum(
            1 for item in order["order_items"]
            if parse_qty(item["quantity"]) - parse_qty(item.get("shipped_quantity") or 0) > 0
        ),
        "all_total": len(order["order_items"]),
    }

    # Store-side inflow log: stock_movements with action='门店订货入库' for the
    # order's store warehouse, joined to canonical_items for the name.
    # Receiving views include the destination DC of a transfer, with the same
    # inbound inventory log as storefront receivers.
    store_inflows: list[dict[str, Any]] = []
    receipt_action = sop.receipt_action_for(order)
    if not is_dc_view:
        try:
            wh_db = sop.open_warehouse_db(order["store_warehouse_code"])
            wh_db.row_factory = sqlite3.Row
            for r in wh_db.execute(
                """SELECT sm.created_at, sm.action, sm.delta, sm.note,
                          i.unit, i.name AS local_name, i.canonical_id
                   FROM stock_movements sm
                   JOIN items i ON i.id = sm.item_id
                   WHERE sm.action = ?
                     AND sm.note LIKE ?
                   ORDER BY sm.id DESC LIMIT 50""",
                (receipt_action, f"%{order['order_no']}%"),
            ).fetchall():
                d = dict(r)
                d["delta"] = parse_qty(d["delta"])
                # Hydrate canonical_name from master.db; fall back to local
                # name if the canonical link is missing or canonical item is
                # not found.
                cid = d.pop("canonical_id")
                local_name = d.pop("local_name")
                frozen_name = next((item['canonical_name'] for item in order['order_items']
                                    if item['canonical_id'] == cid and item.get('product_snapshot')), None)
                if frozen_name:
                    d['canonical_name'] = frozen_name
                    store_inflows.append(d)
                    continue
                if cid is not None:
                    cn = master.execute(
                        "SELECT name FROM canonical_items WHERE id=?",
                        (cid,),
                    ).fetchone()
                    if cn:
                        d["canonical_name"] = cn["name"]
                        store_inflows.append(d)
                        continue
                d["canonical_name"] = local_name
                store_inflows.append(d)
            wh_db.close()
        except Exception:
            store_inflows = []

    # 调货单（flow_type=dc_transfer）与订货单共用详情页，但状态语义是两套：
    # 发送单看发货进度、接收单看收货进度（均由明细派生，主状态不足以表达
    # 部分发货 / 部分收货）。这里算好传给模板，避免模板侧再算一遍。
    transfer_ctx = None
    if order.get("flow_type") == sop.FLOW_DC_TRANSFER:
        progress = dtp.transfer_progress(order)
        doc_state = dtp.document_state(order)
        rcv_state = dtp.receipt_state(order)
        transfer_ctx = {
            "progress": progress,
            "doc_state": doc_state,
            "doc_state_label": dtp.DOC_STATE_LABELS[doc_state],
            "rcv_state": rcv_state,
            "rcv_state_label": dtp.RCV_STATE_LABELS[rcv_state],
        }

    # Preserve ordinary-order UI rules; stricter destination/permission display
    # applies only to the explicitly extended transfer flow.
    can_deliver = wh_type == "storefront" and role in ("manager", "admin")
    can_receive = (wh_type == "storefront" and role in ("manager", "admin")) or is_admin
    if transfer_ctx is not None:
        receiving_manager = is_receiving and (role in ("manager", "admin") or is_admin)
        can_deliver = receiving_manager and has_permission("order.ship")
        can_receive = receiving_manager and has_permission("order.receive")

    return render_template(
        "store_ordering/order_detail.html",
        order=order,
        total_amount=total_amount,
        dc_items_info=dc_items_info,
        is_dc_view=is_dc_view,
        is_dc_receiver=is_dc_receiver,
        # 发货幂等键：页面下发、随表单回传；同一页面重复提交只扣一次。
        ship_op_no=sop.generate_op_no(),
        # 收货幂等键（多仓履约 Task 6）：与发货同模式，门店侧重复提交只入库一次。
        receive_op_no=sop.generate_op_no(),
        store_inflows=store_inflows,
        transfer=transfer_ctx,
        can_review=(is_dc_view and review_allowed),
        review_missing_warehouses=review_missing,
        # 平台管理员直通：与 POST /orders/<id>/ship 的 @require_role("staff")
        # 保持同一判定（permissions.py:212 — is_admin 一律放行）。缺这个分支
        # 会出现「路由允许写、界面不给按钮」：管理员进了未绑 warehouse_users 的
        # 配送中心仓时 g.role 为 None，发货区整块不渲染（2026-11-02 蓝天大厦）。
        can_ship=can_ship,
        exportable_batches=exportable_batches,
        can_propose_change=(config_module.ORDER_CHANGES_ENABLED and order['status'] in ('pending','approved') and not any(p['status']=='pending' for p in order['change_history']) and ocp.can_propose(master, order, int(g.user['id']), current_wh_code)),
        current_warehouse_code=current_wh_code,
        ship_progress=ship_progress,
        can_deliver=can_deliver,
        can_receive=can_receive,
        can_cancel_transfer=(
            order.get("flow_type") == sop.FLOW_DC_TRANSFER
            and current_wh_code == order["dc_warehouse_code"]
            and review_allowed
            and all(parse_qty(it.get("shipped_quantity") or 0) == 0 for it in order["order_items"])
        ),
        # 付款凭证（Issue #135）：门店提交时上传，DC/财务审批时在详情页查看。
        payment_proofs=ppp.list_proofs(master, order_id),
    )


@bp.route("/orders/<int:order_id>/deliveries/<int:batch_id>/export.xlsx")
@require_login
@require_warehouse_type("distribution_center")
def shipment_export_download(order_id: int, batch_id: int):
    # Domain gate mirrors ship: staff ladder OR explicit order.ship (order_ops).
    # Do not use require_role("staff") — side packages have rank=NULL and would 403.
    dc_code = _current_warehouse_code()
    if _current_warehouse_type() != sop.WAREHOUSE_TYPE_DC or dc_code is None:
        abort(403)
    master = get_master_db()
    batch = shipment_export.get_batch(master, order_id, dc_code, batch_id)
    if batch is None:
        abort(404)
    if not _can_download_shipment(master, batch, dc_code):
        abort(403)
    lines = shipment_export.get_batch_lines(master, batch_id, order_id, dc_code)
    if not lines:
        abort(404)
    try:
        profile = shipment_export.shipment_profile(config_module.SHIPMENT_EXPORT_PROFILE_PATH, dc_code)
        workbook, complete = shipment_export.make_workbook(batch, lines, profile)
    except (OSError, ValueError):
        logger.warning("Unable to render shipment export for order %s batch %s", order_id, batch_id)
        abort(503, description="暂时无法生成订货单，请核对发货导出配置后重试。")

    response = send_file(
        workbook,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=shipment_export.workbook_filename(batch, complete=complete),
    )
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp.route("/orders/<int:order_id>/payment-proofs/<int:proof_id>")
@require_login
def payment_proof_download(order_id: int, proof_id: int):
    """凭证预览/下载。可见性与订单详情页完全一致（_order_viewable）。"""
    master = get_master_db()
    order = sop.get_order_detail(master, order_id)
    if order is None:
        abort(404)
    if not _order_viewable(master, order):
        abort(403)
    proof = ppp.get_proof(master, order_id, proof_id)
    if proof is None:
        abort(404)
    try:
        path = ppp.proof_path(config_module.PAYMENT_PROOF_DIR, order_id, proof["stored_name"])
    except ValueError:
        abort(404)
    if not path.is_file():
        abort(404)
    return send_file(
        path,
        mimetype=proof["mime_type"],
        as_attachment=False,
        download_name=proof["original_name"],
    )


# ---------------------------------------------------------------------------
# DC review / ship
# ---------------------------------------------------------------------------

# Issue #19（2026-10-24）：订单管理（`/admin/orders`，平台视角）与订货审批
# （`/review`，配送中心视角）原本是两个模块、两张模板、两套筛选，导航里并列
# 出现，用户反馈「功能重复」。现合并为**同一个页面实现** `order_board.html`，
# 两条 URL 是同一页面的别名：`/review` 保住 DC 导航、审批动作回跳与旧书签，
# `/admin/orders` 保住平台视角语义。
#
# 数据范围仍按身份裁剪，不做权限放宽：平台管理员看全部并可跨仓筛选；非管理员
# 强制限定在当前配送中心，且**忽略** query 里的 ?dc= / ?store=（否则改一个参数
# 就能枚举别家配送中心的订单）。
_ORDER_STATUS_TABS: tuple[tuple[str, str], ...] = (
    ("", "全部"),
    (sop.ORDER_STATUS_PENDING, "待审批"),
    (sop.ORDER_STATUS_APPROVED, "待出库"),
    (sop.ORDER_STATUS_SHIPPED, "已发货"),
    (sop.ORDER_STATUS_DELIVERED, "已送达"),
    (sop.ORDER_STATUS_REJECTED, "已拒绝"),
    (sop.ORDER_STATUS_CANCELLED, "已取消"),
)


def _render_order_board() -> str:
    """合并后的订单页：审批 + 订单管理同一份实现、同一张模板（Issue #19）。

    多仓履约（Task 8 / D7）补充：
      - 非管理员的数据范围从「头仓 = 本仓」改为**参与仓口径**（任意行来源仓
        等于本仓），并忽略 `?warehouse=`（防越权枚举）；
      - 平台管理员新增 `?warehouse=` 参与仓筛选，`?dc=`（头仓）保留；
      - 跨仓单若无任何非管理员用户能对全部参与仓审批，给平台管理员恰一条
        站内告警，并在行上显示「无全权审批人」徽标。
    """
    master = get_master_db()
    is_admin = _is_admin()
    status = request.args.get("status", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    current_wh = _current_warehouse_code()

    if is_admin:
        store = request.args.get("store", "").strip()
        dc = request.args.get("dc", "").strip()
        warehouse = request.args.get("warehouse", "").strip()
    else:
        store = ""
        dc = ""
        warehouse = ""

    # 非管理员锁本仓（参与仓口径）；拿不到当前仓库 code 时必须给空集，绝
    # 不能退化成「不加过滤」——那会把全平台订单吐给范围不明的登录用户。
    participant = warehouse or (None if is_admin else current_wh)
    scope_ok = bool(is_admin or participant)
    orders = (
        sop.list_orders(
            master,
            store_warehouse_code=store or None,
            dc_warehouse_code=dc or None,
            participant_warehouse_code=participant,
            status=status or None,
            start_date=start_date or None,
            end_date=end_date or None,
        )
        if scope_ok
        else []
    )
    # 调货单在列表里按收货进度展示状态，与「我的订单」同源（见 admin_orders 旧注释）。
    orders = dtp.enrich_transfers(master, orders)
    counts = (
        sop.count_orders_by_status(
            master,
            store_warehouse_code=store or None,
            dc_warehouse_code=dc or None,
            participant_warehouse_code=participant,
        )
        if scope_ok
        else {}
    )

    # 无全权审批人诊断：只在跨仓待审批单上评估；幂等写入（每单每管理员一条）。
    for order in orders:
        codes = [p["code"] for p in order.get("participant_warehouses") or []]
        order["no_full_approver"] = (
            order.get("status") == sop.ORDER_STATUS_PENDING
            and len(codes) > 1
            and not sop.has_full_approver(master, codes)
        )
        if order["no_full_approver"]:
            sop.alert_no_full_approver(master, order)

    # 页签必须留在当前 URL 上：从 /review 进来的用户点页签不该被弹到 /admin/orders。
    endpoint = (
        "store_ordering.admin_orders"
        if request.path.rstrip("/").endswith("/admin/orders")
        else "store_ordering.review_list"
    )
    total = sum(counts.values())
    tabs = [
        {
            "code": code,
            "label": label,
            "count": total if code == "" else counts.get(code, 0),
            "url": url_for(
                endpoint,
                status=code or None,
                store=store or None,
                dc=dc or None,
                warehouse=warehouse or None,
                start_date=start_date or None,
                end_date=end_date or None,
            ),
            "active": status == code,
        }
        for code, label in _ORDER_STATUS_TABS
    ]

    return render_template(
        "store_ordering/order_board.html",
        orders=orders,
        status=status,
        store=store,
        dc=dc,
        warehouse=warehouse,
        start_date=start_date,
        end_date=end_date,
        current_warehouse_code=current_wh,
        stores=_list_stores(master) if is_admin else [],
        dcs=_list_dcs(master) if is_admin else [],
        is_admin_view=is_admin,
        tabs=tabs,
    )


@bp.route("/review")
@require_login
@require_warehouse_type("distribution_center")
@require_role("staff")
def review_list() -> str:
    """订货审批 —— 合并后订单页的配送中心入口（Issue #19）。

    保留 URL 的原因：DC 侧栏入口、审批/驳回动作后的回跳、旧书签都指向它。
    页面实现与 `/admin/orders` 完全相同，差异只在数据范围（硬锁本 DC）和标题。
    """
    return _render_order_board()


@bp.route("/orders/<int:order_id>/review", methods=["POST"])
@require_login
@require_warehouse_type("distribution_center")
@require_permission("order.approve")
def review_order_route(order_id: int) -> str:
    """Approve or reject an order.

    D5/D12（多仓履约）：操作者须对订单**全部参与仓**持有 `order.approve`；
    平台管理员绕过。任一参与仓缺权 → 403，并在错误页列出缺失仓清单。
    """
    decision = request.form.get("decision", "").strip()
    note = (request.form.get("note") or "").strip()
    if decision not in (sop.ORDER_STATUS_APPROVED, sop.ORDER_STATUS_REJECTED):
        flash("请选择审批结论")
        return redirect(url_for("store_ordering.review_list"))
    if decision == sop.ORDER_STATUS_REJECTED and not note:
        flash("拒绝审批时必须填写原因")
        return redirect(url_for("store_ordering.review_list"))

    master = get_master_db()
    _assert_order_belongs_to_current_dc(master, order_id)
    allowed, missing = sop.can_act_on_order(
        int(g.user["id"]), order_id, perm="order.approve",
    )
    if not allowed:
        if missing:
            abort(403, description="缺少审批权限的参与仓：" + "、".join(missing))
        abort(403, description="当前用户无权审批该订单")
    try:
        order = sop.review_order(master, order_id, decision, g.user["id"], note or None)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("store_ordering.review_list"))

    event = (
        sop.EVENT_ORDER_APPROVED
        if decision == sop.ORDER_STATUS_APPROVED
        else sop.EVENT_ORDER_REJECTED
    )
    sop.notify_order_event(master, event, order, g.user["id"])
    if event == sop.EVENT_ORDER_APPROVED and order.get("flow_type") != sop.FLOW_DC_TRANSFER:
        wecom_notify.notify_store_order_event(event, order)
    flash("审批已处理")
    return redirect(url_for("store_ordering.review_list"))


@bp.route("/shipments")
@require_login
@require_warehouse_type("distribution_center")
@require_role("staff")
def shipment_list() -> str:
    """Legacy alias. The combined /review page is the canonical entry; this
    just redirects there for any bookmarked deep links."""
    return redirect(url_for("store_ordering.review_list"))


@bp.route("/dc/items", methods=["GET", "POST"])
@require_login
@require_warehouse_type("distribution_center")
@require_role("manager")
def manage_dc_items() -> str:
    """v3.1: DC 品项可订开关管理（DC manager + admin）。

    GET  : 列当前 DC 所有品项（按品类分组），每行带可订 toggle。
    POST : 切换单个品项的 is_orderable。
    """
    dc_code = _current_warehouse_code()
    if dc_code is None and _is_admin():
        # admin 没绑仓库时不绑，这里只允许具体仓库视角
        flash("请先选择配送中心仓库")
        return redirect(url_for("core.dashboard"))

    master = get_master_db()
    if request.method == "POST":
        canonical_id_raw = request.form.get("canonical_id", "")
        is_orderable_raw = request.form.get("is_orderable", "1")
        try:
            cid = int(canonical_id_raw)
            is_orderable = is_orderable_raw == "1"
        except ValueError:
            flash("请求参数无效")
            return redirect(url_for("store_ordering.manage_dc_items"))
        try:
            sop.set_dc_item_orderable(master, dc_code, cid, is_orderable)
        except ValueError as e:
            flash(str(e))
        else:
            flash("已切换为" + ("可订" if is_orderable else "不可订"))
        return redirect(url_for("store_ordering.manage_dc_items"))

    items = sop.list_dc_items_for_management(master, dc_code)
    # 主数据总闸已关闭的行：开关无意义（订货目录已整体过滤），单独计数提示。
    inactive_count = sum(1 for it in items if not it.get("canonical_active"))
    # 按 category_code 分组
    groups: dict[str, list[dict]] = {}
    for it in items:
        groups.setdefault(it.get("category_code") or "未分类", []).append(it)
    return render_template(
        "store_ordering/dc_items.html",
        dc_code=dc_code,
        groups=groups,
        inactive_count=inactive_count,
    )


@bp.route("/dc/items/multiple", methods=["POST"])
@require_login
@require_warehouse_type("distribution_center")
@require_role("manager")
def set_dc_item_multiple() -> str:
    """设置单品起订倍数（v3，2026-10-18）。

    表单：canonical_id + order_multiple。空值 / 0 / 1 一律表示「不限」。
    """
    dc_code = _current_warehouse_code()
    if dc_code is None:
        flash("请先选择配送中心仓库")
        return redirect(url_for("core.dashboard"))

    try:
        canonical_id = int(request.form.get("canonical_id", ""))
    except (TypeError, ValueError):
        flash("请求参数无效")
        return redirect(url_for("store_ordering.manage_dc_items"))

    try:
        multiple = sop.set_dc_item_order_multiple(
            get_master_db(), dc_code, canonical_id,
            request.form.get("order_multiple", ""),
        )
    except ValueError as e:
        flash(str(e))
    else:
        if multiple <= sop.ORDER_MULTIPLE_UNLIMITED:
            flash("已取消起订倍数限制")
        else:
            flash(f"已设为 {sop.fmt_multiple(multiple)} 的整数倍起订")
    return redirect(url_for("store_ordering.manage_dc_items"))


@bp.route("/orders/<int:order_id>/cancel", methods=["POST"])
@require_any_permission("order.create", "order.cancel.any")
def cancel_order_route(order_id: int) -> str:
    """Cancel a pending or approved order (P1-4).

    Permission matrix (PRD §5 + §P1-4):
      - pending: 下单人本人（order.requested_by == g.user.id），或平台管理员
      - approved: 当前 DC 的 manager/admin，或平台管理员
      - 其他状态（shipped/delivered/cancelled/rejected）：不可取消
    """
    master = get_master_db()
    order = sop.get_order_detail(master, order_id)
    if order is None:
        abort(404)
    if not _order_viewable(master, order):
        abort(403)
    if (
        order.get("flow_type") == sop.FLOW_DC_TRANSFER
        and _current_warehouse_code() != order["dc_warehouse_code"]
    ):
        abort(403)

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("取消订单时必须填写原因")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    status = order["status"]
    actor_id = int(g.user["id"])
    is_requestor = int(order["requested_by"]) == actor_id

    if status == sop.ORDER_STATUS_PENDING:
        if not (is_requestor or _is_admin()):
            flash("只有下单人或管理员可以取消待审批订单")
            return redirect(url_for("store_ordering.order_detail", order_id=order_id))
    elif status == sop.ORDER_STATUS_APPROVED:
        # D12（多仓履约）：取消已审批订单 = 审批级动作，须对**全部参与仓**
        # 持有 order.approve；平台管理员绕过。缺失仓在提示里列清楚。
        allowed, missing = sop.can_act_on_order(
            actor_id, order_id, perm="order.approve"
        )
        if not allowed:
            if missing:
                flash("取消已审批订单需对全部参与仓具备审批权限，缺少：" + "、".join(missing))
            else:
                flash("审批后只能由配送中心经理以上或管理员取消")
            return redirect(url_for("store_ordering.order_detail", order_id=order_id))
    else:
        flash(f"订单当前状态 {status} 不可取消")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    try:
        order = sop.cancel_order(master, order_id, actor_id, reason)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    sop.notify_order_event(master, sop.EVENT_ORDER_CANCELLED, order, actor_id)
    flash("订单已取消")
    return redirect(url_for("store_ordering.order_detail", order_id=order_id))


@bp.route("/orders/<int:order_id>/ship", methods=["POST"])
@require_login
@require_warehouse_type("distribution_center")
@require_role("staff")
def ship_order_route(order_id: int) -> str:
    """DC 部分/全部发货（v3 + 多仓履约 Task 5）。

    操作仓 = 当前会话仓，平台管理员也不例外（spec §7/§9：管理员须显式处于
    DC 会话；门店会话直接 403）。订单需在该仓有来源行才可操作。

    表单字段约定：
      - ``op_no``：本批发货的幂等键（详情页下发，提交回传）。缺省时服务端
        生成一个新的（旧客户端兼容）；重试同一 ``op_no`` 不会重复扣减。
      - ``shipped_items[N]=qty``：多值，每行一个明细的本批发货数。N 是
        ``store_order_items.id``。字段存在但全部为空 → 拒绝，绝不全发。
      - ``qty``：兼容 v1/v2 的「全量一次发货」字段；仅作用于**本仓**未发行。
      - 上述两者都缺省（且表单不含任何 ``shipped_items[`` 字段）：走
        ``ship_order_full``，把**本仓**每个明细的剩余可发数量一次性发齐。

    通知：仅在本次调用真正触发 approved→shipped 条件迁移后写一条
    ``store_order_shipped``（锁内 changes()==1 才写）；partial 与幂等重试不发。
    """
    tracking_note = (request.form.get("tracking_note") or "").strip() or None
    wh = g.get("warehouse")
    if wh is None or wh["warehouse_type"] != sop.WAREHOUSE_TYPE_DC:
        # 平台管理员在门店会话 / 未选仓 → 未显式指定操作仓，拒绝（场景 h）。
        abort(403)
    operator_dc_code = str(wh["code"])

    master = get_master_db()
    detail = sop.get_order_detail(master, order_id)
    if detail is None:
        abort(404)
    if operator_dc_code not in sop.order_participants(master, order_id):
        abort(403)

    op_no = (request.form.get("op_no") or "").strip() or sop.generate_op_no()

    # 1. 解析 shipped_items[N] = qty 形式（v3 多值表单）。
    shipped_items_map: dict[int, float] = {}
    has_multival_fields = False
    for key, value in request.form.items():
        if key.startswith("shipped_items[") and key.endswith("]"):
            has_multival_fields = True
            try:
                oid = int(key[len("shipped_items["):-1])
                qty = parse_qty(value)
                # Keep zero/blank lines for domain ownership validation.
                shipped_items_map[oid] = qty
            except (ValueError, TypeError):
                continue

    # 1b. v3 字段没有可解析 ID → 拒绝，不猜、不全发；全零 map 由领域层拒绝。
    if not shipped_items_map and has_multival_fields:
        flash("请至少填写一项发货数量", "error")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    # Preserve legacy qty before adapting against the current remaining quantity.
    legacy_quantity = None
    if not shipped_items_map:
        raw_qty = request.form.get('qty')
        if raw_qty is not None and raw_qty != '':
            qty_value = parse_qty(raw_qty)
            if qty_value > 0:
                legacy_quantity = qty_value

    # 3. 都没填（且不含 shipped_items 字段）→ 本仓 legacy full-ship（旧客户端兼容）。
    if legacy_quantity is not None:
        try:
            order = sop.ship_legacy_quantity(master, order_id=order_id,
                operator_dc_code=operator_dc_code, op_no=op_no, quantity=legacy_quantity,
                shipped_by=g.user['id'], tracking_note=tracking_note)
        except ValueError as e:
            flash(f"出库失败：{e}", "error")
            return redirect(url_for("store_ordering.order_detail", order_id=order_id))
    elif not shipped_items_map:
        try:
            order = sop.ship_order_full(
                master,
                order_id,
                g.user["id"],
                tracking_note,
                operator_dc_code=operator_dc_code,
                op_no=op_no,
            )
        except ValueError as e:
            flash(f"出库失败：{e}", "error")
            return redirect(url_for("store_ordering.shipment_list"))
    else:
        try:
            order = sop.ship_partial(
                master,
                sop.open_warehouse_db,
                order_id=order_id,
                operator_dc_code=operator_dc_code,
                op_no=op_no,
                line_qty=shipped_items_map,
                shipped_by=g.user["id"],
                tracking_note=tracking_note,
            )
        except ValueError as e:
            flash(f"出库失败：{e}", "error")
            return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    # 4. 通知：仅本次调用真正完成 approved→shipped 迁移才触发（幂等重试不发）。
    if order.get("transitioned_to_shipped"):
        sop.notify_order_event(
            master, sop.EVENT_ORDER_SHIPPED, order, g.user["id"]
        )

    # 5. flash 文案：全部发齐 → "出库成功"；部分 → "本批发货 X 件"。
    if order.get("is_fully_shipped"):
        flash("出库成功")
    else:
        shipped_total = sum(
            parse_qty(it.get("shipped_quantity") or 0)
            for it in order.get("order_items", [])
        )
        flash(f"本批发货 {shipped_total:g} 件（订单仍可继续部分发货）")

    return redirect(url_for("store_ordering.order_detail", order_id=order_id))


@bp.route("/orders/<int:order_id>/deliver", methods=["POST"])
@require_permission("order.ship")
def deliver_order_route(order_id: int) -> str:
    """Mark order as delivered (store manager/admin)."""
    master = get_master_db()
    order = sop.get_order_detail(master, order_id)
    if order is None:
        abort(404)
    if not _order_viewable(master, order):
        abort(403)
    if not _is_receiving_warehouse(order):
        if order.get("flow_type") == sop.FLOW_DC_TRANSFER:
            abort(403)
        flash("只有门店可确认收货")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))
    role = g.role["role"] if g.role else None
    if role not in ("manager", "admin") and not _is_admin():
        if order.get("flow_type") == sop.FLOW_DC_TRANSFER:
            abort(403)
        flash("需要经理及以上权限")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))
    if order.get("flow_type") == sop.FLOW_DC_TRANSFER:
        # Use the same receipt protocol as the per-line form. On replay restore
        # the original quantities, including unapplied receipts after a crash.
        op_no = (request.form.get("op_no") or "").strip() or sop.generate_op_no()
        previous = {
            int(r["order_item_id"]): parse_qty(r["quantity"])
            for r in order["receipts"]
            if r.get("op_no") == f"{op_no}:{r['order_item_id']}"
        }
        item_qty = previous or {
            int(item["id"]): qty
            for item in order["order_items"]
            if (qty := sop.order_item_receivable_qty(order["status"], item)) > 0
        }
        if not item_qty:
            flash("暂无可收货物")
            return redirect(url_for("store_ordering.order_detail", order_id=order_id))
        try:
            result = sop.receive_partial(
                master, sop.open_warehouse_db, order_id=order_id, op_no=op_no,
                item_qty=item_qty, received_by=g.user["id"], note="一次性收货已到货物",
            )
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("store_ordering.order_detail", order_id=order_id))
        if not result["idempotent"]:
            event = (
                sop.EVENT_ORDER_DELIVERED if result["transitioned_to_delivered"]
                else sop.EVENT_ORDER_RECEIVED
            )
            sop.notify_order_event(master, event, sop.get_order_detail(master, order_id), g.user["id"])
        flash("已确认收货")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))
    try:
        order = sop.mark_order_delivered(master, order_id, g.user["id"])
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))
    sop.notify_order_event(master, sop.EVENT_ORDER_DELIVERED, order, g.user["id"])
    flash("已确认收货")
    return redirect(url_for("store_ordering.order_detail", order_id=order_id))


@bp.route("/orders/<int:order_id>/receive", methods=["POST"])
@require_permission("order.receive")
@_storefront_or_transfer_receiver
def receive_order_route(order_id: int) -> str:
    """Receive a single order_item into its destination warehouse.

    Form fields:
      order_item_id: the store_order_items.id being received
      quantity:      base-unit quantity being received this batch
      note:          optional free-text note
      op_no:         idempotency key issued by the detail page (Task 6); the
                     line-level key is ``op_no:order_item_id``

    Permission: destination manager/admin (or platform admin); a DC destination
    is allowed only for dc_transfer, never for a normal storefront order.
    """
    master = get_master_db()
    order = sop.get_order_detail(master, order_id)
    if order is None:
        abort(404)
    if not _order_viewable(master, order):
        abort(403)
    if not _is_receiving_warehouse(order):
        if order.get("flow_type") == sop.FLOW_DC_TRANSFER:
            abort(403)
        flash("只有门店可以收货")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))
    role = g.role["role"] if g.role else None
    if role not in ("manager", "admin") and not _is_admin():
        if order.get("flow_type") == sop.FLOW_DC_TRANSFER:
            abort(403)
        flash("需要经理及以上权限")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    order_item_id = request.form.get("order_item_id", type=int)
    quantity = parse_qty(request.form.get("quantity", "0"))
    note = (request.form.get("note") or "").strip() or None
    # 收货幂等键（多仓履约 Task 6）：详情页下发、提交回传；重试同一 op_no
    # 不会重复入库。旧客户端不带该字段时服务端生成新的一次性键。
    op_no = (request.form.get("op_no") or "").strip() or sop.generate_op_no()

    if order_item_id is None or quantity <= 0:
        flash("请填写有效的收货数量")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    try:
        result = sop.receive_partial(
            master,
            sop.open_warehouse_db,
            order_id=order_id,
            op_no=op_no,
            item_qty={order_item_id: quantity},
            received_by=g.user["id"],
            note=note,
        )
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    if result["idempotent"]:
        # 同一 op_no 的重复提交：不重复入库，也不重复发通知。
        flash("该批收货已处理，重复提交未重复入库")
        return redirect(url_for("store_ordering.order_detail", order_id=order_id))

    if result["transitioned_to_delivered"]:
        # 收齐：仅条件迁移 changes()==1 的那次调用发通知（spec §8）。
        refreshed = sop.get_order_detail(master, order_id)
        if refreshed is not None:
            sop.notify_order_event(
                master, sop.EVENT_ORDER_DELIVERED, refreshed, g.user["id"]
            )
        flash("已收齐该订单")
    else:
        # 部分收货：通知 DC 审批人 + 平台管理员，避免门店店长漏感知到货进度
        refreshed = sop.get_order_detail(master, order_id)
        if refreshed is not None:
            sop.notify_order_event(
                master, sop.EVENT_ORDER_RECEIVED, refreshed, g.user["id"]
            )
        flash(f"已收货 {quantity:g} 件")
    return redirect(url_for("store_ordering.order_detail", order_id=order_id))


# ---------------------------------------------------------------------------
# Admin board
# ---------------------------------------------------------------------------

@bp.route("/admin/shipping", methods=["GET", "POST"])
@require_login
@require_role("admin")
def manage_shipping_rule() -> str:
    """v3.1: admin 配置运费规则。

    GET  : 显示当前 active 规则的表单（含示例计算）
    POST : 调 upsert_shipping_rule
    """
    master = get_master_db()
    rule = sop.get_active_shipping_rule(master)

    if request.method == "POST":
        try:
            base_fee = float(request.form.get("base_fee", "0") or 0)
            pct_fee = float(request.form.get("pct_fee", "0") or 0) / 100.0
            active = request.form.get("active", "1") == "1"
        except ValueError:
            flash("运费规则参数无效")
            return redirect(url_for("store_ordering.manage_shipping_rule"))

        sop.upsert_shipping_rule(
            master,
            base_fee=base_fee,
            pct_fee=pct_fee,
            active=active,
        )
        flash("运费规则已保存")
        return redirect(url_for("store_ordering.manage_shipping_rule"))

    # 表单展示：用 100 作为示例订单金额
    sample_subtotal = 100.0
    sample_fee = sop.compute_shipping_fee(sample_subtotal, rule)

    return render_template(
        "store_ordering/shipping.html",
        rule=rule or {},
        sample_fee=sample_fee,
        sample_subtotal=sample_subtotal,
    )


@bp.route("/admin/report")
@require_login
@require_role("admin")
def admin_report() -> str:
    """Platform admin 报表 (P2-4)。

    维度：门店 / DC / 品类 / 品项；指标：订货量 / 出货量 / 收货量 / 欠收量 / 欠收率。
    筛选：日期范围、门店、DC、品类。
    """
    master = get_master_db()
    start_date = request.args.get("start_date", "").strip() or None
    end_date = request.args.get("end_date", "").strip() or None
    store = request.args.get("store", "").strip() or None
    dc = request.args.get("dc", "").strip() or None
    category_code = request.args.get("cat", "").strip() or None

    report = sop.compute_store_order_report(
        master,
        start_date=start_date,
        end_date=end_date,
        store_warehouse_code=store,
        dc_warehouse_code=dc,
        category_code=category_code,
    )

    # 拉品类下拉选项
    cat_rows = master.execute(
        "SELECT code, name FROM canonical_categories ORDER BY code"
    ).fetchall()
    categories = [(r["code"], r["name"]) for r in cat_rows]

    return render_template(
        "store_ordering/report.html",
        report=report,
        start_date=start_date or "",
        end_date=end_date or "",
        store=store or "",
        dc=dc or "",
        category_code=category_code or "",
        categories=categories,
        stores=_list_stores(master),
        dcs=_list_dcs(master),
    )


@bp.route("/admin/orders")
@require_login
@require_warehouse_type("distribution_center")
@require_role("staff")
def admin_orders() -> str:
    """订单管理 —— 合并后订单页的平台入口（Issue #19）。

    与 `/review` 渲染同一页面、同一份实现。数据范围由 `_render_order_board`
    按身份裁剪：平台管理员看全部并可跨仓筛选；非管理员只看到本配送中心。
    """
    return _render_order_board()
