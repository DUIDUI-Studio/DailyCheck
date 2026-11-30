"""配方成本计算纯函数：单位换算、行成本、冰激凌/出品配方总成本。

不做 DB 写。所有数据从调用方传入（conn + ids），无副作用，便于单测。
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal, InvalidOperation


def _safe_decimal(value) -> Decimal:
    """None / 数字 / 字符串 → Decimal(2dp)。None 视作 0。"""
    if value is None or value == "":
        return Decimal("0.00")
    return Decimal(str(value)).quantize(Decimal("0.01"))


def qty_to_stock_units(qty, item: dict) -> Decimal:
    """配方用量 → 库存单位（Decimal, 2dp）。

    item 必须含 gram_per_unit。gram_per_unit > 0 → qty 视为克，除以它；
    否则 qty 即库存单位。
    与 blueprints._helpers.qty_to_stock_units 等价；本函数独立避免 blueprint
    之间的循环依赖（pure 模块不依赖任何 blueprint）。
    """
    qty_d = _safe_decimal(qty)
    gpu = float(item.get("gram_per_unit") or 0)
    if gpu > 0:
        return (qty_d / Decimal(str(gpu))).quantize(Decimal("0.01"))
    return qty_d


def line_cost(
    qty,
    item: dict,
    temp_selling_price: Decimal | None = None,
) -> dict:
    """单条原料行：含克重换算的采购/销售成本。

    Returns: {qty_stock, cost_purchase, cost_selling} (all Decimal)
    """
    qty_stock = qty_to_stock_units(qty, item)
    unit_cost = _safe_decimal(item.get("unit_cost"))
    selling = (
        temp_selling_price
        if temp_selling_price is not None
        else _safe_decimal(item.get("selling_price"))
    )
    return {
        "qty_stock": qty_stock,
        "cost_purchase": (qty_stock * unit_cost).quantize(Decimal("0.01")),
        "cost_selling": (qty_stock * selling).quantize(Decimal("0.01")),
    }


def _margin(sale_price, cost_purchase) -> float | None:
    """Gross margin based on PURCHASE cost (the conservative KPI).

    formula: (sale_price - cost_purchase) / sale_price
    """
    if sale_price is None or float(sale_price) <= 0:
        return None
    sp = float(sale_price)
    cp = float(cost_purchase)
    return round((sp - cp) / sp, 4)


def _margin_selling(cost_selling, cost_purchase) -> float | None:
    """Gross margin based on SELLING cost (the optimistic KPI).

    formula: (cost_selling - cost_purchase) / cost_selling
    Use this to compare to the customer's actual revenue potential — when
    customers buy at the full selling price vs at the negotiated/promo price.
    Returns None if cost_selling <= 0.
    """
    cs = float(cost_selling)
    cp = float(cost_purchase)
    if cs <= 0:
        return None
    return round((cs - cp) / cs, 4)


def _profit(cost_selling, cost_purchase) -> float:
    """Profit = cost_selling - cost_purchase. Always non-negative when not using
    temp prices (cost_selling ≥ cost_purchase since selling price ≥ cost)."""
    return float(cost_selling) - float(cost_purchase)


def _lines_for_recipe(conn, table: str, recipe_id: int, recipe_id_col: str):
    """提取配方的所有 BOM 行（含 items JOIN）。"""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        f"""
        SELECT t.id AS line_id, t.qty_per_unit,
               t.item_id AS item_id,
               i.unit_cost, i.selling_price, i.gram_per_unit,
               i.aux_rate, i.unit
        FROM {table} t
        JOIN items i ON i.id = t.item_id
        WHERE t.{recipe_id_col} = ?
        ORDER BY t.id
        """,
        (recipe_id,),
    ).fetchall()


def ic_recipe_cost(
    conn,
    ic_recipe_id: int,
    temp_prices: dict | None = None,
) -> dict:
    """冰激凌配方总成本（采购 + 销售价值）+ 毛利率 + 每行小计。

    temp_prices: {item_id: Decimal}，覆盖对应 item 的 selling_price。
    """
    temp_prices = temp_prices or {}
    conn.row_factory = sqlite3.Row
    recipe = conn.execute(
        "SELECT id, sale_price, output_qty FROM ic_recipes WHERE id = ?",
        (ic_recipe_id,),
    ).fetchone()
    if recipe is None:
        return None

    rows = _lines_for_recipe(conn, "ic_recipe_items", ic_recipe_id, "ic_recipe_id")
    cost_purchase = Decimal("0.00")
    cost_selling = Decimal("0.00")
    lines = []
    for r in rows:
        item = {
            "unit_cost": r["unit_cost"],
            "selling_price": r["selling_price"],
            "gram_per_unit": r["gram_per_unit"],
            "aux_rate": r["aux_rate"],
            "unit": r["unit"],
        }
        tmp = temp_prices.get(int(r["item_id"])) if temp_prices else None
        lc = line_cost(r["qty_per_unit"], item, temp_selling_price=tmp)
        cost_purchase += lc["cost_purchase"]
        cost_selling += lc["cost_selling"]
        lines.append({
            "item_id": int(r["item_id"]),
            "qty_per_unit": float(r["qty_per_unit"]),
            **lc,
        })

    sale_price = float(recipe["sale_price"] or 0)
    return {
        "cost_purchase": cost_purchase,
        "cost_selling": cost_selling,
        "sale_price": sale_price,
        "margin_purchase": _margin(sale_price, cost_purchase),
        "margin_selling": _margin_selling(cost_selling, cost_purchase),
        "profit": _profit(cost_selling, cost_purchase),
        "lines": lines,
    }


def recipe_cost(
    conn,
    recipe_id: int,
    temp_prices: dict | None = None,
) -> dict:
    """出品配方总成本 + 毛利率。多态原料：
    - source_type='item' → line_cost（克重换算）
    - source_type='ic_recipe' → 按 ic_recipe.cost_purchase_per_unit × qty 计入
      （ic_recipe 引用不展开到底层 items，避免双重计算）
    """
    temp_prices = temp_prices or {}
    conn.row_factory = sqlite3.Row
    recipe = conn.execute(
        "SELECT id, sale_price, output_qty FROM recipes WHERE id = ?",
        (recipe_id,),
    ).fetchone()
    if recipe is None:
        return None

    rows = conn.execute(
        """
        SELECT ri.id AS line_id, ri.source_type, ri.qty_per_unit,
               ri.item_id, ri.ic_recipe_id,
               i.unit_cost, i.selling_price, i.gram_per_unit,
               i.aux_rate, i.unit
        FROM recipe_items ri
        LEFT JOIN items i ON i.id = ri.item_id
        WHERE ri.recipe_id = ?
        ORDER BY ri.id
        """,
        (recipe_id,),
    ).fetchall()

    cost_purchase = Decimal("0.00")
    cost_selling = Decimal("0.00")
    lines = []
    for r in rows:
        if r["source_type"] == "item":
            item = {
                "unit_cost": r["unit_cost"],
                "selling_price": r["selling_price"],
                "gram_per_unit": r["gram_per_unit"],
                "aux_rate": r["aux_rate"],
                "unit": r["unit"],
            }
            tmp = temp_prices.get(int(r["item_id"]))
            lc = line_cost(r["qty_per_unit"], item, temp_selling_price=tmp)
            cost_purchase += lc["cost_purchase"]
            cost_selling += lc["cost_selling"]
            lines.append({
                "line_type": "item",
                "item_id": int(r["item_id"]),
                "qty_per_unit": float(r["qty_per_unit"]),
                **lc,
            })
        elif r["source_type"] == "ic_recipe":
            ic_id = int(r["ic_recipe_id"])
            ic = conn.execute(
                "SELECT id, sale_price, output_qty FROM ic_recipes WHERE id = ?",
                (ic_id,),
            ).fetchone()
            if ic is None:
                continue
            ic_cost = ic_recipe_cost(conn, ic_id, temp_prices=temp_prices)
            out_qty = float(ic["output_qty"] or 0)
            qty = _safe_decimal(r["qty_per_unit"])
            if out_qty > 0:
                per_unit_purchase = (
                    ic_cost["cost_purchase"] / Decimal(str(out_qty))
                ).quantize(Decimal("0.0001"))
                per_unit_selling = (
                    ic_cost["cost_selling"] / Decimal(str(out_qty))
                ).quantize(Decimal("0.0001"))
            else:
                per_unit_purchase = Decimal("0.0000")
                per_unit_selling = Decimal("0.0000")
            line_purchase = (qty * per_unit_purchase).quantize(Decimal("0.01"))
            line_selling = (qty * per_unit_selling).quantize(Decimal("0.01"))
            cost_purchase += line_purchase
            cost_selling += line_selling
            lines.append({
                "line_type": "ic_recipe",
                "ic_recipe_id": ic_id,
                "qty_per_unit": float(r["qty_per_unit"]),
                "cost_purchase": line_purchase,
                "cost_selling": line_selling,
            })

    sale_price = float(recipe["sale_price"] or 0)
    return {
        "cost_purchase": cost_purchase,
        "cost_selling": cost_selling,
        "sale_price": sale_price,
        "margin_purchase": _margin(sale_price, cost_purchase),
        "margin_selling": _margin_selling(cost_selling, cost_purchase),
        "profit": _profit(cost_selling, cost_purchase),
        "lines": lines,
    }


# ---------------------------------------------------------------------------
# 全品牌成本总览（F1, 2026-10-16）
# ---------------------------------------------------------------------------

# 允许的服务端排序列（白名单 —— sort 参数只能取这里的值）
OVERVIEW_SORTABLE = {
    "name", "kind", "output_qty", "sale_price",
    "cost_purchase", "cost_selling",
    "margin_purchase", "margin_supply", "profit",
}


def overview_rows(conn, kind_filter: str = "all", *, calculate=None) -> list[dict]:
    """全品牌产品成本总览：ic_recipes + recipes 统一行结构。

    每行：kind('ic_recipe'|'recipe') / id / name / output_qty /
    cost_purchase / cost_selling / sale_price /
    margin_purchase（零售口径：(售价−采购成本)/售价，售价≤0 → None）/
    margin_supply（供货口径：(销售成本−采购成本)/销售成本，销售成本≤0 → None）/
    profit（供货利润：销售成本−采购成本）/ priced（是否已定价）

    kind_filter: 'all' | 'ic_recipe' | 'recipe'
    """
    conn.row_factory = sqlite3.Row
    out: list[dict] = []

    def _row(kind: str, rid: int, name: str, output_qty, sale_price, c: dict) -> dict:
        cp = float(c["cost_purchase"]) if c["cost_purchase"] is not None else None
        cs = float(c["cost_selling"]) if c["cost_selling"] is not None else None
        sp = float(c.get("sale_price", sale_price) or 0)
        return {
            "kind": kind,
            "id": rid,
            "name": name,
            "output_qty": float(c.get("output_qty", output_qty) or 0),
            "cost_purchase": cp,
            "cost_selling": cs,
            "sale_price": sp,
            "margin_purchase": _margin(sp, cp) if cp is not None else None,
            "margin_supply": _margin_selling(cs, cp) if cs is not None and cp is not None else None,
            "profit": round(cs - cp, 2) if cs is not None and cp is not None else None,
            "priced": sp > 0,
            **{key: value for key, value in c.items()
               if key.startswith(("known_subtotal_", "unit_cost_per_kg_"))
               or key in ("missing", "frozen_at", "usable_yield_g", "version_id", "version",
                          "price_at", "cost_mode", "completeness")},
        }

    if kind_filter in ("all", "ic_recipe"):
        for r in conn.execute(
            "SELECT id, name, output_qty, sale_price FROM ic_recipes ORDER BY id"
        ).fetchall():
            c = (calculate(conn, "ic_recipe", r["id"]) if calculate
                 else ic_recipe_cost(conn, int(r["id"])))
            if c is not None:
                out.append(_row("ic_recipe", int(r["id"]), r["name"],
                                r["output_qty"], r["sale_price"], c))

    if kind_filter in ("all", "recipe"):
        for r in conn.execute(
            "SELECT id, name, output_qty, sale_price FROM recipes ORDER BY id"
        ).fetchall():
            c = (calculate(conn, "recipe", r["id"]) if calculate
                 else recipe_cost(conn, int(r["id"])))
            if c is not None:
                out.append(_row("recipe", int(r["id"]), r["name"],
                                r["output_qty"], r["sale_price"], c))

    return out


def sort_overview_rows(rows: list[dict], sort: str, desc: bool = True) -> list[dict]:
    """服务端排序（白名单列）。None 值恒排最后（无论升降序）。"""
    key = sort if sort in OVERVIEW_SORTABLE else "name"
    present = [r for r in rows if r.get(key) is not None]
    missing = [r for r in rows if r.get(key) is None]

    def _k(row: dict):
        v = row.get(key)
        if isinstance(v, str):
            return (0, 0.0, v)
        return (1, float(v), "")

    present.sort(key=_k, reverse=desc)
    return present + missing


def _number(value) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def traced_recipe_cost(snapshot: dict) -> dict:
    """Recompute dual costs from live or frozen BOM inputs, in grams."""
    head = snapshot["head"]
    yield_g = _number(head.get("usable_yield_g"))
    if yield_g is None:
        yield_g = _number(head.get("output_qty"))
        if head.get("output_unit") == "kg" and yield_g is not None:
            yield_g *= 1000
        elif head.get("output_unit") not in ("g", "克"):
            yield_g = None

    missing = set()
    if yield_g is None:
        missing.add("missing_yield")
    elif yield_g <= 0:
        missing.add("zero_yield")
    if not snapshot["lines"]:
        missing.add("empty_bom")

    known = {"purchase": Decimal(0), "supply": Decimal(0)}
    incomplete = set(known) if not snapshot["lines"] else set()
    lines = []
    price_fields = {"purchase": "unit_cost", "supply": "selling_price"}
    for line in snapshot["lines"]:
        issues = set()
        qty = _number(line["qty_per_unit"])
        stock_qty = None
        prices = {}
        partial = dict.fromkeys(known, Decimal(0))
        unknown = set()
        if line.get("source_type") == "ic_recipe":
            referenced = snapshot["referenced_ic_snapshots"].get(str(line["ic_recipe_id"]))
            if referenced is None:
                issues.add("missing_reference")
                unknown.update(known)
            else:
                sub = traced_recipe_cost(referenced)
                issues.update(sub["missing"])
                sub_yield = sub["usable_yield_g"]
                if sub_yield is None or sub_yield <= 0 or qty is None:
                    unknown.update(known)
                else:
                    stock_qty = qty
                    for side in known:
                        batch = sub[f"batch_cost_{side}"]
                        prices[price_fields[side]] = batch / sub_yield if batch is not None else None
                        partial[side] = sub[f"known_subtotal_{side}"] * qty / sub_yield
                        if sub[f"batch_cost_{side}"] is None:
                            unknown.add(side)
        else:
            conversion = _number(line.get("gram_per_unit"))
            if conversion is None or conversion <= 0:
                issues.add("missing_conversion")
                unknown.update(known)
            elif qty is not None:
                stock_qty = qty / conversion
            if line.get("sku") is None:
                issues.add("missing_item")
                unknown.update(known)
            for side, field in price_fields.items():
                price = _number(line.get(field))
                price_state = line.get("price_state", {}).get(field)
                if price == 0 and price_state != "configured_zero":
                    price_state = "unknown"
                    price = None
                prices[field] = price
                if price is None:
                    issues.add(f"unknown_{side}_price" if price_state == "unknown" else f"missing_{side}_price")
                    unknown.add(side)
                if side not in unknown and qty is not None:
                    partial[side] = qty * price / conversion
        if qty is None or qty <= 0:
            issues.add("invalid_quantity")
            unknown.update(known)
            partial = dict.fromkeys(known, Decimal(0))

        missing.update(issues)
        incomplete.update(unknown)
        for side in known:
            known[side] += partial[side]
        lines.append({
            **line,
            **prices,
            "missing": sorted(issues),
            "qty_stock_units": stock_qty,
            "cost_purchase": None if "purchase" in unknown else partial["purchase"],
            "cost_selling": None if "supply" in unknown else partial["supply"],
            **{f"known_subtotal_{side}": value for side, value in partial.items()},
        })

    result = {
        "usable_yield_g": yield_g,
        "missing": sorted(missing),
        "lines": lines,
        "price_fields": price_fields,
        "frozen_at": snapshot.get("cost_freeze", {}).get("at"),
        "price_at": snapshot.get("cost_freeze", {}).get("at") or snapshot.get("price_at"),
        "cost_mode": "frozen" if snapshot.get("cost_freeze") else "live",
        "completeness": "incomplete" if missing else "complete",
        "version_id": snapshot.get("cost_version", {}).get("version_id"),
        "version": snapshot.get("cost_version", {}).get("version"),
        "output_qty": head.get("output_qty"),
    }
    for side, subtotal in known.items():
        batch_cost = None if side in incomplete else subtotal
        result[f"known_subtotal_{side}"] = subtotal
        result[f"batch_cost_{side}"] = batch_cost
        result[f"unit_cost_per_kg_{side}"] = (
            batch_cost * 1000 / yield_g
            if yield_g is not None and yield_g > 0 and batch_cost is not None
            else None
        )

    cp, cs = result["batch_cost_purchase"], result["batch_cost_supply"]
    sale_price = float(head.get("sale_price") or 0)
    return {
        **result,
        "sale_price": sale_price,
        "cost_purchase": cp,
        "cost_selling": cs,
        "margin_purchase": _margin(sale_price, cp) if cp is not None else None,
        "margin_selling": _margin_selling(cs, cp) if cp is not None and cs is not None else None,
        "profit": round(_profit(cs, cp), 2) if cp is not None and cs is not None else None,
    }
