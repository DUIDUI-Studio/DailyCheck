"""Smoke coverage for Issue #87 same-entry Docker acceptance script."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "shipment_export_same_entry_docker.py"
RUNBOOK = ROOT / "docs" / "runbooks" / "shipment-export-web-mcp-parity.md"


def test_same_entry_docker_script_is_parseable_and_wired():
    source = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert {"_seed_once", "_docker_up", "_accept_case", "main"} <= names
    assert "store_order_shipment_export" in source
    assert "DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH" in source
    assert "资料待补" in source
    assert "python:3.12-slim" in source
    # Field accept must be able to leave busy default MCP 5300 / shared container names.
    assert 'SHIPMENT_EXPORT_DOCKER_WEB_PORT' in source
    assert 'SHIPMENT_EXPORT_DOCKER_MCP_PORT' in source
    assert 'SHIPMENT_EXPORT_DOCKER_NAME' in source


def test_same_entry_docker_env_overrides_bind_independent_ports_and_name(monkeypatch):
    """Regression: ticket accept used 5320/5330 + dedicated container when 5300 was taken."""
    monkeypatch.setenv("SHIPMENT_EXPORT_DOCKER_WEB_PORT", "5320")
    monkeypatch.setenv("SHIPMENT_EXPORT_DOCKER_MCP_PORT", "5330")
    monkeypatch.setenv("SHIPMENT_EXPORT_DOCKER_NAME", "dailycheck-shipment-export-w2-76896203")
    monkeypatch.setenv("SHIPMENT_EXPORT_DOCKER_ROOT", "/tmp/dc-ship-docker-w2-76896203")
    monkeypatch.setenv("SHIPMENT_EXPORT_DOCKER_PRIVATE", "/tmp/dc-ship-docker-private-w2-76896203")
    # Re-exec module bindings the way the script reads os.environ at import time.
    import importlib

    import scripts.shipment_export_same_entry_docker as mod

    importlib.reload(mod)
    assert mod.DEFAULT_WEB_PORT == 5320
    assert mod.DEFAULT_MCP_PORT == 5330
    assert mod.CONTAINER == "dailycheck-shipment-export-w2-76896203"
    assert str(mod.ISO_ROOT) == "/tmp/dc-ship-docker-w2-76896203"
    assert str(mod.PRIVATE_DIR) == "/tmp/dc-ship-docker-private-w2-76896203"
    # Restore defaults for other tests in this process.
    for key in (
        "SHIPMENT_EXPORT_DOCKER_WEB_PORT",
        "SHIPMENT_EXPORT_DOCKER_MCP_PORT",
        "SHIPMENT_EXPORT_DOCKER_NAME",
        "SHIPMENT_EXPORT_DOCKER_ROOT",
        "SHIPMENT_EXPORT_DOCKER_PRIVATE",
    ):
        monkeypatch.delenv(key, raising=False)
    importlib.reload(mod)


def test_parity_runbook_documents_independent_release_route():
    text = RUNBOOK.read_text(encoding="utf-8")
    assert "DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH" in text
    assert "native_pipeline" in text
    assert "独立" in text
    assert "PR #88" in text or "Issue #87" in text
    assert "不把映射 JSON 提交进仓库" in text or "不接受的做法" in text
    assert "SHIPMENT_EXPORT_DOCKER_WEB_PORT" in text
    assert "无头" in text or "headless" in text.lower()
