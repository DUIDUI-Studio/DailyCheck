"""Agent token 签发表单路由：bound_actor_id 绑定边界。

覆盖（选测映射 `blueprints/agent_tokens.py` → `tests/test_agent_tokens*.py`）：
- 绑定活跃非管理员操作者成功落库
- 拒绝不存在 / 已停用身份
- 拒绝平台管理员身份
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

import db as db_module


TS = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _seed_subjects(master_path) -> None:
    """在 logged_client 的 admin(id=1) 之外补非管理员主体。"""
    m = sqlite3.connect(master_path)
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, created_at, is_active) "
        "VALUES (2, 'ops_actor', 'x', 0, ?, 1)",
        (TS,),
    )
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, created_at, is_active) "
        "VALUES (3, 'inactive_ops', 'x', 0, ?, 0)",
        (TS,),
    )
    m.commit()
    m.close()


def _create(client, *, name: str, bound_actor_id: str | None):
    data = {
        "name": name,
        "read_paths": "*",
        "write_paths": "/api/v1/store-orders",
        "warehouses": "wh_test",
        "csrf_token": "x",
    }
    if bound_actor_id is not None:
        data["bound_actor_id"] = bound_actor_id
    return client.post(
        "/admin/agent-tokens/create",
        data=data,
        follow_redirects=True,
    )


def _token_row(name: str):
    m = sqlite3.connect(db_module.MASTER_DB)
    m.row_factory = sqlite3.Row
    row = m.execute(
        "SELECT name, bound_actor_id, revoked_at FROM agent_tokens WHERE name=?",
        (name,),
    ).fetchone()
    m.close()
    return row


def test_create_token_binds_active_non_admin(logged_client):
    client, _wh = logged_client
    _seed_subjects(db_module.MASTER_DB)
    # list_tokens 幂等补 encrypted_token 列（create 路径假定管理页已打开）
    assert client.get("/admin/agent-tokens").status_code == 200

    resp = _create(client, name="bind-ops-ok", bound_actor_id="2")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "已创建 Token" in body or "bind-ops-ok" in body

    row = _token_row("bind-ops-ok")
    assert row is not None
    assert row["bound_actor_id"] == 2
    assert row["revoked_at"] is None


def test_create_token_rejects_missing_and_inactive_actor(logged_client):
    client, _wh = logged_client
    _seed_subjects(db_module.MASTER_DB)

    missing = _create(client, name="bind-missing", bound_actor_id="999")
    assert missing.status_code == 200
    assert "绑定操作者不存在或已停用" in missing.get_data(as_text=True)
    assert _token_row("bind-missing") is None

    inactive = _create(client, name="bind-inactive", bound_actor_id="3")
    assert inactive.status_code == 200
    assert "绑定操作者不存在或已停用" in inactive.get_data(as_text=True)
    assert _token_row("bind-inactive") is None


def test_create_token_rejects_admin_actor(logged_client):
    client, _wh = logged_client
    _seed_subjects(db_module.MASTER_DB)

    resp = _create(client, name="bind-admin", bound_actor_id="1")
    assert resp.status_code == 200
    assert "订单写凭据须绑定非管理员操作者" in resp.get_data(as_text=True)
    assert _token_row("bind-admin") is None
