"""Gene 日常：供应商采购单、来源登记、普通入库（Web）。

最小权限：procurement.po.manage / procurement.source.register / stock.purchase_receive。
管理员更正与跳过核验仍走 /admin/inbound-sources。不含审批与支付。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from flask import (
    Blueprint,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

import config
from blueprints.audit_pure import append_admin_audit
from blueprints.gene_inbound_web import receive_purchase_for_web
from blueprints.inbound_source_pure import (
    SOURCE_EXTERNAL,
    SOURCE_PAPER,
    InboundSourceError,
    list_inbound_sources,
    register_inbound_source,
)
from blueprints.purchase_order_pure import (
    PurchaseOrderError,
    create_purchase_order,
    get_purchase_order,
    list_purchase_orders,
    list_suppliers,
    merge_nocost_revise_lines,
    revise_draft_purchase_order,
    submit_purchase_order,
    void_purchase_order,
)
from db import get_master_db, get_warehouse_db
from mcp_server.infra.errors import ForbiddenError, ValidationError, WriteError
from mcp_server.service.inbound_source_verify import SourceVerifyError, verify_inbound_source_line
from permissions import has_permission, require_permission
from warehouse_paths import resolve_warehouse_path

bp = Blueprint("gene_procurement", __name__)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _actor_id() -> int:
    return int(g.user["id"])


def _tenant_id() -> int:
    return int(g.user["tenant_id"] if "tenant_id" in g.user.keys() else 1)


def _warehouse_code() -> str:
    return str(g.warehouse["code"])


def _allow_unit_cost() -> bool:
    """采购成本仅认 procurement.cost.view，不借用 item.price.view（售价/成本混权）。"""
    return has_permission("procurement.cost.view")


def _item_sku(warehouse_code: str, item_id: int) -> str | None:
    master = get_master_db()
    meta = master.execute(
        "SELECT db_path FROM warehouses WHERE code=?", (warehouse_code,),
    ).fetchone()
    if meta is None:
        return None
    path = resolve_warehouse_path(meta["db_path"], config.BASE_DIR, db_dir=config.DB_DIR)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT sku FROM items WHERE id=?", (item_id,)).fetchone()
        return None if row is None else str(row["sku"])
    finally:
        conn.close()


def _warehouse_items():
    wh = get_warehouse_db()
    return wh.execute(
        "SELECT id, sku, name, unit, quantity FROM items ORDER BY name LIMIT 500"
    ).fetchall()


# ---------------------------------------------------------------------------
# 供应商采购单
# ---------------------------------------------------------------------------


@bp.route("/procurement/orders", methods=["GET"])
@require_permission("procurement.po.manage")
def po_list():
    master = get_master_db()
    orders = list_purchase_orders(
        master,
        warehouse_code=_warehouse_code(),
        include_cost=_allow_unit_cost(),
    )
    return render_template(
        "gene_purchase_orders.html",
        orders=orders,
        can_cost=_allow_unit_cost(),
    )


@bp.route("/procurement/orders/new", methods=["GET"])
@require_permission("procurement.po.manage")
def po_new():
    master = get_master_db()
    return render_template(
        "gene_purchase_order_form.html",
        suppliers=list_suppliers(
            master,
            tenant_id=_tenant_id(),
            warehouse_code=_warehouse_code(),
            active_only=True,
        ),
        items=_warehouse_items(),
        order=None,
        can_cost=_allow_unit_cost(),
    )


@bp.route("/procurement/orders/new", methods=["POST"])
@require_permission("procurement.po.manage")
def po_create():
    master = get_master_db()
    allow_cost = _allow_unit_cost()
    try:
        supplier_raw = (request.form.get("supplier_id") or "").strip()
        if not supplier_raw:
            flash("创建失败：supplier_required")
            return redirect(url_for("gene_procurement.po_new"))
        lines = [{
            "line_no": request.form.get("line_no") or "01",
            "item_id": request.form.get("item_id"),
            "quantity": request.form.get("quantity"),
            "unit": request.form.get("unit") or "件",
            "factor": request.form.get("factor") or 1,
            "unit_cost": request.form.get("unit_cost") if allow_cost else None,
            "note": request.form.get("line_note"),
        }]
        order = create_purchase_order(
            master,
            tenant_id=_tenant_id(),
            warehouse_code=_warehouse_code(),
            supplier_id=supplier_raw,
            actor_id=_actor_id(),
            now=_now(),
            note=request.form.get("note"),
            lines=lines,
            allow_unit_cost=allow_cost,
        )
        master.commit()
    except PurchaseOrderError as exc:
        flash(f"创建失败：{exc.code}")
        return redirect(url_for("gene_procurement.po_new"))
    flash(f"已创建采购单 {order['po_no']}（draft）")
    return redirect(url_for("gene_procurement.po_detail", po_id=order["id"]))


@bp.route("/procurement/orders/<int:po_id>", methods=["GET"])
@require_permission("procurement.po.manage")
def po_detail(po_id: int):
    master = get_master_db()
    allow_cost = _allow_unit_cost()
    try:
        order = get_purchase_order(master, po_id=po_id, include_cost=allow_cost)
    except PurchaseOrderError:
        flash("采购单不存在")
        return redirect(url_for("gene_procurement.po_list"))
    if order["warehouse_code"] != _warehouse_code():
        flash("越仓：无权查看该采购单")
        return redirect(url_for("gene_procurement.po_list"))
    return render_template(
        "gene_purchase_order_detail.html",
        order=order,
        items=_warehouse_items(),
        can_cost=allow_cost,
    )


def _build_revise_lines(*, existing: dict, submitted: list[dict], allow_cost: bool) -> tuple[list[dict], bool]:
    """组装修订行；返回 (lines, allow_unit_cost_write)。"""
    if allow_cost:
        by_sub = {str(s["line_no"]): s for s in submitted}
        lines = []
        seen: set[str] = set()
        for prev in existing.get("lines") or []:
            key = str(prev["line_no"])
            if key in by_sub:
                lines.append(by_sub[key])
                seen.add(key)
            else:
                lines.append({
                    "line_no": prev["line_no"],
                    "item_id": prev["item_id"],
                    "quantity": prev["quantity"],
                    "unit": prev["unit"],
                    "factor": prev["factor"],
                    "unit_cost": prev.get("unit_cost"),
                    "note": prev.get("note"),
                })
        for key, raw in by_sub.items():
            if key not in seen:
                lines.append(raw)
        return lines, True
    lines = merge_nocost_revise_lines(existing.get("lines") or [], submitted)
    return lines, any(ln.get("unit_cost") is not None for ln in lines)


@bp.route("/procurement/orders/<int:po_id>/revise", methods=["POST"])
@require_permission("procurement.po.manage")
def po_revise(po_id: int):
    master = get_master_db()
    allow_cost = _allow_unit_cost()
    began = False
    try:
        # 同事务读改写：避免默认 deferred 下先读后写被并发有成本修订覆盖。
        master.execute("BEGIN IMMEDIATE")
        began = True
        existing = get_purchase_order(master, po_id=po_id, include_cost=True)
        if existing["warehouse_code"] != _warehouse_code():
            flash("越仓：无权修订")
            master.rollback()
            return redirect(url_for("gene_procurement.po_list"))
        expected = request.form.get("updated_at")
        if expected is not None and str(existing.get("updated_at") or "") != str(expected):
            raise PurchaseOrderError("po_revision_conflict", "po_revision_conflict")
        submitted = [{
            "line_no": request.form.get("line_no") or "01",
            "item_id": request.form.get("item_id"),
            "quantity": request.form.get("quantity"),
            "unit": request.form.get("unit") or "件",
            "factor": request.form.get("factor") or 1,
            "unit_cost": request.form.get("unit_cost") if allow_cost else None,
            "note": request.form.get("line_note"),
        }]
        lines, write_cost = _build_revise_lines(
            existing=existing, submitted=submitted, allow_cost=allow_cost,
        )
        order = revise_draft_purchase_order(
            master,
            po_id=po_id,
            actor_id=_actor_id(),
            now=_now(),
            note=request.form.get("note"),
            lines=lines,
            allow_unit_cost=write_cost,
        )
        master.commit()
        began = False
    except PurchaseOrderError as exc:
        if began:
            master.rollback()
        flash(f"修订失败：{exc.code}")
        return redirect(url_for("gene_procurement.po_detail", po_id=po_id))
    except Exception:
        if began:
            master.rollback()
        raise
    flash(f"已修订草稿 {order['po_no']}")
    return redirect(url_for("gene_procurement.po_detail", po_id=po_id))


@bp.route("/procurement/orders/<int:po_id>/submit", methods=["POST"])
@require_permission("procurement.po.manage")
def po_submit(po_id: int):
    master = get_master_db()
    try:
        existing = get_purchase_order(master, po_id=po_id, include_cost=False)
        if existing["warehouse_code"] != _warehouse_code():
            flash("越仓：无权提交")
            return redirect(url_for("gene_procurement.po_list"))
        order = submit_purchase_order(
            master, po_id=po_id, actor_id=_actor_id(), now=_now(),
        )
        master.commit()
    except PurchaseOrderError as exc:
        flash(f"提交失败：{exc.code}")
        return redirect(url_for("gene_procurement.po_detail", po_id=po_id))
    flash(f"采购单 {order['po_no']} 已提交（submitted；审批/支付仍独立）")
    return redirect(url_for("gene_procurement.po_detail", po_id=po_id))


@bp.route("/procurement/orders/<int:po_id>/void", methods=["POST"])
@require_permission("procurement.po.manage")
def po_void(po_id: int):
    master = get_master_db()
    try:
        existing = get_purchase_order(master, po_id=po_id, include_cost=False)
        if existing["warehouse_code"] != _warehouse_code():
            flash("越仓：无权作废")
            return redirect(url_for("gene_procurement.po_list"))
        order = void_purchase_order(
            master, po_id=po_id, actor_id=_actor_id(), now=_now(),
        )
        master.commit()
    except PurchaseOrderError as exc:
        flash(f"作废失败：{exc.code}")
        return redirect(url_for("gene_procurement.po_detail", po_id=po_id))
    flash(f"采购单 {order['po_no']} 已作废")
    return redirect(url_for("gene_procurement.po_detail", po_id=po_id))


# ---------------------------------------------------------------------------
# 来源登记（Gene；更正/跳过核验拒绝）
# ---------------------------------------------------------------------------


@bp.route("/procurement/sources", methods=["GET"])
@require_permission("procurement.source.register")
def source_list():
    master = get_master_db()
    rows = list_inbound_sources(master, warehouse_code=_warehouse_code(), limit=200)
    return render_template(
        "gene_inbound_sources.html",
        rows=rows,
        items=_warehouse_items(),
    )


@bp.route("/procurement/sources/register", methods=["POST"])
@require_permission("procurement.source.register")
def source_register():
    master = get_master_db()
    kind = (request.form.get("source_kind") or SOURCE_EXTERNAL).strip()
    warehouse_code = _warehouse_code()
    # Gene 不得更正或跳过核验
    if request.form.get("correct") == "1" or request.form.get("skip_verify") == "1":
        flash("未授权：更正与跳过核验仅管理员可用")
        return redirect(url_for("gene_procurement.source_list"))

    try:
        item_id = int(request.form.get("item_id"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        flash("品项 ID 无效")
        return redirect(url_for("gene_procurement.source_list"))

    doc_no = request.form.get("doc_no")
    line_no = request.form.get("line_no") or "01"
    expected_qty = request.form.get("expected_qty")
    source_qty = request.form.get("source_qty")
    source_unit = request.form.get("source_unit")
    source_ref = request.form.get("source_ref")
    note = request.form.get("note")

    try:
        if kind == SOURCE_EXTERNAL:
            if not doc_no or not str(doc_no).strip():
                flash("登记失败：doc_no_required")
                return redirect(url_for("gene_procurement.source_list"))
            verified = verify_inbound_source_line(
                doc_no=str(doc_no).strip(),
                line_no=str(line_no or "").strip(),
                warehouse_code=warehouse_code,
                item_id=item_id,
                item_sku=_item_sku(warehouse_code, item_id),
            )
            # 外仓数量/单位/引用强制绑定已核实证据；表单冲突一律拒绝。
            form_qty = None if source_qty in (None, "") else source_qty
            form_unit = (source_unit or "").strip() or None
            form_ref = (source_ref or "").strip() or None
            v_qty = verified.get("source_qty")
            v_unit = verified.get("source_unit")
            v_ref = verified.get("source_ref")
            if form_qty is not None and v_qty is not None and float(form_qty) != float(v_qty):
                flash("来源核实失败：source_qty_conflict")
                return redirect(url_for("gene_procurement.source_list"))
            if form_unit is not None and v_unit is not None and form_unit != v_unit:
                flash("来源核实失败：source_unit_conflict")
                return redirect(url_for("gene_procurement.source_list"))
            if form_ref is not None and v_ref is not None and form_ref != v_ref:
                flash("来源核实失败：source_ref_conflict")
                return redirect(url_for("gene_procurement.source_list"))
            if expected_qty not in (None, "") and v_qty is not None and float(expected_qty) != float(v_qty):
                flash("来源核实失败：expected_qty_conflict")
                return redirect(url_for("gene_procurement.source_list"))
            source_qty = v_qty
            source_unit = v_unit
            source_ref = v_ref
            expected_qty = v_qty if expected_qty in (None, "") else expected_qty
        elif kind == SOURCE_PAPER:
            # 纸单必须显式凭证号，禁止同人同日自动并单。
            if not doc_no or not str(doc_no).strip():
                flash("登记失败：paper_voucher_id_required")
                return redirect(url_for("gene_procurement.source_list"))
            doc_no = str(doc_no).strip()
        else:
            flash("来源类型无效")
            return redirect(url_for("gene_procurement.source_list"))

        result = register_inbound_source(
            master,
            source_kind=kind,
            doc_no=doc_no,
            line_no=line_no,
            warehouse_code=warehouse_code,
            item_id=item_id,
            actor_id=_actor_id(),
            now=_now(),
            expected_qty=expected_qty,
            source_qty=source_qty,
            source_unit=source_unit,
            source_ref=source_ref,
            note=note,
            correct=False,
            allow_correct=False,
        )
        master.commit()
    except SourceVerifyError as exc:
        flash(f"来源核实失败：{exc.code}")
        return redirect(url_for("gene_procurement.source_list"))
    except InboundSourceError as exc:
        flash(f"登记失败：{exc.code}")
        return redirect(url_for("gene_procurement.source_list"))

    detail = (
        f"gene_inbound_source.register kind={kind} doc={result['row']['doc_no']} "
        f"line={result['row']['line_no']} wh={warehouse_code} item={item_id} "
        f"applied={result['applied']} replayed={result['replayed']}"
    )
    append_admin_audit(g.user["username"] if g.user else None, detail)
    if result["replayed"]:
        flash("同源登记已存在（幂等，未改写）")
    else:
        flash(f"来源登记成功（{kind}）")
    return redirect(url_for("gene_procurement.source_list"))


# ---------------------------------------------------------------------------
# 普通入库（绑定来源行）
# ---------------------------------------------------------------------------


@bp.route("/procurement/inbound", methods=["GET"])
@require_permission("stock.purchase_receive")
def inbound_form():
    master = get_master_db()
    sources = list_inbound_sources(master, warehouse_code=_warehouse_code(), limit=200)
    return render_template(
        "gene_inbound_post.html",
        sources=sources,
        items=_warehouse_items(),
    )


@bp.route("/procurement/inbound", methods=["POST"])
@require_permission("stock.purchase_receive")
def inbound_submit():
    master = get_master_db()
    if g.user and g.user["is_admin"]:
        # 超管旁路仍允许合成验收；真实 Gene 为非管理员。
        pass
    try:
        result = receive_purchase_for_web(
            master,
            warehouse_code=_warehouse_code(),
            item_id=request.form.get("item_id"),
            quantity=float(request.form.get("quantity") or 0),
            doc_no=request.form.get("doc_no"),
            line_no=request.form.get("line_no"),
            batch_code=request.form.get("batch_code"),
            actor_id=_actor_id(),
            reason=request.form.get("reason") or "gene-web-inbound",
            factor=float(request.form.get("factor") or 1),
            base_dir=config.BASE_DIR,
            db_dir=config.DB_DIR,
        )
    except (ValidationError, WriteError, ForbiddenError) as exc:
        code = getattr(exc, "code", None) or str(exc)
        flash(f"入库失败：{code}")
        return redirect(url_for("gene_procurement.inbound_form"))
    except Exception as exc:  # noqa: BLE001 — surface unexpected for ops
        flash(f"入库失败：{exc}")
        return redirect(url_for("gene_procurement.inbound_form"))

    if result.get("replayed"):
        flash(
            f"重复提交：返回原入库 #{result.get('id')}，库存未再增加"
        )
    else:
        flash(
            f"入库成功：单 #{result.get('id')} 数量 {result.get('quantity')} "
            f"（{result.get('doc_no')}/{result.get('line_no')}）"
        )
    return redirect(url_for("gene_procurement.inbound_form"))
