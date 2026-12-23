"""Classic and code-bearing MCP credentials retain explicit channel and path bounds."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from werkzeug.security import generate_password_hash

import db
from mcp_server.service import auth

PATH = "/api/v1/items"

# Frozen paths on the existing capability surface, before dynamic packages.
LEGACY_TOOLS = {
    "warehouse_list": ("inventory.view", "GET", "/api/v1/warehouses"),
    "items_list": ("inventory.view", "GET", "/api/v1/items"),
    "items_detail": ("inventory.view", "GET", "/api/v1/items/<id>"),
    "movements_list": ("inventory.view", "GET", "/api/v1/movements"),
    "item_forecast": ("forecast.view", "GET", "/api/v1/forecast/item/<id>"),
    "procurement_store": ("procurement.view", "GET", "/api/v1/procurement/store"),
    "procurement_hub": ("procurement.view", "GET", "/api/v1/procurement/hub"),
    "outbound_list": ("stock.outbound.view", "GET", "/api/v1/outbound"),
    "warehouse_consumption": ("consumption.view", "GET", "/api/v1/consumption/warehouse"),
    "item_consumption": ("consumption.view", "GET", "/api/v1/consumption/item/<id>"),
    "canonical_list": ("canonical.view", "GET", "/api/v1/canonical"),
    "canonical_detail": ("canonical.view", "GET", "/api/v1/canonical/<id>"),
    "canonical_categories": ("canonical.view", "GET", "/api/v1/canonical/categories"),
    "canonical_fanout_targets": ("canonical.view", "GET", "/api/v1/canonical/fanout-targets"),
    "canonical_conflicts": ("canonical.view", "GET", "/api/v1/canonical/conflicts"),
    "canonical_fanout_event": ("canonical.view", "GET", "/api/v1/canonical/fanout/event/<id>"),
    "canonical_create": ("canonical.create", "POST", "/api/v1/canonical"),
    "canonical_update": ("canonical.update", "POST", "/api/v1/canonical/<id>/update"),
    "canonical_claim": ("canonical.claim", "POST", "/api/v1/canonical/claim"),
    "canonical_unclaim": ("canonical.unclaim", "POST", "/api/v1/canonical/unclaim"),
    "canonical_fanout": ("canonical.fanout", "POST", "/api/v1/canonical/fanout"),
    "canonical_resolve_conflict": (
        "canonical.resolve_conflict", "POST", "/api/v1/canonical/conflicts/<id>/resolve",
    ),
    "canonical_set_binding_active": (
        "canonical.set_binding_active", "POST", "/api/v1/canonical/binding-active",
    ),
    "store_order_list": ("order.view", "GET", "/api/v1/store-orders"),
    "store_order_detail": ("order.view", "GET", "/api/v1/store-orders/<id>"),
    "store_order_change_detail": ("order.view", "GET", "/api/v1/store-orders/<id>/changes/<proposal_id>"),
    "store_order_change_submit": ("order.change", "POST", "/api/v1/store-orders/<id>/changes"),
    "store_order_change_preview": ("order.change", "GET", "/api/v1/store-orders/<id>/changes/preview"),
    "store_order_change_withdraw": (
        "order.change", "POST", "/api/v1/store-orders/<id>/changes/<proposal_id>/withdraw",
    ),
    "wms_stock_list": ("wms.view", "GET", "/api/v1/wms/stock"),
    "wms_stock_summary": ("wms.view", "GET", "/api/v1/wms/stock/summary"),
    "wms_documents_list": ("wms.view", "GET", "/api/v1/wms/documents"),
}
POLICY_TOOLS = {
    "routing_item_status": "routing.view",
    "routing_pause_item": "routing.pause",
    "routing_restore_item": "routing.restore",
    "production_consumption": "production.consumption.view",
    "wms_document_lines": "wms.document.lines",
}


@pytest.fixture(params=LEGACY_TOOLS, ids=list(LEGACY_TOOLS))
def legacy_tool(request):
    from mcp_server.protocol.registry import REGISTRY

    tool_name = request.param
    code, method, path = LEGACY_TOOLS[tool_name]
    entry = next(entry for entry in REGISTRY if entry.name == tool_name)
    assert (entry.access.method, entry.access.path) == (method, path)
    assert entry.permission_codes == (code,)
    assert entry.permission_match == "all"
    return code, method, path


def test_registered_legacy_tool_allows_its_explicit_path(legacy_tool):
    code, method, path = legacy_tool
    ctx = auth.AuthContext(
        token_id=1,
        allowed_read_paths=[path] if method == "GET" else [],
        allowed_write_paths=[path] if method != "GET" else [],
        allowed_warehouses=["fixture_source"],
    )
    assert auth.check_path(ctx, method, path)
    assert auth.check_path(replace(ctx, permission_codes=frozenset({code})), method, path)
    assert auth.check_warehouse(ctx, "fixture_source")


def test_registered_legacy_tool_rejects_missing_path_and_managed_grants(legacy_tool):
    from access_packages import preview

    code, method, path = legacy_tool
    pathless = auth.AuthContext(
        token_id=1, allowed_read_paths=[], allowed_write_paths=[], allowed_warehouses=["fixture_source"],
    )
    assert not auth.check_path(pathless, method, path)
    assert not auth.check_path(replace(pathless, permission_codes=frozenset({code})), method, path)
    managed = replace(pathless, permission_codes=frozenset({"item.lifecycle.view"}), managed_access=True)
    assert not auth.check_path(managed, method, path)
    assert not auth.check_warehouse(pathless, "fixture_foreign")
    with pytest.raises(ValueError, match="请选择后台可配置的权限点"):
        preview(None, 1, "create", {"codes": [code]})


@pytest.mark.parametrize("tool_name", POLICY_TOOLS, ids=list(POLICY_TOOLS))
def test_policy_tool_rejects_ordinary_credentials_and_dynamic_packages(tool_name, monkeypatch):
    asyncio.run(_check_policy_tool_denials(tool_name, monkeypatch))


async def _check_policy_tool_denials(tool_name, monkeypatch):
    from mcp import types

    from access_packages import preview
    from mcp_server.protocol import server

    code = POLICY_TOOLS[tool_name]
    monkeypatch.setattr(server, "_audit", lambda *_args: None)
    handlers = server.build_server().request_handlers
    legacy = auth.AuthContext(
        token_id=1, allowed_read_paths=["/api/v1/*"], allowed_write_paths=["/api/v1/*"],
        allowed_warehouses=["fixture_source"],
    )
    managed = replace(legacy, managed_access=True, permission_codes=frozenset({"item.lifecycle.view"}))
    for ctx in (legacy, managed):
        with auth.request_auth(ctx):
            listing = await handlers[types.ListToolsRequest](types.ListToolsRequest())
            assert tool_name not in {tool.name for tool in listing.root.tools}
            request = types.CallToolRequest(params=types.CallToolRequestParams(name=tool_name, arguments={}))
            result = await handlers[types.CallToolRequest](request)
        assert result.root.isError
        assert json.loads(result.root.content[0].text)["message"] == "forbidden_tool"
    with pytest.raises(ValueError, match="请选择后台可配置的权限点"):
        preview(None, 1, "create", {"codes": [code]})


@pytest.mark.parametrize(("format_", "allowed"), [
    (None, True),
    ('["inventory.view"]', True),
    ('{"catalog_version":1,"codes":["inventory.view"]}', True),
    ('[]', False),
    ('["inventory.invalid"]', None),
    ('[1]', None),
    ('{"catalog_version":2,"codes":["inventory.view"]}', None),
    ('{"managed_access":2}', None),
    ('"null"', None),
    ('', None),
])
def test_bearer_formats(logged_client, monkeypatch, format_, allowed):
    import mcp_server.data.unit_of_work as uow

    monkeypatch.setattr(uow, "MASTER_DB", db.MASTER_DB)
    raw = "synthetic-token-for-format-test"
    with closing(sqlite3.connect(db.MASTER_DB)) as conn, conn:
        conn.execute(
            """INSERT INTO agent_tokens
               (name, token_hash, token_prefix, created_by, created_at,
                allowed_read_paths_json, allowed_write_paths_json,
                allowed_warehouse_codes_json, permission_codes_json)
               VALUES (?, ?, ?, 1, 'fixture', ?, '[]', '["wh_test"]', ?)""",
            ("fixture", generate_password_hash(raw, method="pbkdf2:sha256"),
             raw[:8], json.dumps([PATH]), format_),
        )
    ctx = auth.authenticate(f"Bearer {raw}")
    if allowed is None:
        assert ctx is None
    else:
        assert ctx is not None
        assert auth.check_path(ctx, "GET", PATH) is allowed
        assert not auth.check_path(ctx, "GET", "/api/v1/movements")
        assert not auth.check_warehouse(ctx, "another_warehouse")


def test_access_catalog_has_current_web_and_mcp_registrations(logged_client):
    client, _ = logged_client
    result = client.get("/admin/access/?format=json")
    assert result.status_code == 200
    data = result.json
    assert data["version"] == 1
    assert len(data["mcp"]) == 56
    assert len(data["built_in_packages"]) == 14
    assert all(row["intent"] is not None for row in data["web"])
    for row in data["mcp"]:
        assert row["policy_action"] or row["codes"]
        assert set(row["codes"]) <= set(data["permissions"])
    shipment = next(row for row in data["mcp"] if row["tool"] == "store_order_shipment_export")
    assert shipment["codes"] == ["order.ship"]
    assert shipment["access"]["method"] == "GET"
    for endpoint in ("correct_inulin_fulfillment", "release_inulin_receipt"):
        rows = [row for row in data["web"] if row["endpoint"] == f"store_ordering.{endpoint}"]
        assert {row["method"] for row in rows} == {"GET", "POST"}
        assert all(row["intent"] == "platform" and "frozen gate" in row["exception"] for row in rows)
    names = [row["tool"] for row in data["mcp"]]
    assert "purchase_receive" in names
    assert "internal_receive" in names
    internal = next(row for row in data["mcp"] if row["tool"] == "internal_receive")
    assert internal["codes"] == ["stock.internal_receive"]
    assert internal["access"]["path"] == "/api/v1/internal-receive"
    assert not any("purchase_order" in name or "recipe" in name for name in names)
