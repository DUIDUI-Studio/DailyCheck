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

from blueprints import recipe_access
from blueprints._helpers import now, parse_qty
from blueprints.auth import audit
from db import get_master_db, get_warehouse_db
from permissions import (
    has_permission,
    require_login,
    require_permission,
    require_platform_admin,
)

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


# P1 store-facing surfaces (adoption ack / inspection file) must work under a
# storefront warehouse session; everything else stays RD-only.
_P1_STOREFRONT_OK = frozenset({
    "recipe_cost.recipe_store_adoptions",
    "recipe_cost.recipe_inspections",
    "recipe_cost.recipe_history_packet",
})


@bp.before_request
def _require_rd():
    """Recipe-cost module is RD-only; storefronts don't need it (their inventory
    lives in their own DB, not in recipes). Platform admins bypass for testing."""
    from flask import abort

    from permissions import WAREHOUSE_EXEMPT
    if request.endpoint in WAREHOUSE_EXEMPT or request.endpoint is None:
        return None
    if request.endpoint in _P1_STOREFRONT_OK:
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


def _versioned_cost_snapshot(version):
    return {
        **json.loads(version["snapshot_json"]),
        "cost_version": {"version_id": version["id"], "version": version["version"]},
    }


def _cost_snapshot(db, kind, rid, *, approved=True):
    from blueprints.publish_recipe_pure import draft_token, snapshot_recipe

    version = get_master_db().execute(
        "SELECT * FROM recipe_versions "
        "WHERE recipe_type=? AND recipe_id=? AND source_warehouse_code=? "
        "ORDER BY version DESC LIMIT 1", (kind, rid, g.warehouse["code"]),
    ).fetchone()
    saved = _versioned_cost_snapshot(version) if version else None
    if approved and saved and version["status"] in ("approved", "published") and saved.get("cost_freeze"):
        return saved
    live = snapshot_recipe(db, kind, rid)
    if live is not None:
        live["price_at"] = now()
        if saved and "head" in saved and version["status"] == "draft" and draft_token(live) == draft_token(saved):
            live["cost_version"] = saved["cost_version"]
    return live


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
        "版本ID": r["version_id"],
        "版本": r["version"],
        "取价时间": r["price_at"],
        "完整度": r["completeness"],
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


def _cost_card(db, kind, row, view_cost):
    from blueprints.publish_recipe_pure import snapshot_recipe
    from blueprints.recipe_cost_pure import traced_recipe_cost

    rid = row["id"]
    snapshot = _cost_snapshot(db, kind, rid) if view_cost else snapshot_recipe(db, kind, rid)
    cost = traced_recipe_cost(snapshot) if view_cost else {}
    head = snapshot["head"]
    lines = [
        {
            "name": line.get("ic_recipe_name") or line["item_name"],
            "qty": line["qty_per_unit"], "unit": "克",
            **{key: line[key] for key in ("cost_purchase", "cost_selling") if key in line},
        }
        for line in cost.get("lines", snapshot["lines"])
    ]
    return {**head, **cost, "item_count": len(lines), "lines": lines}


def _scoped_recipe_index(kind):
    from blueprints.publish_recipe_pure import list_versions

    master = get_master_db()
    scopes = recipe_access.current_scopes()
    ids = sorted({r["recipe_id"] for r in scopes if r["recipe_type"] == kind})
    rows = []
    for recipe_id in ids:
        versions = list_versions(master, kind, recipe_id, g.warehouse["code"])
        visible = next((row for row in versions if recipe_access.matching_scopes(
            scopes, kind, recipe_id, row["id"],
        )), None)
        if visible is None:
            continue
        snapshot = json.loads(visible["snapshot_json"])
        rows.append({
            "id": recipe_id, "name": snapshot.get("head", {}).get("name") or str(recipe_id),
            "can_edit": recipe_access.allows(scopes, "edit", kind, recipe_id),
        })
    return render_template("recipe_cost/scoped_recipes.html", recipe_type=kind, rows=rows, view_cost=False)


def _recipe_cards(kind, table):
    if recipe_access.uses_filtered_recipe_reads():
        return _scoped_recipe_index(kind)
    db = get_warehouse_db()
    db.execute("BEGIN")
    view_cost = _view_recipe_cost()
    rows = db.execute(f"SELECT id FROM {table} ORDER BY id DESC").fetchall()
    cards = [_cost_card(db, kind, row, view_cost) for row in rows]
    return render_template(
        f"recipe_cost/{table}.html", **{table: cards}, view_cost=view_cost,
        can_edit=has_permission("recipe.rd.edit"),
    )


@bp.route("/recipe-cost/ic-recipes", methods=["GET"])
@require_login
def ic_recipes_list():
    return _recipe_cards("ic_recipe", "ic_recipes")


def _draft_editor_template(kind):
    if g.user["is_admin"] and request.args.get("historical") == "1":
        return f"recipe_cost/{kind}_edit.html"
    return "recipe_cost/rd_draft_edit.html"


@bp.route("/recipe-cost/ic-recipes/new", methods=["GET", "POST"])
@require_permission("recipe.rd.edit")
def ic_recipe_new():
    if request.method == "POST":
        return _save_ic_recipe(None)
    return render_template(
        _draft_editor_template("ic_recipe"),
        recipe_type="ic_recipe", view_cost=_view_recipe_cost(),
        recipe=None,
        bom_rows=[],
        items=_load_items_for_bom(),
    )


@bp.route("/recipe-cost/ic-recipes/<int:ic_recipe_id>/edit", methods=["GET", "POST"])
@recipe_access.require_recipe_action("edit", fixed_type="ic_recipe", id_arg="ic_recipe_id")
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
        _draft_editor_template("ic_recipe"),
        recipe_type="ic_recipe", view_cost=_view_recipe_cost(),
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
@recipe_access.require_recipe_action("edit", fixed_type="ic_recipe", id_arg="ic_recipe_id")
def ic_recipe_bom_row_delete(ic_recipe_id: int, bom_id: int):
    """删除冰激凌配方中的一行原料（行内按钮，点击即落库）。

    与「保存配方」分开：表单只负责新增/改用量，删除有独立入口。
    好处是每行的删除意图自带 bom_id，不存在按索引配对错位的可能
    （旧实现用 `bom_delete[]` checkbox，未勾选就不提交 → 索引整体错位，
    勾第 3 行会删掉第 1 行，静默改坏配方用量）。
    """
    db = get_warehouse_db()
    db.execute("BEGIN IMMEDIATE")
    if not g.user["is_admin"]:
        _check_edit_token(db, "ic_recipe", ic_recipe_id)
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
    sale_price = float(request.form.get("sale_price", "0") or 0) if g.user["is_admin"] else 0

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
        if not g.user["is_admin"]:
            sale_price = db.execute("SELECT sale_price FROM ic_recipes WHERE id=?", (ic_recipe_id,)).fetchone()[0]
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
    if item_price_updates and not g.user["is_admin"]:
        abort(403)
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
    if snapshot is None:
        return None
    # The same warehouse-local recipe ID and BOM may exist in another RD warehouse.
    token = draft_token({**snapshot, "head": {**snapshot["head"], "source": g.warehouse["code"]}})
    if not has_permission("recipe.rd.edit"):
        return recipe_access.protected_token(token, "edit")
    return token


def _check_edit_token(db, recipe_type, recipe_id):
    token = _edit_token(db, recipe_type, recipe_id)
    if token is None:
        abort(404)
    if not recipe_access.token_matches(token, request.form.get("edit_token", "")):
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
    return _recipe_cards("recipe", "recipes")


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


def _scoped_reference_ids(db, recipe_id):
    existing = {row[0] for row in db.execute(
        "SELECT ic_recipe_id FROM recipe_items WHERE recipe_id=? AND source_type='ic_recipe'",
        (recipe_id,),
    )}
    selected = {scope["recipe_id"] for scope in recipe_access.current_scopes()
                if scope["recipe_type"] == "ic_recipe" and scope["scope_kind"] == "recipe"}
    return existing | selected


def _draft_reference_choices(recipe_id=None):
    db = get_warehouse_db()
    if has_permission("recipe.rd.edit"):
        return db.execute("SELECT id, name FROM ic_recipes ORDER BY name").fetchall()
    allowed = sorted(_scoped_reference_ids(db, recipe_id))
    if not allowed:
        return []
    params = ",".join("?" for _ in allowed)
    return db.execute(f"SELECT id, name FROM ic_recipes WHERE id IN ({params}) ORDER BY name",
                      allowed).fetchall()


@bp.route("/recipe-cost/recipes/new", methods=["GET", "POST"])
@require_permission("recipe.rd.edit")
def recipe_new():
    if request.method == "POST":
        return _save_recipe(None)
    return render_template(
        _draft_editor_template("recipe"),
        recipe_type="recipe", view_cost=_view_recipe_cost(),
        recipe=None,
        bom_rows=[],
        items=_load_items_for_bom(),
        ic_recipes=_load_ic_recipes_for_picker() if request.args.get("historical") == "1" and g.user["is_admin"]
        else _draft_reference_choices(),
    )


@bp.route("/recipe-cost/recipes/<int:recipe_id>/edit", methods=["GET", "POST"])
@recipe_access.require_recipe_action("edit", fixed_type="recipe")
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
        _draft_editor_template("recipe"),
        recipe_type="recipe", view_cost=_view_recipe_cost(),
        recipe=recipe,
        edit_token=_edit_token(db, "recipe", recipe_id),
        bom_rows=bom_rows,
        items=_load_items_for_bom(),
        ic_recipes=_load_ic_recipes_for_picker() if request.args.get("historical") == "1" and g.user["is_admin"]
        else _draft_reference_choices(recipe_id),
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
@recipe_access.require_recipe_action("edit", fixed_type="recipe")
def recipe_bom_row_delete(recipe_id: int, bom_id: int):
    """删除出品配方中的一行原料（行内按钮，点击即落库）。

    与「保存配方」分开：表单只负责新增/改用量，删除有独立入口。
    好处是每行的删除意图自带 bom_id，不存在按索引配对错位的可能
    （旧实现用 `bom_delete[]` checkbox，未勾选就不提交 → 索引整体错位，
    勾第 3 行会删掉第 1 行，静默改坏配方用量）。
    """
    db = get_warehouse_db()
    db.execute("BEGIN IMMEDIATE")
    if not g.user["is_admin"]:
        _check_edit_token(db, "recipe", recipe_id)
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
    sale_price = float(request.form.get("sale_price", "0") or 0) if g.user["is_admin"] else 0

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
        if not g.user["is_admin"]:
            sale_price = db.execute("SELECT sale_price FROM recipes WHERE id=?", (recipe_id,)).fetchone()[0]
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
    allowed_references = None if has_permission("recipe.rd.edit") else _scoped_reference_ids(db, recipe_id)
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
            if allowed_references is not None and target[1] not in allowed_references:
                abort(403)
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
    """Trace current costs or an exact approved snapshot.

    Default JSON remains for API/export. Pass ``view=page`` for a readable
    HTML page that labels purchase vs store-supply and the freeze timestamp.
    """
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
        snapshot = _versioned_cost_snapshot(version)
        if "cost_freeze" not in snapshot:
            return {"error": "version_not_frozen"}, 409
    else:
        db = get_warehouse_db()
        db.execute("BEGIN")
        snapshot = _cost_snapshot(db, kind, rid, approved=request.args.get("live") != "1")
        version = None
    if snapshot is None:
        return {"error": "not_found"}, 404
    cost = traced_recipe_cost(snapshot)
    lines = [
        {key: (round(float(value), 4) if isinstance(value, Decimal) else value)
         for key, value in line.items()}
        for line in cost.pop("lines")
    ]
    payload = {
        **{key: (round(float(value), 4) if isinstance(value, Decimal) else value)
           for key, value in cost.items()},
        "cost_purchase": round(float(cost["cost_purchase"]), 2)
        if cost["cost_purchase"] is not None else None,
        "cost_selling": round(float(cost["cost_selling"]), 2)
        if cost["cost_selling"] is not None else None,
        "lines": lines,
    }
    if request.args.get("view") == "page":
        freeze = snapshot.get("cost_freeze") or {}
        name = (snapshot.get("head") or {}).get("name") or f"{kind}#{rid}"
        version_row = dict(version) if version is not None else {}
        page_cost = {
            **payload,
            "version": version_row.get("version") or freeze.get("version"),
            "version_id": version_row.get("id") or request.args.get("version_id"),
            "price_at": (
                freeze.get("price_at") or freeze.get("frozen_at")
                or freeze.get("approved_at") or freeze.get("at")
            ),
            "cost_mode": freeze.get("cost_mode") or payload.get("cost_mode"),
            "completeness": payload.get("completeness"),
            "usable_yield_g": payload.get("usable_yield_g"),
            "batch_cost_purchase": payload.get("batch_cost_purchase"),
            "batch_cost_supply": payload.get("batch_cost_supply"),
            "unit_cost_per_kg_purchase": payload.get("unit_cost_per_kg_purchase"),
            "unit_cost_per_kg_supply": payload.get("unit_cost_per_kg_supply"),
            "missing": payload.get("missing") or [],
        }
        return render_template(
            "recipe_cost/frozen_cost.html",
            kind=kind, rid=rid, name=name, cost=page_cost,
        )
    return payload


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

def _export_recipe_list(kind, table):
    db = get_warehouse_db()
    db.execute("BEGIN")
    rows = db.execute(f"SELECT id FROM {table} ORDER BY id").fetchall()
    fields = (
        "id", "name", "output_qty", "output_unit", "sale_price", "cost_purchase",
        "cost_selling", "profit", "item_count", "created_at", "updated_at",
        "version_id", "version", "price_at", "cost_mode", "completeness",
    )
    out = []
    for row in rows:
        card = _cost_card(db, kind, row, True)
        out.append({
            **{key: card.get(key) for key in fields},
            **{f"{key}_pct": round(card[key] * 100, 2) if card[key] is not None else None
               for key in ("margin_purchase", "margin_selling")},
            "missing": ", ".join(card["missing"]),
        })
    return _csv_response(out, f"{table}_{_stamp()}.csv")


@bp.route("/recipe-cost/ic-recipes/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def ic_recipes_export_csv():
    return _export_recipe_list("ic_recipe", "ic_recipes")


@bp.route("/recipe-cost/recipes/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def recipes_export_csv():
    return _export_recipe_list("recipe", "recipes")


def _bom_export(kind, rid, list_endpoint):
    from blueprints.recipe_cost_pure import traced_recipe_cost

    if "version_id" in request.args:
        version_id = request.args.get("version_id", type=int)
        if version_id is None:
            abort(400)
        version = _source_version(get_master_db(), kind, rid, version_id)
        snapshot = _versioned_cost_snapshot(version)
        if "cost_freeze" not in snapshot:
            abort(409)
    else:
        db = get_warehouse_db()
        db.execute("BEGIN")
        snapshot = _cost_snapshot(db, kind, rid, approved=request.args.get("live") != "1")
    if snapshot is None:
        flash("配方不存在")
        return redirect(url_for(list_endpoint))
    cost = traced_recipe_cost(snapshot)
    name = snapshot["head"]["name"]
    metadata = {
        "recipe_id": rid, "recipe_name": name,
        **{key: cost[key] for key in (
            "version_id", "version", "price_at", "cost_mode", "completeness",
            "usable_yield_g", "batch_cost_purchase", "batch_cost_supply",
            "unit_cost_per_kg_purchase", "unit_cost_per_kg_supply",
        )},
        "missing": ", ".join(cost["missing"]),
    }
    out = []
    for number, line in enumerate(cost["lines"], 1):
        out.append({
            **metadata, "line_no": number,
            "source_type": line.get("source_type", "item"),
            "category": line["category_name"], "item_id": line["item_id"],
            "item_name": line["item_name"], "ic_recipe_id": line.get("ic_recipe_id"),
            "ingredient": line.get("ic_recipe_name") or line["item_name"],
            "qty_per_unit": line["qty_per_unit"], "unit": "克",
            **{key: line.get(key) for key in (
                "qty_stock_units", "unit_cost", "selling_price", "cost_purchase", "cost_selling",
                "known_subtotal_purchase", "known_subtotal_supply",
            )},
            "line_missing": ", ".join(line["missing"]),
        })
    # Even an empty BOM carries the version and incomplete-cost evidence.
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    return _csv_response(out or [metadata], f"{kind}_{rid}_{safe_name}_{_stamp()}.csv")


@bp.route("/recipe-cost/ic-recipes/<int:ic_recipe_id>/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def ic_recipe_bom_export_csv(ic_recipe_id):
    return _bom_export("ic_recipe", ic_recipe_id, "recipe_cost.ic_recipes_list")


@bp.route("/recipe-cost/recipes/<int:recipe_id>/export.csv", methods=["GET"])
@require_permission("report.cost.view")
def recipe_bom_export_csv(recipe_id):
    return _bom_export("recipe", recipe_id, "recipe_cost.recipes_list")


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


def _ensure_store_bom_item(conn, line, prices_by_item):
    from blueprints.publish_recipe_pure import apply_item_to_warehouse

    apply_item_to_warehouse(conn, {
        "sku": line["sku"], "name": line["item_name"], "category_name": line["category_name"],
        "unit": line["item_unit"], "gram_per_unit": line["gram_per_unit"],
        "aux_unit": None, "aux_rate": 0, "safety_stock": 0,
        "canonical_id": line.get("canonical_id"),
    }, action="keep", configured_prices=prices_by_item.get(line.get("canonical_id"), {}))
    return _resolve_target_item_id(conn, line)


def _configured_store_prices(master, snapshot):
    from blueprints.publish_recipe_pure import PRICE_FIELDS
    from config import CANONICAL_POLICY

    if CANONICAL_POLICY["q6_price_ownership"] != "canonical_managed":
        return {}
    ids = {
        line["canonical_id"]
        for component in [snapshot, *snapshot.get("referenced_ic_snapshots", {}).values()]
        for line in component["lines"] if line.get("canonical_id") is not None
    }
    return {
        item_id: {field: row[field] for field in PRICE_FIELDS if row[field] is not None}
        for item_id in ids
        if (row := master.execute(
            "SELECT unit_cost, selling_price FROM canonical_items WHERE id=?", (item_id,),
        ).fetchone()) is not None
    }


def _ensure_ic_recipe_in_target(tc, ic_snap: dict, prices_by_item) -> int:
    """D2：确保目标仓存在被引用的冰激凌配方，返回目标仓 ic_recipe id。

    匹配键 = name（ic_recipes.name UNIQUE）。已存在 → 复用（门店价格/
    BOM 自治，不覆盖）；不存在 → 用快照递归重建（先 ensure items，
    再插 ic_recipe + BOM 行）。
    """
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
        sku_to_id[ln["sku"]] = _ensure_store_bom_item(tc, ln, prices_by_item)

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
        _write_store_recipe(conn, snapshot, prices_by_item=_configured_store_prices(master_conn, snapshot))


def _write_store_recipe(conn, snapshot, *, restore=None, current=None, prices_by_item=None):
    from blueprints.publish_recipe_pure import (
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
        sku_to_new_id[ln["sku"]] = _ensure_store_bom_item(conn, ln, prices_by_item or {})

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
                    target_ic_id = _ensure_ic_recipe_in_target(conn, ref_snap, prices_by_item or {})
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
@require_permission("recipe.rd.edit")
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


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/submit", methods=["POST"])
@recipe_access.require_recipe_action("edit")
def recipe_submit(recipe_type, recipe_id, version_id):
    from blueprints.publish_recipe_pure import submit_version

    try:
        usable = request.form.get("usable_yield_g", "").strip()
        yield_g = float(usable) if usable else None
        if yield_g is not None and (not math.isfinite(yield_g) or yield_g < 0):
            raise ValueError
    except ValueError:
        return {"error": "可用出成必须是非负克数"}, 400
    return _transition_draft(
        recipe_type, recipe_id, version_id, submit_version, "recipe_submit", "草稿已提交",
        usable_yield_g=yield_g,
    )


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/approve", methods=["POST"])
@recipe_access.require_recipe_action("approve")
def recipe_approve(recipe_type, recipe_id, version_id):
    from blueprints.publish_recipe_pure import approve_version

    return _transition_draft(
        recipe_type, recipe_id, version_id, approve_version, "recipe_approve", "已批准并冻结成本",
    )


def _transition_draft(recipe_type, recipe_id, version_id, transition, action, message, **kwargs):
    from blueprints.publish_recipe_pure import snapshot_recipe, workflow_token

    master = get_master_db()
    version = _source_version(master, recipe_type, recipe_id, version_id)
    expected = request.form.get("draft_token", "")
    if not (has_permission("recipe.rd.edit") or has_permission("recipe.rd.approve")):
        if version["status"] != "draft":
            return {"error": "只能操作当前草稿"}, 409
        current = workflow_token(version, json.loads(version["snapshot_json"]))
        if not recipe_access.token_matches(recipe_access.protected_token(current, "workflow"), expected):
            return {"error": "草稿内容已变化，请重新保存并核对"}, 409
        # Transition recomputes this fingerprint under the existing database
        # lock to catch changes between this check and the actual operation.
        expected = current
    rd = get_warehouse_db()
    rd.execute("BEGIN IMMEDIATE")
    snapshot = snapshot_recipe(rd, recipe_type, recipe_id)
    if snapshot is None:
        abort(404)
    try:
        frozen = transition(
            master, version_id, expected_token=expected,
            snapshot=snapshot, user_id=g.user["id"], **kwargs,
        )
        master.commit()
    except ValueError as exc:
        master.rollback()
        return {"error": str(exc)}, 409
    rd.commit()
    details = dict(frozen["cost_freeze"]) if frozen else {"version_id": version_id}
    audit(f"recipe_cost.{action}", recipe_type, recipe_id, details)
    flash(message)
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
@require_permission("recipe.rd.edit")
def recipe_publish_preview(recipe_type, recipe_id, version_id):
    from blueprints.publish_recipe_pure import (
        get_version,
        independently_approved,
        validate_publish_targets,
    )

    master = get_master_db()
    version = _source_version(master, recipe_type, recipe_id, version_id)
    if version["status"] not in ("draft", "approved"):
        return {"error": "该版本不可预览发布"}, 409
    try:
        codes = validate_publish_targets(master, request.args.getlist("warehouse_codes"))
    except ValueError as exc:
        return {"error": str(exc)}, 400
    allowed = {warehouse["code"] for warehouse in _list_storefront_warehouses()}
    if not set(codes) <= allowed:
        abort(403)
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
        targets=targets, view_cost=_view_recipe_cost(),
        can_publish=(g.user["is_admin"] and version["status"] == "approved"
                     and independently_approved(snapshot, version)),
    )


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/store-versions", methods=["GET"])
@require_permission("recipe.rd.edit")
def recipe_store_versions(recipe_type, recipe_id):
    """Read back applied store versions for granted storefronts (not business adoption).

    HTML is the Carl-facing acceptance surface; ``format=json`` keeps the prior
    machine contract for engineering scripts.
    """
    from blueprints.publish_recipe_pure import RECIPE_TYPES, validate_publish_targets

    source = _rd_source()
    if recipe_type not in RECIPE_TYPES:
        abort(404)
    master = get_master_db()
    try:
        codes = validate_publish_targets(master, request.args.getlist("warehouse_codes"))
    except ValueError as exc:
        return {"error": str(exc)}, 400
    allowed_rows = _list_storefront_warehouses()
    allowed = {warehouse["code"] for warehouse in allowed_rows}
    names = {warehouse["code"]: warehouse["name"] for warehouse in allowed_rows}
    if g.user["is_admin"]:
        allowed |= set(codes)
        for code in codes:
            names.setdefault(code, code)
    if not set(codes) <= allowed:
        abort(403)
    stores = []
    for code in codes:
        row = _store_readback(master, code, source, recipe_type, recipe_id)
        stores.append({**row, "name": names.get(code) or row.get("name") or code})
    payload = {"stores": stores, "business_adoption": "unverified"}
    if request.args.get("format") == "json":
        return payload
    wh_db = get_warehouse_db()
    table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
    head = wh_db.execute(
        f"SELECT id, name FROM {table} WHERE id = ?", (recipe_id,),
    ).fetchone()
    if head is None:
        abort(404)
    return render_template(
        "recipe_cost/store_versions.html",
        recipe_type=recipe_type,
        recipe=head,
        stores=stores,
        business_adoption=payload["business_adoption"],
    )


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
    published = master.execute(
        "SELECT version FROM recipe_versions WHERE id=?", (version_id,),
    ).fetchone()
    biz = f"V{published['version']}" if published else f"id={version_id}"
    if successes:
        try:
            user_ids = [row["id"] for row in master.execute("SELECT id FROM users WHERE is_admin=1")]
            emit_event(
                master,
                "recipe_published",
                summary or f"配方 {biz} 已写入获准门店配方库（不含 Gene 订货上架）",
                target_url=_history_url(recipe_type, recipe_id), user_ids=user_ids,
            )
            master.commit()
        except Exception as exc:  # noqa: BLE001 — notification failure cannot undo a publish
            master.rollback()
            audit("recipe_cost.recipe_publish.notify_failed", recipe_type, recipe_id,
                  {"error": str(exc)})
    flash(
        f"发布完成：{biz} 已写入 {successes}/{len(result['per_warehouse'])} 家获准门店配方库；"
        "Gene 订货目录上架由 Gene 侧维护，本操作不表示已上架。"
    )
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
# P1: SOP / 过敏原 / 食安 / 逐店采用 / 试制 / 抽检改版
# ---------------------------------------------------------------------------

def _p1_master():
    from blueprints.rd_p1_pure import ensure_p1_tables

    master = get_master_db()
    ensure_p1_tables(master)
    return master


def _user_store_codes() -> set[str]:
    master = get_master_db()
    if g.user["is_admin"]:
        rows = master.execute(
            "SELECT code FROM warehouses WHERE warehouse_type='storefront'",
        )
        return {row[0] for row in rows}
    rows = master.execute(
        """SELECT w.code FROM warehouses w
           JOIN warehouse_users wu ON wu.warehouse_id=w.id
           WHERE w.warehouse_type='storefront' AND wu.user_id=?""",
        (g.user["id"],),
    )
    return {row[0] for row in rows}


@bp.route(
    "/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/sop",
    methods=["GET", "POST"],
)
@require_login
def recipe_sop_bind(recipe_type, recipe_id, version_id):
    """Editors bind SOP; independent approvers may open the same page to sign food safety."""
    from blueprints.rd_p1_pure import bind_sop, get_sop_binding, pending_reasons_for_version

    can_edit = has_permission("recipe.rd.edit")
    can_approve = has_permission("recipe.rd.approve")
    if not (can_edit or can_approve):
        abort(403)
    master = _p1_master()
    version = _source_version(master, recipe_type, recipe_id, version_id)
    if request.method == "POST":
        if not can_edit:
            abort(403)
        allergens = [part.strip() for part in request.form.get("allergens", "").split(",") if part.strip()]
        try:
            binding = bind_sop(
                master,
                version_id,
                sop_code=request.form.get("sop_code", ""),
                sop_version=int(request.form.get("sop_version") or 0),
                allergens=allergens,
                content_summary=request.form.get("content_summary"),
            )
            master.commit()
            audit("recipe_cost.sop_bind", recipe_type, recipe_id, {
                "version_id": version_id, "sop": binding["sop_code"],
            })
            flash("已绑定同版 SOP / 过敏原（食安需独立签核）")
            return redirect(url_for(
                "recipe_cost.recipe_sop_bind",
                recipe_type=recipe_type, recipe_id=recipe_id, version_id=version_id,
            ))
        except ValueError as exc:
            master.rollback()
            return {"error": str(exc)}, 409
    binding = get_sop_binding(master, version_id)
    return render_template(
        "recipe_cost/sop_bind.html",
        recipe_type=recipe_type,
        recipe_id=recipe_id,
        version=version,
        binding=binding,
        pending_reasons=pending_reasons_for_version(master, version_id),
        can_edit=can_edit,
        can_food_safety=can_approve,
    )


@bp.route(
    "/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/food-safety",
    methods=["POST"],
)
@require_permission("recipe.rd.approve")
def recipe_food_safety_sign(recipe_type, recipe_id, version_id):
    from blueprints.rd_p1_pure import sign_food_safety

    master = _p1_master()
    version = _source_version(master, recipe_type, recipe_id, version_id)
    try:
        sign_food_safety(
            master, version_id, user_id=g.user["id"], editor_id=version["created_by"],
        )
        master.commit()
    except ValueError as exc:
        master.rollback()
        return {"error": str(exc)}, 409
    audit("recipe_cost.food_safety_sign", recipe_type, recipe_id, {"version_id": version_id})
    flash("食安签核完成")
    return redirect(url_for(
        "recipe_cost.recipe_sop_bind",
        recipe_type=recipe_type, recipe_id=recipe_id, version_id=version_id,
    ))


def _p1_configurable_storefronts() -> list[dict]:
    """Storefronts RD may assign as adoption targets for the current source.

    RD editors often lack storefront ``warehouse_users`` rows; still limit to
    the current tenant's storefronts (not arbitrary codes). Non-RD falls back
    to granted storefront membership.
    """
    master = get_master_db()
    if g.user["is_admin"]:
        return _list_storefront_warehouses()
    warehouse = g.get("warehouse")
    if (
        has_permission("recipe.rd.edit")
        and warehouse is not None
        and warehouse["warehouse_type"] == "rd"
    ):
        rows = master.execute(
            """SELECT code, name FROM warehouses
               WHERE warehouse_type='storefront' AND tenant_id=?
               ORDER BY code""",
            (g.tenant_id,),
        )
        return [dict(row) for row in rows]
    return _list_storefront_warehouses()


@bp.route(
    "/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/adoptions",
    methods=["GET", "POST"],
)
@require_login
def recipe_store_adoptions(recipe_type, recipe_id, version_id):
    """RD configures targets; store users ack their own store only."""
    from blueprints.publish_recipe_pure import RECIPE_TYPES, get_version
    from blueprints.rd_p1_pure import (
        acknowledge_store_adoption,
        configure_store_adoption,
        store_adoption_status,
    )

    if recipe_type not in RECIPE_TYPES:
        abort(404)
    master = _p1_master()
    can_configure = has_permission("recipe.rd.edit") and g.get("warehouse") and (
        g.warehouse["warehouse_type"] == "rd"
    )
    # RD configure/read must be sourced from the current RD warehouse.
    if can_configure:
        version = _source_version(master, recipe_type, recipe_id, version_id)
    else:
        version = get_version(master, version_id)
        if version is None or version["recipe_type"] != recipe_type or version["recipe_id"] != recipe_id:
            abort(404)

    allowed_stores = _user_store_codes()
    configurable = {w["code"] for w in _p1_configurable_storefronts()} if can_configure else set()

    if request.method == "POST":
        action = request.form.get("action")
        code = request.form.get("warehouse_code", "").strip()
        if action == "configure":
            if not can_configure:
                abort(403)
            if code not in configurable:
                abort(403)
            if version["status"] not in ("approved", "published", "superseded"):
                return {"error": "仅已批准或已发布版本可配置门店采用"}, 409
            try:
                configure_store_adoption(
                    master, version_id, code, user_id=g.user["id"],
                )
                master.commit()
            except ValueError as exc:
                master.rollback()
                return {"error": str(exc)}, 409
            flash(f"已配置门店采用目标：{code}（待签收，不算已采用）")
        elif action == "ack":
            if code not in allowed_stores:
                abort(403)
            try:
                ack_status = acknowledge_store_adoption(
                    master, version_id, code, user_id=g.user["id"],
                    training_completed=request.form.get("training_completed") == "1",
                )
                master.commit()
            except ValueError as exc:
                master.rollback()
                return {"error": str(exc)}, 409
            flash(
                f"{code} 培训签收完成 → 业务采用="
                f"{ack_status.get('business_adoption')}"
            )
        else:
            abort(400)
        return redirect(url_for(
            "recipe_cost.recipe_store_adoptions",
            recipe_type=recipe_type, recipe_id=recipe_id, version_id=version_id,
            warehouse_codes=request.args.getlist("warehouse_codes") or None,
        ))

    codes = request.args.getlist("warehouse_codes")
    if not codes:
        if can_configure:
            codes = sorted(configurable)
        else:
            codes = sorted(allowed_stores)
    rows = []
    for code in codes:
        if can_configure and code not in configurable and not g.user["is_admin"]:
            rows.append({
                "warehouse_code": code,
                "adoption_status": "unauthorized",
                "business_adoption": "forbidden",
                "pending_reasons": ["越权：非本源仓可分配目标店"],
                "version": version["version"],
            })
            continue
        if code not in allowed_stores and not g.user["is_admin"] and not can_configure:
            rows.append({
                "warehouse_code": code,
                "adoption_status": "unauthorized",
                "business_adoption": "forbidden",
                "pending_reasons": ["越权：当前账号无权查看该门店"],
                "version": version["version"],
            })
            continue
        if can_configure or code in allowed_stores or g.user["is_admin"]:
            rows.append(store_adoption_status(master, version_id, code))
        else:
            rows.append({
                "warehouse_code": code,
                "adoption_status": "unauthorized",
                "business_adoption": "forbidden",
                "pending_reasons": ["越权"],
                "version": version["version"],
            })
    # Never label pending_ack as adopted in aggregate.
    if any(r.get("business_adoption") == "adopted" for r in rows) and any(
        r.get("business_adoption") == "pending_ack" for r in rows
    ):
        aggregate = "mixed"
    elif rows and all(r.get("business_adoption") == "adopted" for r in rows):
        aggregate = "adopted"
    else:
        aggregate = "not_fully_adopted"

    wh_db = get_warehouse_db() if g.get("warehouse") else None
    recipe_name = f"#{recipe_id}"
    if wh_db is not None and g.warehouse and g.warehouse["warehouse_type"] == "rd":
        table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
        head = wh_db.execute(f"SELECT name FROM {table} WHERE id=?", (recipe_id,)).fetchone()
        if head:
            recipe_name = head[0]

    payload = {
        "stores": rows,
        "business_adoption_aggregate": aggregate,
        "version": dict(version),
    }
    if request.args.get("format") == "json":
        return payload
    return render_template(
        "recipe_cost/store_adoptions.html",
        recipe_type=recipe_type,
        recipe_id=recipe_id,
        recipe_name=recipe_name,
        version=version,
        stores=rows,
        aggregate=aggregate,
        can_configure=can_configure,
        allowed_stores=sorted(allowed_stores),
        available_warehouses=_p1_configurable_storefronts() if can_configure else [],
        source_warehouse_code=version["source_warehouse_code"],
    )


@bp.route(
    "/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/trials",
    methods=["GET", "POST"],
)
@require_permission("recipe.rd.edit")
def recipe_trial_batches(recipe_type, recipe_id, version_id):
    from blueprints.rd_p1_pure import (
        create_trial_batch,
        freeze_cost_from_trial,
        list_trial_batches,
    )

    master = _p1_master()
    version = _source_version(master, recipe_type, recipe_id, version_id)
    if request.method == "POST":
        ingredients = []
        names = request.form.getlist("ing_name")
        qtys = request.form.getlist("ing_qty")
        units = request.form.getlist("ing_unit")
        for name, qty, unit in zip(names, qtys, units, strict=False):
            if not name.strip():
                continue
            ingredients.append({"name": name.strip(), "qty": float(qty), "unit": unit.strip()})
        try:
            purchase = float(request.form.get("purchase_batch_cost") or 0)
            batch = create_trial_batch(
                master,
                version_id,
                batch_code=request.form.get("batch_code", ""),
                ingredients=ingredients,
                target_yield_kg=float(request.form.get("target_yield_kg") or 0),
                actual_yield_kg=float(request.form.get("actual_yield_kg") or 0),
                blind_score=float(request.form["blind_score"]) if request.form.get("blind_score") else None,
                deviation_note=request.form.get("deviation_note"),
                disposition=request.form.get("disposition"),
                change_reason=request.form.get("change_reason"),
                purchase_batch_cost=purchase,
                user_id=g.user["id"],
            )
            cost = freeze_cost_from_trial(
                purchase_batch_cost=purchase,
                actual_yield_kg=batch["actual_yield_kg"],
            )
            master.commit()
            audit("recipe_cost.trial_batch", recipe_type, recipe_id, {
                "version_id": version_id, "batch_id": batch["id"], "cost": cost,
            })
            flash(
                f"试制批次已登记；复算采购单位成本="
                f"{cost['unit_cost_per_kg_purchase']} 元/kg"
                if cost["unit_cost_per_kg_purchase"] is not None
                else "试制批次已登记（出成无效，未产出单位成本）"
            )
        except (ValueError, TypeError) as exc:
            master.rollback()
            return {"error": str(exc)}, 409
        return redirect(url_for(
            "recipe_cost.recipe_trial_batches",
            recipe_type=recipe_type, recipe_id=recipe_id, version_id=version_id,
        ))
    batches = list_trial_batches(master, version_id)
    costs = [
        {
            **batch,
            "cost": freeze_cost_from_trial(
                purchase_batch_cost=float(batch.get("purchase_batch_cost") or 0),
                actual_yield_kg=batch.get("actual_yield_kg") or 0,
            ),
        }
        for batch in batches
    ]
    return render_template(
        "recipe_cost/trial_batches.html",
        recipe_type=recipe_type,
        recipe_id=recipe_id,
        version=version,
        batches=costs,
    )


def _p1_scope_codes(*, rd_can_see_all_authorized: bool = True) -> tuple[set[str], bool]:
    """Return (allowed storefront codes, is_rd_viewer)."""
    allowed = _user_store_codes()
    is_rd = bool(
        has_permission("recipe.rd.edit")
        or has_permission("recipe.rd.approve")
        or g.user["is_admin"]
    )
    if g.user["is_admin"] and rd_can_see_all_authorized:
        return allowed, True
    return allowed, is_rd


@bp.route(
    "/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/inspections",
    methods=["GET", "POST"],
)
@require_login
def recipe_inspections(recipe_type, recipe_id, version_id):
    from blueprints.publish_recipe_pure import RECIPE_TYPES, get_version
    from blueprints.rd_p1_pure import (
        file_inspection_feedback,
        historical_version_packet,
        inspection_scope_status,
        link_inspection_to_revision,
        list_inspections,
        retire_version_after_successor_effective,
        successor_ready_at_store,
    )

    if recipe_type not in RECIPE_TYPES:
        abort(404)
    master = _p1_master()
    version = get_version(master, version_id)
    if version is None or version["recipe_type"] != recipe_type or version["recipe_id"] != recipe_id:
        abort(404)
    # RD session may only act on versions sourced from the current RD warehouse.
    _wh = g.get("warehouse")
    if _wh is not None and _wh["warehouse_type"] == "rd":
        if version["source_warehouse_code"] != _rd_source():
            abort(403)

    allowed_stores, is_rd = _p1_scope_codes()

    if request.method == "POST":
        action = request.form.get("action")
        if action == "file":
            code = request.form.get("warehouse_code", "").strip()
            if code not in allowed_stores and not has_permission("recipe.rd.edit"):
                abort(403)
            try:
                feedback = file_inspection_feedback(
                    master, version_id,
                    warehouse_code=code,
                    finding=request.form.get("finding", ""),
                    user_id=g.user["id"],
                )
                master.commit()
                flash(f"抽检已登记 #{feedback['id']}")
            except ValueError as exc:
                master.rollback()
                return {"error": str(exc)}, 409
        elif action == "revise":
            if not has_permission("recipe.rd.edit"):
                abort(403)
            if _wh is not None and _wh["warehouse_type"] == "rd":
                if version["source_warehouse_code"] != _rd_source():
                    abort(403)
            feedback_id = request.form.get("feedback_id", type=int)
            new_version_id = request.form.get("resulting_version_id", type=int)
            try:
                linked = link_inspection_to_revision(
                    master,
                    feedback_id,
                    new_version_id,
                    origin_version_id=version_id,
                )
                label = linked.get("resulting_business_version") or f"id={new_version_id}"
                try:
                    retire_version_after_successor_effective(
                        master, version_id, feedback_id=feedback_id,
                    )
                    master.commit()
                    flash(
                        f"已关联改版 {label}，且后继版已在目标店生效，旧版已停用；"
                        "历史 SOP/批准/批次/签收仍可回查"
                    )
                except ValueError as retire_exc:
                    master.commit()
                    flash(
                        f"已关联改版 {label}；旧版暂留："
                        f"{retire_exc}。待独立批准→发布→门店采用后再点「确认停用旧版」。"
                    )
            except ValueError as exc:
                master.rollback()
                return {"error": str(exc)}, 409
        elif action == "retire":
            if not has_permission("recipe.rd.edit"):
                abort(403)
            if _wh is not None and _wh["warehouse_type"] == "rd":
                if version["source_warehouse_code"] != _rd_source():
                    abort(403)
            feedback_id = request.form.get("feedback_id", type=int)
            try:
                result = retire_version_after_successor_effective(
                    master, version_id, feedback_id=feedback_id,
                )
                master.commit()
                gate = result["gate"]
                flash(
                    f"旧版已停用（后继 V{gate['business_version']} @ {gate['warehouse_code']} 已生效）"
                )
            except ValueError as exc:
                master.rollback()
                return {"error": str(exc)}, 409
        else:
            abort(400)
        return redirect(url_for(
            "recipe_cost.recipe_inspections",
            recipe_type=recipe_type, recipe_id=recipe_id, version_id=version_id,
        ))

    scope = inspection_scope_status(
        master, version_id,
        allowed_warehouse_codes=allowed_stores,
        is_rd_viewer=is_rd,
    )
    if scope["access"] == "out_of_scope":
        payload = {
            "access": "out_of_scope",
            "message": scope["message"],
            "business_version": scope["business_version"],
            "inspections": [],
            "history": None,
        }
        if request.args.get("format") == "json":
            return payload, 403
        return render_template(
            "recipe_cost/inspections.html",
            recipe_type=recipe_type,
            recipe_id=recipe_id,
            version=version,
            inspections=[],
            history=None,
            scope=scope,
            can_edit=False,
            allowed_stores=[],
        ), 403

    filter_codes = None if (is_rd and g.user["is_admin"]) else set(scope["allowed_warehouse_codes"])
    if is_rd and not g.user["is_admin"]:
        filter_codes = set(scope["allowed_warehouse_codes"])
    rows = list_inspections(master, version_id, warehouse_codes=filter_codes)
    for row in rows:
        resulting = row.get("resulting_version_id")
        if resulting:
            try:
                row["retire_gate"] = successor_ready_at_store(
                    master, resulting, row["warehouse_code"],
                )
            except ValueError as exc:
                row["retire_gate"] = {"ready": False, "message": str(exc)}
        else:
            row["retire_gate"] = None
    packet = historical_version_packet(
        master, version_id, allowed_warehouse_codes=filter_codes,
    )
    if request.args.get("format") == "json":
        return {
            "access": "ok",
            "business_version": scope["business_version"],
            "source_warehouse_code": version["source_warehouse_code"],
            "inspections": rows,
            "history": {
                **packet,
                "version": {
                    k: packet["version"][k]
                    for k in (
                        "id", "version", "status", "created_at", "published_at",
                        "created_by", "business_version_label",
                        "source_warehouse_code", "recipe_type", "recipe_id",
                    )
                    if k in packet["version"]
                },
            },
        }
    return render_template(
        "recipe_cost/inspections.html",
        recipe_type=recipe_type,
        recipe_id=recipe_id,
        version=version,
        inspections=rows,
        history=packet,
        scope=scope,
        can_edit=has_permission("recipe.rd.edit"),
        allowed_stores=sorted(scope["allowed_warehouse_codes"]),
    )


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/history-packet")
@require_login
def recipe_history_packet(recipe_type, recipe_id, version_id):
    from blueprints.publish_recipe_pure import RECIPE_TYPES, get_version
    from blueprints.rd_p1_pure import historical_version_packet, inspection_scope_status

    if recipe_type not in RECIPE_TYPES:
        abort(404)
    master = _p1_master()
    version = get_version(master, version_id)
    if version is None or version["recipe_type"] != recipe_type or version["recipe_id"] != recipe_id:
        abort(404)
    allowed_stores, is_rd = _p1_scope_codes()
    if not (is_rd or allowed_stores):
        abort(403)
    scope = inspection_scope_status(
        master, version_id,
        allowed_warehouse_codes=allowed_stores,
        is_rd_viewer=is_rd,
    )
    if scope["access"] == "out_of_scope":
        payload = {
            "access": "out_of_scope",
            "message": scope["message"],
            "business_version": scope["business_version"],
        }
        if request.args.get("format") == "json":
            return payload, 403
        return render_template(
            "recipe_cost/history_packet.html",
            recipe_type=recipe_type,
            recipe_id=recipe_id,
            packet=None,
            scope=scope,
        ), 403
    filter_codes = None if (is_rd and g.user["is_admin"]) else set(scope["allowed_warehouse_codes"])
    if is_rd and not g.user["is_admin"]:
        filter_codes = set(scope["allowed_warehouse_codes"])
    packet = historical_version_packet(
        master, version_id, allowed_warehouse_codes=filter_codes,
    )
    if request.args.get("format") == "json":
        # Strip raw snapshot blob for readability; keep status/ids.
        slim = {
            "access": "ok",
            **packet,
            "version": {
                k: packet["version"][k]
                for k in (
                    "id", "version", "status", "created_at", "published_at",
                    "created_by", "business_version_label",
                )
                if k in packet["version"]
            },
        }
        return slim
    return render_template(
        "recipe_cost/history_packet.html",
        recipe_type=recipe_type,
        recipe_id=recipe_id,
        packet=packet,
        scope=scope,
    )


@bp.route("/recipe-cost/<recipe_type>/<int:recipe_id>/versions/<int:version_id>/gene-handoff")
@require_login
def recipe_gene_handoff(recipe_type, recipe_id, version_id):
    """Minimal Gene handoff read model: item / business version / store / times."""
    from blueprints.publish_recipe_pure import RECIPE_TYPES, get_version
    from blueprints.rd_p1_pure import gene_handoff_fields

    if recipe_type not in RECIPE_TYPES:
        abort(404)
    if not (
        has_permission("recipe.rd.edit")
        or has_permission("recipe.rd.approve")
        or g.user["is_admin"]
    ):
        abort(403)
    master = _p1_master()
    version = get_version(master, version_id)
    if version is None or version["recipe_type"] != recipe_type or version["recipe_id"] != recipe_id:
        abort(404)
    allowed_stores, _is_rd = _p1_scope_codes()
    codes = request.args.getlist("warehouse_codes") or sorted(allowed_stores)
    if not g.user["is_admin"]:
        codes = [c for c in codes if c in allowed_stores]
    handoff = gene_handoff_fields(master, version_id, codes)
    if request.args.get("format") == "json":
        return handoff
    return render_template(
        "recipe_cost/gene_handoff.html",
        recipe_type=recipe_type,
        recipe_id=recipe_id,
        version=version,
        handoff=handoff,
    )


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
        get_event_warehouses,
        independently_approved,
        list_publish_events_for_recipe,
        list_versions,
        workflow_token,
    )
    from config import MASTER_DB

    if recipe_type not in ("ic_recipe", "recipe"):
        abort(404)

    scoped_only = recipe_access.uses_filtered_recipe_reads()
    scopes = recipe_access.current_scopes()
    can_edit = g.warehouse["warehouse_type"] == "rd" and has_permission("recipe.rd.edit")
    can_approve = g.warehouse["warehouse_type"] == "rd" and has_permission("recipe.rd.approve")
    view_cost = not scoped_only and _view_recipe_cost()
    with closing(_sq.connect(MASTER_DB)) as master_conn:
        master_conn.row_factory = _sq.Row
        versions = list_versions(master_conn, recipe_type, recipe_id, g.warehouse["code"])
        if scoped_only:
            versions = [version for version in versions if recipe_access.matching_scopes(
                scopes, recipe_type, recipe_id, version["id"],
            )]
            if not versions:
                abort(404)
            visible_head = json.loads(versions[0]["snapshot_json"]).get("head", {})
            head = {"id": recipe_id, "name": visible_head.get("name") or str(recipe_id)}
            events = []
        else:
            # Legacy readers continue to use the live source name and full history.
            table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
            head = get_warehouse_db().execute(
                f"SELECT id, name FROM {table} WHERE id = ?", (recipe_id,),
            ).fetchone()
            if head is None:
                flash("配方不存在")
                return redirect(url_for(
                    "recipe_cost.ic_recipes_list" if recipe_type == "ic_recipe" else "recipe_cost.recipes_list"
                ))
            events = list_publish_events_for_recipe(
                master_conn, recipe_type, recipe_id, g.warehouse["code"],
            )
        for version in versions:
            snapshot = json.loads(version.pop("snapshot_json"))
            version["frozen"] = "cost_freeze" in snapshot
            version["submitted"] = snapshot.get("submission")
            version["independently_approved"] = independently_approved(snapshot, version)
            version["approval"] = snapshot.get("cost_freeze", {})
            version["lines"] = [
                {"name": line.get("ic_recipe_name") or line["item_name"], "qty": line["qty_per_unit"]}
                for line in snapshot.get("lines", [])
            ]
            version["can_submit"] = can_edit or recipe_access.allows(
                scopes, "edit", recipe_type, recipe_id, version["id"],
            )
            version["can_approve"] = (
                (can_approve or recipe_access.allows(scopes, "approve", recipe_type, recipe_id, version["id"]))
                and version["submitted"]
                and g.user["id"] not in snapshot.get("editor_ids", [version["created_by"]])
            )
            if version["status"] == "draft" and "head" in snapshot and (
                version["can_submit"] or version["can_approve"]
            ):
                token = workflow_token(version, snapshot)
                version["draft_token"] = token if can_edit or can_approve else (
                    recipe_access.protected_token(token, "workflow")
                )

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
        available_warehouses=_list_storefront_warehouses() if can_edit else [],
        can_edit=can_edit, can_approve=can_approve,
        view_cost=view_cost, scoped_only=scoped_only,
        show_actions=can_edit or can_approve or view_cost or any(
            row["can_submit"] or row["can_approve"] for row in versions
        ),
    )


def _list_storefront_warehouses() -> list[dict]:
    """Limit preview to explicitly granted storefronts in the user's tenant."""
    master = get_master_db()
    if g.user["is_admin"]:
        rows = master.execute(
            "SELECT code, name FROM warehouses WHERE warehouse_type='storefront' ORDER BY code",
        )
    else:
        rows = master.execute(
            """SELECT w.code, w.name FROM warehouses w
               JOIN warehouse_users wu ON wu.warehouse_id=w.id
               WHERE w.warehouse_type='storefront' AND w.tenant_id=? AND wu.user_id=?
               ORDER BY w.code""",
            (g.tenant_id, g.user["id"]),
        )
    return [dict(row) for row in rows]
