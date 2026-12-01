"""平台管理员：采购到货来源（external_mirror）受控登记。"""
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
from blueprints.inbound_source_pure import (
    InboundSourceError,
    list_external_mirrors,
    register_external_mirror,
)
from db import get_master_db
from mcp_server.service.inbound_source_verify import SourceVerifyError, verify_inbound_source_line
from permissions import require_platform_admin
from warehouse_paths import resolve_warehouse_path

bp = Blueprint("inbound_sources", __name__)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _actor_id() -> int:
    return int(g.user["id"])


def _actor_name() -> str | None:
    return g.user["username"] if g.user else None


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


@bp.route("/admin/inbound-sources", methods=["GET"])
@require_platform_admin
def index():
    master = get_master_db()
    warehouses = master.execute(
        "SELECT code, name FROM warehouses ORDER BY code"
    ).fetchall()
    rows = list_external_mirrors(master, limit=200)
    return render_template(
        "inbound_sources.html",
        rows=rows,
        warehouses=warehouses,
    )


@bp.route("/admin/inbound-sources/register", methods=["POST"])
@require_platform_admin
def register():
    master = get_master_db()
    doc_no = request.form.get("doc_no")
    line_no = request.form.get("line_no")
    warehouse_code = request.form.get("warehouse_code")
    item_id_raw = request.form.get("item_id")
    expected_qty = request.form.get("expected_qty")
    note = request.form.get("note")
    correct = request.form.get("correct") == "1"
    correction_reason = request.form.get("correction_reason")
    skip_verify = request.form.get("skip_verify") == "1"

    try:
        item_id = int(item_id_raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        flash("品项 ID 无效")
        return redirect(url_for("inbound_sources.index"))

    source_qty = request.form.get("source_qty")
    source_unit = request.form.get("source_unit")
    source_ref = request.form.get("source_ref")

    try:
        if not skip_verify:
            verified = verify_inbound_source_line(
                doc_no=str(doc_no or "").strip(),
                line_no=str(line_no or "").strip(),
                warehouse_code=str(warehouse_code or "").strip(),
                item_id=item_id,
                item_sku=_item_sku(str(warehouse_code or "").strip(), item_id),
            )
            source_qty = verified.get("source_qty") if source_qty in (None, "") else source_qty
            source_unit = verified.get("source_unit") if not source_unit else source_unit
            source_ref = verified.get("source_ref") if not source_ref else source_ref
            if expected_qty in (None, "") and verified.get("source_qty") is not None:
                # 默认：外部数量按 1:1 记为基位上限；换算由到货 factor 处理。
                expected_qty = verified["source_qty"]
        result = register_external_mirror(
            master,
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
            correct=correct,
            correction_reason=correction_reason,
        )
        master.commit()
    except SourceVerifyError as exc:
        flash(f"来源核实失败：{exc.code}")
        return redirect(url_for("inbound_sources.index"))
    except InboundSourceError as exc:
        flash(f"登记失败：{exc.code}")
        return redirect(url_for("inbound_sources.index"))

    detail = (
        f"inbound_source.register doc={result['row']['doc_no']} line={result['row']['line_no']} "
        f"wh={result['row']['warehouse_code']} item={result['row']['item_id']} "
        f"applied={result['applied']} replayed={result['replayed']} corrected={result['corrected']} "
        f"skip_verify={int(skip_verify)}"
    )
    if result.get("corrected"):
        detail += f" reason={result['row'].get('correction_reason')}"
    append_admin_audit(_actor_name(), detail)

    if result["replayed"]:
        flash("同源登记已存在（幂等，未改写）")
    elif result["corrected"]:
        flash("来源登记已更正（已写审计）")
    else:
        flash("来源登记成功")
    return redirect(url_for("inbound_sources.index"))
