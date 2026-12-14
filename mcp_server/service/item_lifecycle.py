"""Gene 品项生命周期 MCP 写服务（Issue #69 / #75）。

复用 canonical_pure / store_ordering_pure / item_routing_pure，不开放全局
``/api/v1/canonical*`` 写 path。写操作要求：
  - 显式仓库白名单（拒绝 ``allowed_warehouses is None``）
  - 经典 token 绑定活跃非管理员 ``bound_actor_id``
  - 操作者对目标仓持有对应 ``item.lifecycle.*`` 权限点
  - 禁止改 ``items.is_active``（下架只改 ``is_orderable``）
  - Issue #75：受权仓内可审计地同步已绑定分类，并维护主档采购成本 /
    门店售价（须显式 warehouse_codes；通用 fanout 仍不改已有 category_id）
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from typing import Any

import blueprints.canonical_pure as cp
import blueprints.item_routing_pure as irp
import blueprints.store_ordering_pure as sop
import config
from db import migrate_warehouse_db_columns
from mcp_server.data.master import resolve_warehouse
from mcp_server.data.unit_of_work import master_connection
from mcp_server.infra.errors import ForbiddenError, NotFoundError, ValidationError
from mcp_server.service.auth import AuthContext, check_warehouse
from mcp_server.service.store_order_writes import _require_actor_permission
from warehouse_paths import resolve_warehouse_path

_UPDATE_FIELDS = frozenset({
    "name", "unit", "gram_per_unit", "aux_unit", "aux_rate",
    "category_code", "barcode",
    "selling_price", "unit_cost",
})
_PRICE_WRITE_CODES = {
    "unit_cost": "item.lifecycle.cost.edit",
    "selling_price": "item.lifecycle.store_supply.edit",
}
_PRICE_FIELDS = frozenset(_PRICE_WRITE_CODES)
_FORBIDDEN_UPDATE = frozenset({
    "status", "quantity", "safety_stock",
    "is_active", "canonical_sku", "id",
})


_PRICE_READ_CODES = {
    "unit_cost": "item.lifecycle.cost.view",
    "selling_price": "item.lifecycle.store_supply.view",
}


def _project_prices(ctx: AuthContext, value, *, actor_fields=None):
    """Apply read grants even to before/after snapshots returned by a write."""
    if not ctx.managed_access and ctx.permission_codes is None:
        return value
    if isinstance(value, dict):
        held = ctx.permission_codes or frozenset()
        if ctx.managed_access:
            held = held.intersection(actor_fields or ())
        return {key: _project_prices(ctx, member, actor_fields=actor_fields)
                for key, member in value.items()
                if key not in _PRICE_READ_CODES or _PRICE_READ_CODES[key] in held}
    if isinstance(value, list):
        return [_project_prices(ctx, member, actor_fields=actor_fields) for member in value]
    return value


def _project_aliases(item, warehouses):
    if "aliases" not in item:
        return item
    return {**item, "aliases": [alias for alias in item["aliases"]
                               if not alias["warehouse_code"] or alias["warehouse_code"] in warehouses]}


def _managed_subject_scope(ctx, conn, canonical_id, tenant_id, *, establishing=None):
    if not ctx.managed_access:
        return
    item = conn.execute(
        "SELECT tenant_id FROM canonical_items WHERE id=?", (canonical_id,),
    ).fetchone()
    if item is None or item[0] != tenant_id:
        raise ForbiddenError("forbidden_canonical_scope")
    source = irp.get_routing(conn, canonical_id)
    if source:
        _require_warehouses(ctx, source)
        if establishing is not None and source != establishing:
            # Changing the origin may affect stores outside the old or new scope.
            raise ForbiddenError("forbidden_source_reassignment")
        return source
    origin = conn.execute(
        "SELECT warehouse_code FROM access_canonical_origins WHERE canonical_id=?",
        (canonical_id,),
    ).fetchone()
    if origin is None or not check_warehouse(ctx, origin[0]):
        raise ForbiddenError("forbidden_canonical_scope")
    if establishing is not None and origin[0] != establishing:
        raise ForbiddenError("forbidden_source_reassignment")
    return origin[0]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _require_write_scope(ctx: AuthContext) -> list[str]:
    if ctx.read_only:
        raise ForbiddenError("forbidden_read_only")
    codes = ctx.allowed_warehouses
    if codes is None:
        raise ForbiddenError("forbidden_unscoped_write")
    if not codes:
        raise ForbiddenError("forbidden_warehouse")
    return list(codes)


def _resolve_write_actor(ctx: AuthContext, conn, actor_id: object) -> tuple[int, int, str]:
    bound = ctx.bound_actor_id
    if bound is None:
        raise ForbiddenError("forbidden_unbound_actor")
    try:
        bound_id = int(bound)
    except (TypeError, ValueError):
        raise ForbiddenError("forbidden_unbound_actor") from None
    if bound_id <= 0:
        raise ForbiddenError("forbidden_unbound_actor")

    if actor_id is not None and str(actor_id).strip() != "":
        try:
            presented = int(actor_id)
        except (TypeError, ValueError):
            raise ValidationError("actor_id required") from None
        if presented != bound_id:
            raise ForbiddenError("forbidden_actor_mismatch")

    row = conn.execute(
        "SELECT id, username, is_active, tenant_id, is_admin FROM users WHERE id=?",
        (bound_id,),
    ).fetchone()
    if row is None or not row["is_active"]:
        raise ForbiddenError("forbidden_actor")
    if bool(row["is_admin"]):
        raise ForbiddenError("forbidden_admin_actor")
    return int(row["id"]), int(row["tenant_id"]), str(row["username"])



def _require_warehouses(ctx: AuthContext, *codes: str) -> None:
    for code in codes:
        if not code or not check_warehouse(ctx, code):
            raise ForbiddenError("forbidden_warehouse")


def _open_warehouse(db_path: str) -> sqlite3.Connection:
    path = resolve_warehouse_path(db_path, config.BASE_DIR, db_dir=config.DB_DIR)
    migrate_warehouse_db_columns(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _warehouse_row(conn, code: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT code, db_path, warehouse_type, tenant_id FROM warehouses WHERE code=?",
        (code,),
    ).fetchone()
    if row is None:
        raise NotFoundError("warehouse_not_found")
    return row


def _assert_dc(conn, code: str, tenant_id: int) -> sqlite3.Row:
    row = _warehouse_row(conn, code)
    if int(row["tenant_id"]) != tenant_id:
        raise ForbiddenError("forbidden_actor_permission")
    if row["warehouse_type"] != "distribution_center":
        raise ValidationError("source_warehouse must be distribution_center")
    return row


def _assert_store(conn, code: str, tenant_id: int) -> sqlite3.Row:
    row = _warehouse_row(conn, code)
    if int(row["tenant_id"]) != tenant_id:
        raise ForbiddenError("forbidden_actor_permission")
    if row["warehouse_type"] != "storefront":
        raise ValidationError("target store must be storefront")
    return row


def _audit(
    conn,
    *,
    actor_id: int,
    username: str,
    action: str,
    canonical_id: int | None,
    warehouses: list[str],
    detail: dict[str, Any],
    commit: bool = True,
) -> None:
    """Append master.item_lifecycle_audit（表由 migrate 幂等创建）。"""
    _ensure_audit_table(conn)
    conn.execute(
        """INSERT INTO item_lifecycle_audit
           (actor_id, username, action, canonical_id, warehouse_codes_json,
            detail_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            actor_id,
            username,
            action,
            canonical_id,
            json.dumps(sorted(warehouses), ensure_ascii=False),
            json.dumps(detail, ensure_ascii=False),
            _now(),
        ),
    )
    if commit:
        conn.commit()


def _ensure_audit_table(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS item_lifecycle_audit (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               actor_id INTEGER NOT NULL,
               username TEXT,
               action TEXT NOT NULL,
               canonical_id INTEGER,
               warehouse_codes_json TEXT,
               detail_json TEXT,
               created_at TEXT NOT NULL
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_item_lifecycle_audit_created "
        "ON item_lifecycle_audit(created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_item_lifecycle_audit_canonical "
        "ON item_lifecycle_audit(canonical_id)"
    )


def _fanout_to(
    master_conn,
    warehouse_codes: list[str],
    canonical_ids: list[int],
    *,
    actor_id: int,
    summary: str,
) -> dict:
    wh_db_map: dict[str, sqlite3.Connection] = {}
    try:
        for code in warehouse_codes:
            wh = resolve_warehouse(code)
            if wh is None:
                raise NotFoundError("warehouse_not_found")
            wh_db_map[code] = _open_warehouse(wh["db_path"])
        return cp.fanout_canonical_items(
            master_conn,
            wh_db_map,
            canonical_ids=canonical_ids,
            warehouse_codes=list(warehouse_codes),
            action="overwrite",
            force=False,
            started_by=actor_id,
            summary=summary,
        )
    except ValueError as e:
        raise ValidationError(str(e)) from None
    finally:
        for c in wh_db_map.values():
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass


# ── reads ─────────────────────────────────────────────────────────────

def _actor_can(conn, ctx, tenant, warehouse, code):
    try:
        _require_actor_permission(conn, ctx.bound_actor_id, tenant, [warehouse], code, managed=True)
    except ForbiddenError:
        return False
    return True


def _actor_price_fields(conn, ctx, tenant, warehouse):
    return {code for code in set(_PRICE_READ_CODES.values()).intersection(ctx.permission_codes or ())
            if _actor_can(conn, ctx, tenant, warehouse, code)}


def _managed_read_scope(conn, ctx):
    warehouse_codes = ctx.allowed_warehouses
    if not warehouse_codes or not ctx.bound_actor_id:
        raise ForbiddenError("forbidden_canonical_scope")
    params = ",".join("?" for _ in warehouse_codes)
    rows = conn.execute(
        f"""SELECT w.code, w.warehouse_type, w.tenant_id
              FROM warehouses w
              JOIN users u ON u.id=? AND u.tenant_id=w.tenant_id
               AND u.is_active=1 AND u.is_admin=0
              JOIN tenants t ON t.id=w.tenant_id AND t.status='active'
             WHERE w.code IN ({params})""", (ctx.bound_actor_id, *warehouse_codes),
    ).fetchall()
    if not rows or {row["code"] for row in rows} != set(warehouse_codes):
        raise ForbiddenError("forbidden_canonical_scope")
    tenant = rows[0]["tenant_id"]
    visible = [row for row in rows if _actor_can(
        conn, ctx, tenant, row["code"], "item.lifecycle.view",
    )]
    sources = tuple(row["code"] for row in visible if row["warehouse_type"] == "distribution_center")
    if not sources:
        raise ForbiddenError("forbidden_canonical_scope")
    return tenant, sources, tuple(row["code"] for row in visible)


def _managed_items_query(tenant, sources):
    """Use the current route, falling back only to a recorded managed origin."""
    params = ",".join("?" for _ in sources)
    return f"""
        WITH scoped_items AS (
            SELECT c.*, coalesce(r.fulfillment_warehouse_code,o.warehouse_code) AS scoped_source
              FROM canonical_items c
              LEFT JOIN item_routing r ON r.canonical_id=c.id AND r.tenant_id=c.tenant_id
              LEFT JOIN access_canonical_origins o ON o.canonical_id=c.id
             WHERE c.tenant_id=?
               AND coalesce(r.fulfillment_warehouse_code,o.warehouse_code) IN ({params})
        )
    """, [tenant, *sources]


def list_items(
    ctx: AuthContext,
    *,
    status: str | None = None,
    category_code: str | None = None,
    q: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict:
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    filters = {"status": status or None, "category_code": category_code or None, "q": q or None}
    with master_connection(read_only=True) as conn:
        if ctx.managed_access:
            conn.execute("BEGIN")
            tenant, sources, _ = _managed_read_scope(conn, ctx)
            scope, params = _managed_items_query(tenant, sources)
            where, filter_params = cp.build_canonical_filter(**filters)
            params.extend(filter_params)
            total = conn.execute(scope + "SELECT count(*) FROM scoped_items" + where, params).fetchone()[0]
            rows = conn.execute(
                scope + "SELECT * FROM scoped_items" + where + " ORDER BY id LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            visible_fields = {source: _actor_price_fields(conn, ctx, tenant, source)
                              for source in {row["scoped_source"] for row in rows}}
            items = []
            for row in rows:
                item = dict(row)
                source = item.pop("scoped_source")
                items.append(_project_prices(ctx, item, actor_fields=visible_fields[source]))
        else:
            items = _project_prices(ctx, cp.list_canonical_items(conn, **filters, limit=limit, offset=offset))
            total = cp.count_canonical_items(conn, **filters)
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": total > offset + len(items),
    }


def get_detail(ctx: AuthContext, canonical_id: int) -> dict:
    with master_connection(read_only=True) as conn:
        warehouse_codes = None
        if ctx.managed_access:
            conn.execute("BEGIN")
            tenant, sources, warehouse_codes = _managed_read_scope(conn, ctx)
            scope, params = _managed_items_query(tenant, sources)
            match = conn.execute(scope + "SELECT scoped_source FROM scoped_items WHERE id=?",
                                 (*params, canonical_id)).fetchone()
            if match is None:
                raise NotFoundError("canonical_not_found")
            route = match[0]
        else:
            route = irp.get_routing(conn, int(canonical_id))
        try:
            detail = cp.get_canonical_item_detail(conn, int(canonical_id))
        except ValueError as e:
            raise NotFoundError(str(e)) from None
        source_fields = None
        if ctx.managed_access:
            source_fields = _actor_price_fields(conn, ctx, tenant, route)
            detail = _project_aliases(detail, warehouse_codes)
        detail = _project_prices(ctx, detail, actor_fields=source_fields)
        raw = cp.collect_bindings(
            conn,
            warehouse_types=cp.BINDING_ALL_TYPES,
            read_only=True,
            base_dir=ctx.warehouse_base_dir,
            warehouse_codes=warehouse_codes,
            canonical_id=canonical_id,
        )
    matching: list[dict] = []
    for wh_code, rows in raw.items():
        if ctx.allowed_warehouses is not None and wh_code not in ctx.allowed_warehouses:
            continue
        for r in rows:
            if r.get("canonical_id") == int(canonical_id):
                matching.append({"warehouse_code": wh_code, **r})
    if route is not None and ctx.allowed_warehouses is not None and route not in ctx.allowed_warehouses:
        route = None
    return {
        "canonical": detail,
        "bindings": _project_prices(ctx, matching),
        "bound_warehouse_count": len({m["warehouse_code"] for m in matching}),
        "source_warehouse_code": route,
    }


# ── writes ────────────────────────────────────────────────────────────

def create_item(
    ctx: AuthContext,
    *,
    actor_id: object,
    name: str,
    unit: str,
    category_code: str | None = None,
    gram_per_unit: float = 0,
    aux_unit: str | None = None,
    aux_rate: float = 0,
    barcode: str | None = None,
) -> dict:
    scope = _require_write_scope(ctx)
    if not name or not str(name).strip():
        raise ValidationError("name required")
    if not unit or not str(unit).strip():
        raise ValidationError("unit required")
    with master_connection() as conn:
        actor, tenant_id, username = _resolve_write_actor(ctx, conn, actor_id)
        _require_actor_permission(
            conn, actor, tenant_id, scope, "item.lifecycle.create", managed=ctx.managed_access,
        )
        origin = None
        if ctx.managed_access:
            # Current item routing uses tenant 1 and a single authoritative DC.
            candidates = conn.execute(
                "SELECT code FROM warehouses WHERE tenant_id=? AND warehouse_type='distribution_center'",
                (tenant_id,),
            )
            sources = [row[0] for row in candidates if row[0] in scope]
            if tenant_id != 1 or len(sources) != 1:
                raise ForbiddenError("one_fulfillment_origin_required")
            origin = sources[0]
        try:
            row = cp.create_canonical_item(
                conn,
                name=str(name).strip(),
                unit=str(unit).strip(),
                category_code=category_code,
                gram_per_unit=float(gram_per_unit or 0),
                aux_unit=aux_unit,
                aux_rate=float(aux_rate or 0),
                barcode=barcode,
                status="active",
                selling_price=None,
                unit_cost=None,
                created_from="item_lifecycle",
                created_by=actor,
                commit=not ctx.managed_access,
            )
        except ValueError as e:
            raise ValidationError(str(e)) from None
        if origin:
            conn.execute("INSERT INTO access_canonical_origins VALUES (?, ?)", (row["id"], origin))
        _audit(
            conn,
            actor_id=actor,
            username=username,
            action="item_lifecycle.create",
            canonical_id=int(row["id"]),
            warehouses=scope,
            detail={"name": row["name"], "unit": row["unit"], "sku": row["canonical_sku"]},
        )
    return _project_prices(ctx, {"applied": True, "canonical": row})


def _normalize_price(field: str, raw: Any) -> float:
    if raw is None or (isinstance(raw, str) and not str(raw).strip()):
        raise ValidationError(f"{field} required")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValidationError(f"{field} must be a number") from None
    if not math.isfinite(val):
        raise ValidationError(f"{field} must be a finite number")
    if val < 0:
        raise ValidationError(f"{field} must be non-negative")
    if field == "selling_price" and val <= 0:
        raise ValidationError("selling_price must be positive")
    return val


def _resolve_local_category_id(
    wh_conn: sqlite3.Connection,
    *,
    warehouse_code: str,
    category_code: str,
    category_name: str | None,
) -> int:
    """Resolve exactly one local category; missing/conflict → ValidationError.

    Prefer unique ``canonical_code`` match. Name fallback only accepts rows whose
    ``canonical_code`` is empty; a same-name row already mapped to another code
    is a conflict, not a silent rematch.
    """
    wh_conn.row_factory = sqlite3.Row
    by_code = wh_conn.execute(
        "SELECT id FROM categories WHERE canonical_code=? ORDER BY id ASC",
        (category_code,),
    ).fetchall()
    if len(by_code) > 1:
        raise ValidationError(
            f"category_mapping_conflict:{warehouse_code}:{category_code}"
        )
    if len(by_code) == 1:
        return int(by_code[0]["id"])
    if category_name:
        by_name = wh_conn.execute(
            """SELECT id, canonical_code FROM categories
               WHERE name=? ORDER BY id ASC""",
            (category_name,),
        ).fetchall()
        if not by_name:
            raise ValidationError(
                f"category_mapping_missing:{warehouse_code}:{category_code}"
            )
        usable = [
            r for r in by_name
            if not (r["canonical_code"] or "").strip()
        ]
        conflicting = [
            r for r in by_name
            if (r["canonical_code"] or "").strip()
            and str(r["canonical_code"]) != str(category_code)
        ]
        if conflicting or len(usable) != 1:
            raise ValidationError(
                f"category_mapping_conflict:{warehouse_code}:{category_code}"
            )
        return int(usable[0]["id"])
    raise ValidationError(f"category_mapping_missing:{warehouse_code}:{category_code}")


def _load_binding_row(
    wh_conn: sqlite3.Connection,
    canonical_id: int,
    *,
    include_alias: bool = False,
) -> sqlite3.Row | None:
    wh_conn.row_factory = sqlite3.Row
    if include_alias:
        return wh_conn.execute(
            """SELECT id, category_id, unit_cost, selling_price, quantity, is_active,
                      is_orderable, sku, canonical_id, updated_at,
                      COALESCE(is_alias, 0) AS is_alias
               FROM items WHERE canonical_id=?
               ORDER BY COALESCE(is_alias, 0) ASC, id ASC LIMIT 1""",
            (int(canonical_id),),
        ).fetchone()
    return wh_conn.execute(
        """SELECT id, category_id, unit_cost, selling_price, quantity, is_active,
                  is_orderable, sku, canonical_id, updated_at,
                  COALESCE(is_alias, 0) AS is_alias
           FROM items WHERE canonical_id=? AND COALESCE(is_alias, 0)=0
           ORDER BY id ASC LIMIT 1""",
        (int(canonical_id),),
    ).fetchone()


def _bound_warehouse_codes(master_conn, canonical_id: int, tenant_id: int, *, storefront_only=False) -> list[str]:
    """Warehouses with any binding, including an alias of this canonical item."""
    stores: list[str] = []
    rows = master_conn.execute(
        """SELECT code, db_path FROM warehouses
           WHERE tenant_id=? AND (?=0 OR warehouse_type='storefront')
           ORDER BY code""",
        (tenant_id, storefront_only),
    ).fetchall()
    for row in rows:
        wh_conn = _open_warehouse(row["db_path"])
        try:
            if _load_binding_row(
                wh_conn, canonical_id, include_alias=True,
            ) is not None:
                stores.append(str(row["code"]))
        finally:
            wh_conn.close()
    return stores


def _assert_price_store_scope(ctx: AuthContext, master_conn, cid: int, tenant_id: int, targets: list[str]) -> None:
    for store_code in _bound_warehouse_codes(master_conn, cid, tenant_id, storefront_only=True):
        if not check_warehouse(ctx, store_code):
            raise ForbiddenError("forbidden_price_affects_store" if ctx.managed_access
                                 else f"forbidden_price_affects_store:{store_code}")
        if store_code not in targets:
            raise ValidationError(f"price_requires_explicit_store:{store_code}")


def _update_master_fields(master_conn, canonical_id: int, fields: dict[str, Any]) -> dict:
    """Apply whitelist fields without committing (caller owns the transaction)."""
    if not fields:
        return cp.get_canonical_item_detail(master_conn, canonical_id)
    # Reuse validation from canonical_pure, then rewrite without its commit.
    allowed = {
        "name", "unit", "gram_per_unit", "aux_unit", "aux_rate",
        "category_code", "barcode", "selling_price", "unit_cost",
    }
    bad = set(fields) - allowed
    if bad:
        raise ValidationError(f"unsupported fields: {sorted(bad)}")
    payload = dict(fields)
    for pf in _PRICE_FIELDS:
        if pf in payload:
            payload[pf] = _normalize_price(pf, payload[pf])
    # §1.8.2：gram_per_unit = aux_rate if aux_unit=='克' else 0（扇出口径）。
    if "aux_unit" in payload or "aux_rate" in payload:
        existing = master_conn.execute(
            "SELECT aux_unit, aux_rate FROM canonical_items WHERE id=?",
            (canonical_id,),
        ).fetchone()
        if existing is None:
            raise NotFoundError("canonical_not_found")
        new_aux_unit = (
            payload["aux_unit"] if "aux_unit" in payload else existing["aux_unit"]
        )
        if "aux_rate" in payload:
            new_aux_rate = float(payload["aux_rate"] or 0)
        else:
            new_aux_rate = float(existing["aux_rate"] or 0)
        payload["gram_per_unit"] = new_aux_rate if new_aux_unit == "克" else 0.0
    payload["updated_at"] = _now()
    set_clause = ", ".join(f"{k}=?" for k in payload)
    cur = master_conn.execute(
        f"UPDATE canonical_items SET {set_clause} WHERE id=?",
        (*payload.values(), canonical_id),
    )
    if cur.rowcount == 0:
        raise NotFoundError("canonical_not_found")
    return cp.get_canonical_item_detail(master_conn, canonical_id)


def _restore_binding(db_path: str, item_id: int, before: dict[str, Any]) -> None:
    """Restore binding via a fresh connection, including original updated_at (may be NULL)."""
    last_exc: Exception | None = None
    for _ in range(8):
        conn = _open_warehouse(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE items
                   SET category_id=?, unit_cost=?, selling_price=?, updated_at=?
                   WHERE id=?""",
                (
                    before["category_id"],
                    before["unit_cost"],
                    before["selling_price"],
                    before.get("updated_at"),
                    item_id,
                ),
            )
            conn.commit()
            return
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    raise ValidationError(f"binding_restore_failed:{last_exc}")


def update_item(
    ctx: AuthContext,
    *,
    actor_id: object,
    canonical_id: int,
    fields: dict[str, Any],
    warehouse_codes: list[str] | None = None,
    sync_binding_category: bool = False,
) -> dict:
    """Update master whitelist fields; optionally sync category/prices to bindings.

    Issue #75：价格与已绑定分类同步必须给出 ``warehouse_codes``。校验全部通过后
    再写主档与目标仓；缺映射 / 越权 / 无绑定 → 明确失败且不做部分写入。
    不改 SKU、库存、可订、启停、路由与订单历史。
    """
    _require_write_scope(ctx)
    bad = set(fields) & _FORBIDDEN_UPDATE
    if bad:
        raise ForbiddenError("forbidden_field")
    unknown = set(fields) - _UPDATE_FIELDS
    if unknown:
        raise ValidationError(f"unsupported fields: {sorted(unknown)}")
    clean = {k: v for k, v in fields.items() if k in _UPDATE_FIELDS}
    targets = [
        str(c).strip() for c in (warehouse_codes or []) if str(c).strip()
    ]
    price_fields = sorted(set(clean) & _PRICE_FIELDS)
    if ctx.permission_codes is not None or ctx.managed_access:
        for field in price_fields:
            if _PRICE_WRITE_CODES[field] not in (ctx.permission_codes or ()):
                raise ForbiddenError(f"forbidden_field:{field}")
    want_price = bool(price_fields)
    want_category_sync = bool(sync_binding_category) or ("category_code" in clean)
    if want_price or want_category_sync:
        if not targets:
            raise ValidationError(
                "warehouse_codes required to sync binding category or prices"
            )
    if not clean and not (want_category_sync and targets):
        raise ValidationError("no fields to update")
    if targets:
        _require_warehouses(ctx, *targets)

    for pf in price_fields:
        clean[pf] = _normalize_price(pf, clean[pf])

    cid = int(canonical_id)
    wh_db_map: dict[str, sqlite3.Connection] = {}
    try:
        with master_connection() as conn:
            actor, tenant_id, username = _resolve_write_actor(ctx, conn, actor_id)
            perm_targets = targets or list(ctx.allowed_warehouses or [])
            _require_actor_permission(
                conn, actor, tenant_id, perm_targets, "item.lifecycle.update", managed=ctx.managed_access,
            )
            source = None
            if ctx.managed_access:
                source = _managed_subject_scope(ctx, conn, cid, tenant_id)
                impacted = _bound_warehouse_codes(conn, cid, tenant_id)
                _require_warehouses(ctx, *impacted)
                _require_actor_permission(
                    conn, actor, tenant_id, sorted(set(perm_targets) | set(impacted)),
                    "item.lifecycle.update", managed=True,
                )
            existing = conn.execute(
                "SELECT * FROM canonical_items WHERE id=?", (cid,),
            ).fetchone()
            if existing is None:
                raise NotFoundError("canonical_not_found")
            before_master = {
                "category_code": existing["category_code"],
                "unit_cost": existing["unit_cost"],
                "selling_price": existing["selling_price"],
            }

            freeze_store_conns: dict[str, sqlite3.Connection] = {}
            if want_price:
                # 冻结本租户全部门店仓，阻止并发 publish 在检查后建出范围外绑定。
                scoped_stores = conn.execute(
                    """SELECT code, db_path FROM warehouses
                       WHERE warehouse_type='storefront' AND tenant_id=?
                       ORDER BY code""",
                    (tenant_id,),
                ).fetchall()
                for srow in scoped_stores:
                    scode = str(srow["code"])
                    sconn = _open_warehouse(srow["db_path"])
                    try:
                        sconn.execute("BEGIN IMMEDIATE")
                    except sqlite3.OperationalError as e:
                        sconn.close()
                        for c in freeze_store_conns.values():
                            c.rollback()
                            c.close()
                        raise ValidationError(f"warehouse_busy:{scode}:{e}") from None
                    freeze_store_conns[scode] = sconn
                wh_db_map.update(freeze_store_conns)
                _assert_price_store_scope(ctx, conn, cid, tenant_id, targets)

            planned: list[dict[str, Any]] = []
            if targets and (want_price or want_category_sync):
                code_to_name = {
                    r["code"]: r["name"]
                    for r in conn.execute(
                        "SELECT code, name FROM canonical_categories"
                    ).fetchall()
                }
                for code in targets:
                    wh_row = _warehouse_row(conn, code)
                    if int(wh_row["tenant_id"]) != tenant_id:
                        raise ForbiddenError("forbidden_actor_permission")
                    wh = resolve_warehouse(code)
                    if wh is None:
                        raise NotFoundError("warehouse_not_found")
                    if code in wh_db_map:
                        wh_conn = wh_db_map[code]
                    else:
                        wh_conn = _open_warehouse(wh["db_path"])
                        # 先占写锁，避免部分仓已 commit、他仓因锁失败留下半写入。
                        try:
                            wh_conn.execute("BEGIN IMMEDIATE")
                        except sqlite3.OperationalError as e:
                            for c in wh_db_map.values():
                                c.rollback()
                            wh_conn.close()
                            raise ValidationError(
                                f"warehouse_busy:{code}:{e}"
                            ) from None
                        wh_db_map[code] = wh_conn
                    binding = _load_binding_row(
                        wh_conn, cid, include_alias=True,
                    )
                    if binding is None:
                        for c in wh_db_map.values():
                            c.rollback()
                        raise ValidationError(
                            f"binding_not_found:{code}"
                        )
                    is_alias = int(binding["is_alias"] or 0) == 1
                    is_store = wh_row["warehouse_type"] == "storefront"
                    # 门店在改价场景只需确认影响面；仅别名绑定也可。
                    if is_store and want_price and not want_category_sync:
                        continue
                    if want_category_sync and is_alias:
                        for c in wh_db_map.values():
                            c.rollback()
                        raise ValidationError(f"primary_binding_required:{code}")
                    prior_updated = binding["updated_at"]
                    plan: dict[str, Any] = {
                        "warehouse_code": code,
                        "db_path": wh["db_path"],
                        "item_id": int(binding["id"]),
                        "is_storefront": bool(is_store),
                        "before": {
                            "category_id": binding["category_id"],
                            "unit_cost": float(binding["unit_cost"] or 0),
                            "selling_price": float(binding["selling_price"] or 0),
                            "quantity": float(binding["quantity"] or 0),
                            "is_active": int(binding["is_active"] or 0),
                            "is_orderable": int(binding["is_orderable"] or 0),
                            "sku": binding["sku"],
                            "updated_at": prior_updated,
                        },
                    }
                    if want_category_sync:
                        cat_code = clean.get(
                            "category_code", existing["category_code"]
                        )
                        if not cat_code:
                            raise ValidationError("category_code required for sync")
                        plan["category_id"] = _resolve_local_category_id(
                            wh_conn,
                            warehouse_code=code,
                            category_code=str(cat_code),
                            category_name=code_to_name.get(str(cat_code)),
                        )
                    # 订货价取履约仓正售价：价格只写非门店绑定。
                    if not is_store:
                        if "unit_cost" in clean:
                            plan["unit_cost"] = clean["unit_cost"]
                        if "selling_price" in clean:
                            plan["selling_price"] = clean["selling_price"]
                    if "category_id" in plan or "unit_cost" in plan or "selling_price" in plan:
                        planned.append(plan)

            # Check the final impact set under the established warehouse locks,
            # before touching master data, warehouse rows or the audit ledger.
            if want_price:
                _assert_price_store_scope(ctx, conn, cid, tenant_id, targets)
                if ctx.managed_access:
                    affected = set(_bound_warehouse_codes(conn, cid, tenant_id))
                    affected.update([source, *targets])
                    warehouses = sorted(affected)
                    _require_warehouses(ctx, *warehouses)
                    for field in price_fields:
                        try:
                            _require_actor_permission(
                                conn, actor, tenant_id, warehouses,
                                _PRICE_WRITE_CODES[field], managed=True,
                            )
                        except ForbiddenError:
                            raise ForbiddenError(f"forbidden_actor_field:{field}") from None

            applied_bindings: list[dict[str, Any]] = []
            for plan in planned:
                wh_conn = wh_db_map[plan["warehouse_code"]]
                sets: list[str] = []
                params: list[Any] = []
                changed: dict[str, Any] = {}
                if "category_id" in plan:
                    sets.append("category_id=?")
                    params.append(plan["category_id"])
                    changed["category_id"] = plan["category_id"]
                if "unit_cost" in plan:
                    sets.append("unit_cost=?")
                    params.append(plan["unit_cost"])
                    changed["unit_cost"] = plan["unit_cost"]
                if "selling_price" in plan:
                    sets.append("selling_price=?")
                    params.append(plan["selling_price"])
                    changed["selling_price"] = plan["selling_price"]
                if not sets:
                    continue
                sets.append("updated_at=?")
                params.append(_now())
                params.append(plan["item_id"])
                wh_conn.execute(
                    f"UPDATE items SET {', '.join(sets)} WHERE id=?",
                    params,
                )
                check = wh_conn.execute(
                    """SELECT quantity, is_active, is_orderable, sku, category_id,
                              unit_cost, selling_price
                       FROM items WHERE id=?""",
                    (plan["item_id"],),
                ).fetchone()
                before = plan["before"]
                if (
                    float(check["quantity"] or 0) != before["quantity"]
                    or int(check["is_active"] or 0) != before["is_active"]
                    or int(check["is_orderable"] or 0) != before["is_orderable"]
                    or check["sku"] != before["sku"]
                ):
                    for c in wh_db_map.values():
                        c.rollback()
                    raise ValidationError("binding_identity_guard_failed")
                plan["changed"] = changed
                plan["after"] = {
                    "category_id": int(check["category_id"]),
                    "unit_cost": float(check["unit_cost"] or 0),
                    "selling_price": float(check["selling_price"] or 0),
                    "quantity": float(check["quantity"] or 0),
                    "is_active": int(check["is_active"] or 0),
                    "is_orderable": int(check["is_orderable"] or 0),
                    "sku": check["sku"],
                }
                applied_bindings.append({
                    "warehouse_code": plan["warehouse_code"],
                    "item_id": plan["item_id"],
                    "before": before,
                    "after": plan["after"],
                    "changed": changed,
                })

            committed_codes: list[str] = []
            master_committed = False
            try:
                row = (
                    _update_master_fields(conn, cid, dict(clean))
                    if clean
                    else cp.get_canonical_item_detail(conn, cid)
                )
                canonical_fields = _actor_price_fields(conn, ctx, tenant_id, source) if source else None
                if source:
                    visible_alias_warehouses = {alias["warehouse_code"] for alias in row.get("aliases", [])
                                                if alias["warehouse_code"]}
                    row = _project_aliases(row, {code for code in visible_alias_warehouses
                                                 if check_warehouse(ctx, code) and _actor_can(
                                                     conn, ctx, tenant_id, code, "item.lifecycle.view",
                                                 )})
                projected_bindings = []
                for binding in applied_bindings:
                    fields = _actor_price_fields(conn, ctx, tenant_id, binding["warehouse_code"]) if source else None
                    projected_bindings.append(_project_prices(ctx, binding, actor_fields=fields))
                result = {
                    "applied": True,
                    "canonical": _project_prices(ctx, row, actor_fields=canonical_fields),
                    "bindings": projected_bindings,
                }
                # commit 前最后一次影响面检查：若期间有新门店绑定，拒绝并回滚未提交写。
                if want_price:
                    _assert_price_store_scope(ctx, conn, cid, tenant_id, targets)
                _audit(
                    conn,
                    actor_id=actor,
                    username=username,
                    action="item_lifecycle.update",
                    canonical_id=cid,
                    warehouses=targets or perm_targets,
                    detail={
                        "fields": sorted(clean),
                        "warehouse_codes": targets,
                        "sync_binding_category": bool(want_category_sync and targets),
                        "before_master": before_master,
                        "bindings": [
                            {
                                "warehouse_code": b["warehouse_code"],
                                "item_id": b["item_id"],
                                "changed": b["changed"],
                            }
                            for b in applied_bindings
                        ],
                    },
                    commit=False,
                )
                # 非门店写入可先落盘；门店写入留在冻结事务内，待主库 commit
                # 成功后再提交，避免「门店 commit → 重加锁」空窗被并发抢锁。
                write_codes = {p["warehouse_code"] for p in planned}
                # 按仓类型延迟门店提交（含仅分类同步、未进价格冻结集的路径）。
                store_write_codes = {
                    p["warehouse_code"] for p in planned if p.get("is_storefront")
                }
                non_store_write_codes = write_codes - store_write_codes
                for code in non_store_write_codes:
                    wh_db_map[code].commit()
                    committed_codes.append(code)
                conn.commit()
                master_committed = True
                store_failures: list[str] = []
                for code in store_write_codes:
                    last_exc: Exception | None = None
                    for _ in range(8):
                        try:
                            wh_db_map[code].commit()
                            committed_codes.append(code)
                            last_exc = None
                            break
                        except Exception as store_exc:  # noqa: BLE001
                            last_exc = store_exc
                    if last_exc is not None:
                        store_failures.append(f"{code}:{last_exc}")
                for scode, sconn in freeze_store_conns.items():
                    if scode in store_write_codes and scode in committed_codes:
                        continue
                    try:
                        sconn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                if store_failures:
                    # 主档与非门店已提交：不得回滚补偿履约仓，否则与主档分裂。
                    raise ValidationError(
                        "store_binding_sync_failed:" + ",".join(store_failures)
                    )
            except Exception as exc:
                for c in wh_db_map.values():
                    try:
                        c.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                if not master_committed:
                    try:
                        conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    restore_errors: list[str] = []
                    for plan in planned:
                        if plan["warehouse_code"] not in committed_codes:
                            continue
                        try:
                            _restore_binding(
                                plan["db_path"],
                                plan["item_id"],
                                plan["before"],
                            )
                        except Exception as restore_exc:  # noqa: BLE001
                            restore_errors.append(
                                f"{plan['warehouse_code']}:{restore_exc}"
                            )
                    if restore_errors:
                        raise ValidationError(
                            "partial_write_unrestored:" + ",".join(restore_errors)
                        ) from exc
                if isinstance(exc, (ValidationError, ForbiddenError, NotFoundError)):
                    raise
                raise ValidationError(f"binding_commit_failed:{exc}") from exc
            return result

    finally:
        for c in wh_db_map.values():
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass


def set_source(
    ctx: AuthContext,
    *,
    actor_id: object,
    canonical_id: int,
    source_warehouse_code: str,
) -> dict:
    _require_write_scope(ctx)
    _require_warehouses(ctx, source_warehouse_code)
    with master_connection() as conn:
        actor, tenant_id, username = _resolve_write_actor(ctx, conn, actor_id)
        _require_actor_permission(
            conn, actor, tenant_id, [source_warehouse_code], "item.lifecycle.publish", managed=ctx.managed_access,
        )
        _assert_dc(conn, source_warehouse_code, tenant_id)
        _managed_subject_scope(ctx, conn, int(canonical_id), tenant_id, establishing=source_warehouse_code)
        existing = conn.execute(
            "SELECT id FROM canonical_items WHERE id=?", (int(canonical_id),),
        ).fetchone()
        if existing is None:
            raise NotFoundError("canonical_not_found")
        fanout = _fanout_to(
            conn,
            [source_warehouse_code],
            [int(canonical_id)],
            actor_id=actor,
            summary="item_lifecycle.set_source",
        )
        # 新建/映射后强制来源仓不可订，直至显式 publish。
        sop.set_warehouse_item_orderable(
            conn, source_warehouse_code, int(canonical_id), False,
            require_canonical_active=True,
        )
        try:
            irp.set_routing(
                conn, int(canonical_id), source_warehouse_code, actor_id=actor,
            )
            conn.commit()
        except irp.StockoutPausedError as e:
            raise ValidationError(str(e)) from None
        except ValueError as e:
            raise ValidationError(str(e)) from None
        _audit(
            conn,
            actor_id=actor,
            username=username,
            action="item_lifecycle.set_source",
            canonical_id=int(canonical_id),
            warehouses=[source_warehouse_code],
            detail={
                "source_warehouse_code": source_warehouse_code,
                "fanout_event_id": fanout.get("event_id"),
                "is_orderable": 0,
            },
        )
    return {
        "applied": True,
        "canonical_id": int(canonical_id),
        "source_warehouse_code": source_warehouse_code,
        "is_orderable": False,
        "fanout": fanout,
    }


def publish(
    ctx: AuthContext,
    *,
    actor_id: object,
    canonical_id: int,
    store_warehouse_codes: list[str],
    enable_orderable: bool = True,
) -> dict:
    _require_write_scope(ctx)
    stores = [str(c).strip() for c in (store_warehouse_codes or []) if str(c).strip()]
    if not stores:
        raise ValidationError("store_warehouse_codes required")
    _require_warehouses(ctx, *stores)
    with master_connection() as conn:
        actor, tenant_id, username = _resolve_write_actor(ctx, conn, actor_id)
        for code in stores:
            _assert_store(conn, code, tenant_id)
        _require_actor_permission(
            conn, actor, tenant_id, stores, "item.lifecycle.publish", managed=ctx.managed_access,
        )
        _managed_subject_scope(ctx, conn, int(canonical_id), tenant_id)
        source = irp.get_routing(conn, int(canonical_id))
        if not source:
            raise ValidationError("source mapping required before publish")
        _require_warehouses(ctx, source)
        _require_actor_permission(
            conn, actor, tenant_id, [source], "item.lifecycle.publish", managed=ctx.managed_access,
        )
        fanout = _fanout_to(
            conn,
            stores,
            [int(canonical_id)],
            actor_id=actor,
            summary="item_lifecycle.publish",
        )
        # 目标门店默认可订；来源仓仅在显式发布后打开。
        for code in stores:
            sop.set_warehouse_item_orderable(
                conn, code, int(canonical_id), True, require_canonical_active=True,
            )
        if enable_orderable:
            sop.set_warehouse_item_orderable(
                conn, source, int(canonical_id), True, require_canonical_active=True,
            )
        _audit(
            conn,
            actor_id=actor,
            username=username,
            action="item_lifecycle.publish",
            canonical_id=int(canonical_id),
            warehouses=[source, *stores],
            detail={
                "stores": stores,
                "source_warehouse_code": source,
                "enable_orderable": bool(enable_orderable),
                "fanout_event_id": fanout.get("event_id"),
            },
        )
    return {
        "applied": True,
        "canonical_id": int(canonical_id),
        "source_warehouse_code": source,
        "store_warehouse_codes": stores,
        "is_orderable": bool(enable_orderable),
        "fanout": fanout,
    }


def set_orderable(
    ctx: AuthContext,
    *,
    actor_id: object,
    canonical_id: int,
    warehouse_code: str,
    is_orderable: bool,
) -> dict:
    _require_write_scope(ctx)
    _require_warehouses(ctx, warehouse_code)
    with master_connection() as conn:
        actor, tenant_id, username = _resolve_write_actor(ctx, conn, actor_id)
        row = _warehouse_row(conn, warehouse_code)
        if int(row["tenant_id"]) != tenant_id:
            raise ForbiddenError("forbidden_actor_permission")
        _require_actor_permission(
            conn, actor, tenant_id, [warehouse_code], "item.lifecycle.orderable", managed=ctx.managed_access,
        )
        try:
            sop.set_warehouse_item_orderable(
                conn,
                warehouse_code,
                int(canonical_id),
                bool(is_orderable),
                require_canonical_active=True,
            )
        except ValueError as e:
            raise ValidationError(str(e)) from None
        _audit(
            conn,
            actor_id=actor,
            username=username,
            action="item_lifecycle.set_orderable",
            canonical_id=int(canonical_id),
            warehouses=[warehouse_code],
            detail={"warehouse_code": warehouse_code, "is_orderable": bool(is_orderable)},
        )
    return {
        "applied": True,
        "canonical_id": int(canonical_id),
        "warehouse_code": warehouse_code,
        "is_orderable": bool(is_orderable),
    }


def delist(
    ctx: AuthContext,
    *,
    actor_id: object,
    canonical_id: int,
    store_warehouse_code: str,
) -> dict:
    """门店下架：只写 is_orderable=0，绝不改 is_active。"""
    _require_write_scope(ctx)
    _require_warehouses(ctx, store_warehouse_code)
    with master_connection() as conn:
        actor, tenant_id, username = _resolve_write_actor(ctx, conn, actor_id)
        _assert_store(conn, store_warehouse_code, tenant_id)
        _require_actor_permission(
            conn, actor, tenant_id, [store_warehouse_code], "item.lifecycle.orderable", managed=ctx.managed_access,
        )
        try:
            sop.set_warehouse_item_orderable(
                conn,
                store_warehouse_code,
                int(canonical_id),
                False,
                require_canonical_active=False,
            )
        except ValueError as e:
            raise ValidationError(str(e)) from None
        # 防御：确认未改 is_active
        binding = sop.get_store_binding_by_canonical(
            conn, store_warehouse_code, int(canonical_id),
        )
        if binding is None:
            raise NotFoundError("store_binding_not_found")
        _audit(
            conn,
            actor_id=actor,
            username=username,
            action="item_lifecycle.delist",
            canonical_id=int(canonical_id),
            warehouses=[store_warehouse_code],
            detail={
                "store_warehouse_code": store_warehouse_code,
                "is_orderable": 0,
                "is_active": int(binding.get("is_active") if binding.get("is_active") is not None else 1),
            },
        )
    return {
        "applied": True,
        "canonical_id": int(canonical_id),
        "store_warehouse_code": store_warehouse_code,
        "is_orderable": False,
        "is_active": int(binding.get("is_active") if binding.get("is_active") is not None else 1),
    }
