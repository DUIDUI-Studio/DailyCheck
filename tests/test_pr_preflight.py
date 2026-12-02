"""Unified local PR preflight entry for body / Issue / MCP gates."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "agent_framework" / "pr_preflight.py"


def _load():
    spec = importlib.util.spec_from_file_location("pr_preflight_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def preflight():
    return _load()


VALID_BODY = """## 报告 1/4：需求对齐

- R1 已对齐 Owner 授权范围

## Checklist

- [x] 定向检查

## 生产侧事项

- 类别：工程门禁；无库存写入；按 §五适用步骤办理

No-Issue: lean-release local preflight fixture
"""


def test_body_format_requires_three_sections(preflight):
    errors = preflight.body_format_errors("## Checklist\n")
    assert any("报告 1/4" in e for e in errors)
    assert any("生产侧事项" in e for e in errors)


def test_body_format_rejects_literal_cross(preflight):
    body = VALID_BODY.replace("已对齐 Owner 授权范围", "❌ 待填")
    errors = preflight.body_format_errors(body)
    assert any("红叉" in e for e in errors)


def test_cli_rejects_missing_body(tmp_path):
    missing = tmp_path / "missing.md"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--body-file", str(missing), "--branch", "chore/x"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "body file missing" in proc.stderr


def test_cli_reports_hygiene_failure(tmp_path):
    body = tmp_path / "body.md"
    body.write_text(VALID_BODY.replace("No-Issue: lean-release local preflight fixture", ""), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--body-file",
            str(body),
            "--branch",
            "chore/lean-release-no-issue",
            "--base",
            "HEAD",
            "--head",
            "HEAD",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "check_pr_hygiene" in proc.stderr or "No-Issue" in proc.stderr
