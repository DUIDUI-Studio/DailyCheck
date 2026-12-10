"""Agent token management (platform admin only).

CRITICAL SECURITY NOTE: The raw token is shown exactly once after creation.
There is no way to retrieve it again. Store it immediately.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import generate_password_hash

from blueprints.agent_token_policies import (
    handle_policy_action,
    management_context,
    revoke_policy_token,
)
from config import AGENT_TOKEN_PREFIX_LEN, SECRET_KEY
from db import get_master_db
from mcp_server.service.auth import reserved_credential
from permissions import require_platform_admin


def _fernet():
    import base64
    import hashlib

    from cryptography.fernet import Fernet
    # Derive a stable Fernet key from the app SECRET_KEY
    key = base64.urlsafe_b64encode(hashlib.sha256(SECRET_KEY.encode()).digest())
    return Fernet(key)


def _encrypt_token(raw: str) -> str:
    return _fernet().encrypt(raw.encode()).decode()


def _decrypt_token(encrypted: str) -> str:
    return _fernet().decrypt(encrypted.encode()).decode()


def _ensure_encrypted_token_col(db):
    """Add encrypted_token column if it doesn't exist (zero-cost on repeated runs)."""
    cols = [r[1] for r in db.execute("PRAGMA table_info(agent_tokens)")]
    if "encrypted_token" not in cols:
        db.execute("ALTER TABLE agent_tokens ADD COLUMN encrypted_token TEXT")
        db.commit()
        # Reload schema cache so subsequent SELECT in the same request sees the new column
        db.execute("PRAGMA schema_reload")


bp = Blueprint("agent_tokens", __name__)


def _parse_paths(s: str) -> str:
    s = s.strip()
    if not s:
        return "[]"
    if s == "*":
        return '["*"]'
    return json.dumps([p.strip() for p in s.split(",") if p.strip()])


def _parse_warehouses(s: str) -> str:
    s = s.strip()
    if not s:
        return "null"
    return json.dumps([w.strip() for w in s.split(",") if w.strip()])


@bp.route("/admin/agent-tokens", methods=["GET"])
@require_platform_admin
def list_tokens():
    db = get_master_db()
    _ensure_encrypted_token_col(db)
    rows = db.execute(
        """SELECT id, name, created_by, created_at, revoked_at,
                  allowed_read_paths_json, allowed_write_paths_json,
                  allowed_warehouse_codes_json, encrypted_token
           FROM agent_tokens
           ORDER BY created_at DESC"""
    ).fetchall()
    tokens = []
    for row in rows:
        token_value = None
        if row["encrypted_token"] and not row["revoked_at"]:
            try:
                token_value = _decrypt_token(row["encrypted_token"])
            except Exception:
                token_value = None
        tokens.append({**row, "token_value": token_value})
    warehouses = db.execute(
        "SELECT id, code, name FROM warehouses ORDER BY id"
    ).fetchall()
    new_token = session.pop("_new_token", None)
    new_token_name = session.pop("_new_token_name", None)
    from mcp_server.protocol.issuance_packages import ISSUANCE_PACKAGES

    classic_packages = [
        {"name": name, "notes": meta.get("notes", ""), "codes": meta.get("permission_codes") or []}
        for name, meta in ISSUANCE_PACKAGES.items()
        if meta.get("token_kind") == "classic"
    ]
    return render_template(
        "agent_tokens.html",
        tokens=tokens,
        warehouses=warehouses,
        new_token=new_token,
        new_token_name=new_token_name,
        issuance_packages=classic_packages,
        **management_context(db),
    )


@bp.route("/admin/agent-tokens/create", methods=["POST"])
@require_platform_admin
def create_token():
    if "policy_action" in request.form:
        return handle_policy_action(get_master_db())
    from mcp_server.service.token_issuance import (
        assert_new_classic_token_codes,
        codes_for_package,
        expand_paths_for_codes,
        parse_permission_codes,
        permission_codes_json,
    )

    name = request.form.get("name", "").strip()
    read_paths = request.form.get("read_paths", "").strip()
    write_paths = request.form.get("write_paths", "").strip()
    warehouses = request.form.get("warehouses", "").strip()
    bound_raw = request.form.get("bound_actor_id", "").strip()
    package = request.form.get("package", "").strip()
    permissions = request.form.get("permissions", "").strip()
    allow_path_only = request.form.get("allow_path_only") == "1"

    if not name:
        flash("Token 名称必填")
        return redirect(url_for("agent_tokens.list_tokens"))

    bound_actor_id = None
    if bound_raw:
        try:
            bound_actor_id = int(bound_raw)
        except ValueError:
            flash("bound_actor_id 须为整数用户 id")
            return redirect(url_for("agent_tokens.list_tokens"))
        subject = get_master_db().execute(
            "SELECT id, is_active, is_admin FROM users WHERE id=?",
            (bound_actor_id,),
        ).fetchone()
        if subject is None or not subject["is_active"]:
            flash("绑定操作者不存在或已停用")
            return redirect(url_for("agent_tokens.list_tokens"))
        if subject["is_admin"]:
            flash("订单写凭据须绑定非管理员操作者")
            return redirect(url_for("agent_tokens.list_tokens"))
        bound_actor_id = int(subject["id"])

    codes: list[str] = []
    perm_json = None
    try:
        if package:
            codes = codes_for_package(package)
        if permissions:
            for c in parse_permission_codes(permissions):
                if c not in codes:
                    codes.append(c)
        if allow_path_only:
            if codes:
                flash("--allow-path-only 不能与权限点/签发包同时使用")
                return redirect(url_for("agent_tokens.list_tokens"))
            if not read_paths and not write_paths:
                flash("纯 path 签发仍需填写读写 path")
                return redirect(url_for("agent_tokens.list_tokens"))
            read_json = _parse_paths(read_paths or "*")
            write_json = _parse_paths(write_paths)
        else:
            assert_new_classic_token_codes(codes)
            derived_read, derived_write = expand_paths_for_codes(codes)
            read_json = _parse_paths(read_paths) if read_paths else json.dumps(derived_read)
            write_json = _parse_paths(write_paths) if write_paths else json.dumps(derived_write)
            perm_json = permission_codes_json(codes)
    except ValueError as exc:
        flash(str(exc))
        return redirect(url_for("agent_tokens.list_tokens"))

    raw_token = secrets.token_urlsafe(32)
    token_hash = generate_password_hash(raw_token, method="pbkdf2:sha256")
    encrypted = _encrypt_token(raw_token)

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db = get_master_db()
    try:
        db.execute(
            """INSERT INTO agent_tokens
               (name, token_hash, token_prefix, encrypted_token, created_by, created_at,
                allowed_read_paths_json, allowed_write_paths_json,
                allowed_warehouse_codes_json, bound_actor_id, permission_codes_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                token_hash,
                raw_token[:AGENT_TOKEN_PREFIX_LEN],
                encrypted,
                g.user["id"],
                now,
                read_json,
                write_json,
                _parse_warehouses(warehouses),
                bound_actor_id,
                perm_json,
            ),
        )
        db.commit()
    except sqlite3.IntegrityError:
        flash(f"Token 名称 '{name}' 已存在")
        return redirect(url_for("agent_tokens.list_tokens"))

    flash(f"已创建 Token '{name}'", "token-created")
    session["_new_token"] = raw_token
    session["_new_token_name"] = name
    _log_admin_action(f"create token '{name}'")
    return redirect(url_for("agent_tokens.list_tokens"))


@bp.route("/admin/agent-tokens/<int:token_id>/revoke", methods=["POST"])
@require_platform_admin
def revoke_token(token_id: int):
    db = get_master_db()
    row = db.execute(
        "SELECT id, name, revoked_at, token_prefix FROM agent_tokens WHERE id=?", (token_id,)
    ).fetchone()
    if row is None:
        abort(404)
    policy_token = reserved_credential(row["token_prefix"] or "")
    if policy_token and current_app.config.get("DRY_RUN"):
        abort(409, "演练模式未撤销策略令牌。")
    if row["revoked_at"] is not None:
        flash(f"Token '{row['name']}' 已经是 revoked 状态")
        return redirect(url_for("agent_tokens.list_tokens"))

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if policy_token:
        if revoke_policy_token(db, token_id, now):
            flash(f"Token '{row['name']}' 已撤销", "token-revoked")
        else:
            current = db.execute("SELECT revoked_at FROM agent_tokens WHERE id = ?", (token_id,)).fetchone()
            if current is None or current["revoked_at"] is None:
                abort(409, "策略令牌未撤销。")
            flash(f"Token '{row['name']}' 已经撤销")
        return redirect(url_for("agent_tokens.list_tokens"))
    db.execute(
        "UPDATE agent_tokens SET revoked_at=? WHERE id=?",
        (now, token_id),
    )
    db.commit()
    flash(f"Token '{row['name']}' 已撤销", "token-revoked")
    _log_admin_action(f"revoke token '{row['name']}' #{token_id}")
    return redirect(url_for("agent_tokens.list_tokens"))


def _log_admin_action(detail: str) -> None:
    """Append an admin action line via the single shared implementation."""
    from blueprints.audit_pure import append_admin_audit

    append_admin_audit(g.user["username"] if g.user else None, detail)
