"""平台管理员：按仓供应商登记 / 启停（带审计）。

Gene 建单只读本仓已启用供应商；禁止虚构默认供应商。
"""
from __future__ import annotations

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

from blueprints.audit_pure import append_admin_audit
from blueprints.purchase_order_pure import PurchaseOrderError
from blueprints.supplier_pure import list_suppliers, register_supplier, set_supplier_active
from db import get_master_db
from permissions import require_platform_admin

bp = Blueprint("admin_suppliers", __name__)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _actor_id() -> int:
    return int(g.user["id"])


def _tenant_id() -> int:
    return int(g.user["tenant_id"] if "tenant_id" in g.user.keys() else 1)


@bp.route("/admin/suppliers", methods=["GET"])
@require_platform_admin
def index():
    master = get_master_db()
    warehouses = master.execute(
        "SELECT code, name FROM warehouses ORDER BY code"
    ).fetchall()
    wh_filter = (request.args.get("warehouse_code") or "").strip() or None
    rows = list_suppliers(
        master,
        tenant_id=_tenant_id(),
        warehouse_code=wh_filter,
        active_only=False,
    )
    return render_template(
        "admin_suppliers.html",
        rows=rows,
        warehouses=warehouses,
        warehouse_filter=wh_filter or "",
    )


@bp.route("/admin/suppliers/register", methods=["POST"])
@require_platform_admin
def register():
    master = get_master_db()
    try:
        result = register_supplier(
            master,
            tenant_id=_tenant_id(),
            warehouse_code=request.form.get("warehouse_code"),
            code=request.form.get("code"),
            name=request.form.get("name"),
            source_ref=request.form.get("source_ref"),
            actor_id=_actor_id(),
            now=_now(),
        )
        master.commit()
    except PurchaseOrderError as exc:
        flash(f"登记失败：{exc.code}")
        return redirect(url_for("admin_suppliers.index"))
    row = result["row"]
    append_admin_audit(
        g.user["username"] if g.user else None,
        f"supplier.register wh={row['warehouse_code']} code={row['code']} "
        f"name={row['name']} source_ref={row['source_ref']} "
        f"id={row['id']} applied={result['applied']} replayed={result['replayed']}",
    )
    if result["replayed"]:
        flash("同源供应商已存在（幂等）")
    else:
        flash(f"已登记供应商 {row['code']} @ {row['warehouse_code']}")
    return redirect(url_for(
        "admin_suppliers.index", warehouse_code=row["warehouse_code"],
    ))


@bp.route("/admin/suppliers/<int:supplier_id>/set-active", methods=["POST"])
@require_platform_admin
def set_active(supplier_id: int):
    master = get_master_db()
    want_active = request.form.get("is_active") == "1"
    try:
        result = set_supplier_active(
            master,
            tenant_id=_tenant_id(),
            supplier_id=supplier_id,
            warehouse_code=request.form.get("warehouse_code"),
            is_active=want_active,
            actor_id=_actor_id(),
            now=_now(),
        )
        master.commit()
    except PurchaseOrderError as exc:
        flash(f"启停失败：{exc.code}")
        return redirect(url_for("admin_suppliers.index"))
    row = result["row"]
    append_admin_audit(
        g.user["username"] if g.user else None,
        f"supplier.set_active id={row['id']} wh={row['warehouse_code']} "
        f"active={row['is_active']} applied={result['applied']}",
    )
    flash(f"供应商 {row['code']} 已{'启用' if row['is_active'] else '停用'}")
    return redirect(url_for(
        "admin_suppliers.index", warehouse_code=row["warehouse_code"],
    ))
