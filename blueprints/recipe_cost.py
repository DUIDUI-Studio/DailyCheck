"""Recipe cost: ice-cream recipes + serving recipes with cost/margin."""
from __future__ import annotations

import csv
import io
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from blueprints._helpers import now, parse_qty
from blueprints.auth import audit
from db import get_master_db, get_warehouse_db
from permissions import has_permission, require_login, require_permission, require_platform_admin

bp = Blueprint("recipe_cost", __name__)


# ---------------------------------------------------------------------------
# CSV export helpers
# ---------------------------------------------------------------------------

def _csv_response(rows: list[dict], filename: str) -> Response:
    """Build a CSV response with a UTF-8 BOM so Excel opens Chinese correctly.

    `rows` is an iterable of dicts; column order = first row's key order.
    Use `csv.DictWriter` so missing keys yield empty cells (vs KeyError).
    """
    if not rows:
        # Header-only file when there's no data — still gives a valid download.
        body = ""
        keys: list[str] = []
    else:
        keys = list(rows[0].keys())
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=keys, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        body = buf.getvalue()

    # BOM + content. Filename wrapped in quotes for clients that don't
    # RFC 5987 encode (Excel on Windows reads the plain filename).
    return Response(
        "\ufeff" + body,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"; '
                                   f"filename*=UTF-8''{filename}",
            "Cache-Control": "no-store",
        },
    )


def _stamp() -> str:
    """Filename-safe timestamp, e.g. '20260903-001530'."""
    return datetime.now().strftime("%Y%m%d-%H%M%S")


@bp.before_request
def _require_rd():
    """Recipe-cost module is RD-only; storefronts don't need it (their inventory
    lives in their own DB, not in recipes). Platform admins bypass for testing."""
    from flask import abort

    from permissions import WAREHOUSE_EXEMPT
    if request.endpoint in WAREHOUSE_EXEMPT or request.endpoint is None:
        return None
    if g.user is not None and g.user["is_admin"]:
        return None
    wh = g.get("warehouse")
    if wh is None:
        return None  # require_login redirects to picker
    if wh["warehouse_type"] != "rd":
        flash("配方功能仅在研发中心可用")
        abort(403)
        return None
    return None


@bp.route("/recipe-cost/")
@require_login
def landing():
    """入口：跳到全品牌成本总览（F1 驾驶舱优先）。"""
    endpoint = "recipe_cost.overview" if _view_recipe_cost() else "recipe_cost.ic_recipes_list"
    return redirect(url_for(endpoint))


def _view_recipe_cost():
    return has_permission("report.cost.view")


def _cost_snapshot(db, kind, rid, *, approved=True):
    from blueprints.publish_recipe_pure import snapshot_recipe

    if approved and g.get("warehouse"):
        version = get_master_db().execute(
            "SELECT status, snapshot_json FROM recipe_versions "
            "WHERE recipe_type=? AND recipe_id=? AND source_warehouse_code=? "
            "ORDER BY version DESC LIMIT 1", (kind, rid, g.warehouse["code"]),
        ).fetchone()
        if version and version["status"] in ("approved", "published"):
            frozen = json.loads(version["snapshot_json"])
            if "cost_freeze" in frozen:
                return frozen
    return snapshot_recipe(db, kind, rid)


def _overview_cost_rows(db, kind):
    from blueprints.recipe_cost_pure import overview_rows, traced_recipe_cost

    db.execute("BEGIN")

    def calculate(db, recipe_type, rid):
        return traced_recipe_cost(_cost_snapshot(db, recipe_type, rid))

    return overview_rows(db, kind_filter=kind, calculate=calculate)


# ---------------------------------------------------------------------------
# 全品牌成本总览 (F1)
# ---------------------------------------------------------------------------

@bp.route("/recipe-cost/overview", methods=["GET"])
@require_permission("report.cost.view")
def overview():
    """全品牌产品成本总览：ic_recipes + recipes 统一表格。

    Query: kind=all|ic_recipe|recipe, sort=白名单列, dir=asc|desc
    """
    from blueprints.recipe_cost_pure import sort_overview_rows

    db = get_warehouse_db()
    kind = request.args.get("kind", "all")
    if kind not in ("all", "ic_recipe", "recipe"):
        kind = "all"
    sort = request.args.get("sort", "name")
    desc = request.args.get("dir", "desc") != "asc"

    rows = sort_overview_rows(_overview_cost_rows(db, kind), sort, desc)
    summary = {
        "total": len(rows),
        "ic_count": sum(1 for r in rows if r["kind"] == "ic_recipe"),
        "recipe_count": sum(1 for r in rows if r["kind"] == "recipe"),
        "unpriced": sum(1 for r in rows if not r["priced"]),
        "neg_profit": sum(1 for r in rows if r["profit"] is not None and r["profit"] < 0),
    }
    return render_template(
        "recipe_cost/overview.html",
        rows=rows,
        summary=summary,
        kind=kind,
        sort=sort,
        dir="desc" if desc else "asc",
    )


@bp.route("/recipe-cost/overview/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def overview_export_csv():
    """总览 CSV：与页面同一数据源（overview_rows），支持 kind/sort/dir。"""
    from blueprints.recipe_cost_pure import sort_overview_rows

    db = get_warehouse_db()
    kind = request.args.get("kind", "all")
    if kind not in ("all", "ic_recipe", "recipe"):
        kind = "all"
    sort = request.args.get("sort", "name")
    desc = request.args.get("dir", "desc") != "asc"
    rows = sort_overview_rows(_overview_cost_rows(db, kind), sort, desc)

    kind_label = {"ic_recipe": "冰激凌配方", "recipe": "出品配方"}
    out = [{
        "类型": kind_label[r["kind"]],
        "名称": r["name"],
        "出品量(g)": r["output_qty"],
        "采购成本": r["cost_purchase"],
        "销售成本": r["cost_selling"],
        "售价": round(r["sale_price"], 2),
        "采购毛利率%": (
            round(r["margin_purchase"] * 100, 2)
            if r["margin_purchase"] is not None else ""
        ),
        "供货毛利率%": (
            round(r["margin_supply"] * 100, 2)
            if r["margin_supply"] is not None else ""
        ),
        "供货利润": r["profit"],
        "可用出成(g)": r["usable_yield_g"],
        "采购已知小计": r["known_subtotal_purchase"],
        "供货已知小计": r["known_subtotal_supply"],
        "采购元/kg": r["unit_cost_per_kg_purchase"],
        "供货元/kg": r["unit_cost_per_kg_supply"],
        "缺项": ", ".join(r["missing"]),
        "冻结时间": r["frozen_at"],
    } for r in rows]
    return _csv_response(out, f"recipe_overview_{_stamp()}.csv")


# ---------------------------------------------------------------------------
# 冰激凌配方 (ic_recipes)
# ---------------------------------------------------------------------------

def _load_items_for_bom() -> list:
    """Return items for the BOM item picker."""
    db = get_warehouse_db()
    return db.execute(
        """SELECT i.id, i.name, i.unit, i.gram_per_unit, i.aux_rate, i.aux_unit,
                  i.unit_cost, i.selling_price, c.name AS category_name
           FROM items i JOIN categories c ON c.id = i.category_id
           ORDER BY c.name, i.name"""
    ).fetchall()


def _build_ic_card_lines(db, lines):
    """把 ic_recipe_cost 返回的纯成本行补全为卡片展示行（带品项名 + 单位）。

    pure 函数的 lines 只有 item_id / 用量 / 成本，没有可读名称；这里一次性
    JOIN items+categories 取名称与单位标签（克 / 库存单位），避免逐行查询。
    """
    meta = {}
    for r in db.execute(
        "SELECT i.id, i.name AS item_name, i.unit AS item_unit, "
        "i.gram_per_unit, c.name AS category_name "
        "FROM items i JOIN categories c ON c.id = i.category_id"
    ).fetchall():
        gpu = float(r["gram_per_unit"] or 0)
        meta[r["id"]] = {
            "name": f"{r['category_name']} / {r['item_name']}",
            "unit": "克" if gpu > 0 else (r["item_unit"] or ""),
        }
    out = []
    for ln in lines:
        m = meta.get(ln["item_id"], {"name": f"原料#{ln['item_id']}", "unit": ""})
        out.append({
            "name": m["name"],
            "qty": float(ln["qty_per_unit"]),
            "unit": m["unit"],
            "cost_purchase": float(ln["cost_purchase"]),
            "cost_selling": float(ln["cost_selling"]),
        })
    return out


def _build_recipe_card_lines(db, lines):
    """把 recipe_cost 返回的 lines（含 item / ic_recipe 两种类型）补全为卡片展示行。"""
    # 品项元数据
    item_meta = {}
    for r in db.execute(
        "SELECT i.id, i.name AS item_name, i.unit AS item_unit, "
        "i.gram_per_unit, c.name AS category_name "
        "FROM items i JOIN categories c ON c.id = i.category_id"
    ).fetchall():
        gpu = float(r["gram_per_unit"] or 0)
        item_meta[r["id"]] = {
            "name": f"{r['category_name']} / {r['item_name']}",
            "unit": "克" if gpu > 0 else (r["item_unit"] or ""),
        }
    # 冰激凌配方元数据
    ic_meta = {}
    for r in db.execute("SELECT id, name FROM ic_recipes").fetchall():
        ic_meta[r["id"]] = r["name"]
    out = []
    for ln in lines:
        if ln.get("line_type") == "ic_recipe":
            name = ic_meta.get(ln.get("ic_recipe_id"), f"冰激凌配方#{ln.get('ic_recipe_id')}")
            out.append({
                "name": name,
                "qty": float(ln.get("qty_per_unit", 0)),
                # D1：ic_recipe 引用行 qty 语义 = 克（与成本计算口径一致）
                "unit": "克",
                "cost_purchase": float(ln["cost_purchase"]),
                "cost_selling": float(ln["cost_selling"]),
            })
        else:
            m = item_meta.get(ln.get("item_id"), {"name": f"原料#{ln.get('item_id')}", "unit": ""})
            out.append({
                "name": m["name"],
                "qty": float(ln.get("qty_per_unit", 0)),
                "unit": m["unit"],
                "cost_purchase": float(ln["cost_purchase"]),
                "cost_selling": float(ln["cost_selling"]),
            })
    return out


def _limited_recipe_list(db, kind, rows):
    from blueprints.publish_recipe_pure import snapshot_recipe

    cards = []
    for row in rows:
        snapshot = snapshot_recipe(db, kind, row["id"])
        lines = [{
            "name": line.get("ic_recipe_name") or line["item_name"],
            "qty": line["qty_per_unit"], "unit": "克",
        } for line in snapshot["lines"]]
        cards.append({
            "id": row["id"], "name": row["name"], "output_unit": row["output_unit"],
            "output_qty": row["output_qty"], "item_count": len(lines), "lines": lines,
        })
    table = "ic_recipes" if kind == "ic_recipe" else "recipes"
    return render_template(f"recipe_cost/{table}.html", **{table: cards}, view_cost=False)


@bp.route("/recipe-cost/ic-recipes", methods=["GET"])
@require_login
def ic_recipes_list():
    db = get_warehouse_db()
    from blueprints.recipe_cost_pure import ic_recipe_cost
    rows = db.execute(
        "SELECT id, name, output_unit, output_qty, sale_price, created_at "
        "FROM ic_recipes ORDER BY id DESC"
    ).fetchall()
    if not _view_recipe_cost():
        return _limited_recipe_list(db, "ic_recipe", rows)
    enriched = []
    for r in rows:
        c = ic_recipe_cost(db, int(r["id"]))
        sale_price = float(r["sale_price"] or 0)
        cp = float(c["cost_purchase"])
        cs = float(c["cost_selling"])
        # 三套口径（与编辑页 footer 对齐）：
        #   采购毛利 = 售价 − 采购成本；销售毛利 = 售价 − 销售小计；利润 = 销售小计 − 采购成本
        margin_purchase_amt = round(sale_price - cp, 2)
        margin_selling_amt = round(sale_price - cs, 2)
        profit = round(cs - cp, 2)
        enriched.append({
            **dict(r),
            "cost_purchase": cp,
            "cost_selling": cs,
            "margin_purchase": c["margin_purchase"],
            "margin_selling": c.get("margin_selling"),
            "margin_purchase_amt": margin_purchase_amt,
            "margin_selling_amt": margin_selling_amt,
            "margin_selling_pct": (
                round((sale_price - cs) / sale_price, 4) if sale_price > 0 else None
            ),
            "profit": profit,
            "item_count": len(c["lines"]),
            "lines": _build_ic_card_lines(db, c["lines"]),
        })
    return render_template(
        "recipe_cost/ic_recipes.html",
        ic_recipes=enriched,
        view_cost=True,
    )


@bp.route("/recipe-cost/ic-recipes/new", methods=["GET", "POST"])
@require_platform_admin
def ic_recipe_new():
    if request.method == "POST":
        return _save_ic_recipe(None)
    return render_template(
        "recipe_cost/ic_recipe_edit.html",
        recipe=None,
        bom_rows=[],
        items=_load_items_for_bom(),
    )


@bp.route("/recipe-cost/ic-recipes/<int:ic_recipe_id>/edit", methods=["GET", "POST"])
@require_platform_admin
def ic_recipe_edit(ic_recipe_id: int):
    if request.method == "POST":
        return _save_ic_recipe(ic_recipe_id)
    db = get_warehouse_db()
    db.execute("BEGIN")
    recipe = db.execute(
        "SELECT * FROM ic_recipes WHERE id = ?", (ic_recipe_id,)
    ).fetchone()
    if recipe is None:
        flash("冰激凌配方不存在")
        return redirect(url_for("recipe_cost.ic_recipes_list"))
    bom_rows = db.execute(
        """SELECT ri.*, i.name AS item_name, i.unit AS item_unit,
                  i.gram_per_unit, i.aux_rate, i.aux_unit,
                  i.unit_cost, i.selling_price
           FROM ic_recipe_items ri JOIN items i ON i.id = ri.item_id
           WHERE ri.ic_recipe_id = ? ORDER BY ri.id""",
        (ic_recipe_id,),
    ).fetchall()
    return render_template(
        "recipe_cost/ic_recipe_edit.html",
        recipe=recipe,
        edit_token=_edit_token(db, "ic_recipe", ic_recipe_id),
        bom_rows=bom_rows,
        items=_load_items_for_bom(),
    )


@bp.route("/recipe-cost/ic-recipes/<int:ic_recipe_id>/delete", methods=["POST"])
@require_platform_admin
def ic_recipe_delete(ic_recipe_id: int):
    db = get_warehouse_db()
    used = db.execute(
        "SELECT COUNT(*) AS c FROM recipe_items "
        "WHERE source_type='ic_recipe' AND ic_recipe_id=?",
        (ic_recipe_id,),
    ).fetchone()["c"]
    if used > 0:
        flash(f"该冰激凌配方被 {used} 个出品配方引用，无法删除")
        return redirect(url_for("recipe_cost.ic_recipes_list"))
    db.execute("DELETE FROM ic_recipes WHERE id = ?", (ic_recipe_id,))
    db.commit()
    audit("recipe_cost.ic_recipe.delete", "ic_recipe", ic_recipe_id)
    flash("冰激凌配方已删除")
    return redirect(url_for("recipe_cost.ic_recipes_list"))


@bp.route(
    "/recipe-cost/ic-recipes/<int:ic_recipe_id>/bom/<int:bom_id>/delete",
    methods=["POST"],
)
@require_platform_admin
def ic_recipe_bom_row_delete(ic_recipe_id: int, bom_id: int):
    """删除冰激凌配方中的一行原料（行内按钮，点击即落库）。

    与「保存配方」分开：表单只负责新增/改用量，删除有独立入口。
    好处是每行的删除意图自带 bom_id，不存在按索引配对错位的可能
    （旧实现用 `bom_delete[]` checkbox，未勾选就不提交 → 索引整体错位，
    勾第 3 行会删掉第 1 行，静默改坏配方用量）。
    """
    db = get_warehouse_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        """SELECT ri.id, ri.item_id, i.name AS item_name
           FROM ic_recipe_items ri LEFT JOIN items i ON i.id = ri.item_id
           WHERE ri.id = ? AND ri.ic_recipe_id = ?""",
        (bom_id, ic_recipe_id),
    ).fetchone()
    if row is None:
        # 借 A 配方的 URL 删 B 配方的行 —— 不允许。
        flash("该配方行不存在或不属于此冰激凌配方", "error")
        return redirect(url_for("recipe_cost.ic_recipe_edit", ic_recipe_id=ic_recipe_id))

    db.execute("DELETE FROM ic_recipe_items WHERE id = ?", (bom_id,))
    _refresh_output_qty(db, "ic_recipe", ic_recipe_id)
    _upsert_recipe_draft("ic_recipe", ic_recipe_id, user_id=g.user["id"])
    db.commit()
    audit("recipe_cost.ic_recipe_bom.delete", "ic_recipe", ic_recipe_id, {
        "bom_id": bom_id, "item_id": int(row["item_id"]),
        "item_name": row["item_name"],
    })
    flash(f"已删除原料「{row['item_name']}」")
    return redirect(url_for("recipe_cost.ic_recipe_edit", ic_recipe_id=ic_recipe_id))


def _save_ic_recipe(ic_recipe_id: int | None):
    """Create or update an ic_recipe + its BOM rows.

    Form fields: name / note / output_unit / output_qty / sale_price /
                 bom_row_id[] / bom_item_id[] / bom_qty[]

    删除原料行不在本表单里 —— 那是独立路由（ic_recipe_bom_row_delete），
    删除意图自带 bom_id。原实现用 `bom_delete[]` 与 `bom_row_id[]` 平行数组
    按索引配对，而 checkbox 未勾选就不提交 → 数组长度必然短于行数 →
    索引整体错位（勾第 3 行却删掉第 1 行，静默改坏配方用量）。

    `output_qty` is auto-computed as Σ(bom.qty_per_unit) of surviving rows
    (grams in RD world). The user-supplied value is overwritten.
    """
    name = request.form.get("name", "").strip()
    note = request.form.get("note", "").strip()
    output_unit = "g"  # hard-coded: 冰激凌配方 always grams
    sale_price = float(request.form.get("sale_price", "0") or 0)

    if not name:
        flash("配方名称为必填", "error")
        if ic_recipe_id:
            return redirect(url_for("recipe_cost.ic_recipe_edit", ic_recipe_id=ic_recipe_id))
        return redirect(url_for("recipe_cost.ic_recipe_new"))
    if sale_price < 0:
        flash("售价不能为负", "error")

    db = get_warehouse_db()
    db.execute("BEGIN IMMEDIATE")
    if ic_recipe_id is not None:
        _check_edit_token(db, "ic_recipe", ic_recipe_id)
    created = False
    if ic_recipe_id is None:
        try:
            # Insert with placeholder output_qty=0; we'll update after BOM.
            # 不在这里 commit —— 配方行与 BOM 行必须同生共死（Issue #47）：
            # 早先配方先 commit、BOM 后失败 → 留下半保存的空配方。
            db.execute(
                """INSERT INTO ic_recipes
                   (name, note, output_unit, output_qty, sale_price,
                    created_at, updated_at)
                   VALUES (?, ?, ?, 0, ?, ?, ?)""",
                (name, note, output_unit, sale_price, now(), now()),
            )
            new_id = int(db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
            created = True
        except sqlite3.IntegrityError:
            db.rollback()
            flash("配方名称已存在", "error")
            return redirect(url_for("recipe_cost.ic_recipe_new"))
    else:
        # output_qty updated after BOM processing
        pass

    # Process BOM rows (works for both new + existing)
    bom_ids = request.form.getlist("bom_row_id")
    item_ids = request.form.getlist("bom_item_id")
    qtys = request.form.getlist("bom_qty")
    sp_adjs = request.form.getlist("bom_sp_adj")
    has_sp_adj = "bom_sp_adj" in request.form  # 仅当字段存在时才更新
    added = updated = 0
    target_id = ic_recipe_id if ic_recipe_id is not None else new_id
    item_price_updates = {}  # {int(item_id): float(sp_adj)} → 写回 items 表
    failed_row = None

    for i in range(len(bom_ids)):
        row_id = bom_ids[i].strip()
        item_id = item_ids[i].strip() if i < len(item_ids) else ""
        qty = parse_qty(qtys[i]) if i < len(qtys) else 0.0
        if not item_id or qty <= 0:
            continue
        # 收集需要更新到品项表的销售单价
        if has_sp_adj:
            sp_adj_raw = sp_adjs[i].strip() if i < len(sp_adjs) else ""
            sp_adj = parse_qty(sp_adj_raw) if sp_adj_raw else None
            if sp_adj is not None and sp_adj > 0:
                item_price_updates[int(item_id)] = sp_adj
        # ic_recipe_items 有 UNIQUE(ic_recipe_id, item_id)：两行指向同一原料
        # 会撞唯一约束。撞了就整批回滚（半保存的配方比不保存更难排查），
        # 并指明第几行重复 —— 不再让 IntegrityError 冒成 500。
        try:
            if row_id:
                cursor = db.execute(
                    "UPDATE ic_recipe_items SET item_id=?, qty_per_unit=? "
                    "WHERE id=? AND ic_recipe_id=?",
                    (int(item_id), qty, int(row_id), target_id),
                )
                if cursor.rowcount != 1 and not current_app.config.get("DRY_RUN"):
                    abort(409, "原料行不属于当前配方")
                updated += 1
            else:
                db.execute(
                    "INSERT INTO ic_recipe_items (ic_recipe_id, item_id, qty_per_unit)"
                    " VALUES (?, ?, ?)",
                    (target_id, int(item_id), qty),
                )
                added += 1
        except sqlite3.IntegrityError:
            failed_row = i + 1
            break

    if failed_row is not None:
        # 整批回滚：配方行与 BOM 行一起撤销，不留半保存。
        db.rollback()
        flash(
            f"保存失败：第 {failed_row} 行的原料与配方中其它行重复，本次修改已全部撤销",
            "error",
        )
        if created:
            return redirect(url_for("recipe_cost.ic_recipe_new"))
        return redirect(url_for("recipe_cost.ic_recipe_edit", ic_recipe_id=target_id))

    # 将调整后的原料销售单价持久化到品项表（items.selling_price）
    if item_price_updates:
        _ts = now()
        for iid, sp in item_price_updates.items():
            db.execute(
                "UPDATE items SET selling_price=?, selling_price_updated_at=?"
                " WHERE id=?",
                (sp, _ts, iid),
            )

    # output_qty is ALWAYS derived from the surviving BOM rows in DB
    # (grams in the RD world). This makes it non-editable-by-nature and also
    # prevents the metadata-only form submit from zeroing it out.
    _sum = db.execute(
        "SELECT COALESCE(SUM(qty_per_unit), 0) AS g "
        "FROM ic_recipe_items WHERE ic_recipe_id=?",
        (target_id,),
    ).fetchone()
    output_qty_final = round(float(_sum["g"]), 2)

    # Now update output_qty + sale_price + name/note for the recipe
    try:
        db.execute(
            """UPDATE ic_recipes SET name=?, note=?, output_unit=?,
               output_qty=?, sale_price=?, updated_at=? WHERE id=?""",
            (name, note, output_unit, output_qty_final, sale_price, _recipe_revision(), target_id),
        )
    except sqlite3.IntegrityError:
        # ic_recipes.name UNIQUE：改成已存在的名字 → 整批回滚，不再 500。
        db.rollback()
        flash("保存失败：配方名称已存在，本次修改已全部撤销", "error")
        if created:
            return redirect(url_for("recipe_cost.ic_recipe_new"))
        return redirect(url_for("recipe_cost.ic_recipe_edit", ic_recipe_id=target_id))

    _upsert_recipe_draft("ic_recipe", target_id, user_id=g.user["id"])
    db.commit()
    if created:
        audit("recipe_cost.ic_recipe.create", "ic_recipe", target_id, {"name": name})
    audit("recipe_cost.ic_recipe.update", "ic_recipe", target_id, {
        "added": added, "updated": updated,
        "output_qty": output_qty_final,
    })
    flash("冰激凌配方已保存")
    return redirect(url_for("recipe_cost.ic_recipe_edit", ic_recipe_id=target_id))


def _refresh_output_qty(db, kind, recipe_id):
    table = "ic_recipes" if kind == "ic_recipe" else "recipes"
    line_table = f"{kind}_items"
    id_column = f"{kind}_id"
    total = db.execute(
        f"SELECT COALESCE(SUM(qty_per_unit), 0) FROM {line_table} WHERE {id_column}=?",
        (recipe_id,),
    ).fetchone()[0]
    qty = round(total, 2)
    db.execute(f"UPDATE {table} SET output_qty=?, updated_at=? WHERE id=?",
               (qty, _recipe_revision(), recipe_id))
    return qty


def _recipe_revision():
    return datetime.now().isoformat(sep=" ", timespec="microseconds")


def _edit_token(db, recipe_type, recipe_id):
    from blueprints.publish_recipe_pure import draft_token, snapshot_recipe

    snapshot = snapshot_recipe(db, recipe_type, recipe_id)
    return draft_token(snapshot) if snapshot else None


def _check_edit_token(db, recipe_type, recipe_id):
    token = _edit_token(db, recipe_type, recipe_id)
    if token is None:
        abort(404)
    if token != request.form.get("edit_token"):
        abort(409, "配方已变更，请重新打开编辑页")


def _upsert_recipe_draft(recipe_type: str, recipe_id: int, user_id: int | None):
    from blueprints.publish_recipe_pure import snapshot_recipe, upsert_draft_version

    warehouse = g.get("warehouse")
    if warehouse is None or warehouse["warehouse_type"] != "rd":
        return
    source = get_warehouse_db()
    snapshot = snapshot_recipe(source, recipe_type, recipe_id)
    master = get_master_db()
    try:
        upsert_draft_version(master, recipe_type, recipe_id, warehouse["code"], snapshot, user_id)
        master.commit()
    except sqlite3.Error:
        master.rollback()
        source.rollback()
        current_app.logger.exception("Unable to save recipe draft")
        abort(503, "无法保存配方草稿，请重试")


# ---------------------------------------------------------------------------
# 出品配方 (recipes)
# ---------------------------------------------------------------------------

@bp.route("/recipe-cost/recipes", methods=["GET"])
@require_login
def recipes_list():
    db = get_warehouse_db()
    from blueprints.recipe_cost_pure import recipe_cost
    rows = db.execute(
        "SELECT id, name, output_unit, output_qty, sale_price, created_at "
        "FROM recipes ORDER BY id DESC"
    ).fetchall()
    if not _view_recipe_cost():
        return _limited_recipe_list(db, "recipe", rows)
    enriched = []
    for r in rows:
        c = recipe_cost(db, int(r["id"]))
        sale_price = float(r["sale_price"] or 0)
        cp = float(c["cost_purchase"])
        cs = float(c["cost_selling"])
        margin_purchase_amt = round(sale_price - cp, 2)
        margin_selling_amt = round(sale_price - cs, 2)
        profit = round(cs - cp, 2)
        enriched.append({
            **dict(r),
            "cost_purchase": cp,
            "cost_selling": cs,
            "margin_purchase": c["margin_purchase"],
            "margin_selling": c.get("margin_selling"),
            "margin_purchase_amt": margin_purchase_amt,
            "margin_selling_amt": margin_selling_amt,
            "margin_selling_pct": (
                round((sale_price - cs) / sale_price, 4) if sale_price > 0 else None
            ),
            "profit": profit,
            "item_count": len(c["lines"]),
            "lines": _build_recipe_card_lines(db, c["lines"]),
        })
    return render_template("recipe_cost/recipes.html", recipes=enriched, view_cost=True)


def _load_ic_recipes_for_picker() -> list:
    db = get_warehouse_db()
    from blueprints.recipe_cost_pure import ic_recipe_cost
    rows = db.execute(
        "SELECT id, name, sale_price, output_unit, output_qty FROM ic_recipes ORDER BY name"
    ).fetchall()
    enriched = []
    for r in rows:
        c = ic_recipe_cost(db, int(r["id"]))
        out_qty = float(r["output_qty"] or 1)
        enriched.append({
            **dict(r),
            "cost_purchase_per_unit": float(c["cost_purchase"]) / out_qty if out_qty > 0 else 0.0,
            "cost_selling_per_unit": float(c["cost_selling"]) / out_qty if out_qty > 0 else 0.0,
        })
    return enriched


@bp.route("/recipe-cost/recipes/new", methods=["GET", "POST"])
@require_platform_admin
def recipe_new():
    if request.method == "POST":
        return _save_recipe(None)
    return render_template(
        "recipe_cost/recipe_edit.html",
        recipe=None,
        bom_rows=[],
        items=_load_items_for_bom(),
        ic_recipes=_load_ic_recipes_for_picker(),
    )


@bp.route("/recipe-cost/recipes/<int:recipe_id>/edit", methods=["GET", "POST"])
@require_platform_admin
def recipe_edit(recipe_id: int):
    if request.method == "POST":
        return _save_recipe(recipe_id)
    db = get_warehouse_db()
    db.execute("BEGIN")
    recipe = db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if recipe is None:
        flash("出品配方不存在")
        return redirect(url_for("recipe_cost.recipes_list"))
    bom_rows = db.execute(
        """SELECT ri.*, i.name AS item_name, i.unit AS item_unit,
                  i.gram_per_unit, i.aux_rate, i.aux_unit,
                  i.unit_cost, i.selling_price,
                  ic.name AS ic_recipe_name
           FROM recipe_items ri
           LEFT JOIN items i ON i.id = ri.item_id
           LEFT JOIN ic_recipes ic ON ic.id = ri.ic_recipe_id
           WHERE ri.recipe_id = ? ORDER BY ri.id""",
        (recipe_id,),
    ).fetchall()
    return render_template(
        "recipe_cost/recipe_edit.html",
        recipe=recipe,
        edit_token=_edit_token(db, "recipe", recipe_id),
        bom_rows=bom_rows,
        items=_load_items_for_bom(),
        ic_recipes=_load_ic_recipes_for_picker(),
    )


@bp.route("/recipe-cost/recipes/<int:recipe_id>/delete", methods=["POST"])
@require_platform_admin
def recipe_delete(recipe_id: int):
    db = get_warehouse_db()
    db.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
    db.commit()
    audit("recipe_cost.recipe.delete", "recipe", recipe_id)
    flash("出品配方已删除")
    return redirect(url_for("recipe_cost.recipes_list"))


@bp.route(
    "/recipe-cost/recipes/<int:recipe_id>/bom/<int:bom_id>/delete",
    methods=["POST"],
)
@require_platform_admin
def recipe_bom_row_delete(recipe_id: int, bom_id: int):
    """删除出品配方中的一行原料（行内按钮，点击即落库）。

    与「保存配方」分开：表单只负责新增/改用量，删除有独立入口。
    好处是每行的删除意图自带 bom_id，不存在按索引配对错位的可能
    （旧实现用 `bom_delete[]` checkbox，未勾选就不提交 → 索引整体错位，
    勾第 3 行会删掉第 1 行，静默改坏配方用量）。
    """
    db = get_warehouse_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        """SELECT ri.id, ri.source_type, ri.item_id, ri.ic_recipe_id,
                  i.name AS item_name, ic.name AS ic_recipe_name
           FROM recipe_items ri
           LEFT JOIN items i ON i.id = ri.item_id
           LEFT JOIN ic_recipes ic ON ic.id = ri.ic_recipe_id
           WHERE ri.id = ? AND ri.recipe_id = ?""",
        (bom_id, recipe_id),
    ).fetchone()
    if row is None:
        # 借 A 配方的 URL 删 B 配方的行 —— 不允许。
        flash("该配方行不存在或不属于此出品配方", "error")
        return redirect(url_for("recipe_cost.recipe_edit", recipe_id=recipe_id))

    db.execute("DELETE FROM recipe_items WHERE id = ?", (bom_id,))
    _refresh_output_qty(db, "recipe", recipe_id)
    _upsert_recipe_draft("recipe", recipe_id, user_id=g.user["id"])
    db.commit()
    audit("recipe_cost.recipe_bom.delete", "recipe", recipe_id, {
        "bom_id": bom_id,
        "source_type": row["source_type"],
        "item_id": row["item_id"],
        "ic_recipe_id": row["ic_recipe_id"],
        "name": row["item_name"] or row["ic_recipe_name"],
    })
    flash(f"已删除原料「{row['item_name'] or row['ic_recipe_name']}」")
    return redirect(url_for("recipe_cost.recipe_edit", recipe_id=recipe_id))


def _save_recipe(recipe_id):
    """Create or update a serving recipe + its BOM rows.

    删除原料行不在本表单里 —— 那是独立路由（recipe_bom_row_delete），
    删除意图自带 bom_id。旧实现用 `bom_delete[]` 与 `bom_row_id[]` 平行数组
    按索引配对，而 checkbox 未勾选就不提交 → 数组长度必然短于行数 →
    索引整体错位（勾第 3 行却删掉第 1 行，静默改坏配方用量）。
    """
    name = request.form.get("name", "").strip()
    note = request.form.get("note", "").strip()
    output_unit = "g"  # RD world: output always grams
    sale_price = float(request.form.get("sale_price", "0") or 0)

    if not name:
        flash("配方名称为必填", "error")
        if recipe_id:
            return redirect(url_for("recipe_cost.recipe_edit", recipe_id=recipe_id))
        return redirect(url_for("recipe_cost.recipe_new"))
    if sale_price < 0:
        flash("售价不能为负", "error")

    db = get_warehouse_db()
    db.execute("BEGIN IMMEDIATE")
    if recipe_id is not None:
        _check_edit_token(db, "recipe", recipe_id)
    created = False
    if recipe_id is None:
        try:
            # 不在这里 commit —— 配方行与 BOM 行必须同生共死（Issue #47）：
            # 早先配方先 commit、BOM 后失败 → 留下半保存的空配方。
            db.execute(
                """INSERT INTO recipes
                   (name, note, output_unit, output_qty, sale_price,
                    sale_price_updated_at, created_at, updated_at)
                   VALUES (?, ?, ?, 0, ?, ?, ?, ?)""",
                (name, note, output_unit, sale_price, now(), now(), now()),
            )
            new_id = int(db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
            created = True
        except sqlite3.IntegrityError:
            db.rollback()
            flash("配方名称已存在", "error")
            return redirect(url_for("recipe_cost.recipe_new"))
    else:
        old = db.execute(
            "SELECT sale_price FROM recipes WHERE id=?", (recipe_id,)
        ).fetchone()
        old_sp = float(old["sale_price"] or 0) if old else 0
        sp_updated_at = now() if sale_price != old_sp else None
        try:
            db.execute(
                """UPDATE recipes SET name=?, note=?, output_unit=?,
                   sale_price=?, sale_price_updated_at=?,
                   updated_at=? WHERE id=?""",
                (name, note, output_unit, sale_price, sp_updated_at,
                 now(), recipe_id),
            )
        except sqlite3.IntegrityError:
            # recipes.name UNIQUE：改成已存在的名字 → 整批回滚，不再 500。
            db.rollback()
            flash("保存失败：配方名称已存在，本次修改已全部撤销", "error")
            return redirect(url_for("recipe_cost.recipe_edit", recipe_id=recipe_id))

    # BOM rows (多态)
    bom_ids = request.form.getlist("bom_row_id")
    source_types = request.form.getlist("bom_source_type")
    item_ids = request.form.getlist("bom_item_id")
    ic_ids = request.form.getlist("bom_ic_recipe_id")
    qtys = request.form.getlist("bom_qty")
    added = updated = 0
    target_id = recipe_id if recipe_id is not None else new_id
    failed_row = None
    seen_targets = {}  # ("item"|"ic_recipe", target_id) → 行号
    item_values = iter(item_ids)
    ic_values = iter(ic_ids)

    for i in range(len(bom_ids)):
        row_id = bom_ids[i].strip()
        st = source_types[i].strip() if i < len(source_types) else "item"
        item_id = (
            item_ids[i] if len(item_ids) == len(bom_ids)
            else next(item_values, "") if st == "item" else ""
        ).strip()
        ic_id = (
            ic_ids[i] if len(ic_ids) == len(bom_ids)
            else next(ic_values, "") if st == "ic_recipe" else ""
        ).strip()
        qty = parse_qty(qtys[i]) if i < len(qtys) else 0.0
        if qty <= 0:
            continue
        if st == "item":
            if not item_id:
                continue
            target = ("item", int(item_id))
        elif st == "ic_recipe":
            if not ic_id:
                continue
            target = ("ic_recipe", int(ic_id))
        else:
            continue
        # recipe_items 没有 UNIQUE 约束（多态：item_id / ic_recipe_id 二选一），
        # 所以重复原料要在这里判 —— 否则同一原料被静默记两行、用量与成本
        # 口径一起失真。撞了就整批回滚，并指明第几行重复。
        if target in seen_targets:
            failed_row = i + 1
            break
        seen_targets[target] = i + 1
        try:
            if row_id:
                if st == "item":
                    cursor = db.execute(
                        """UPDATE recipe_items SET source_type='item',
                           item_id=?, ic_recipe_id=NULL, qty_per_unit=?
                           WHERE id=? AND recipe_id=?""",
                        (int(item_id), qty, int(row_id), target_id),
                    )
                else:
                    cursor = db.execute(
                        """UPDATE recipe_items SET source_type='ic_recipe',
                           item_id=NULL, ic_recipe_id=?, qty_per_unit=?
                           WHERE id=? AND recipe_id=?""",
                        (int(ic_id), qty, int(row_id), target_id),
                    )
                if cursor.rowcount != 1 and not current_app.config.get("DRY_RUN"):
                    abort(409, "原料行不属于当前配方")
                updated += 1
            else:
                if st == "item":
                    db.execute(
                        """INSERT INTO recipe_items
                           (recipe_id, source_type, item_id, ic_recipe_id, qty_per_unit)
                           VALUES (?, 'item', ?, NULL, ?)""",
                        (target_id, int(item_id), qty),
                    )
                else:
                    db.execute(
                        """INSERT INTO recipe_items
                           (recipe_id, source_type, item_id, ic_recipe_id, qty_per_unit)
                           VALUES (?, 'ic_recipe', NULL, ?, ?)""",
                        (target_id, int(ic_id), qty),
                    )
                added += 1
        except sqlite3.IntegrityError:
            failed_row = i + 1
            break
        # For items: each qty is in grams (input form is grams per serving).
        # D1（2026-10-16）：ic_recipe 行的 qty 语义 = 克（与 item 行一致，
        # 与 recipe_cost_pure.recipe_cost 的成本折算口径对齐）。
        # 旧实现按「份」× ic.output_qty 累计，和成本层（按克）互相矛盾；
        # 出品配方的心智模型是「小杯 120g = 基料 100g + 酱 20g」，
        # 用户按克配料，因此统一为克。

    if failed_row is not None:
        # 整批回滚：配方行与 BOM 行一起撤销，不留半保存。
        db.rollback()
        flash(
            f"保存失败：第 {failed_row} 行的原料与配方中其它行重复，本次修改已全部撤销",
            "error",
        )
        if created:
            return redirect(url_for("recipe_cost.recipe_new"))
        return redirect(url_for("recipe_cost.recipe_edit", recipe_id=target_id))

    output_qty = _refresh_output_qty(db, "recipe", target_id)
    _upsert_recipe_draft("recipe", target_id, user_id=g.user["id"])
    db.commit()
    if created:
        audit("recipe_cost.recipe.create", "recipe", target_id, {"name": name})
    audit("recipe_cost.recipe.update", "recipe", target_id, {
        "added": added, "updated": updated,
        "output_qty": output_qty,
    })
    flash("出品配方已保存")
    return redirect(url_for("recipe_cost.recipe_edit", recipe_id=target_id))


@bp.route("/recipe-cost/items/<int:item_id>/update-selling-price", methods=["POST"])
@require_platform_admin
def update_selling_price(item_id: int):
    """滑块"保存为新价"按钮：POST 写回 items.selling_price。"""
    db = get_warehouse_db()
    new_sp_raw = request.form.get("selling_price", "0") or "0"
    try:
        new_sp = float(new_sp_raw)
    except ValueError:
        flash("销售单价格式错误")
        return redirect(request.referrer or url_for("core.land"))
    if new_sp < 0:
        flash("销售单价不能为负")
        return redirect(request.referrer or url_for("core.land"))

    old_row = db.execute(
        "SELECT selling_price FROM items WHERE id=?", (item_id,)
    ).fetchone()
    if old_row is None:
        flash("品项不存在")
        return redirect(request.referrer or url_for("core.land"))
    old_sp = float(old_row["selling_price"] or 0)

    db.execute(
        "UPDATE items SET selling_price=?, selling_price_updated_at=?, "
        "updated_at=? WHERE id=?",
        (new_sp, now(), now(), item_id),
    )
    db.commit()
    audit("recipe_cost.items.update_selling_price", "item", item_id, {
        "old": old_sp, "new": new_sp,
    })
    flash(f"已保存新售价 ¥{new_sp:.2f}")
    return redirect(request.referrer or url_for("core.land"))


@bp.route("/recipe-cost/api/cost/<kind>/<int:rid>", methods=["GET"])
@require_permission("report.cost.view")
def api_cost(kind: str, rid: int):
    """Trace current costs or an exact approved snapshot."""
    from decimal import Decimal

    from blueprints.publish_recipe_pure import RECIPE_TYPES
    from blueprints.recipe_cost_pure import traced_recipe_cost

    if kind not in RECIPE_TYPES:
        return {"error": "unknown_kind"}, 400
    if "version_id" in request.args:
        version_id = request.args.get("version_id", type=int)
        if version_id is None:
            return {"error": "invalid_version_id"}, 400
        version = _source_version(get_master_db(), kind, rid, version_id)
        snapshot = json.loads(version["snapshot_json"])
        if "cost_freeze" not in snapshot:
            return {"error": "version_not_frozen"}, 409
    else:
        db = get_warehouse_db()
        db.execute("BEGIN")
        snapshot = _cost_snapshot(db, kind, rid, approved=request.args.get("live") != "1")
    if snapshot is None:
        return {"error": "not_found"}, 404
    cost = traced_recipe_cost(snapshot)
    lines = [
        {key: (round(float(value), 4) if isinstance(value, Decimal) else value)
         for key, value in line.items()}
        for line in cost.pop("lines")
    ]
    return {
        **{key: (round(float(value), 4) if isinstance(value, Decimal) else value)
           for key, value in cost.items()},
        "cost_purchase": round(float(cost["cost_purchase"]), 2)
        if cost["cost_purchase"] is not None else None,
        "cost_selling": round(float(cost["cost_selling"]), 2)
        if cost["cost_selling"] is not None else None,
        "lines": lines,
    }


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

@bp.route("/recipe-cost/ic-recipes/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def ic_recipes_export_csv():
    """Flat list of every ic_recipe with computed cost / margin columns."""
    db = get_warehouse_db()
    from blueprints.recipe_cost_pure import ic_recipe_cost
    rows = db.execute(
        "SELECT id, name, output_unit, output_qty, sale_price, "
        "       created_at, updated_at "
        "FROM ic_recipes ORDER BY id"
    ).fetchall()
    out = []
    for r in rows:
        c = ic_recipe_cost(db, int(r["id"]))
        cp = float(c["cost_purchase"])
        cs = float(c["cost_selling"])
        sp = float(r["sale_price"] or 0)
        out.append({
            "id": r["id"],
            "name": r["name"],
            "output_qty": float(r["output_qty"] or 0),
            "output_unit": r["output_unit"],
            "sale_price": sp,
            "cost_purchase": cp,
            "cost_selling": cs,
            "margin_purchase_pct": (
                round((sp - cp) / sp * 100, 2) if sp > 0 else None
            ),
            "margin_selling_pct": (
                round((cs - cp) / cs * 100, 2) if cs > 0 else None
            ),
            "profit": round(cs - cp, 2),
            "item_count": len(c["lines"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        })
    return _csv_response(out, f"ic_recipes_{_stamp()}.csv")


@bp.route("/recipe-cost/recipes/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def recipes_export_csv():
    """Flat list of every serving recipe (出品配方) with computed columns."""
    db = get_warehouse_db()
    from blueprints.recipe_cost_pure import recipe_cost
    rows = db.execute(
        "SELECT id, name, output_unit, output_qty, sale_price, "
        "       created_at, updated_at "
        "FROM recipes ORDER BY id"
    ).fetchall()
    out = []
    for r in rows:
        c = recipe_cost(db, int(r["id"]))
        cp = float(c["cost_purchase"])
        cs = float(c["cost_selling"])
        sp = float(r["sale_price"] or 0)
        out.append({
            "id": r["id"],
            "name": r["name"],
            "output_qty": float(r["output_qty"] or 0),
            "output_unit": r["output_unit"],
            "sale_price": sp,
            "cost_purchase": cp,
            "cost_selling": cs,
            "margin_purchase_pct": (
                round((sp - cp) / sp * 100, 2) if sp > 0 else None
            ),
            "margin_selling_pct": (
                round((cs - cp) / cs * 100, 2) if cs > 0 else None
            ),
            "profit": round(cs - cp, 2),
            "item_count": len(c["lines"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        })
    return _csv_response(out, f"recipes_{_stamp()}.csv")


@bp.route("/recipe-cost/ic-recipes/<int:ic_recipe_id>/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def ic_recipe_bom_export_csv(ic_recipe_id: int):
    """BOM rows (one per ingredient line) for a single ic_recipe."""
    db = get_warehouse_db()
    recipe = db.execute(
        "SELECT id, name, output_unit, output_qty, sale_price "
        "FROM ic_recipes WHERE id=?", (ic_recipe_id,),
    ).fetchone()
    if recipe is None:
        flash("冰激凌配方不存在")
        return redirect(url_for("recipe_cost.ic_recipes_list"))
    rows = db.execute(
        """SELECT ri.item_id, ri.qty_per_unit,
                  i.name AS item_name, c.name AS category_name,
                  i.unit, i.gram_per_unit, i.unit_cost, i.selling_price
           FROM ic_recipe_items ri
           JOIN items i ON i.id = ri.item_id
           JOIN categories c ON c.id = i.category_id
           WHERE ri.ic_recipe_id = ?
           ORDER BY ri.id""",
        (ic_recipe_id,),
    ).fetchall()
    out = []
    for r in rows:
        gpu = float(r["gram_per_unit"] or 0)
        unit_label = "克" if gpu > 0 else (r["unit"] or "")
        qty = float(r["qty_per_unit"])
        if gpu > 0:
            qty_stock = round(qty / gpu, 4)
        else:
            qty_stock = qty
        unit_cost = float(r["unit_cost"] or 0)
        selling = float(r["selling_price"] or 0)
        out.append({
            "recipe_id": recipe["id"],
            "recipe_name": recipe["name"],
            "line_no": len(out) + 1,
            "category": r["category_name"],
            "item_id": r["item_id"],
            "item_name": r["item_name"],
            "qty_per_unit": qty,
            "unit": unit_label,
            "qty_stock_units": qty_stock,
            "unit_cost": unit_cost,
            "selling_price": selling,
            "cost_purchase": round(qty_stock * unit_cost, 4),
            "cost_selling": round(qty_stock * selling, 4),
        })
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in recipe["name"])
    return _csv_response(out, f"ic_recipe_{recipe['id']}_{safe_name}_{_stamp()}.csv")


@bp.route("/recipe-cost/recipes/<int:recipe_id>/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def recipe_bom_export_csv(recipe_id: int):
    """BOM rows for a single recipe (出品配方), polymorphic (item or ic_recipe)."""
    db = get_warehouse_db()
    recipe = db.execute(
        "SELECT id, name, output_unit, output_qty, sale_price "
        "FROM recipes WHERE id=?", (recipe_id,),
    ).fetchone()
    if recipe is None:
        flash("出品配方不存在")
        return redirect(url_for("recipe_cost.recipes_list"))
    rows = db.execute(
        """SELECT ri.id AS line_id, ri.source_type, ri.qty_per_unit,
                  ri.item_id, ri.ic_recipe_id,
                  i.name AS item_name, i.unit AS item_unit,
                  i.gram_per_unit, i.unit_cost, i.selling_price,
                  c.name AS category_name,
                  ic.name AS ic_recipe_name, ic.output_qty AS ic_output_qty
           FROM recipe_items ri
           LEFT JOIN items i ON i.id = ri.item_id
           LEFT JOIN categories c ON c.id = i.category_id
           LEFT JOIN ic_recipes ic ON ic.id = ri.ic_recipe_id
           WHERE ri.recipe_id = ?
           ORDER BY ri.id""",
        (recipe_id,),
    ).fetchall()
    out = []
    for r in rows:
        qty = float(r["qty_per_unit"])
        if r["source_type"] == "item":
            gpu = float(r["gram_per_unit"] or 0)
            unit_label = "克" if gpu > 0 else (r["item_unit"] or "")
            qty_stock = round(qty / gpu, 4) if gpu > 0 else qty
            unit_cost = float(r["unit_cost"] or 0)
            selling = float(r["selling_price"] or 0)
            out.append({
                "recipe_id": recipe["id"],
                "recipe_name": recipe["name"],
                "line_no": len(out) + 1,
                "source_type": "item",
                "ingredient": f"{r['category_name']} / {r['item_name']}",
                "qty_per_unit": qty,
                "unit": unit_label,
                "qty_stock_units": qty_stock,
                "unit_cost": unit_cost,
                "selling_price": selling,
                "cost_purchase": round(qty_stock * unit_cost, 4),
                "cost_selling": round(qty_stock * selling, 4),
            })
        elif r["source_type"] == "ic_recipe":
            # D1：ic_recipe 行 qty 语义 = 克。qty_stock_units 即克数本身；
            # 成本 = 每克成本 × 克数（与 recipe_cost_pure 口径一致）。
            from blueprints.recipe_cost_pure import ic_recipe_cost
            ic_cost = ic_recipe_cost(db, int(r["ic_recipe_id"]))
            ic_grams = float(r["ic_output_qty"] or 0)
            if ic_cost and ic_grams > 0:
                per_unit_cp = float(ic_cost["cost_purchase"]) / ic_grams
                per_unit_cs = float(ic_cost["cost_selling"]) / ic_grams
            else:
                per_unit_cp = per_unit_cs = 0.0
            out.append({
                "recipe_id": recipe["id"],
                "recipe_name": recipe["name"],
                "line_no": len(out) + 1,
                "source_type": "ic_recipe",
                "ingredient": r["ic_recipe_name"],
                "qty_per_unit": qty,
                "unit": "克",
                "qty_stock_units": round(qty, 4),
                "unit_cost": round(per_unit_cp, 4),
                "selling_price": round(per_unit_cs, 4),
                "cost_purchase": round(per_unit_cp * qty, 4),
                "cost_selling": round(per_unit_cs * qty, 4),
            })
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in recipe["name"])
    return _csv_response(out, f"recipe_{recipe['id']}_{safe_name}_{_stamp()}.csv")


# ---------------------------------------------------------------------------
# Publish recipes to storefronts (cross-warehouse)
# ---------------------------------------------------------------------------

def _resolve_target_item_id(target_conn, line: dict) -> int:
    """P0-4 —— 在目标仓定位 BOM 行对应的 items.id。

    身份键优先级与 apply_item_to_warehouse 一致：canonical_id 优先，
    sku 兜底（门店行可能是别名/旧 sku）。
    """
    canonical_id = line.get("canonical_id")
    if canonical_id:
        row = target_conn.execute(
            "SELECT id FROM items WHERE canonical_id = ?", (int(canonical_id),)
        ).fetchone()
        if row is not None:
            return int(row["id"])
    row = target_conn.execute(
        "SELECT id FROM items WHERE sku = ?", (line["sku"],)
    ).fetchone()
    if row is None:
        raise ValueError(
            f"BOM 品项 {line['sku']}（{line.get('item_name') or ''}）"
            f"在目标仓未能定位"
        )
    return int(row["id"])


def _ensure_ic_recipe_in_target(tc, ic_snap: dict) -> int:
    """D2：确保目标仓存在被引用的冰激凌配方，返回目标仓 ic_recipe id。

    匹配键 = name（ic_recipes.name UNIQUE）。已存在 → 复用（门店价格/
    BOM 自治，不覆盖）；不存在 → 用快照递归重建（先 ensure items，
    再插 ic_recipe + BOM 行）。
    """
    from blueprints.publish_recipe_pure import apply_item_to_warehouse

    head = ic_snap["head"]
    name = head["name"]
    row = tc.execute(
        "SELECT id FROM ic_recipes WHERE name = ?", (name,)
    ).fetchone()
    if row is not None:
        return int(row["id"])

    ts = now()
    # 1. 确保 BOM 品项存在（与出品配方发布同一套身份键规则）。
    sku_to_id: dict[str, int] = {}
    for ln in ic_snap["lines"]:
        snap_item = {
            "sku": ln["sku"],
            "name": ln["item_name"],
            "category_name": ln["category_name"],
            "unit": ln["item_unit"],
            "gram_per_unit": ln["gram_per_unit"],
            "unit_cost": ln["unit_cost"] or 0,
            "selling_price": ln["selling_price"] or 0,
            "aux_unit": None,
            "aux_rate": 0,
            "safety_stock": 0,
            "canonical_id": ln.get("canonical_id"),
        }
        apply_item_to_warehouse(tc, snap_item, action="keep")
        sku_to_id[ln["sku"]] = _resolve_target_item_id(tc, ln)

    # 2. 建 ic_recipe 头 + BOM 行。
    tc.execute(
        """INSERT INTO ic_recipes
           (name, note, output_unit, output_qty, sale_price,
            created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (name, head.get("note") or "",
         head.get("output_unit") or "g",
         float(head.get("output_qty") or 0),
         float(head.get("sale_price") or 0), ts, ts),
    )
    new_id = int(tc.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
    for ln in ic_snap["lines"]:
        tc.execute(
            "INSERT INTO ic_recipe_items (ic_recipe_id, item_id, qty_per_unit)"
            " VALUES (?, ?, ?)",
            (new_id, sku_to_id[ln["sku"]], float(ln["qty_per_unit"])),
        )
    return new_id


def _store_db_path(master_conn, target_code):
    from blueprints.publish_recipe_pure import (
        _resolve_warehouse_db_path,
        validate_publish_targets,
    )

    validate_publish_targets(master_conn, [target_code])
    return Path(_resolve_warehouse_db_path(master_conn, target_code))


def _apply_recipe_snapshot_to_warehouse(master_conn, target_code: str, snapshot: dict) -> None:
    """Apply the recipe, BOM and source-version receipt in one store transaction."""
    path = _store_db_path(master_conn, target_code)
    if not path.is_file():
        raise ValueError("门店数据库不可用")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        _write_store_recipe(conn, snapshot)


def _write_store_recipe(conn, snapshot, *, restore=None, current=None):
    from blueprints.publish_recipe_pure import (
        apply_item_to_warehouse,
        store_recipe_digest,
        store_recipe_state,
    )

    publication = snapshot.get("publication")
    recipe_type = snapshot["recipe_type"]
    source_recipe_id = snapshot["recipe_id"]
    if publication and current is None:
        current = store_recipe_state(conn, publication["source"], recipe_type, source_recipe_id)
        if current and current["target_recipe_id"] is not None and (
            store_recipe_digest(conn, recipe_type, current["target_recipe_id"]) != current["digest"]
        ):
            raise ValueError("门店配方已在本地变更，请先核对")
        if current and current["version_id"] == publication["version_id"]:
            # Recover a committed store write when the master transaction did not finish.
            return
        if current and current["highest_version"] >= publication["version"]:
            raise ValueError("目标门店已处理同版或更新版本")
    if restore is not None:
        snapshot = restore

    recipe_type = snapshot["recipe_type"]
    head = snapshot["head"]
    lines = snapshot["lines"]

    table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
    bom_table = "ic_recipe_items" if recipe_type == "ic_recipe" else "recipe_items"
    bom_id_col = "ic_recipe_id" if recipe_type == "ic_recipe" else "recipe_id"

    ts = now()

    # Ensure items exist first so the BOM can reference them.
    # P0-4（docs/2026-10-09-item-master-unify-plan.md §3）：配方发布
    # 只负责「确保品项在本仓存在」，不再覆盖门店已存在行的任何字段
    # （action="keep"）—— 名称/单位/克重属于主数据，价格属于本仓，
    # 两者都不该由一次配方发布改写。
    # Skip polymorphic ic_recipe lines — they reference another ic_recipe,
    # not an item, so there's nothing to insert into the items table.
    sku_to_new_id: dict[str, int] = {}
    for ln in lines:
        if recipe_type == "recipe" and ln.get("source_type") == "ic_recipe":
            continue
        snap_item = {
            "sku": ln["sku"],
            "name": ln["item_name"],
            "category_name": ln["category_name"],
            "unit": ln["item_unit"],
            "gram_per_unit": ln["gram_per_unit"],
            "unit_cost": ln["unit_cost"] or 0,
            "selling_price": ln["selling_price"] or 0,
            "aux_unit": None,
            "aux_rate": 0,
            "safety_stock": 0,
            # P0-4：把主数据身份带过去，目标仓按 canonical_id 优先匹配，
            # 避免同物因 sku 不同而在门店重复建行（通道身份键统一）。
            "canonical_id": ln.get("canonical_id"),
        }
        apply_item_to_warehouse(conn, snap_item, action="keep")
        sku_to_new_id[ln["sku"]] = _resolve_target_item_id(conn, ln)

    fields = (
        head["name"], head["note"] or "", head["output_unit"] or "g",
        float(head["output_qty"] or 0), float(head["sale_price"] or 0), ts,
    )
    new_recipe_id = current["target_recipe_id"] if current else None
    if new_recipe_id is None:
        new_recipe_id = conn.execute(
            f"""INSERT INTO {table}
                (name, note, output_unit, output_qty, sale_price, updated_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""", (*fields, ts),
        ).lastrowid
    else:
        updated = conn.execute(
            f"""UPDATE {table} SET name=?, note=?, output_unit=?, output_qty=?,
                sale_price=?, updated_at=? WHERE id=?""", (*fields, new_recipe_id),
        )
        if updated.rowcount != 1:
            raise ValueError("已登记的门店配方不存在")
        conn.execute(f"DELETE FROM {bom_table} WHERE {bom_id_col}=?", (new_recipe_id,))

    # BOM lines.
    for ln in lines:
        if recipe_type == "ic_recipe":
            conn.execute(
                f"""INSERT INTO {bom_table} ({bom_id_col}, item_id, qty_per_unit)
                   VALUES (?, ?, ?)""",
                (new_recipe_id, sku_to_new_id[ln["sku"]],
                 float(ln["qty_per_unit"])),
            )
        else:
            # polymorphic recipe — respect the source's source_type
            st = ln.get("source_type") or "item"
            if st == "ic_recipe":
                # D2：递归确保目标仓存在被引用的冰激凌配方，
                # 然后写入引用行（旧实现直接 skip，门店配方缺基料行）。
                ic_id = ln.get("ic_recipe_id")
                ref_snap = (
                    snapshot.get("referenced_ic_snapshots") or {}
                ).get(str(int(ic_id)))
                if ref_snap is None:
                    # 旧 draft 快照没有挂 referenced_ic_snapshots：
                    # 目标仓若有同名配方仍可复用，否则明确失败。
                    by_name = conn.execute(
                        "SELECT id FROM ic_recipes WHERE name = ?",
                        (ln.get("ic_recipe_name") or "",),
                    ).fetchone()
                    if by_name is None:
                        raise ValueError(
                            f"被引用冰激凌配方「{ln.get('ic_recipe_name') or ic_id}」"
                            f"缺少快照且目标仓不存在同名配方；"
                            f"请在研发中心重新保存该出品配方后再发布"
                        )
                    target_ic_id = int(by_name["id"])
                else:
                    target_ic_id = _ensure_ic_recipe_in_target(conn, ref_snap)
                conn.execute(
                    f"""INSERT INTO {bom_table} ({bom_id_col}, source_type,
                       item_id, ic_recipe_id, qty_per_unit)
                       VALUES (?, 'ic_recipe', NULL, ?, ?)""",
                    (new_recipe_id, target_ic_id,
                     float(ln["qty_per_unit"])),
                )
                continue
            conn.execute(
                f"""INSERT INTO {bom_table} ({bom_id_col}, source_type,
                   item_id, ic_recipe_id, qty_per_unit)
                   VALUES (?, 'item', ?, NULL, ?)""",
                (new_recipe_id, sku_to_new_id[ln["sku"]],
                 float(ln["qty_per_unit"])),
            )
    if publication and restore is None:
        _record_store_recipe(conn, snapshot, {
            **publication,
            "target_recipe_id": new_recipe_id,
            "previous_receipt_id": current["receipt_id"] if current else None,
            "highest_version": publication["version"],
            "digest": store_recipe_digest(conn, recipe_type, new_recipe_id),
        })


def _record_store_recipe(conn, snapshot, state):
    conn.execute(
        """INSERT INTO audit_log (action, target_type, target_id, detail, created_at)
           VALUES ('recipe_cost.store_apply', ?, ?, ?, ?)""",
        (snapshot["recipe_type"], snapshot["recipe_id"], json.dumps(state), now()),
    )


def _revoke_store_recipe(master_conn, target_code, snapshot):
    from blueprints.publish_recipe_pure import get_version, store_recipe_digest, store_recipe_state

    publication = snapshot["publication"]
    version_id = publication["version_id"]
    recipe_type, recipe_id = snapshot["recipe_type"], snapshot["recipe_id"]
    path = _store_db_path(master_conn, target_code)
    if not path.is_file():
        raise ValueError("门店数据库不可用")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        current = store_recipe_state(conn, publication["source"], recipe_type, recipe_id)
        if current and current.get("revoked_version_id") == version_id:
            return
        if not current or current["version_id"] != version_id:
            raise ValueError("门店当前应用版本已变更或缺少应用凭据")
        if store_recipe_digest(conn, recipe_type, current["target_recipe_id"]) != current["digest"]:
            raise ValueError("门店配方已在本地变更，请先核对")
        previous_id = current["previous_receipt_id"]
        previous = (
            store_recipe_state(conn, publication["source"], recipe_type, recipe_id,
                               receipt_id=previous_id) if previous_id else None
        )
        if previous_id and previous is None:
            raise ValueError("无法读取原门店应用凭据")
        if previous and previous["version_id"] is not None:
            version = get_version(master_conn, previous["version_id"])
            if version is None:
                raise ValueError("无法读取门店原有版本快照")
            _write_store_recipe(conn, snapshot, restore=json.loads(version["snapshot_json"]),
                                current=current)
            target_id = current["target_recipe_id"]
            restored = {**previous, "target_recipe_id": target_id,
                        "digest": store_recipe_digest(conn, recipe_type, target_id)}
            restored.pop("receipt_id")
        else:
            table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
            target_id = current["target_recipe_id"]
            if recipe_type == "ic_recipe" and conn.execute(
                "SELECT 1 FROM recipe_items WHERE source_type='ic_recipe' AND ic_recipe_id=?",
                (target_id,),
            ).fetchone():
                raise ValueError("门店出品仍引用该基料，无法撤回")
            conn.execute(f"DELETE FROM {table} WHERE id=?", (target_id,))
            restored = {"source": publication["source"], "target_recipe_id": None,
                        "version_id": None, "version": None, "previous_receipt_id": None}
        _record_store_recipe(conn, snapshot, {
            **restored, "highest_version": current["highest_version"],
            "revoked_version_id": version_id,
        })


def _rd_source():
    warehouse = g.get("warehouse")
    if warehouse is None or warehouse["warehouse_type"] != "rd":
        abort(403)
    return warehouse["code"]


def _source_version(master, recipe_type, recipe_id, version_id):
    from blueprints.publish_recipe_pure import get_version

    source = _rd_source()
    version = get_version(master, version_id)
    if version is None or (
        version["recipe_type"], version["recipe_id"], version["source_warehouse_code"]
    ) != (recipe_type, recipe_id, source):
        abort(404)
    return version


def _history_url(recipe_type, recipe_id):
    return url_for("recipe_cost.recipe_versions_history", recipe_type=recipe_type, recipe_id=recipe_id)


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/draft", methods=["POST"])
@require_platform_admin
def recipe_capture_draft(recipe_type, recipe_id):
    """Capture a preexisting RD recipe whose history has no draft."""
    from blueprints.publish_recipe_pure import RECIPE_TYPES, list_versions, snapshot_recipe

    source = _rd_source()
    if recipe_type not in RECIPE_TYPES:
        abort(404)
    rd = get_warehouse_db()
    rd.execute("BEGIN IMMEDIATE")
    if snapshot_recipe(rd, recipe_type, recipe_id) is None:
        abort(404)
    if list_versions(get_master_db(), recipe_type, recipe_id, source):
        abort(409, "已有历史版本，请在配方编辑页保存草稿")
    _upsert_recipe_draft(recipe_type, recipe_id, user_id=g.user["id"])
    rd.commit()
    return redirect(_history_url(recipe_type, recipe_id))


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/approve", methods=["POST"])
@require_platform_admin
def recipe_approve(recipe_type, recipe_id, version_id):
    from blueprints.publish_recipe_pure import approve_version, snapshot_recipe

    master = get_master_db()
    _source_version(master, recipe_type, recipe_id, version_id)
    try:
        usable = request.form.get("usable_yield_g", "").strip()
        yield_g = float(usable) if usable else None
        if yield_g is not None and (not math.isfinite(yield_g) or yield_g < 0):
            return {"error": "可用出成必须是非负克数"}, 400
    except ValueError:
        return {"error": "可用出成必须是非负克数"}, 400
    rd = get_warehouse_db()
    rd.execute("BEGIN IMMEDIATE")
    snapshot = snapshot_recipe(rd, recipe_type, recipe_id)
    if snapshot is None:
        abort(404)
    try:
        approve_version(
            master, version_id, expected_token=request.form.get("draft_token", ""),
            snapshot=snapshot, user_id=g.user["id"], usable_yield_g=yield_g,
        )
        master.commit()
    except ValueError as exc:
        master.rollback()
        return {"error": str(exc)}, 409
    rd.commit()
    audit("recipe_cost.recipe_approve", recipe_type, recipe_id, {"version_id": version_id})
    flash("已批准并冻结成本")
    return redirect(_history_url(recipe_type, recipe_id))


def _store_readback(master, code, source, recipe_type, recipe_id):
    from blueprints.publish_recipe_pure import read_store_recipe

    try:
        return read_store_recipe(master, code, source, recipe_type, recipe_id)
    except (OSError, sqlite3.Error):
        return {"warehouse_code": code, "status": "unavailable"}


def _preview_bom(snapshot):
    return [
        (line.get("source_type"), line["item_id"], line.get("ic_recipe_id"), line["qty_per_unit"])
        for line in snapshot["lines"]
    ], {key: _preview_bom(ref) for key, ref in snapshot["referenced_ic_snapshots"].items()}


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/preview", methods=["GET"])
@require_platform_admin
def recipe_publish_preview(recipe_type, recipe_id, version_id):
    from blueprints.publish_recipe_pure import get_version, validate_publish_targets

    master = get_master_db()
    version = _source_version(master, recipe_type, recipe_id, version_id)
    if version["status"] != "approved":
        return {"error": "只有已批准的版本可发布"}, 409
    try:
        codes = validate_publish_targets(master, request.args.getlist("warehouse_codes"))
    except ValueError as exc:
        return {"error": str(exc)}, 400
    snapshot = json.loads(version["snapshot_json"])
    targets = []
    for code in codes:
        state = _store_readback(master, code, _rd_source(), recipe_type, recipe_id)
        previous = get_version(master, state["version_id"]) if state.get("version_id") else None
        before = json.loads(previous["snapshot_json"]) if previous else None
        targets.append({
            **state,
            "previous_name": before["head"]["name"] if before else None,
            "previous_line_count": len(before["lines"]) if before else None,
            "bom_changed": _preview_bom(before) != _preview_bom(snapshot) if before else None,
        })
    return render_template(
        "recipe_cost/publish_preview.html", recipe_type=recipe_type, recipe_id=recipe_id,
        version=version, name=snapshot["head"]["name"], line_count=len(snapshot["lines"]),
        targets=targets,
    )


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/store-versions", methods=["GET"])
@require_platform_admin
def recipe_store_versions(recipe_type, recipe_id):
    from blueprints.publish_recipe_pure import RECIPE_TYPES, validate_publish_targets

    source = _rd_source()
    if recipe_type not in RECIPE_TYPES:
        abort(404)
    master = get_master_db()
    try:
        codes = validate_publish_targets(master, request.args.getlist("warehouse_codes"))
    except ValueError as exc:
        return {"error": str(exc)}, 400
    return {
        "stores": [_store_readback(master, code, source, recipe_type, recipe_id) for code in codes],
        "business_adoption": "unverified",
    }


def _handle_recipe_publish(recipe_type: str, recipe_id: int):
    from blueprints.notifications_pure import emit_event
    from blueprints.publish_recipe_pure import publish_version

    if g.get("warehouse") is None:
        flash("请先选择一个仓库")
        return redirect(url_for("auth.warehouse_picker"))
    _rd_source()
    version_id = request.form.get("version_id", type=int)
    if version_id is None:
        return {"error": "请选择已批准的版本"}, 409

    if current_app.config.get("DRY_RUN"):
        return {"error": "预览环境不写入门店配方"}, 409
    master = get_master_db()
    _source_version(master, recipe_type, recipe_id, version_id)
    summary = request.form.get("summary", "").strip() or None
    codes = request.form.getlist("warehouse_codes")
    try:
        result = publish_version(
            master, version_id, codes, g.user["id"], summary, _apply_recipe_snapshot_to_warehouse,
        )
        master.commit()
    except ValueError as exc:
        master.rollback()
        return {"error": str(exc)}, 409

    audit("recipe_cost.recipe_publish", recipe_type, recipe_id, {
        "event_id": result["event_id"], "status": result["status"], "targets": codes,
    })
    successes = sum(row["status"] == "success" for row in result["per_warehouse"])
    if successes:
        try:
            user_ids = [row["id"] for row in master.execute("SELECT id FROM users WHERE is_admin=1")]
            emit_event(
                master, "recipe_published", summary or f"配方 V{version_id} 写入 {successes} 家门店",
                target_url=_history_url(recipe_type, recipe_id), user_ids=user_ids,
            )
            master.commit()
        except Exception as exc:  # noqa: BLE001 — notification failure cannot undo a publish
            master.rollback()
            audit("recipe_cost.recipe_publish.notify_failed", recipe_type, recipe_id,
                  {"error": str(exc)})
    flash(f"发布完成：{successes}/{len(result['per_warehouse'])} 家门店写入成功")
    return redirect(_history_url(recipe_type, recipe_id))


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/events/<int:event_id>/<action>", methods=["POST"])
@require_platform_admin
def recipe_publish_event_action(recipe_type, recipe_id, event_id, action):
    from blueprints.publish_recipe_pure import (
        get_publish_event,
        retry_failed_publish,
        revoke_publish,
    )

    if current_app.config.get("DRY_RUN"):
        return {"error": "预览环境不写入门店配方"}, 409
    master = get_master_db()
    event = get_publish_event(master, event_id)
    if event is None or action not in ("retry", "revoke"):
        abort(404)
    _source_version(master, recipe_type, recipe_id, event["recipe_version_id"])
    try:
        if action == "retry":
            result = retry_failed_publish(master, event_id, _apply_recipe_snapshot_to_warehouse)
        else:
            result = revoke_publish(master, event_id, _revoke_store_recipe)
        master.commit()
    except ValueError as exc:
        master.rollback()
        return {"error": str(exc)}, 409
    audit(f"recipe_cost.recipe_publish.{action}", recipe_type, recipe_id, {
        "event_id": event_id, "status": result["status"],
    })
    return redirect(_history_url(recipe_type, recipe_id))


@bp.route("/recipe-cost/ic-recipes/<int:ic_recipe_id>/publish", methods=["POST"])
@require_platform_admin
def ic_recipe_publish(ic_recipe_id: int):
    return _handle_recipe_publish("ic_recipe", ic_recipe_id)


# ---------------------------------------------------------------------------
# F2: 门店存量配方导入（products/product_bom → RD ic_recipes）
# ---------------------------------------------------------------------------

def _open_source_warehouse(master_conn, code: str):
    """打开源门店 db（只读用途），返回 conn 或 None。"""
    import sqlite3 as _sq

    from blueprints.publish_recipe_pure import _resolve_warehouse_db_path
    path = _resolve_warehouse_db_path(master_conn, code)
    if path is None or not Path(path).exists():
        return None
    conn = _sq.connect(path)
    conn.row_factory = _sq.Row
    return conn


@bp.route("/recipe-cost/import", methods=["GET"])
@require_platform_admin
def import_index():
    """第一步：选择源门店。列出各 storefront 仓的产品数与冲突概况。"""
    import sqlite3 as _sq
    from contextlib import closing

    from blueprints.recipe_import_pure import list_source_warehouses, scan_source_products
    from config import MASTER_DB

    rd_db = get_warehouse_db()
    warehouses = []
    with closing(_sq.connect(MASTER_DB)) as master_conn:
        master_conn.row_factory = _sq.Row
        for w in list_source_warehouses(master_conn):
            entry = {**w, "product_count": 0, "importable": 0,
                     "conflicts": 0, "error": None}
            src = _open_source_warehouse(master_conn, w["code"])
            if src is None:
                entry["error"] = "门店数据库不可用"
                warehouses.append(entry)
                continue
            try:
                prods = scan_source_products(src, rd_db)
                entry["product_count"] = len(prods)
                entry["importable"] = sum(1 for p in prods if p["importable"])
                entry["conflicts"] = sum(1 for p in prods if p["conflict"])
            except Exception as exc:  # noqa: BLE001 — 单仓不可达不阻断整页
                entry["error"] = str(exc)
            finally:
                src.close()
            warehouses.append(entry)
    return render_template("recipe_cost/import.html", warehouses=warehouses)


@bp.route("/recipe-cost/import/preview", methods=["GET"])
@require_platform_admin
def import_preview():
    """第二步：预览某门店全部产品的匹配情况。"""
    import sqlite3 as _sq
    from contextlib import closing

    from blueprints.recipe_import_pure import scan_source_products
    from config import MASTER_DB

    code = request.args.get("warehouse", "").strip()
    if not code:
        flash("请先选择源门店")
        return redirect(url_for("recipe_cost.import_index"))

    rd_db = get_warehouse_db()
    with closing(_sq.connect(MASTER_DB)) as master_conn:
        master_conn.row_factory = _sq.Row
        src = _open_source_warehouse(master_conn, code)
    if src is None:
        flash(f"门店 {code} 数据库不可用")
        return redirect(url_for("recipe_cost.import_index"))
    try:
        products = scan_source_products(src, rd_db)
    finally:
        src.close()
    return render_template(
        "recipe_cost/import_preview.html",
        warehouse_code=code,
        products=products,
    )


@bp.route("/recipe-cost/import", methods=["POST"])
@require_platform_admin
def import_execute():
    """第三步：勾选导入。事务性写入 RD ic_recipes + 草稿版本 + audit。"""
    import sqlite3 as _sq
    from contextlib import closing

    from blueprints.recipe_import_pure import import_products, scan_source_products
    from config import MASTER_DB

    code = request.form.get("warehouse", "").strip()
    conflict_mode = request.form.get("conflict_mode", "skip")
    if conflict_mode not in ("skip", "overwrite"):
        conflict_mode = "skip"
    selected = {int(x) for x in request.form.getlist("product_ids") if x.strip().isdigit()}
    if not code or not selected:
        flash("请选择源门店并至少勾选一个产品")
        return redirect(url_for("recipe_cost.import_index"))

    rd_db = get_warehouse_db()
    with closing(_sq.connect(MASTER_DB)) as master_conn:
        master_conn.row_factory = _sq.Row
        src = _open_source_warehouse(master_conn, code)
    if src is None:
        flash(f"门店 {code} 数据库不可用")
        return redirect(url_for("recipe_cost.import_index"))

    try:
        all_products = scan_source_products(src, rd_db)
    finally:
        src.close()
    picked = [p for p in all_products if p["product_id"] in selected]
    if not picked:
        flash("勾选的产品在源门店不存在")
        return redirect(url_for("recipe_cost.import_preview", warehouse=code))

    result = import_products(
        target_conn=rd_db,
        products=picked,
        conflict_mode=conflict_mode,
        source_warehouse_code=code,
    )

    # 每个导入成功的 ic_recipe 建草稿版本（进入发布链路）
    user_id = g.user["id"] if g.user else None
    for _pid, new_recipe_id, _name in result["imported"]:
        _upsert_recipe_draft("ic_recipe", new_recipe_id, user_id=user_id)

    audit("recipe_cost.import", "warehouse", None, {
        "source": code,
        "conflict_mode": conflict_mode,
        "imported": [
            {"product_id": pid, "ic_recipe_id": rid, "name": n}
            for pid, rid, n in result["imported"]
        ],
        "skipped_count": len(result["skipped"]),
        "rejected_count": len(result["rejected"]),
    })

    n_imp = len(result["imported"])
    n_skip = len(result["skipped"])
    n_rej = len(result["rejected"])
    flash(f"导入完成：成功 {n_imp} / 跳过 {n_skip} / 拒绝 {n_rej}")
    for pid, name, reason in result["rejected"][:5]:
        flash(f"拒绝 #{pid} {name}：{reason}")
    if n_imp:
        return redirect(url_for("recipe_cost.overview"))
    return redirect(url_for("recipe_cost.import_preview", warehouse=code))


@bp.route("/recipe-cost/recipes/<int:recipe_id>/publish", methods=["POST"])
@require_platform_admin
def recipe_publish(recipe_id: int):
    return _handle_recipe_publish("recipe", recipe_id)


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/versions", methods=["GET"])
@require_login
def recipe_versions_history(recipe_type: str, recipe_id: int):
    """Show version history + publish events for a recipe."""
    import sqlite3 as _sq
    from contextlib import closing

    from blueprints.publish_recipe_pure import (
        draft_token,
        get_event_warehouses,
        list_publish_events_for_recipe,
        list_versions,
    )
    from config import MASTER_DB

    if recipe_type not in ("ic_recipe", "recipe"):
        abort(404)

    # Resolve human-readable source name from current warehouse db.
    wh_db = get_warehouse_db()
    table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
    head = wh_db.execute(
        f"SELECT id, name FROM {table} WHERE id = ?", (recipe_id,)
    ).fetchone()
    if head is None:
        flash("配方不存在")
        return redirect(url_for(
            "recipe_cost.ic_recipes_list" if recipe_type == "ic_recipe"
            else "recipe_cost.recipes_list"
        ))

    with closing(_sq.connect(MASTER_DB)) as master_conn:
        master_conn.row_factory = _sq.Row
        versions = list_versions(master_conn, recipe_type, recipe_id, g.warehouse["code"])
        events = list_publish_events_for_recipe(
            master_conn, recipe_type, recipe_id, g.warehouse["code"]
        )
        for version in versions:
            snapshot = json.loads(version.pop("snapshot_json"))
            version["frozen"] = "cost_freeze" in snapshot
            if version["status"] == "draft" and g.user["is_admin"]:
                version["draft_token"] = draft_token(snapshot)

        # Attach per-event warehouse rows.
        for ev in events:
            if g.user["is_admin"]:
                ev["warehouses"] = get_event_warehouses(master_conn, int(ev["id"]))

    return render_template(
        "recipe_cost/recipe_versions.html",
        recipe_type=recipe_type,
        recipe=head,
        versions=versions,
        events=events,
        available_warehouses=_list_storefront_warehouses() if g.user["is_admin"] else [],
        view_cost=_view_recipe_cost(),
    )


def _list_storefront_warehouses() -> list[dict]:
    """All storefront warehouses (excludes rd_*) — for the publish UI picker."""
    import sqlite3 as _sq
    from contextlib import closing

    from config import MASTER_DB
    with closing(_sq.connect(MASTER_DB)) as master_conn:
        master_conn.row_factory = _sq.Row
        rows = master_conn.execute(
            "SELECT code, name FROM warehouses "
            "WHERE warehouse_type = 'storefront' ORDER BY code"
        ).fetchall()
    return [dict(r) for r in rows]
