"""Transactional administration and request-time scoped grant resolution."""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
from datetime import datetime, timezone

from werkzeug.security import generate_password_hash

from permission_catalog import ACTOR_CODES, DEPENDENCIES, MCP_CODES, RD_SCOPED_CODES, WEB_CODES

MANAGED_TOKEN = '{"managed_access":1}'
_CHANNEL_CODES = {"web": WEB_CODES, "mcp": MCP_CODES, "actor": ACTOR_CODES}

_ACTIVE_JOINS = """
    FROM access_bindings b
    JOIN access_packages p ON p.role_id=b.role_id
    JOIN roles r ON r.id=p.role_id AND r.is_builtin=0
    JOIN warehouses w ON w.id=b.warehouse_id AND w.tenant_id=r.tenant_id
    JOIN tenants t ON t.id=w.tenant_id AND t.status='active'
"""
_ACTIVE_FILTER = """
    WHERE b.subject_kind=? AND b.subject_id=? AND b.channel=?
      AND b.withdrawn_at IS NULL AND b.starts_at<=? AND b.expires_at>?
"""

_ACTIVE = _ACTIVE_JOINS + _ACTIVE_FILTER


class AccessConflict(ValueError):
    """A concurrent change or conflicting retry invalidated the preview."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _encoded(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _time(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("请提供带时区的起止时间")
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _package(conn, role_id: int):
    row = conn.execute(
        """SELECT r.*, p.version FROM roles r JOIN access_packages p ON p.role_id=r.id
           WHERE r.id=? AND r.is_builtin=0""", (role_id,),
    ).fetchone()
    if row is None:
        raise ValueError("自定义角色包不存在")
    return dict(row)


def _codes(conn, role_id: int) -> set[str]:
    return {row[0] for row in conn.execute(
        "SELECT permission_code FROM role_permissions WHERE role_id=?", (role_id,),
    )}


def _bound_rows(conn, role_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        """SELECT b.*, s.anchor_version_id, s.scope_kind FROM access_bindings b
           LEFT JOIN access_recipe_scopes s ON s.binding_id=b.id
           WHERE b.role_id=? ORDER BY b.id""", (role_id,),
    )]


def user_warehouses(conn, user_id: int, tenant_id: int) -> list[int]:
    now = utc_now()
    return [row[0] for row in conn.execute(
        "SELECT DISTINCT w.id " + _ACTIVE + " AND w.tenant_id=?",
        ("user", user_id, "web", now, now, tenant_id),
    )]


def user_codes(conn, user_id: int, tenant_id: int, warehouse_id: int, channel="web",
               *, excluding=0) -> set[str]:
    now = utc_now()
    roles = conn.execute(
        "SELECT r.id " + _ACTIVE + " AND w.tenant_id=? AND w.id=? AND b.id<>?",
        ("user", user_id, channel, now, now, tenant_id, warehouse_id, excluding),
    ).fetchall()
    return set().union(*(_codes(conn, row[0]) for row in roles)) & _CHANNEL_CODES[channel]


def recipe_scopes(conn, user_id: int, tenant_id: int, warehouse_id: int, *, excluding=0) -> list[dict]:
    now = utc_now()
    rows = conn.execute(
        """SELECT v.recipe_type, v.recipe_id, v.id AS anchor_version_id,
                  v.version, s.scope_kind, rp.permission_code, b.id AS binding_id,
                  b.role_id, b.starts_at, b.expires_at """ + _ACTIVE_JOINS + """
           JOIN access_recipe_scopes s ON s.binding_id=b.id
           JOIN recipe_versions v ON v.id=s.anchor_version_id AND v.source_warehouse_code=w.code
           JOIN role_permissions rp ON rp.role_id=r.id
        """ + _ACTIVE_FILTER + """
           AND w.tenant_id=? AND w.id=? AND w.warehouse_type='rd' AND b.id<>?
           AND EXISTS (
               SELECT 1 FROM users u WHERE u.id=b.subject_id AND u.tenant_id=w.tenant_id
                 AND u.is_active=1 AND u.is_admin=0
           )
           ORDER BY v.recipe_type, v.recipe_id, v.id, b.id, rp.permission_code""",
        ("user", user_id, "web", now, now, tenant_id, warehouse_id, excluding),
    ).fetchall()
    return [dict(row) for row in rows if row["permission_code"] in RD_SCOPED_CODES]


def _legacy_codes(conn, user_id, tenant_id, warehouse_id):
    return {row[0] for row in conn.execute(
        """SELECT rp.permission_code FROM warehouse_users wu
           JOIN roles r ON r.code=wu.role AND (r.is_builtin=1 OR r.tenant_id=?)
           JOIN role_permissions rp ON rp.role_id=r.id
           WHERE wu.user_id=? AND wu.warehouse_id=?""", (tenant_id, user_id, warehouse_id),
    )}


def actor_codes(conn, actor_id: int, tenant_id: int, warehouse_code: str) -> set[str]:
    row = conn.execute(
        """SELECT w.id FROM warehouses w JOIN users u ON u.tenant_id=w.tenant_id
           WHERE w.tenant_id=? AND w.code=? AND u.id=? AND u.is_admin=0 AND u.is_active=1""",
        (tenant_id, warehouse_code, actor_id),
    ).fetchone()
    if row is None:
        return set()
    return user_codes(conn, actor_id, tenant_id, row[0], channel="actor")


def agent_access(conn, token_id: int, bound_actor_id: int) -> tuple[set[str], list[str]] | None:
    now = utc_now()
    row = conn.execute(
        """SELECT r.id, w.code, w.tenant_id, b.id """ + _ACTIVE + """
           AND EXISTS (SELECT 1 FROM users u WHERE u.id=? AND u.tenant_id=w.tenant_id
                       AND u.is_active=1 AND u.is_admin=0)""",
        ("agent", token_id, "mcp", now, now, bound_actor_id),
    ).fetchone()
    if row is None:
        return None
    warehouses = [wh[0] for wh in conn.execute(
        """SELECT w.code FROM access_agent_warehouses aw
           JOIN warehouses w ON w.id=aw.warehouse_id
           WHERE aw.binding_id=? AND w.tenant_id=? ORDER BY w.code""", (row[3], row[2]),
    )]
    return _codes(conn, row[0]) & MCP_CODES, sorted({row[1], *warehouses})


def _validate_subject(conn, *, kind, subject_id, warehouse_id, channel, issuer):
    wh = conn.execute("SELECT * FROM warehouses WHERE id=?", (warehouse_id,)).fetchone()
    if wh is None:
        raise ValueError("仓店不存在")
    actor_id = subject_id
    if kind == "agent":
        token = conn.execute(
            """SELECT bound_actor_id FROM agent_tokens WHERE id=? AND revoked_at IS NULL
               AND permission_codes_json=?""", (subject_id, MANAGED_TOKEN),
        ).fetchone()
        if token is None:
            raise ValueError("请选择受管且未撤销的 Agent 凭证")
        actor_id = token[0]
    actor = conn.execute("SELECT * FROM users WHERE id=?", (actor_id,)).fetchone()
    if (actor is None or not actor["is_active"] or actor["is_admin"]
            or actor["tenant_id"] != wh["tenant_id"] or actor_id == issuer):
        raise ValueError("对象必须是该租户的有效非平台账号，且不能是办理人")
    if channel not in ({"mcp"} if kind == "agent" else {"web", "actor"}):
        raise ValueError("对象与渠道不匹配")
    return wh


def _allowed_at_warehouse(codes, warehouse, channel):
    if channel == "web":
        if codes & {"recipe.rd.edit", "recipe.rd.approve"} and warehouse["warehouse_type"] != "rd":
            raise ValueError("研发权限只可分配给研发仓")
        if codes & {"procurement.po.manage", "procurement.source.register",
                    "procurement.cost.view"} and warehouse["warehouse_type"] == "rd":
            raise ValueError("采购权限需要库存仓")


def _validate_codes(codes):
    allowed = WEB_CODES | MCP_CODES | ACTOR_CODES | RD_SCOPED_CODES
    if not codes or set(codes) - allowed:
        raise ValueError("请选择后台可配置的权限点")
    if set(codes) & RD_SCOPED_CODES and set(codes) - RD_SCOPED_CODES:
        raise ValueError("对象限定研发角色包须单独配置")
    missing = {" / ".join(required) for code, required in DEPENDENCIES.items()
               if code in codes and not set(required).intersection(codes)}
    if missing:
        raise ValueError("缺少依赖：" + ", ".join(sorted(missing)))


def preview(conn, issuer: int, action: str, payload: dict) -> dict:
    """Produce the exact optimistic-concurrency snapshot used at publication."""
    if action in {"create", "edit"}:
        codes = sorted(set(payload["codes"]))
        _validate_codes(codes)
        if not 1 <= len(payload["name"].strip()) <= 80:
            raise ValueError("角色名称须为 1–80 字")
        current, affected = None, []
        if action == "edit":
            current = _package(conn, payload["role_id"])
            if current["version"] != payload["version"]:
                raise AccessConflict("角色包版本已更新，请重新预览")
            affected = _bound_rows(conn, current["id"])
            for row in affected:
                if row["withdrawn_at"] is None and row["expires_at"] > utc_now():
                    wh = conn.execute(
                        "SELECT * FROM warehouses WHERE id=?", (row["warehouse_id"],),
                    ).fetchone()
                    _allowed_at_warehouse(set(codes) & _CHANNEL_CODES[row["channel"]],
                                          wh, row["channel"])
            current["codes"] = sorted(_codes(conn, current["id"]))
            if affected and bool(set(codes) & RD_SCOPED_CODES) != bool(
                set(current["codes"]) & RD_SCOPED_CODES
            ):
                raise ValueError("已有绑定的角色包不能切换对象范围类型")
        else:
            if not re.fullmatch(r"custom_[a-z0-9_]{1,50}", payload["code"]):
                raise ValueError("角色代号须以 custom_ 开头，使用小写英文、数字或下划线")
            tenant = conn.execute(
                "SELECT 1 FROM tenants WHERE id=? AND status='active'", (payload["tenant_id"],),
            ).fetchone()
            if tenant is None:
                raise ValueError("租户不可用")
            if conn.execute("SELECT 1 FROM roles WHERE tenant_id=? AND code=?",
                            (payload["tenant_id"], payload["code"])).fetchone():
                raise AccessConflict("角色代号已存在")
        return {"before": current, "after": codes, "affected": affected}

    if action == "bind":
        role = _package(conn, payload["role_id"])
        if role["version"] != payload["version"]:
            raise AccessConflict("角色包版本已更新，请重新预览")
        wh = _validate_subject(conn, kind=payload["kind"], subject_id=payload["subject_id"],
                               warehouse_id=payload["warehouse_id"], channel=payload["channel"],
                               issuer=issuer)
        if role["tenant_id"] != wh["tenant_id"]:
            raise ValueError("角色包与仓店须属于同一租户")
        if payload.get("brand"):
            raise ValueError("当前仓店没有可独立验证的品牌权限边界")
        start, end = _time(payload["starts_at"]), _time(payload["expires_at"])
        if start >= end or end <= utc_now():
            raise ValueError("有效期须有未来的截止时间")
        package_codes = _codes(conn, role["id"])
        scope = _rd_binding_scope(conn, wh, payload, package_codes)
        codes = package_codes & (
            RD_SCOPED_CODES if scope else _CHANNEL_CODES[payload["channel"]]
        )
        if not codes:
            raise ValueError("该角色包在所选渠道没有权限")
        _allowed_at_warehouse(codes, wh, payload["channel"])
        extra_warehouses = []
        if payload["kind"] == "agent":
            for warehouse_id in sorted(set(payload.get("additional_warehouses") or [])):
                other = _validate_subject(
                    conn, kind="agent", subject_id=payload["subject_id"],
                    warehouse_id=warehouse_id, channel="mcp", issuer=issuer,
                )
                extra_warehouses.append((warehouse_id, other["code"]))
            old = conn.execute(
                """SELECT id FROM access_bindings WHERE subject_kind='agent' AND subject_id=?""",
                (payload["subject_id"],),
            ).fetchone()
            if old:
                raise AccessConflict("该凭证已绑定；定向分配请签发另一凭证")
            before = set()
        else:
            overlapping = conn.execute(
                """SELECT s.scope_kind, s.anchor_version_id, v.recipe_type, v.recipe_id
                   FROM access_bindings b LEFT JOIN access_recipe_scopes s ON s.binding_id=b.id
                   LEFT JOIN recipe_versions v ON v.id=s.anchor_version_id
                   WHERE b.subject_kind='user' AND b.subject_id=? AND b.channel=?
                     AND b.warehouse_id=? AND b.role_id=? AND b.withdrawn_at IS NULL
                     AND b.starts_at<? AND b.expires_at>?""",
                (payload["subject_id"], payload["channel"], wh["id"], role["id"], end, start),
            ).fetchall()
            if any(_matches_overlapping_scope(scope, row) for row in overlapping):
                raise AccessConflict("相同时段已有此角色包绑定")
            before = user_codes(conn, payload["subject_id"], role["tenant_id"],
                                wh["id"], payload["channel"])
            before.update(_legacy_codes(conn, payload["subject_id"], role["tenant_id"], wh["id"]))
        missing = {}
        if payload["kind"] == "agent":
            actor_id = conn.execute(
                "SELECT bound_actor_id FROM agent_tokens WHERE id=?", (payload["subject_id"],),
            ).fetchone()[0]
            for wh_id, wh_code in [(wh["id"], wh["code"]), *extra_warehouses]:
                actor_grants = actor_codes(conn, actor_id, role["tenant_id"], wh_code)
                actor_grants.update(_legacy_codes(conn, actor_id, role["tenant_id"], wh_id))
                absent = sorted((codes & ACTOR_CODES) - actor_grants)
                if absent:
                    missing[wh_code] = absent
        return {"before": sorted(before), "after": sorted(before | codes),
                "grant": sorted(codes), "starts_at": start, "expires_at": end,
                "warehouse": wh["code"], "missing_actor_permissions": missing,
                "rd_scope": scope, "additional_warehouses": [list(value) for value in extra_warehouses]}

    if action == "withdraw":
        row = conn.execute(
            "SELECT * FROM access_bindings WHERE id=?", (payload["binding_id"],),
        ).fetchone()
        if row is None or row["version"] != payload["version"] or row["withdrawn_at"] is not None:
            raise AccessConflict("绑定状态已更新，请重新读取")
        scope = conn.execute(
            """SELECT s.scope_kind, s.anchor_version_id, v.recipe_type, v.recipe_id, v.version
               FROM access_recipe_scopes s LEFT JOIN recipe_versions v ON v.id=s.anchor_version_id
               WHERE s.binding_id=?""", (row["id"],),
        ).fetchone()
        rd_scope = dict(scope) if scope else None
        remaining = set()
        object_grants = []
        if row["subject_kind"] == "user":
            role = _package(conn, row["role_id"])
            subject, tenant, warehouse = row["subject_id"], role["tenant_id"], row["warehouse_id"]
            remaining = user_codes(
                conn, subject, tenant, warehouse, row["channel"], excluding=row["id"],
            ) | _legacy_codes(conn, subject, tenant, warehouse)
            if row["channel"] == "web":
                object_grants = [
                    grant for grant in recipe_scopes(conn, subject, tenant, warehouse, excluding=row["id"])
                    if rd_scope is None or _matches_overlapping_scope(rd_scope, grant)
                ]
        return {
            "before": dict(row), "after": "withdrawn", "rd_scope": rd_scope,
            "remaining_warehouse_permissions": sorted(remaining),
            "remaining_object_grants": object_grants,
        }
    if action == "issue":
        actor = conn.execute("SELECT * FROM users WHERE id=?", (payload["actor_id"],)).fetchone()
        if (actor is None or not actor["is_active"] or actor["is_admin"]
                or issuer == actor["id"] or not 1 <= len(payload["name"].strip()) <= 80):
            raise ValueError("须选择有效非平台操作账号并提供凭证名称")
        return {"before": None, "after": "unbound_agent", "actor": actor["id"]}
    raise ValueError("未知操作")


def _rd_binding_scope(conn, warehouse, payload, codes):
    kind = payload.get("rd_scope")
    anchor_id = payload.get("anchor_version_id")
    if not (codes & RD_SCOPED_CODES):
        if kind or anchor_id is not None:
            raise ValueError("请选择对象限定研发角色包")
        return None
    if (payload["channel"] != "web" or payload["kind"] != "user"
            or warehouse["warehouse_type"] != "rd" or kind not in {"recipe", "version"}):
        raise ValueError("对象限定研发角色包必须绑定研发仓的 Web 用户和配方或版本")
    anchor = conn.execute(
        """SELECT id AS anchor_version_id, recipe_type, recipe_id, version, source_warehouse_code
           FROM recipe_versions WHERE id=? AND source_warehouse_code=?
             AND recipe_type IN ('recipe','ic_recipe')""",
        (anchor_id, warehouse["code"]),
    ).fetchone()
    if anchor is None:
        raise ValueError("所选配方版本不属于本研发仓")
    return {"scope_kind": kind, **dict(anchor)}


def _matches_overlapping_scope(scope, row):
    if scope is None:
        return row["scope_kind"] is None
    if row["scope_kind"] is None:
        return False
    return (
        (scope["recipe_type"], scope["recipe_id"]) == (row["recipe_type"], row["recipe_id"])
        and (scope["scope_kind"] == "recipe" or row["scope_kind"] == "recipe"
             or scope["anchor_version_id"] == row["anchor_version_id"])
    )


def _apply(conn, issuer, action, payload, state):
    now = utc_now()
    if action in {"create", "edit"}:
        if action == "create":
            role_id = conn.execute(
                """INSERT INTO roles(code, tenant_id, name, is_builtin, created_at)
                   VALUES (?, ?, ?, 0, ?)""",
                (payload["code"], payload["tenant_id"], payload["name"].strip(), now),
            ).lastrowid
            conn.execute("INSERT INTO access_packages VALUES (?, 1)", (role_id,))
        else:
            role_id = payload["role_id"]
            conn.execute("UPDATE roles SET name=? WHERE id=?", (payload["name"].strip(), role_id))
            conn.execute("UPDATE access_packages SET version=version+1 WHERE role_id=?", (role_id,))
            conn.execute("DELETE FROM role_permissions WHERE role_id=?", (role_id,))
        conn.executemany("INSERT INTO role_permissions VALUES (?, ?)",
                         [(role_id, code) for code in state["after"]])
        return {"role_id": role_id}, None
    if action == "bind":
        binding_id = conn.execute(
            """INSERT INTO access_bindings
               (role_id, subject_kind, subject_id, warehouse_id, channel, starts_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (payload["role_id"], payload["kind"], payload["subject_id"], payload["warehouse_id"],
             payload["channel"], state["starts_at"], state["expires_at"]),
        ).lastrowid
        if scope := state["rd_scope"]:
            conn.execute(
                "INSERT INTO access_recipe_scopes VALUES (?, ?, ?)",
                (binding_id, scope["anchor_version_id"], scope["scope_kind"]),
            )
        conn.executemany(
            "INSERT INTO access_agent_warehouses VALUES (?, ?)",
            [(binding_id, value[0]) for value in state["additional_warehouses"]],
        )
        return {"binding_id": binding_id}, None
    if action == "withdraw":
        conn.execute(
            "UPDATE access_bindings SET withdrawn_at=?, version=version+1 WHERE id=?",
            (now, payload["binding_id"]),
        )
        if state["before"]["subject_kind"] == "agent":
            conn.execute("UPDATE agent_tokens SET revoked_at=coalesce(revoked_at, ?) WHERE id=?",
                         (now, state["before"]["subject_id"]))
        return {"binding_id": payload["binding_id"]}, None

    raw = "dcg_" + secrets.token_urlsafe(32)
    token_id = conn.execute(
        """INSERT INTO agent_tokens
           (name, token_hash, token_prefix, created_by, created_at, allowed_read_paths_json,
            allowed_write_paths_json, allowed_warehouse_codes_json, bound_actor_id,
            permission_codes_json)
           VALUES (?, ?, ?, ?, ?, '[]', '[]', '[]', ?, ?)""",
        (payload["name"].strip(), generate_password_hash(raw, method="pbkdf2:sha256"),
         raw[:8], issuer, now, payload["actor_id"], MANAGED_TOKEN),
    ).lastrowid
    return {"token_id": token_id}, raw


def change(conn, *, issuer, request_id, reference="", action="", payload=None,
           expected=None, decision=None):
    """Apply a confirmed preview and record it in the same transaction."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,80}", request_id):
        raise ValueError("无效请求编号")
    try:
        conn.execute("BEGIN IMMEDIATE")
        authority = conn.execute("SELECT is_active, is_admin FROM users WHERE id=?", (issuer,)).fetchone()
        if authority is None or not all(authority):
            raise PermissionError("需要有效的平台管理权限")
        existing = conn.execute(
            "SELECT * FROM access_changes WHERE request_id=?", (request_id,),
        ).fetchone()
        if decision:
            if decision != "cancel" or existing is None:
                raise ValueError("仅可取消历史待办")
            if existing["status"] != "pending":
                return _receipt(existing)
            conn.execute(
                """UPDATE access_changes SET status='cancelled', decided_by=?, decided_at=?
                   WHERE request_id=?""", (issuer, utc_now(), request_id),
            )
            conn.commit()
            return {"status": "cancelled"}, None
        if existing:
            if (existing["actor_id"], existing["request_ref"], existing["action"], existing["payload"]
                    ) != (issuer, reference, action, _encoded(payload)):
                raise AccessConflict("请求编号已用于不同操作")
            return _receipt(existing)
        if len(reference) > 200:
            raise ValueError("审计备注不得超过 200 字")

        state = preview(conn, issuer, action, payload)
        if state != expected:
            raise AccessConflict("预览已过期，请重新预览")
        result, raw = _apply(conn, issuer, action, payload, state)
        now = utc_now()
        conn.execute(
            """INSERT INTO access_changes
               (request_id,actor_id,request_ref,action,payload,preview,result,
                status,decided_by,decided_at,created_at)
               VALUES (?,?,?,?,?,?,?,'applied',?,?,?)""",
            (request_id, issuer, reference, action, _encoded(payload), _encoded(state),
             _encoded(result), issuer, now, now),
        )
        conn.commit()
        return {"status": "applied", **result}, raw
    except sqlite3.IntegrityError as exc:
        raise AccessConflict("授权记录已变化，请重新预览") from exc
    finally:
        if conn.in_transaction:
            conn.rollback()


def _receipt(row):
    return {"status": row["status"], **json.loads(row["result"] or "{}")}, None
