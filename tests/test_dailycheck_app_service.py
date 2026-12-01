"""Contract: wdg-systemd Flask unit must launch via project venv Python."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "deploy" / "systemd" / "dailycheck-app.service"
MCP_UNIT = ROOT / "deploy" / "systemd" / "dailycheck-mcp.service"
VENV_PYTHON = "/opt/dailycheck/.venv/bin/python"


def test_dailycheck_app_service_execstart_uses_venv():
    text = UNIT.read_text(encoding="utf-8")
    assert f"ExecStart={VENV_PYTHON}" in text
    assert "ExecStart=/usr/bin/python3" not in text


def test_dailycheck_mcp_service_stays_on_venv():
    text = MCP_UNIT.read_text(encoding="utf-8")
    assert f"ExecStart={VENV_PYTHON}" in text
