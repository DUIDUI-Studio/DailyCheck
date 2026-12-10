"""MCP option-A permission_codes dual-read on check_path / issuance helpers."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

import pytest
from werkzeug.security import generate_password_hash

import db as db_module
from mcp_server.service.auth import AuthContext, authenticate, check_path
from mcp_server.service.token_issuance import (
    assert_new_classic_token_codes,
    codes_for_package,
    expand_paths_for_codes,
)


def test_check_path_legacy_still_uses_path_acl():
    ctx = AuthContext(
        1,
        ["/api/v1/items"],
        [],
        ["wh_a"],
        permission_codes=None,
    )
    assert check_path(ctx, "GET", "/api/v1/items") is True
    assert check_path(ctx, "GET", "/api/v1/outbound") is False


def test_check_path_codes_mode_ignores_missing_path_grant():
    # Paths empty, but inventory.view grants items_list.
    ctx = AuthContext(1, [], [], ["wh_a"], permission_codes=frozenset({"inventory.view"}))
    assert check_path(ctx, "GET", "/api/v1/items") is True
    assert check_path(ctx, "GET", "/api/v1/outbound") is False
    assert check_path(ctx, "POST", "/api/v1/outbound") is False


def test_check_path_codes_mode_store_order_create_any_match():
    ctx = AuthContext(
        1, [], [], ["wh_a"], permission_codes=frozenset({"order.create"}),
    )
    assert check_path(ctx, "POST", "/api/v1/store-orders") is True
    ctx2 = AuthContext(
        1, [], [], ["wh_a"], permission_codes=frozenset({"transfer.create"}),
    )
    assert check_path(ctx2, "POST", "/api/v1/store-orders") is True
    ctx3 = AuthContext(1, [], [], ["wh_a"], permission_codes=frozenset({"order.view"}))
    assert check_path(ctx3, "POST", "/api/v1/store-orders") is False


def test_package_expand_and_assert(tmp_path, monkeypatch):
    codes = codes_for_package("mcp_ops_readonly")
    assert "inventory.view" in codes
    assert "order.view" in codes
    reads, writes = expand_paths_for_codes(codes)
    assert "/api/v1/items" in reads
    assert writes == []
    assert_new_classic_token_codes(codes)
    with pytest.raises(ValueError, match="path-only"):
        assert_new_classic_token_codes([])


def test_authenticate_loads_permission_codes(logged_client, monkeypatch):
    _client, _wh = logged_client
    # MCP UoW binds mcp_server.config.MASTER_DB at import time.
    import mcp_server.config as mcp_config
    import mcp_server.data.unit_of_work as uow

    monkeypatch.setattr(mcp_config, "MASTER_DB", db_module.MASTER_DB)
    monkeypatch.setattr(uow, "MASTER_DB", db_module.MASTER_DB)
    raw = "testtokn" + ("x" * 24)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(db_module.MASTER_DB)
    conn.execute(
        """INSERT INTO agent_tokens
           (name, token_hash, token_prefix, created_by, created_at,
            allowed_read_paths_json, allowed_write_paths_json,
            allowed_warehouse_codes_json, permission_codes_json)
           VALUES (?, ?, ?, 1, ?, '[]', '[]', '["wh_a"]', ?)""",
        (
            "codes-token",
            generate_password_hash(raw, method="pbkdf2:sha256"),
            raw[:8],
            now,
            json.dumps(["inventory.view"]),
        ),
    )
    conn.commit()
    conn.close()

    ctx = authenticate(f"Bearer {raw}")
    assert ctx is not None
    assert ctx.permission_codes == frozenset({"inventory.view"})
    assert check_path(ctx, "GET", "/api/v1/movements") is True


def test_tool_grants_match_registry_and_matrix():
    """Keep option-A grants aligned without editing pinned-producer mcp_contracts."""
    from pathlib import Path

    from mcp_server.protocol.registry import REGISTRY
    from mcp_server.protocol.tool_grants import TOOL_GRANTS
    from permissions_manifest import PERMISSION_CATALOG

    assert set(TOOL_GRANTS) == {entry.name for entry in REGISTRY}
    for entry in REGISTRY:
        grant = TOOL_GRANTS[entry.name]
        if entry.policy_only:
            assert not grant.codes and not entry.permission_codes
            continue
        assert entry.permission_codes == grant.codes
        assert entry.permission_match == grant.match
        assert set(grant.codes) <= set(PERMISSION_CATALOG)

    matrix_path = Path("docs/integrations/dailycheck-mcp/PERMISSION_MATRIX.json")
    matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
    matrix_tools = {row["tool_name"]: row for row in matrix["tools"]}
    assert set(matrix_tools) == {entry.name for entry in REGISTRY}
    for entry in REGISTRY:
        row = matrix_tools[entry.name]
        got = list(row.get("token_permission_codes") or [])
        if entry.policy_only:
            assert got == []
        else:
            assert got == list(entry.permission_codes)
