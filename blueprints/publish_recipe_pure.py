"""Cross-warehouse recipe publishing: snapshot + apply.

Drafts can be edited until approval freezes their BOM and price inputs.
Publishing records per-warehouse outcomes for that immutable version.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

RECIPE_TYPES = ("ic_recipe", "recipe")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _serialise(obj: Any) -> Any:
    """JSON can't handle Decimal / datetime — normalise to primitives."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(obj, dict):
        return {k: _serialise(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialise(v) for v in obj]
    return obj


def snapshot_recipe(conn, recipe_type: str, recipe_id: int) -> dict:
    """Capture current state of a recipe (in its warehouse db) as a dict.

    Includes the BOM lines with item details (name, unit, gram_per_unit,
    unit_cost, selling_price) so the snapshot is self-contained for
    cross-warehouse replay.
    """
    if recipe_type not in RECIPE_TYPES:
        raise ValueError(f"unknown recipe_type: {recipe_type!r}")
    conn.row_factory = sqlite3.Row

    table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
    bom_table = "ic_recipe_items" if recipe_type == "ic_recipe" else "recipe_items"
    bom_id_col = "ic_recipe_id" if recipe_type == "ic_recipe" else "recipe_id"

    head = conn.execute(
        f"SELECT * FROM {table} WHERE id = ?", (recipe_id,)
    ).fetchone()
    if head is None:
        return None

    # recipe_items has source_type ('item' | 'ic_recipe') for polymorphism;
    # ic_recipe_items does not — it always references a raw item. Skip the
    # source_type column for ic_recipe so the SQL is valid against either
    # table schema.
    if recipe_type == "recipe":
        select_cols = (
            "t.id AS line_id, t.qty_per_unit, t.source_type, t.item_id, "
            "t.ic_recipe_id, ic.name AS ic_recipe_name"
        )
    else:
        select_cols = "t.id AS line_id, t.qty_per_unit, t.item_id"
    ic_join = (
        "LEFT JOIN ic_recipes ic ON ic.id = t.ic_recipe_id"
        if recipe_type == "recipe" else ""
    )
    lines = conn.execute(
        f"""
        SELECT {select_cols},
               i.sku, i.name AS item_name, i.unit AS item_unit,
               i.gram_per_unit, i.unit_cost, i.selling_price,
               i.canonical_id, i.selling_price_updated_at, i.canonical_synced_json,
               i.category_id, c.name AS category_name
        FROM {bom_table} t
        LEFT JOIN items i ON i.id = t.item_id
        LEFT JOIN categories c ON c.id = i.category_id
        {ic_join}
        WHERE t.{bom_id_col} = ?
        ORDER BY t.id
        """,
        (recipe_id,),
    ).fetchall()

    # D2（2026-10-16）：多态 recipe 引用了冰激凌配方时，把被引用
    # ic_recipe 的完整快照挂进来，发布到目标仓时可递归重建
    # （目标仓已有同名配方则复用，不覆盖）。
    referenced: dict[str, dict] = {}
    if recipe_type == "recipe":
        for r in lines:
            if r["source_type"] == "ic_recipe" and r["ic_recipe_id"] is not None:
                sub = snapshot_recipe(conn, "ic_recipe", int(r["ic_recipe_id"]))
                if sub is not None:
                    referenced[str(int(r["ic_recipe_id"]))] = sub

    captured_lines = []
    for line in lines:
        captured = dict(line)
        states = item_price_states(captured)
        captured.pop("canonical_synced_json")
        captured.pop("selling_price_updated_at")
        captured["price_state"] = states
        captured_lines.append(captured)
    return _serialise({
        "recipe_type": recipe_type,
        "recipe_id": recipe_id,
        "head": dict(head),
        "lines": captured_lines,
        # Only meaningful for polymorphic 'recipe' type; 'ic_recipe'
        # always uses source_type='item' implicitly.
        "has_polymorphic_lines": any("source_type" in r.keys() for r in lines),
        "referenced_ic_snapshots": referenced,
    })


PRICE_FIELDS = ("unit_cost", "selling_price")


def item_price_states(item):
    try:
        synced = json.loads(item.get("canonical_synced_json") or "{}")
    except (TypeError, ValueError):
        synced = {}
    states = {}
    for field in PRICE_FIELDS:
        value = item.get(field)
        if value is None or value == "":
            states[field] = "pending"
        elif value == 0:
            from_canonical = isinstance(synced, dict) and synced.get(field) == 0
            from_local = field == "selling_price" and bool(item.get("selling_price_updated_at"))
            states[field] = "configured_zero" if from_local or from_canonical else "unknown"
        else:
            states[field] = "configured"
    return states


def list_unmanaged_bom_items(conn, recipe_type: str, recipe_id: int) -> list[dict]:
    """P0-4 —— 列出某配方 BOM 中「未纳管主数据」的品项行。

    未纳管 = items.canonical_id IS NULL，或 BOM 指向的 item 已不存在（悬空引用）。
    多态 recipe 的行若 source_type='ic_recipe' 引用的是另一张配方而非品项，
    不参与主数据校验。

    依据 docs/2026-10-09-item-master-unify-plan.md §3 P0-4：
    配方发布前必须校验 BOM 品项全部已纳管，未纳管则拒绝发布。
    """
    if recipe_type not in RECIPE_TYPES:
        raise ValueError(f"unknown recipe_type: {recipe_type!r}")
    conn.row_factory = sqlite3.Row
    bom_table = "ic_recipe_items" if recipe_type == "ic_recipe" else "recipe_items"
    bom_id_col = "ic_recipe_id" if recipe_type == "ic_recipe" else "recipe_id"
    extra = " AND t.source_type = 'item'" if recipe_type == "recipe" else ""
    rows = conn.execute(
        f"""SELECT t.id AS line_id, i.sku, i.name, i.unit, i.canonical_id,
                   c.name AS category_name
            FROM {bom_table} t
            LEFT JOIN items i ON i.id = t.item_id
            LEFT JOIN categories c ON c.id = i.category_id
            WHERE t.{bom_id_col} = ?{extra}
              AND (i.id IS NULL OR i.canonical_id IS NULL)
            ORDER BY t.id""",
        (recipe_id,),
    ).fetchall()
    out = [dict(r) for r in rows]

    # D2：多态出品配方引用的冰激凌配方，其 BOM 品项同样必须已纳管，
    # 否则发布到目标仓时 _resolve_target_item_id 会失败。递归校验一层
    # （ic_recipe 的 BOM 只可能是 item，不会无限递归）。
    # 按 (sku, name) 去重 —— 同一原料可能同时出现在多态行本身和
    # 被引用基料的 BOM 里，报两遍没有意义。
    if recipe_type == "recipe":
        seen = {
            (r.get("sku"), r.get("name")) for r in out
        }
        ic_rows = conn.execute(
            """SELECT DISTINCT t.ic_recipe_id
               FROM recipe_items t
               WHERE t.recipe_id = ? AND t.source_type = 'ic_recipe'
                 AND t.ic_recipe_id IS NOT NULL""",
            (recipe_id,),
        ).fetchall()
        for ic_row in ic_rows:
            for sub in list_unmanaged_bom_items(
                conn, "ic_recipe", int(ic_row["ic_recipe_id"])
            ):
                key = (sub.get("sku"), sub.get("name"))
                if key not in seen:
                    seen.add(key)
                    out.append(sub)
    return out


def _next_version(conn, recipe_type: str, recipe_id: int) -> int:
    """Version+1, or 1 if no versions yet."""
    row = conn.execute(
        "SELECT MAX(version) AS v FROM recipe_versions "
        "WHERE recipe_type = ? AND recipe_id = ?",
        (recipe_type, recipe_id),
    ).fetchone()
    return int(row["v"] or 0) + 1


def _latest_version_row(conn, recipe_type: str, recipe_id: int, source: str):
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT * FROM recipe_versions "
        "WHERE recipe_type = ? AND recipe_id = ? AND source_warehouse_code = ? "
        "ORDER BY version DESC LIMIT 1",
        (recipe_type, recipe_id, source),
    ).fetchone()


def upsert_draft_version(
    master_conn,
    recipe_type: str,
    recipe_id: int,
    source_warehouse_code: str,
    snapshot: dict,
    user_id: int | None,
    notes: str | None = None,
) -> int:
    """Create or update the source warehouse's current draft."""
    _begin_write(master_conn)
    latest = _latest_version_row(master_conn, recipe_type, recipe_id, source_warehouse_code)
    editors = {user_id}
    if latest is not None and latest["status"] == "draft":
        editors.update(json.loads(latest["snapshot_json"]).get("editor_ids", [latest["created_by"]]))
    snapshot = {**snapshot, "editor_ids": sorted(editor for editor in editors if editor is not None)}
    snap_json = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    if latest is not None and latest["status"] == "draft":
        master_conn.execute(
            """UPDATE recipe_versions
               SET snapshot_json = ?, notes = ?, created_by = ?, created_at = ?
               WHERE id = ? AND status = 'draft'""",
            (snap_json, notes, user_id, now_str(), latest["id"]),
        )
        return int(latest["id"])

    # The legacy UNIQUE constraint allocates version numbers across source warehouses.
    cur = master_conn.execute(
        """INSERT INTO recipe_versions
           (recipe_type, recipe_id, source_warehouse_code, version,
            status, snapshot_json, notes, created_by, created_at)
           VALUES (?, ?, ?, ?, 'draft', ?, ?, ?, ?)""",
        (recipe_type, recipe_id, source_warehouse_code,
         _next_version(master_conn, recipe_type, recipe_id), snap_json, notes, user_id, now_str()),
    )
    return int(cur.lastrowid)


def _begin_write(conn):
    conn.row_factory = sqlite3.Row
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def draft_token(snapshot: dict) -> str:
    """Fingerprint recipe structure. Prices are deliberately sampled at approval."""
    content = {
        "head": snapshot["head"],
        "lines": [
            {k: v for k, v in line.items() if k not in ("unit_cost", "selling_price", "price_state")}
            for line in snapshot["lines"]
        ],
        "references": {
            key: draft_token(sub)
            for key, sub in snapshot.get("referenced_ic_snapshots", {}).items()
        },
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def get_version(conn, version_id: int):
    conn.row_factory = sqlite3.Row
    return conn.execute("SELECT * FROM recipe_versions WHERE id = ?", (version_id,)).fetchone()


def workflow_token(version, snapshot) -> str:
    fields = (
        version["id"], version["source_warehouse_code"], version["created_by"],
        version["created_at"], draft_token(snapshot), snapshot.get("submission"),
    )
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _checked_draft(conn, version_id, expected_token, live):
    _begin_write(conn)
    version = get_version(conn, version_id)
    if version is None or version["status"] != "draft":
        raise ValueError("只能操作当前草稿")
    original = json.loads(version["snapshot_json"])
    if workflow_token(version, original) != expected_token or draft_token(original) != draft_token(live):
        raise ValueError("草稿内容已变化，请重新保存并核对")
    return version, original


def submit_version(conn, version_id, *, expected_token, snapshot, user_id, usable_yield_g):
    version, original = _checked_draft(conn, version_id, expected_token, snapshot)
    if version["created_by"] is None:
        raise ValueError("草稿缺少编辑凭据，请重新保存")
    if original.get("submission"):
        raise ValueError("草稿已提交")
    original["submission"] = {"by": user_id, "at": now_str(), "usable_yield_g": usable_yield_g}
    conn.execute(
        "UPDATE recipe_versions SET snapshot_json=? WHERE id=?",
        (json.dumps(original, ensure_ascii=False, sort_keys=True), version_id),
    )


def approve_version(conn, version_id, *, expected_token: str, snapshot: dict, user_id: int) -> dict:
    """Freeze the submitted revision and sample current prices under the source lock."""
    version, original = _checked_draft(conn, version_id, expected_token, snapshot)
    editor = version["created_by"]
    editors = original.get("editor_ids", [editor])
    if editor is None or user_id == editor or user_id in editors:
        raise ValueError("本版本编辑者不能批准")
    submission = original.get("submission")
    if not submission:
        raise ValueError("请先提交草稿")
    frozen = {
        **snapshot,
        "editor_ids": editors,
        "submission": submission,
        "head": {**snapshot["head"], "usable_yield_g": submission["usable_yield_g"]},
        "cost_freeze": {
            "at": now_str(), "by": user_id, "editor_id": editor,
            "edited_at": version["created_at"], "version_id": version_id,
        },
    }
    conn.execute(
        "UPDATE recipe_versions SET status='approved', snapshot_json=? "
        "WHERE id=? AND status='draft'",
        (json.dumps(frozen, ensure_ascii=False, sort_keys=True), version_id),
    )
    return frozen


def independently_approved(snapshot, version):
    evidence = snapshot.get("cost_freeze", {})
    editor = version["created_by"]
    return (
        bool(snapshot.get("submission")) and editor is not None
        and evidence.get("version_id") == version["id"]
        and evidence.get("editor_id") == editor
        and evidence.get("edited_at") == version["created_at"]
        and evidence.get("by") is not None and evidence["by"] != editor
        and evidence["by"] not in snapshot.get("editor_ids", ())
        and bool(evidence.get("at"))
    )


def list_versions(master_conn, recipe_type: str, recipe_id: int,
                  source: str | None = None) -> list[dict]:
    master_conn.row_factory = sqlite3.Row
    rows = master_conn.execute(
        "SELECT * FROM recipe_versions "
        "WHERE recipe_type = ? AND recipe_id = ? AND (? IS NULL OR source_warehouse_code = ?) "
        "ORDER BY version DESC",
        (recipe_type, recipe_id, source, source),
    ).fetchall()
    return [dict(r) for r in rows]


def get_published_version_for_recipe(master_conn, recipe_type: str, recipe_id: int):
    """Latest 'published' version, or None."""
    master_conn.row_factory = sqlite3.Row
    return master_conn.execute(
        "SELECT * FROM recipe_versions "
        "WHERE recipe_type = ? AND recipe_id = ? AND status = 'published' "
        "ORDER BY version DESC LIMIT 1",
        (recipe_type, recipe_id),
    ).fetchone()


def _version_scope(version) -> tuple:
    return version["source_warehouse_code"], version["recipe_type"], version["recipe_id"]


def _publication_snapshot(version) -> dict:
    return {
        **json.loads(version["snapshot_json"]),
        "publication": {
            "source": version["source_warehouse_code"],
            "version_id": version["id"],
            "version": version["version"],
        },
    }


def validate_publish_targets(conn, warehouse_codes: list[str]) -> list[str]:
    codes = list(dict.fromkeys(warehouse_codes))
    if not codes:
        raise ValueError("请至少选择一个目标门店")
    for code in codes:
        row = conn.execute("SELECT warehouse_type FROM warehouses WHERE code=?", (code,)).fetchone()
        if row is None or row[0] != "storefront":
            raise ValueError(f"无效目标门店：{code}")
    return codes


def publish_version(master_conn, version_id: int, warehouse_codes: list[str],
                    user_id: int | None, summary: str | None, apply_func) -> dict:
    """Publish a frozen version; serialize writes in master across publish/retry/revoke."""
    _begin_write(master_conn)
    version = get_version(master_conn, version_id)
    if version is None or version["status"] != "approved":
        raise ValueError("只有已批准的版本可发布")
    snapshot = _publication_snapshot(version)
    if not independently_approved(snapshot, version):
        raise ValueError("版本缺少独立批准的冻结凭据")
    if any(
        not line.get("canonical_id")
        for snap in [snapshot, *snapshot["referenced_ic_snapshots"].values()]
        for line in snap["lines"] if line.get("source_type") != "ic_recipe"
    ):
        raise ValueError("发布已拒绝：冻结 BOM 中有品项尚未纳入品项主数据")
    codes = validate_publish_targets(master_conn, warehouse_codes)
    latest = master_conn.execute(
        "SELECT MAX(version) FROM recipe_versions WHERE source_warehouse_code=? "
        "AND recipe_type=? AND recipe_id=? AND status IN ('published', 'superseded')",
        _version_scope(version),
    ).fetchone()[0]
    if latest is not None and latest > version["version"]:
        raise ValueError("已有更新版本发布")
    pending = master_conn.execute(
        """SELECT e.* FROM recipe_publish_events e
           JOIN recipe_versions v ON v.id=e.recipe_version_id
           WHERE v.source_warehouse_code=? AND v.recipe_type=? AND v.recipe_id=?
             AND e.status='pending'""", _version_scope(version),
    ).fetchone()
    if pending is not None:
        if pending["recipe_version_id"] != version_id:
            raise ValueError("该配方有未完成的发布，请先继续原发布")
        if set(json.loads(pending["target_warehouse_codes_json"])) != set(codes):
            raise ValueError("继续发布时必须沿用原目标门店")
        event_id = pending["id"]
    else:
        event_id = master_conn.execute(
            """INSERT INTO recipe_publish_events
               (recipe_version_id, summary, status, started_by, started_at,
                target_warehouse_codes_json)
               VALUES (?, ?, 'pending', ?, ?, ?)""",
            (version_id, summary, user_id, now_str(), json.dumps(codes, ensure_ascii=False)),
        ).lastrowid
        for code in codes:
            master_conn.execute(
                "INSERT INTO recipe_publish_event_warehouses "
                "(publish_event_id, warehouse_code, status) VALUES (?, ?, 'pending')",
                (event_id, code),
            )
        # Persist the original scope before touching any independently committed store DB.
        master_conn.commit()
        _begin_write(master_conn)
        if get_publish_event(master_conn, event_id)["status"] != "pending":
            raise ValueError("原发布已完成")
    result = _apply_event(master_conn, event_id, version, codes, apply_func)
    master_conn.execute(
        "UPDATE recipe_versions SET status='superseded' WHERE source_warehouse_code=? "
        "AND recipe_type=? AND recipe_id=? AND status='published'", _version_scope(version),
    )
    master_conn.execute(
        "UPDATE recipe_versions SET status='published', published_at=? WHERE id=?",
        (now_str(), version_id),
    )
    return result


def _apply_event(conn, event_id, version, codes, apply_func) -> dict:
    snapshot = _publication_snapshot(version)
    for code in codes:
        try:
            apply_func(conn, code, snapshot)
            status, error = "success", None
        except Exception as exc:  # noqa: BLE001 — isolate a target failure
            status, error = "failed", str(exc)
        conn.execute(
            "UPDATE recipe_publish_event_warehouses SET status=?, error_message=?, applied_at=? "
            "WHERE publish_event_id=? AND warehouse_code=?",
            (status, error, now_str(), event_id, code),
        )
    return _event_result(conn, event_id, version["id"])


def _event_result(conn, event_id, version_id, *, revoking=False) -> dict:
    rows = get_event_warehouses(conn, event_id)
    successes = sum(row["status"] == "success" for row in rows)
    if revoking:
        overall = "revoke_partial" if successes else "revoked"
    else:
        overall = "complete" if successes == len(rows) else "partial" if successes else "failed"
    conn.execute(
        "UPDATE recipe_publish_events SET status=?, completed_at=? WHERE id=?",
        (overall, now_str(), event_id),
    )
    return {"event_id": event_id, "version_id": version_id,
            "per_warehouse": rows, "status": overall}


def get_publish_event(conn, event_id):
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT * FROM recipe_publish_events WHERE id=?", (event_id,),
    ).fetchone()


def retry_failed_publish(conn, event_id: int, apply_func) -> dict:
    _begin_write(conn)
    event = get_publish_event(conn, event_id)
    if event is None or event["status"] not in ("partial", "failed"):
        raise ValueError("该事件没有待重试的发布失败门店")
    version = get_version(conn, event["recipe_version_id"])
    if version["status"] != "published":
        raise ValueError("该版本已被取代，不能重试")
    codes = [row["warehouse_code"] for row in get_event_warehouses(conn, event_id)
             if row["status"] == "failed"]
    return _apply_event(conn, event_id, version, codes, apply_func)


def revoke_publish(conn, event_id: int, revoke_func) -> dict:
    """Revert only stores that still have this event's version applied."""
    _begin_write(conn)
    event = get_publish_event(conn, event_id)
    if event is None or event["status"] not in ("complete", "partial", "revoke_partial"):
        raise ValueError("该事件没有可撤回的发布")
    version = get_version(conn, event["recipe_version_id"])
    for row in get_event_warehouses(conn, event_id):
        if row["status"] != "success":
            continue
        try:
            revoke_func(conn, row["warehouse_code"], _publication_snapshot(version))
            status, error = "revoked", None
        except Exception as exc:  # noqa: BLE001 — isolate a target failure
            status, error = "success", str(exc)
        conn.execute(
            "UPDATE recipe_publish_event_warehouses SET status=?, error_message=?, applied_at=? "
            "WHERE id=?", (status, error, now_str(), row["id"]),
        )
    return _event_result(conn, event_id, version["id"], revoking=True)


def list_publish_events_for_recipe(
    master_conn, recipe_type: str, recipe_id: int, source: str | None = None,
) -> list[dict]:
    master_conn.row_factory = sqlite3.Row
    rows = master_conn.execute(
        "SELECT e.*, v.version FROM recipe_publish_events e "
        "JOIN recipe_versions v ON v.id=e.recipe_version_id "
        "WHERE v.recipe_type=? AND v.recipe_id=? "
        "AND (? IS NULL OR v.source_warehouse_code=?) ORDER BY e.id DESC",
        (recipe_type, recipe_id, source, source),
    ).fetchall()
    return [dict(row) for row in rows]


def store_recipe_state(conn, source: str, recipe_type: str, recipe_id: int,
                       *, receipt_id: int | None = None) -> dict | None:
    row = conn.execute(
        """SELECT id, detail FROM audit_log
           WHERE action='recipe_cost.store_apply' AND target_type=? AND target_id=?
             AND json_extract(detail, '$.source')=? AND (? IS NULL OR id=?)
           ORDER BY id DESC LIMIT 1""",
        (recipe_type, recipe_id, source, receipt_id, receipt_id),
    ).fetchone()
    return {**json.loads(row[1]), "receipt_id": row[0]} if row else None


def store_recipe_digest(conn, recipe_type: str, recipe_id: int) -> str | None:
    """Summarize the actual store recipe and its BOM, excluding local item prices."""
    table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
    head = conn.execute(
        f"SELECT name, note, output_unit, output_qty, sale_price FROM {table} WHERE id=?",
        (recipe_id,),
    ).fetchone()
    if head is None:
        return None
    columns = "item_id, qty_per_unit" if recipe_type == "ic_recipe" else (
        "source_type, item_id, ic_recipe_id, qty_per_unit"
    )
    lines = conn.execute(
        f"SELECT {columns} FROM {recipe_type}_items WHERE {recipe_type}_id=? ORDER BY id",
        (recipe_id,),
    )
    return hashlib.sha256(json.dumps([tuple(head), [tuple(row) for row in lines]]).encode()).hexdigest()



def read_store_recipe(master_conn, code: str, source: str,
                      recipe_type: str, recipe_id: int) -> dict:
    """Read the store's transaction receipt and actual recipe row."""
    validate_publish_targets(master_conn, [code])
    path = Path(_resolve_warehouse_db_path(master_conn, code))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        state = store_recipe_state(conn, source, recipe_type, recipe_id)
        if state is None:
            return {"warehouse_code": code, "status": "untracked"}
        if state["version_id"] is None:
            return {"warehouse_code": code, "status": "withdrawn"}
        table = "ic_recipes" if recipe_type == "ic_recipe" else "recipes"
        head = conn.execute(
            f"SELECT id, name FROM {table} WHERE id=?", (state["target_recipe_id"],),
        ).fetchone()
        if head is None:
            return {"warehouse_code": code, "status": "missing_recipe"}
        if state["digest"] != store_recipe_digest(conn, recipe_type, state["target_recipe_id"]):
            return {"warehouse_code": code, "status": "changed_locally",
                    "recipe_id": head[0], "name": head[1]}
        snapshot = snapshot_recipe(conn, recipe_type, head[0])
        prices = {
            line["item_id"]: {"item_id": line["item_id"], "name": line["item_name"], **line["price_state"]}
            for component in [snapshot, *snapshot["referenced_ic_snapshots"].values()]
            for line in component["lines"] if line.get("item_id") is not None
        }
        return {
            "warehouse_code": code, "status": "applied", "item_price_states": list(prices.values()), "version_id": state["version_id"],
            "version": state["version"], "recipe_id": head[0], "name": head[1],
        }


def get_event_warehouses(master_conn, event_id: int) -> list[dict]:
    master_conn.row_factory = sqlite3.Row
    rows = master_conn.execute(
        "SELECT * FROM recipe_publish_event_warehouses "
        "WHERE publish_event_id = ? ORDER BY warehouse_code",
        (event_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Item / category cross-warehouse sync (used by publish blueprint + tests)
# ---------------------------------------------------------------------------

ITEM_DEFAULT_ACTION = "overwrite"  # default if not specified


def snapshot_item(conn, item_id: int) -> dict:
    """Capture a single item (in its warehouse db) with category info.

    Returns the row as a dict, including canonical_id / canonical_status /
    is_alias / is_store_exclusive / canonical_synced_json columns when
    present in the schema (idempotent across schema versions).
    """
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """SELECT i.*, c.name AS category_name
           FROM items i JOIN categories c ON c.id = i.category_id
           WHERE i.id = ?""",
        (item_id,),
    ).fetchone()
    return _serialise(dict(row)) if row else None


def apply_item_to_warehouse(
    target_conn,
    source_snapshot: dict,
    action: str = ITEM_DEFAULT_ACTION,
    *,
    configured_prices: dict | None = None,
) -> str:
    """Apply an item snapshot to a target warehouse db. Returns final action.

    `action`:
    - 'overwrite': UPDATE if item exists, else INSERT.
                   MATCH key (per Spec §6.1.1 + design §1.2):
                     1. canonical_id (T7 已纳管 → 走主数据身份)
                     2. sku 兜底(原始 SKU,与 canonical_sku 区分)
                   WRITE fields (per Spec §2.2 + §7.2):
                     - INSERT: 写 name/category/unit/gram_per_unit/aux_unit/aux_rate/safety_stock
                     - OVERWRITE: 写 name/category/unit/gram_per_unit/aux_unit/aux_rate
                       **不写** unit_cost/selling_price/safety_stock
                       （Q4=freeze；P0-9 起价格收归主数据，配方发布非价格通道）
    - 'keep':      if item exists, do nothing. else INSERT.
    - 'merge':     UPDATE non-null snapshot fields on existing item,
                   else INSERT.
    Category is auto-created on first use if missing.
    """
    target_conn.row_factory = sqlite3.Row

    # 1. Ensure category exists.
    cat_name = source_snapshot["category_name"]
    row = target_conn.execute(
        "SELECT id FROM categories WHERE name = ?", (cat_name,)
    ).fetchone()
    if row is None:
        target_conn.execute(
            "INSERT INTO categories (name, description, created_at) "
            "VALUES (?, '系统固定品类', ?)",
            (cat_name, now_str()),
        )
        cat_id = int(target_conn.execute(
            "SELECT id FROM categories WHERE name = ?", (cat_name,)
        ).fetchone()["id"])
    else:
        cat_id = int(row["id"])

    sku = source_snapshot["sku"]

    # ─────────────────────────────────────────────────────────────────
    # T12: 匹配键改为 canonical_id 优先, sku 兜底
    # ─────────────────────────────────────────────────────────────────
    canonical_id = source_snapshot.get("canonical_id")
    existing = None
    if canonical_id is not None:
        existing = target_conn.execute(
            "SELECT id FROM items WHERE canonical_id = ?", (canonical_id,)
        ).fetchone()
    if existing is None:
        existing = target_conn.execute(
            "SELECT id FROM items WHERE sku = ?", (sku,)
        ).fetchone()

    if existing is None:
        # Recipe publication supplies only canonical configuration on creation.
        # The legacy columns are NOT NULL. SQLite stores a blank as TEXT, so a
        # pending price stays distinguishable from NUMERIC zero without a rewrite.
        columns = [
            "sku", "name", "category_id", "quantity", "safety_stock",
            "unit", "gram_per_unit", "aux_unit", "aux_rate", "updated_at", "canonical_id",
        ]
        values = [
            sku, source_snapshot["name"], cat_id, 0,
            float(source_snapshot["safety_stock"] or 0), source_snapshot["unit"],
            float(source_snapshot["gram_per_unit"] or 0), source_snapshot["aux_unit"],
            float(source_snapshot["aux_rate"] or 0), now_str(), canonical_id,
        ]
        if configured_prices is not None:
            columns.extend((*PRICE_FIELDS, "canonical_synced_json"))
            values.extend(configured_prices.get(field, "") for field in PRICE_FIELDS)
            values.append(json.dumps(configured_prices, sort_keys=True))
        placeholders = ", ".join("?" for _ in values)
        target_conn.execute(f"INSERT INTO items ({', '.join(columns)}) VALUES ({placeholders})", values)
        return "inserted"

    if action == "keep":
        return "kept"

    if action == "overwrite":
        # T12: 不再覆盖 unit_cost / selling_price / safety_stock(§7.2 措施)
        target_conn.execute(
            """UPDATE items SET
               name=?, category_id=?, unit=?,
               gram_per_unit=?, aux_unit=?, aux_rate=?,
               updated_at=?
               WHERE id=?""",
            (
                source_snapshot["name"], cat_id,
                source_snapshot["unit"],
                float(source_snapshot["gram_per_unit"] or 0),
                source_snapshot["aux_unit"], float(source_snapshot["aux_rate"] or 0),
                now_str(), int(existing["id"]),
            ),
        )
        return "overwritten"

    # merge: only fill fields that are non-null/zero in target but set in source.
    if action == "merge":
        cur = target_conn.execute(
            "SELECT * FROM items WHERE id=?", (int(existing["id"]),)
        ).fetchone()
        updates = {}
        if not cur["gram_per_unit"]:
            updates["gram_per_unit"] = float(source_snapshot["gram_per_unit"] or 0)
        if not cur["aux_unit"]:
            updates["aux_unit"] = source_snapshot["aux_unit"]
        if not cur["aux_rate"]:
            updates["aux_rate"] = float(source_snapshot["aux_rate"] or 0)
        # 注: 不再 merge unit_cost / selling_price (§7.2)
        updates["updated_at"] = now_str()
        if updates:
            set_clause = ", ".join(f"{k}=?" for k in updates)
            target_conn.execute(
                f"UPDATE items SET {set_clause} WHERE id=?",
                (*updates.values(), int(existing["id"])),
            )
        return "merged"

    raise ValueError(f"unknown action: {action!r}")


def publish_items(
    master_conn,
    source_conn,
    source_warehouse_code: str,
    item_ids: list[int],
    warehouse_codes: list[str],
    user_id: int | None,
    summary: str | None,
    default_action: str = ITEM_DEFAULT_ACTION,
) -> dict:
    """Publish items from a source warehouse to target warehouses.

    Returns event summary dict.
    """
    master_conn.row_factory = sqlite3.Row

    target_codes_json = json.dumps(warehouse_codes, ensure_ascii=False)
    cur = master_conn.execute(
        """INSERT INTO item_publish_events
           (summary, status, started_by, started_at,
            target_warehouse_codes_json, item_count)
           VALUES (?, 'pending', ?, ?, ?, ?)""",
        (summary, user_id, now_str(), target_codes_json, len(item_ids)),
    )
    event_id = int(cur.lastrowid)

    # Snapshot each source item.
    snapshots = []
    for item_id in item_ids:
        snap = snapshot_item(source_conn, item_id)
        if snap is None:
            master_conn.execute(
                """INSERT INTO item_publish_event_items
                   (publish_event_id, item_id, source_warehouse_code,
                    target_warehouse_code, status, error_message, action)
                   VALUES (?, ?, ?, '', 'failed', ?, ?)""",
                (event_id, item_id, source_warehouse_code,
                 f"item {item_id} not found in source", default_action),
            )
            continue
        snapshots.append((item_id, snap))

    any_failed = False

    # Per warehouse, per item: apply.
    for wh_code in warehouse_codes:
        target_path = _resolve_warehouse_db_path(master_conn, wh_code)
        if target_path is None or not Path(target_path).exists():
            master_conn.execute(
                """INSERT INTO item_publish_event_warehouses
                   (publish_event_id, warehouse_code, status, error_message, applied_at)
                   VALUES (?, ?, 'failed', ?, ?)""",
                (event_id, wh_code, f"warehouse db not found at {target_path}",
                 now_str()),
            )
            any_failed = True
            continue

        wh_failed = False
        with sqlite3.connect(target_path) as tc:
            tc.execute("PRAGMA foreign_keys = ON")
            for item_id, snap in snapshots:
                try:
                    action = apply_item_to_warehouse(tc, snap, default_action)
                    master_conn.execute(
                        """INSERT INTO item_publish_event_items
                           (publish_event_id, item_id, source_warehouse_code,
                            target_warehouse_code, status, action)
                           VALUES (?, ?, ?, ?, 'success', ?)""",
                        (event_id, item_id, source_warehouse_code,
                         wh_code, action),
                    )
                except Exception as exc:  # noqa: BLE001
                    master_conn.execute(
                        """INSERT INTO item_publish_event_items
                           (publish_event_id, item_id, source_warehouse_code,
                            target_warehouse_code, status, error_message, action)
                           VALUES (?, ?, ?, ?, 'failed', ?, ?)""",
                        (event_id, item_id, source_warehouse_code,
                         wh_code, str(exc), default_action),
                    )
                    wh_failed = True

        master_conn.execute(
            """INSERT INTO item_publish_event_warehouses
               (publish_event_id, warehouse_code, status, error_message, applied_at)
               VALUES (?, ?, ?, NULL, ?)""",
            (event_id, wh_code, "failed" if wh_failed else "success",
             now_str()),
        )
        if wh_failed:
            any_failed = True

    overall = "complete" if not any_failed else "partial"
    if not snapshots or not warehouse_codes:
        overall = "failed"

    master_conn.execute(
        "UPDATE item_publish_events SET status=?, completed_at=? WHERE id=?",
        (overall, now_str(), event_id),
    )
    return {"event_id": event_id, "status": overall,
            "item_count": len(snapshots), "warehouse_count": len(warehouse_codes)}


def _resolve_warehouse_db_path(master_conn, warehouse_code: str) -> str | None:
    """Resolve a warehouse db path from master.db.

    master.db stores paths like 'db/warehouses/wh_001.db' (relative to
    the repo, BASE_DIR). Resolve through the shared data-root contract:
    the configured DB_DIR replaces the legacy ``db/`` prefix, other
    relative forms keep their legacy BASE_DIR fallback, and absolute
    paths are returned unchanged.

    Returns the resolved path; a missing file is reported by the caller.
    """
    from config import BASE_DIR, DB_DIR
    from warehouse_paths import resolve_warehouse_path

    master_conn.row_factory = sqlite3.Row
    row = master_conn.execute(
        "SELECT db_path FROM warehouses WHERE code = ?", (warehouse_code,)
    ).fetchone()
    if row is None:
        return None
    return str(resolve_warehouse_path(row["db_path"], BASE_DIR, db_dir=DB_DIR))


def list_item_publish_events(master_conn, limit: int = 50) -> list[dict]:
    master_conn.row_factory = sqlite3.Row
    rows = master_conn.execute(
        "SELECT * FROM item_publish_events ORDER BY started_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_item_event_details(master_conn, event_id: int) -> dict:
    """Combined view of an item_publish_event + per-warehouse + per-item rows.

    Each event_item row is enriched with the source item's name + sku by
    looking up `(source_warehouse_code, item_id)` against the source
    warehouse's items table. Misses (item deleted/renamed since publish)
    fall back to '—' so the page still renders.
    """
    master_conn.row_factory = sqlite3.Row
    event = master_conn.execute(
        "SELECT * FROM item_publish_events WHERE id = ?", (event_id,)
    ).fetchone()
    if event is None:
        return None
    warehouses = master_conn.execute(
        "SELECT * FROM item_publish_event_warehouses WHERE publish_event_id = ?",
        (event_id,),
    ).fetchall()
    items = master_conn.execute(
        "SELECT * FROM item_publish_event_items WHERE publish_event_id = ?",
        (event_id,),
    ).fetchall()

    # Resolve item names by source warehouse. Group lookups so each
    # source warehouse is opened at most once even if it has 100 items.
    name_by_src: dict[str, dict[int, dict]] = {}
    for r in items:
        src = r["source_warehouse_code"]
        if not src or src in name_by_src:
            continue
        name_by_src[src] = _load_item_names_for(master_conn, src)

    enriched = []
    for r in items:
        row = dict(r)
        src = r["source_warehouse_code"]
        item_id = r["item_id"]
        if src and name_by_src.get(src):
            item = name_by_src[src].get(item_id)
            if item:
                row["item_name"] = item["name"]
                row["item_sku"] = item["sku"]
            else:
                row.setdefault("item_name", "—")
                row.setdefault("item_sku", "—")
        else:
            row.setdefault("item_name", "—")
            row.setdefault("item_sku", "—")
        enriched.append(row)

    return {
        "event": dict(event),
        "warehouses": [dict(r) for r in warehouses],
        # Avoid the key name 'items' — dict.items is a builtin method and
        # Jinja's attribute lookup would shadow the data on `detail.items`.
        "event_items": enriched,
    }


def _load_item_names_for(master_conn, source_warehouse_code: str) -> dict[int, dict]:
    """Open the source warehouse db and return {item_id: {name, sku}}.

    Returns {} if the source warehouse can't be opened (deleted, missing
    file, etc.) — callers fall back to "—".
    """
    from contextlib import closing
    target_path = _resolve_warehouse_db_path(master_conn, source_warehouse_code)
    if target_path is None or not __import__("pathlib").Path(target_path).exists():
        return {}
    try:
        with closing(sqlite3.connect(target_path)) as src_conn:
            src_conn.row_factory = sqlite3.Row
            rows = src_conn.execute("SELECT id, sku, name FROM items").fetchall()
            return {r["id"]: {"name": r["name"], "sku": r["sku"]} for r in rows}
    except sqlite3.Error:
        return {}
