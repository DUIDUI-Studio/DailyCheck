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


def test_parity_runbook_documents_independent_release_route():
    text = RUNBOOK.read_text(encoding="utf-8")
    assert "DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH" in text
    assert "native_pipeline" in text
    assert "独立" in text
    assert "PR #88" in text or "Issue #87" in text
    assert "不把映射 JSON 提交进仓库" in text or "不接受的做法" in text
