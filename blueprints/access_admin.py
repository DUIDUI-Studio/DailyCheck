"""Scoped access packages for the existing platform admin authority."""
from __future__ import annotations

import json
import secrets
import sqlite3

from flask import Blueprint, abort, current_app, g, jsonify, make_response, render_template, request

import access_packages as grants
from db import get_master_db
from permission_catalog import MCP_CODES, RD_SCOPED_CODES, WEB_CODES, export_catalog
from permissions import require_platform_admin
from permissions_manifest import PERMISSION_CATALOG

bp = Blueprint("access_admin", __name__, url_prefix="/admin/access")


@bp.after_request
def prevent_cached_admin_data(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/")
@require_platform_admin
def index():
    conn = get_master_db()
    catalog = export_catalog(current_app.url_map)
    if request.args.get("format") == "json":
        return jsonify(catalog)
    query = request.args.get("q", "").strip().casefold()
    roles = [dict(row) for row in conn.execute(
        """SELECT r.*, p.version FROM roles r JOIN access_packages p ON p.role_id=r.id
           ORDER BY r.tenant_id, r.name""",
    )]
    selected = request.args.get("role", type=int)
    role = next((row for row in roles if row["id"] == selected), None)
    role_codes = grants._codes(conn, selected) if role else set()
    if request.args.get("copy") and role:
        role = {**role, "name": role["name"] + "（副本）", "code": "custom_", "id": None}
    options = [(code, meta) for code, meta in sorted(catalog["permissions"].items())
               if not query or query in code.casefold() or query in meta["description"].casefold()
               or any(query in action["label"].casefold() or query in action["name"].casefold()
                      for action in meta.get("actions", ()))
               or code in role_codes]
    return render_template(
        "access_admin.html", options=options, roles=roles, role=role, role_codes=role_codes,
        users=conn.execute("SELECT id,username FROM users WHERE is_active=1 AND is_admin=0").fetchall(),
        warehouses=conn.execute("SELECT id,name,code FROM warehouses ORDER BY code").fetchall(),
        tenants=conn.execute("SELECT id,name FROM tenants ORDER BY id").fetchall(),
        tokens=conn.execute(
            """SELECT id,name,bound_actor_id FROM agent_tokens
               WHERE permission_codes_json=? AND revoked_at IS NULL ORDER BY id""",
            (grants.MANAGED_TOKEN,),
        ).fetchall(),
        recipe_versions=conn.execute(
            """SELECT v.id, v.recipe_type, v.recipe_id, v.version, w.code,
                      CASE WHEN json_valid(v.snapshot_json)
                           THEN json_extract(v.snapshot_json, '$.head.name') END AS recipe_name
               FROM recipe_versions v JOIN warehouses w ON w.code=v.source_warehouse_code
               WHERE w.warehouse_type='rd' AND v.recipe_type IN ('recipe','ic_recipe')
               ORDER BY w.code, v.recipe_type, v.recipe_id, v.version DESC""",
        ).fetchall(),
        bindings=conn.execute(
            """SELECT b.*, r.name, w.code, s.scope_kind, s.anchor_version_id FROM access_bindings b
               JOIN roles r ON r.id=b.role_id JOIN warehouses w ON w.id=b.warehouse_id
               LEFT JOIN access_recipe_scopes s ON s.binding_id=b.id
               ORDER BY b.id DESC""",
        ).fetchall(),
        history=conn.execute(
            """SELECT * FROM access_changes
               WHERE status='pending' OR rowid IN (
                   SELECT rowid FROM access_changes ORDER BY created_at DESC, rowid DESC LIMIT 100
               )
               ORDER BY created_at DESC, rowid DESC""",
        ).fetchall(),
        now=grants.utc_now(), version=catalog["version"], query=query, label=_label,
    )


def _label(code):
    return PERMISSION_CATALOG[code]["description"]


def _payload(action):
    form = request.form
    if action in {"create", "edit"}:
        payload = {"name": form["name"].strip(), "codes": sorted(set(form.getlist("codes")))}
        if action == "edit":
            payload.update(role_id=int(form["role_id"]), version=int(form["version"]))
        else:
            payload.update(code=form["code"].strip(), tenant_id=int(form["tenant_id"]))
        if not set(payload["codes"]) <= WEB_CODES | MCP_CODES | RD_SCOPED_CODES:
            raise ValueError("存在不可配置的权限点")
        return payload
    if action == "bind":
        role_id, version = map(int, form["package"].split(":"))
        kind = form["kind"]
        if kind not in {"user", "agent"}:
            raise ValueError("无效的绑定对象类型")
        return {
            "role_id": role_id, "version": version, "kind": kind,
            "subject_id": int(form["agent_id"] if kind == "agent" else form["user_id"]),
            "warehouse_id": int(form["warehouse_id"]), "channel": form["channel"],
            "starts_at": form["starts_at"], "expires_at": form["expires_at"],
            "brand": form.get("brand", "").strip(),
            "rd_scope": form.get("rd_scope") or None,
            "anchor_version_id": int(form["anchor_version_id"]) if form.get("anchor_version_id") else None,
            "additional_warehouses": [int(value) for value in form.getlist("additional_warehouses")]
            if kind == "agent" else [],
        }
    if action == "withdraw":
        return {"binding_id": int(form["binding_id"]), "version": int(form["version"])}
    if action == "issue":
        return {"actor_id": int(form["actor_id"]), "name": form["name"].strip()}
    raise ValueError("未知操作")


@bp.post("/preview")
@require_platform_admin
def preview():
    action = request.form.get("action", "")
    try:
        payload = _payload(action)
        state = grants.preview(get_master_db(), g.user["id"], action, payload)
    except ValueError as exc:
        abort(409 if isinstance(exc, grants.AccessConflict) else 400, str(exc))
    return render_template(
        "access_preview.html", action=action, payload=payload, state=state,
        request_id=secrets.token_urlsafe(20),
    )


@bp.post("/change")
@require_platform_admin
def change():
    if current_app.config.get("DRY_RUN"):
        abort(503, "只读预演期间暂停权限变更")
    form = request.form
    try:
        result, raw = grants.change(
            get_master_db(), issuer=g.user["id"], request_id=form["request_id"],
            reference=form.get("reference", ""), action=form.get("action", ""),
            payload=json.loads(form["payload"]) if "payload" in form else None,
            expected=json.loads(form["expected"]) if "expected" in form else None,
            decision=form.get("decision"),
        )
    except grants.AccessConflict as exc:
        abort(409, str(exc))
    except PermissionError as exc:
        abort(403, str(exc))
    except (ValueError, TypeError, KeyError) as exc:
        abort(400, str(exc))
    except sqlite3.DatabaseError:
        abort(503, "权限存储不可用，请用同一请求重试")
    return make_response(render_template("access_result.html", result=result, token=raw))
