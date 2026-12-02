"""P1 RD center: SOP/allergen/food-safety binding, store adoption, trials, inspection.

Pure helpers only — no Flask. Gene ordering shelf state is intentionally out of scope;
handoff fields are limited to item id, recipe version, store, effective/retired times.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from blueprints.recipe_cost_pure import traced_recipe_cost


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _loads(raw: str | None, default: Any):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def ensure_p1_tables(conn: sqlite3.Connection) -> None:
    """Idempotent DDL for P1 adoption / trial / inspection tables."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS recipe_sop_bindings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_version_id INTEGER NOT NULL UNIQUE,
            sop_code TEXT NOT NULL,
            sop_version INTEGER NOT NULL,
            content_summary TEXT,
            allergens_json TEXT NOT NULL DEFAULT '[]',
            food_safety_signed_by INTEGER,
            food_safety_signed_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
        );

        CREATE TABLE IF NOT EXISTS store_recipe_adoptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_version_id INTEGER NOT NULL,
            warehouse_code TEXT NOT NULL,
            config_status TEXT NOT NULL DEFAULT 'configured',
            configured_at TEXT NOT NULL,
            configured_by INTEGER,
            ack_status TEXT NOT NULL DEFAULT 'pending',
            ack_by INTEGER,
            ack_at TEXT,
            training_completed_at TEXT,
            pending_reasons_json TEXT NOT NULL DEFAULT '[]',
            UNIQUE(recipe_version_id, warehouse_code),
            FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
        );

        CREATE TABLE IF NOT EXISTS recipe_trial_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_version_id INTEGER NOT NULL,
            batch_code TEXT NOT NULL,
            ingredients_json TEXT NOT NULL,
            target_yield_kg REAL,
            actual_yield_kg REAL,
            blind_score REAL,
            deviation_note TEXT,
            disposition TEXT,
            change_reason TEXT,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
        );

        CREATE TABLE IF NOT EXISTS store_inspection_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_version_id INTEGER NOT NULL,
            warehouse_code TEXT NOT NULL,
            finding TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            resulting_version_id INTEGER,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
        );
        """
    )


def bind_sop(
    conn,
    recipe_version_id: int,
    *,
    sop_code: str,
    sop_version: int,
    allergens: list[str],
    content_summary: str | None = None,
) -> dict:
    """Bind SOP + allergens to an approved/published/superseded frozen version."""
    version = conn.execute(
        "SELECT id, status, version FROM recipe_versions WHERE id=?",
        (recipe_version_id,),
    ).fetchone()
    if version is None:
        raise ValueError("版本不存在")
    if version["status"] not in ("approved", "published", "superseded"):
        raise ValueError("仅已批准或已发布版本可绑定 SOP")
    if not sop_code.strip():
        raise ValueError("SOP 编号不能为空")
    if int(sop_version) <= 0:
        raise ValueError("SOP 版本必须为正整数")
    cleaned = [a.strip() for a in allergens if a and str(a).strip()]
    if not cleaned:
        raise ValueError("至少声明一种过敏原，或显式填写「无」")
    now = now_str()
    existing = conn.execute(
        "SELECT id, food_safety_signed_by, food_safety_signed_at FROM recipe_sop_bindings "
        "WHERE recipe_version_id=?",
        (recipe_version_id,),
    ).fetchone()
    payload = (
        sop_code.strip(),
        int(sop_version),
        (content_summary or "").strip() or None,
        json.dumps(cleaned, ensure_ascii=False),
        now,
        recipe_version_id,
    )
    if existing:
        conn.execute(
            """UPDATE recipe_sop_bindings
               SET sop_code=?, sop_version=?, content_summary=?, allergens_json=?,
                   food_safety_signed_by=NULL, food_safety_signed_at=NULL, created_at=?
               WHERE recipe_version_id=?""",
            payload,
        )
    else:
        conn.execute(
            """INSERT INTO recipe_sop_bindings
               (sop_code, sop_version, content_summary, allergens_json, created_at,
                recipe_version_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            payload,
        )
    _refresh_adoption_pending_reasons(conn, recipe_version_id)
    return get_sop_binding(conn, recipe_version_id)


def sign_food_safety(conn, recipe_version_id: int, *, user_id: int, editor_id: int | None) -> dict:
    """Independent food-safety sign-off; signer must not be the recipe editor."""
    binding = get_sop_binding(conn, recipe_version_id)
    if binding is None:
        raise ValueError("请先绑定同版 SOP 与过敏原")
    if editor_id is not None and user_id == editor_id:
        raise ValueError("配方编辑者不能做食安签核")
    if binding.get("food_safety_signed_by"):
        raise ValueError("食安已签核，勿重复签核")
    now = now_str()
    conn.execute(
        "UPDATE recipe_sop_bindings SET food_safety_signed_by=?, food_safety_signed_at=? "
        "WHERE recipe_version_id=?",
        (user_id, now, recipe_version_id),
    )
    _refresh_adoption_pending_reasons(conn, recipe_version_id)
    return get_sop_binding(conn, recipe_version_id)


def get_sop_binding(conn, recipe_version_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM recipe_sop_bindings WHERE recipe_version_id=?",
        (recipe_version_id,),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["allergens"] = _loads(data.pop("allergens_json"), [])
    return data


def pending_reasons_for_version(conn, recipe_version_id: int, *, expected_sop_version: int | None = None) -> list[str]:
    """Explicit blockers that keep a store from being treated as adopted."""
    reasons: list[str] = []
    version = conn.execute(
        "SELECT id, status, version FROM recipe_versions WHERE id=?",
        (recipe_version_id,),
    ).fetchone()
    if version is None:
        return ["版本不存在"]
    binding = get_sop_binding(conn, recipe_version_id)
    if binding is None:
        reasons.append("缺少同版 SOP 与过敏原绑定")
    else:
        if expected_sop_version is not None and binding["sop_version"] != expected_sop_version:
            reasons.append(
                f"SOP 版本错配：期望 V{expected_sop_version}，实际 SOP V{binding['sop_version']}"
            )
        if version["version"] != binding["sop_version"]:
            reasons.append(
                f"SOP/V{binding['sop_version']} 与配方 V{version['version']} 版本不一致"
            )
        if not binding.get("food_safety_signed_by"):
            reasons.append("缺少独立食安签核")
        if not binding.get("allergens"):
            reasons.append("过敏原清单为空")
    return reasons


def _refresh_adoption_pending_reasons(conn, recipe_version_id: int) -> None:
    reasons = pending_reasons_for_version(conn, recipe_version_id)
    rows = conn.execute(
        "SELECT id, ack_status FROM store_recipe_adoptions WHERE recipe_version_id=?",
        (recipe_version_id,),
    ).fetchall()
    for row in rows:
        if row["ack_status"] == "acked" and reasons:
            # Keep historical ack, but expose that adoption is no longer clean.
            ack_status = "blocked"
        else:
            ack_status = row["ack_status"]
        conn.execute(
            "UPDATE store_recipe_adoptions SET pending_reasons_json=?, ack_status=? WHERE id=?",
            (json.dumps(reasons, ensure_ascii=False), ack_status, row["id"]),
        )


def configure_store_adoption(
    conn,
    recipe_version_id: int,
    warehouse_code: str,
    *,
    user_id: int,
    expected_sop_version: int | None = None,
) -> dict:
    """Mark a store as configured for a frozen version (does not equal adopted)."""
    version = conn.execute(
        "SELECT id, status FROM recipe_versions WHERE id=?",
        (recipe_version_id,),
    ).fetchone()
    if version is None:
        raise ValueError("版本不存在")
    if version["status"] not in ("approved", "published", "superseded"):
        raise ValueError("仅已批准或已发布版本可配置门店采用")
    reasons = pending_reasons_for_version(
        conn, recipe_version_id, expected_sop_version=expected_sop_version,
    )
    now = now_str()
    existing = conn.execute(
        "SELECT id FROM store_recipe_adoptions WHERE recipe_version_id=? AND warehouse_code=?",
        (recipe_version_id, warehouse_code),
    ).fetchone()
    if existing:
        conn.execute(
            """UPDATE store_recipe_adoptions
               SET config_status='configured', configured_at=?, configured_by=?,
                   ack_status='pending', ack_by=NULL, ack_at=NULL,
                   training_completed_at=NULL, pending_reasons_json=?
               WHERE id=?""",
            (now, user_id, json.dumps(reasons, ensure_ascii=False), existing["id"]),
        )
    else:
        conn.execute(
            """INSERT INTO store_recipe_adoptions
               (recipe_version_id, warehouse_code, config_status, configured_at,
                configured_by, ack_status, pending_reasons_json)
               VALUES (?, ?, 'configured', ?, ?, 'pending', ?)""",
            (
                recipe_version_id,
                warehouse_code,
                now,
                user_id,
                json.dumps(reasons, ensure_ascii=False),
            ),
        )
    return store_adoption_status(conn, recipe_version_id, warehouse_code)


def acknowledge_store_adoption(
    conn,
    recipe_version_id: int,
    warehouse_code: str,
    *,
    user_id: int,
    training_completed: bool = True,
) -> dict:
    """Store ack + training. Never returns adopted when blockers remain."""
    row = conn.execute(
        "SELECT * FROM store_recipe_adoptions WHERE recipe_version_id=? AND warehouse_code=?",
        (recipe_version_id, warehouse_code),
    ).fetchone()
    if row is None or row["config_status"] != "configured":
        raise ValueError("本店未配置该版本，无法签收")
    reasons = pending_reasons_for_version(conn, recipe_version_id)
    if reasons:
        conn.execute(
            "UPDATE store_recipe_adoptions SET pending_reasons_json=?, ack_status='blocked' "
            "WHERE id=?",
            (json.dumps(reasons, ensure_ascii=False), row["id"]),
        )
        raise ValueError("待确认：" + "；".join(reasons))
    if not training_completed:
        raise ValueError("请先完成培训签收")
    now = now_str()
    conn.execute(
        """UPDATE store_recipe_adoptions
           SET ack_status='acked', ack_by=?, ack_at=?, training_completed_at=?,
               pending_reasons_json='[]'
           WHERE id=?""",
        (user_id, now, now, row["id"]),
    )
    return store_adoption_status(conn, recipe_version_id, warehouse_code)


def store_adoption_status(conn, recipe_version_id: int, warehouse_code: str) -> dict:
    """Business adoption read model for one store."""
    version = conn.execute(
        "SELECT id, version, status, published_at, created_at FROM recipe_versions WHERE id=?",
        (recipe_version_id,),
    ).fetchone()
    binding = get_sop_binding(conn, recipe_version_id)
    row = conn.execute(
        "SELECT * FROM store_recipe_adoptions WHERE recipe_version_id=? AND warehouse_code=?",
        (recipe_version_id, warehouse_code),
    ).fetchone()
    if row is None:
        return {
            "warehouse_code": warehouse_code,
            "recipe_version_id": recipe_version_id,
            "version": version["version"] if version else None,
            "adoption_status": "unauthorized",
            "business_adoption": "not_in_scope",
            "pending_reasons": ["门店不在采用范围"],
            "configured": False,
            "acked": False,
            "sop": binding,
            "configured_at": None,
            "ack_at": None,
            "training_completed_at": None,
        }
    data = dict(row)
    reasons = _loads(data.pop("pending_reasons_json"), [])
    blockers = pending_reasons_for_version(conn, recipe_version_id)
    reasons = list(dict.fromkeys([*reasons, *blockers]))
    acked = data["ack_status"] == "acked" and not reasons
    if data["config_status"] != "configured":
        adoption_status = "revoked"
        business = "revoked"
    elif reasons:
        adoption_status = "pending_confirm"
        business = "pending_confirm"
    elif data["ack_status"] == "acked":
        adoption_status = "adopted"
        business = "adopted"
    else:
        adoption_status = "pending_ack"
        business = "pending_ack"
    return {
        "warehouse_code": warehouse_code,
        "recipe_version_id": recipe_version_id,
        "version": version["version"] if version else None,
        "version_status": version["status"] if version else None,
        "adoption_status": adoption_status,
        "business_adoption": business,
        "pending_reasons": reasons,
        "configured": True,
        "acked": acked,
        "sop": binding,
        "configured_at": data.get("configured_at"),
        "ack_at": data.get("ack_at"),
        "training_completed_at": data.get("training_completed_at"),
        "ack_by": data.get("ack_by"),
    }


def list_adoptions_for_recipe(conn, recipe_type: str, recipe_id: int, source: str) -> list[dict]:
    rows = conn.execute(
        """SELECT a.*, v.version, v.status AS version_status
           FROM store_recipe_adoptions a
           JOIN recipe_versions v ON v.id=a.recipe_version_id
           WHERE v.recipe_type=? AND v.recipe_id=? AND v.source_warehouse_code=?
           ORDER BY v.version DESC, a.warehouse_code""",
        (recipe_type, recipe_id, source),
    ).fetchall()
    out = []
    for row in rows:
        out.append(store_adoption_status(conn, row["recipe_version_id"], row["warehouse_code"]))
    return out


def _decode_trial_ingredients(raw: str | None) -> tuple[list[dict], float | None]:
    parsed = _loads(raw, [])
    if isinstance(parsed, dict):
        return list(parsed.get("lines") or []), parsed.get("purchase_batch_cost")
    return list(parsed or []), None


def create_trial_batch(
    conn,
    recipe_version_id: int,
    *,
    batch_code: str,
    ingredients: list[dict],
    target_yield_kg: float,
    actual_yield_kg: float,
    blind_score: float | None = None,
    deviation_note: str | None = None,
    disposition: str | None = None,
    change_reason: str | None = None,
    purchase_batch_cost: float | None = None,
    user_id: int | None = None,
) -> dict:
    version = conn.execute(
        "SELECT id, status FROM recipe_versions WHERE id=?",
        (recipe_version_id,),
    ).fetchone()
    if version is None:
        raise ValueError("版本不存在")
    if not batch_code.strip():
        raise ValueError("试制批号不能为空")
    if not ingredients:
        raise ValueError("试制批次需记录原料与称量单位")
    for line in ingredients:
        if not line.get("name") or line.get("qty") is None or not line.get("unit"):
            raise ValueError("原料行需含 name / qty / unit")
    now = now_str()
    payload = {"lines": ingredients, "purchase_batch_cost": purchase_batch_cost}
    cur = conn.execute(
        """INSERT INTO recipe_trial_batches
           (recipe_version_id, batch_code, ingredients_json, target_yield_kg,
            actual_yield_kg, blind_score, deviation_note, disposition, change_reason,
            created_by, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            recipe_version_id,
            batch_code.strip(),
            json.dumps(payload, ensure_ascii=False),
            float(target_yield_kg),
            float(actual_yield_kg),
            blind_score,
            (deviation_note or "").strip() or None,
            (disposition or "").strip() or None,
            (change_reason or "").strip() or None,
            user_id,
            now,
        ),
    )
    return get_trial_batch(conn, cur.lastrowid)


def get_trial_batch(conn, batch_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM recipe_trial_batches WHERE id=?", (batch_id,),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    lines, purchase = _decode_trial_ingredients(data.pop("ingredients_json"))
    data["ingredients"] = lines
    data["purchase_batch_cost"] = purchase
    return data


def list_trial_batches(conn, recipe_version_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM recipe_trial_batches WHERE recipe_version_id=? ORDER BY id",
        (recipe_version_id,),
    ).fetchall()
    out = []
    for row in rows:
        data = dict(row)
        lines, purchase = _decode_trial_ingredients(data.pop("ingredients_json"))
        data["ingredients"] = lines
        data["purchase_batch_cost"] = purchase
        out.append(data)
    return out


def freeze_cost_from_trial(
    *,
    purchase_batch_cost: float,
    actual_yield_kg: float,
) -> dict:
    """Recompute frozen unit cost evidence from a trial batch (kg basis)."""
    if actual_yield_kg is None or float(actual_yield_kg) <= 0:
        return {
            "purchase_batch_cost": purchase_batch_cost,
            "actual_yield_kg": actual_yield_kg,
            "unit_cost_per_kg_purchase": None,
            "missing": ["zero_or_missing_yield"],
        }
    unit = round(float(purchase_batch_cost) / float(actual_yield_kg), 6)
    return {
        "purchase_batch_cost": purchase_batch_cost,
        "actual_yield_kg": float(actual_yield_kg),
        "unit_cost_per_kg_purchase": unit,
        "missing": [],
        "basis": "trial_batch_purchase_over_usable_yield_kg",
    }


def compute_version_frozen_cost(snapshot: dict) -> dict:
    """Reuse P0 traced cost against a frozen snapshot."""
    return traced_recipe_cost(snapshot)


def file_inspection_feedback(
    conn,
    recipe_version_id: int,
    *,
    warehouse_code: str,
    finding: str,
    user_id: int | None = None,
) -> dict:
    if not finding.strip():
        raise ValueError("抽检反馈不能为空")
    adoption = store_adoption_status(conn, recipe_version_id, warehouse_code)
    if adoption["adoption_status"] == "unauthorized":
        raise ValueError("对照店无权提交抽检")
    if adoption["business_adoption"] != "adopted":
        raise ValueError("仅已采用门店可触发抽检改版")
    cur = conn.execute(
        """INSERT INTO store_inspection_feedback
           (recipe_version_id, warehouse_code, finding, status, created_by, created_at)
           VALUES (?, ?, ?, 'open', ?, ?)""",
        (recipe_version_id, warehouse_code, finding.strip(), user_id, now_str()),
    )
    return get_inspection(conn, cur.lastrowid)


def get_inspection(conn, feedback_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM store_inspection_feedback WHERE id=?", (feedback_id,),
    ).fetchone()
    return _decorate_inspection(conn, dict(row)) if row else None


def _business_version_label(conn, version_id: int | None) -> str | None:
    if version_id is None:
        return None
    row = conn.execute(
        "SELECT version FROM recipe_versions WHERE id=?", (version_id,),
    ).fetchone()
    if row is None:
        return None
    return f"V{row['version']}"


def _decorate_inspection(conn, row: dict) -> dict:
    """Attach business version labels so UI never confuses internal ids with Vn."""
    data = dict(row)
    resulting_id = data.get("resulting_version_id")
    data["resulting_business_version"] = _business_version_label(conn, resulting_id)
    data["resulting_version_internal_id"] = resulting_id
    return data


def list_inspections(
    conn,
    recipe_version_id: int,
    *,
    warehouse_codes: list[str] | set[str] | None = None,
) -> list[dict]:
    """List inspections; optionally restrict to authorized store codes."""
    if warehouse_codes is None:
        rows = conn.execute(
            "SELECT * FROM store_inspection_feedback WHERE recipe_version_id=? ORDER BY id",
            (recipe_version_id,),
        ).fetchall()
    else:
        codes = sorted({c for c in warehouse_codes if c})
        if not codes:
            return []
        placeholders = ",".join("?" for _ in codes)
        rows = conn.execute(
            f"""SELECT * FROM store_inspection_feedback
                WHERE recipe_version_id=? AND warehouse_code IN ({placeholders})
                ORDER BY id""",
            (recipe_version_id, *codes),
        ).fetchall()
    return [_decorate_inspection(conn, dict(r)) for r in rows]


def inspection_scope_status(
    conn,
    recipe_version_id: int,
    *,
    allowed_warehouse_codes: set[str] | list[str],
    is_rd_viewer: bool = False,
) -> dict:
    """Decide whether the caller may read inspections / related history.

    Store users with zero overlapping adoption/config scope get an explicit
    out-of-scope marker and must not receive other stores' detail rows.
    RD viewers see only their authorized warehouse set.
    """
    allowed = {c for c in allowed_warehouse_codes if c}
    version = conn.execute(
        "SELECT id, version, status FROM recipe_versions WHERE id=?",
        (recipe_version_id,),
    ).fetchone()
    if version is None:
        return {
            "access": "missing",
            "business_version": None,
            "allowed_warehouse_codes": sorted(allowed),
            "message": "版本不存在",
        }
    if is_rd_viewer:
        return {
            "access": "ok",
            "business_version": f"V{version['version']}",
            "allowed_warehouse_codes": sorted(allowed),
            "message": None,
        }
    if not allowed:
        return {
            "access": "out_of_scope",
            "business_version": f"V{version['version']}",
            "allowed_warehouse_codes": [],
            "message": "越范围：当前账号无权查看该配方抽检或关联历史",
        }
    scoped = []
    for code in sorted(allowed):
        status = store_adoption_status(conn, recipe_version_id, code)
        if status["business_adoption"] != "not_in_scope":
            scoped.append(code)
    if not scoped:
        return {
            "access": "out_of_scope",
            "business_version": f"V{version['version']}",
            "allowed_warehouse_codes": sorted(allowed),
            "message": "越范围：本店未在该版本作用范围内，不披露他店抽检详情",
        }
    return {
        "access": "ok",
        "business_version": f"V{version['version']}",
        "allowed_warehouse_codes": scoped,
        "message": None,
    }


def _version_row(conn, version_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM recipe_versions WHERE id=?", (version_id,),
    ).fetchone()
    return dict(row) if row else None


def assert_same_recipe_chain(origin: dict, resulting: dict) -> None:
    """Reject cross-source / cross-recipe / non-successor links."""
    if (
        origin["recipe_type"],
        origin["recipe_id"],
        origin["source_warehouse_code"],
    ) != (
        resulting["recipe_type"],
        resulting["recipe_id"],
        resulting["source_warehouse_code"],
    ):
        raise ValueError(
            "改版目标必须与抽检原版同一来源仓与配方链"
            f"（期望 {origin['source_warehouse_code']}/"
            f"{origin['recipe_type']}#{origin['recipe_id']}）"
        )
    if int(resulting["version"]) <= int(origin["version"]):
        raise ValueError(
            f"后继业务版号必须大于原版 V{origin['version']}，"
            f"实际为 V{resulting['version']}"
        )


def successor_ready_at_store(conn, resulting_version_id: int, warehouse_code: str) -> dict:
    """Independent-approve → publish → store adoption gate for retiring an older version."""
    from blueprints.publish_recipe_pure import independently_approved

    resulting = _version_row(conn, resulting_version_id)
    if resulting is None:
        raise ValueError("后继版本不存在")
    snapshot = _loads(resulting.get("snapshot_json"), {})
    approved = independently_approved(snapshot, resulting)
    published = resulting["status"] == "published" and bool(resulting.get("published_at"))
    adoption = store_adoption_status(conn, resulting_version_id, warehouse_code)
    adopted = adoption.get("business_adoption") == "adopted"
    ready = bool(approved and published and adopted)
    return {
        "ready": ready,
        "independently_approved": approved,
        "published": published,
        "business_adoption": adoption.get("business_adoption"),
        "warehouse_code": warehouse_code,
        "resulting_version_id": resulting_version_id,
        "business_version": resulting["version"],
        "message": None
        if ready
        else (
            "后继版尚未在目标店生效：须独立批准、发布到目标店，"
            "且该店 business_adoption=adopted 后才能停用旧版"
        ),
    }


def link_inspection_to_revision(
    conn,
    feedback_id: int,
    resulting_version_id: int,
    *,
    origin_version_id: int,
) -> dict:
    """Bind an inspection on ``origin_version_id`` to a same-chain successor version.

    Does **not** retire the origin version; call
    :func:`retire_version_after_successor_effective` after the successor is
    independently approved, published, and adopted at the inspecting store.
    """
    feedback = get_inspection(conn, feedback_id)
    if feedback is None:
        raise ValueError("抽检记录不存在")
    if feedback["status"] not in ("open", "triggered_revision"):
        raise ValueError("抽检已关闭")
    if int(feedback["recipe_version_id"]) != int(origin_version_id):
        raise ValueError("抽检记录不属于 URL 指定的原版，拒绝串链")
    origin = _version_row(conn, origin_version_id)
    if origin is None:
        raise ValueError("原版不存在")
    resulting = _version_row(conn, resulting_version_id)
    if resulting is None:
        raise ValueError("改版目标版本不存在")
    assert_same_recipe_chain(origin, resulting)
    if resulting["status"] not in ("approved", "published"):
        raise ValueError("后继版须先独立批准（approved/published）才能关联抽检改版")
    from blueprints.publish_recipe_pure import independently_approved

    if not independently_approved(_loads(resulting.get("snapshot_json"), {}), resulting):
        raise ValueError("后继版缺少独立批准凭据，不能关联抽检改版")
    conn.execute(
        """UPDATE store_inspection_feedback
           SET status='triggered_revision', resulting_version_id=?
           WHERE id=?""",
        (resulting_version_id, feedback_id),
    )
    return get_inspection(conn, feedback_id)


def retire_version(
    conn,
    recipe_version_id: int,
    *,
    reason: str = "superseded_by_inspection_revision",
) -> dict:
    """Low-level supersede marker. Prefer :func:`retire_version_after_successor_effective`."""
    version = _version_row(conn, recipe_version_id)
    if version is None:
        raise ValueError("版本不存在")
    if version["status"] == "draft":
        raise ValueError("草稿不能标记停用")
    now = now_str()
    snapshot = _loads(version["snapshot_json"], {})
    snapshot["retired"] = {"at": now, "reason": reason}
    conn.execute(
        "UPDATE recipe_versions SET status='superseded', snapshot_json=? WHERE id=? "
        "AND status IN ('published', 'approved', 'superseded')",
        (json.dumps(snapshot, ensure_ascii=False, sort_keys=True), recipe_version_id),
    )
    row = conn.execute(
        "SELECT * FROM recipe_versions WHERE id=?", (recipe_version_id,),
    ).fetchone()
    return dict(row)


def retire_version_after_successor_effective(
    conn,
    origin_version_id: int,
    *,
    feedback_id: int | None = None,
    resulting_version_id: int | None = None,
) -> dict:
    """Retire origin only after linked successor is effective at the inspecting store."""
    origin = _version_row(conn, origin_version_id)
    if origin is None:
        raise ValueError("原版不存在")
    if feedback_id is not None:
        feedback = get_inspection(conn, feedback_id)
        if feedback is None:
            raise ValueError("抽检记录不存在")
        if int(feedback["recipe_version_id"]) != int(origin_version_id):
            raise ValueError("抽检记录不属于该原版")
        resulting_version_id = feedback.get("resulting_version_id") or resulting_version_id
        warehouse_code = feedback["warehouse_code"]
    else:
        if resulting_version_id is None:
            raise ValueError("须提供抽检记录或后继版本")
        row = conn.execute(
            """SELECT * FROM store_inspection_feedback
               WHERE recipe_version_id=? AND resulting_version_id=?
               ORDER BY id DESC LIMIT 1""",
            (origin_version_id, resulting_version_id),
        ).fetchone()
        if row is None:
            raise ValueError("未找到指向此后继版的抽检关联")
        feedback = _decorate_inspection(conn, dict(row))
        warehouse_code = feedback["warehouse_code"]
    if resulting_version_id is None:
        raise ValueError("抽检尚未关联后继版，不能停用旧版")
    resulting = _version_row(conn, resulting_version_id)
    if resulting is None:
        raise ValueError("后继版本不存在")
    assert_same_recipe_chain(origin, resulting)
    gate = successor_ready_at_store(conn, resulting_version_id, warehouse_code)
    if not gate["ready"]:
        raise ValueError(gate["message"])
    retired = retire_version(
        conn,
        origin_version_id,
        reason=(
            f"superseded_by_inspection_revision:"
            f"V{resulting['version']}@{warehouse_code}"
        ),
    )
    return {
        "origin": retired,
        "gate": gate,
        "feedback_id": feedback["id"],
        "resulting_version_id": resulting_version_id,
    }


def gene_handoff_fields(conn, recipe_version_id: int, warehouse_codes: list[str]) -> dict:
    """Boundary shared with Gene: item/version/store/effective/retired only.

    Excludes BOM, cost, shelf/orderable flags, and other operational detail.
    """
    version = conn.execute(
        "SELECT * FROM recipe_versions WHERE id=?", (recipe_version_id,),
    ).fetchone()
    if version is None:
        raise ValueError("版本不存在")
    snapshot = _loads(version["snapshot_json"], {})
    head = snapshot.get("head") or {}
    retired = snapshot.get("retired") or {}
    published_at = version["published_at"]
    stores = []
    for code in warehouse_codes:
        adoption = store_adoption_status(conn, recipe_version_id, code)
        if adoption["business_adoption"] == "not_in_scope" and not adoption.get("configured_at"):
            stores.append({
                "warehouse_code": code,
                "in_scope": False,
                "effective_at": None,
                "retired_at": None,
                "adoption_status": adoption["adoption_status"],
                "business_adoption": adoption["business_adoption"],
            })
            continue
        effective = published_at or adoption.get("ack_at") or adoption.get("configured_at")
        stores.append({
            "warehouse_code": code,
            "in_scope": True,
            "effective_at": effective,
            "retired_at": retired.get("at") if version["status"] == "superseded" else None,
            "adoption_status": adoption["adoption_status"],
            "business_adoption": adoption["business_adoption"],
        })
    return {
        "primary_item_id": version["recipe_id"],
        "item_name": head.get("name"),
        "recipe_type": version["recipe_type"],
        "business_version": version["version"],
        "business_version_label": f"V{version['version']}",
        "recipe_version_internal_id": version["id"],
        "status": version["status"],
        "published_at": published_at,
        "retired_at": retired.get("at") if version["status"] == "superseded" else None,
        "stores": stores,
        "note": (
            "Gene 订货目录上架状态由 Gene 侧维护；本页只交接主品项 ID / 业务版号 / "
            "目标店 / 生效与停用时间，不表示已上架。"
        ),
    }


def historical_version_packet(
    conn,
    recipe_version_id: int,
    *,
    allowed_warehouse_codes: list[str] | set[str] | None = None,
) -> dict:
    """After V3 goes live, V2 SOP / approval / trials / acks remain readable.

    When ``allowed_warehouse_codes`` is set, adoptions and inspections are
    filtered to that set so other stores' detail cannot be reverse-read.
    """
    version = conn.execute(
        "SELECT * FROM recipe_versions WHERE id=?", (recipe_version_id,),
    ).fetchone()
    if version is None:
        raise ValueError("版本不存在")
    snapshot = _loads(version["snapshot_json"], {})
    if allowed_warehouse_codes is None:
        adoption_codes = [
            row["warehouse_code"]
            for row in conn.execute(
                "SELECT warehouse_code FROM store_recipe_adoptions WHERE recipe_version_id=?",
                (recipe_version_id,),
            ).fetchall()
        ]
        inspection_filter = None
    else:
        allowed = {c for c in allowed_warehouse_codes if c}
        adoption_codes = [
            row["warehouse_code"]
            for row in conn.execute(
                "SELECT warehouse_code FROM store_recipe_adoptions WHERE recipe_version_id=?",
                (recipe_version_id,),
            ).fetchall()
            if row["warehouse_code"] in allowed
        ]
        inspection_filter = allowed
    version_dict = dict(version)
    version_dict["business_version_label"] = f"V{version['version']}"
    return {
        "version": version_dict,
        "sop": get_sop_binding(conn, recipe_version_id),
        "approval": snapshot.get("cost_freeze"),
        "submission": snapshot.get("submission"),
        "trials": list_trial_batches(conn, recipe_version_id),
        "adoptions": [
            store_adoption_status(conn, recipe_version_id, code)
            for code in adoption_codes
        ],
        "inspections": list_inspections(
            conn, recipe_version_id, warehouse_codes=inspection_filter,
        ),
    }
