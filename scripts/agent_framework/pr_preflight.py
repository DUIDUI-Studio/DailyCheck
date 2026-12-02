#!/usr/bin/env python3
"""PM 本地同一入口：PR 正文格式、Issue/No-Issue、适用 MCP 影响前置校验。

用途
----
在提 PR / 改正文后、再次提交前，用与 CI 同源判据做一次可运行预检，给出明确错误，
避免重复提交。本入口**不**替代托管的 `test` / `agent-framework-reports`，也**不**
发明生产、合并或部署权限。

用法::

    python scripts/agent_framework/pr_preflight.py \\
        --body-file /tmp/pr-body.md \\
        --branch "$(git rev-parse --abbrev-ref HEAD)" \\
        --base origin/main

退出码：0 通过；1 有明确门禁错误；2 入参/环境不可用。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRAMEWORK = Path(__file__).resolve().parent


def body_format_errors(body: str) -> list[str]:
    """与 check_reports 报告 01 同源：三段标题 + 报告段无字面红叉。"""
    errors: list[str] = []
    if "## 报告 1/4" not in body:
        errors.append("PR body 缺二级标题「## 报告 1/4」")
    if "## Checklist" not in body:
        errors.append("PR body 缺二级标题「## Checklist」")
    if "## 生产侧事项" not in body:
        errors.append("PR body 缺二级标题「## 生产侧事项」")
    if "## 报告 1/4" in body:
        section = body.split("## 报告 1/4", 1)[1]
        if "## 报告 2/4" in section:
            section = section.split("## 报告 2/4", 1)[0]
        if "❌" in section:
            errors.append("「报告 1/4」段含未消解的字面红叉，须先消解后再提交")
    return errors


def _run(label: str, argv: list[str], *, env: dict[str, str] | None = None) -> tuple[int, str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    proc = subprocess.run(
        argv,
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=merged,
        check=False,
    )
    text = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, f"[{label}]\n{text.strip()}".strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--body-file", required=True, help="PR 正文文件")
    parser.add_argument(
        "--branch",
        default=os.environ.get("GITHUB_HEAD_REF") or os.environ.get("PR_BRANCH", ""),
        help="源分支名（默认 $GITHUB_HEAD_REF / $PR_BRANCH）",
    )
    parser.add_argument("--base", default=os.environ.get("BASE_SHA") or "origin/main")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args(argv)

    body_path = Path(args.body_file)
    if not body_path.is_file():
        print(f"[pr_preflight] ERROR: body file missing: {body_path}", file=sys.stderr)
        return 2
    try:
        body = body_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"[pr_preflight] ERROR: cannot read body: {exc}", file=sys.stderr)
        return 2

    branch = (args.branch or "").strip()
    if not branch:
        print(
            "[pr_preflight] ERROR: 无法确定分支名；传 --branch 或设 $GITHUB_HEAD_REF",
            file=sys.stderr,
        )
        return 2

    failures: list[str] = []

    for err in body_format_errors(body):
        failures.append(f"body: {err}")

    hy_code, hy_out = _run(
        "check_pr_hygiene",
        [
            sys.executable,
            str(FRAMEWORK / "check_pr_hygiene.py"),
            "--branch",
            branch,
            "--body-file",
            str(body_path),
            "--base",
            args.base,
            "--head",
            args.head,
        ],
    )
    if hy_code == 2:
        print(hy_out, file=sys.stderr)
        print("[pr_preflight] ERROR: 开工规范入口不可用（缺分支或环境）", file=sys.stderr)
        return 2
    if hy_code != 0:
        failures.append(hy_out or "check_pr_hygiene failed")

    mcp_code, mcp_out = _run(
        "check_mcp_impact",
        [
            sys.executable,
            str(FRAMEWORK / "check_mcp_impact.py"),
            "--base",
            args.base,
            "--head",
            args.head,
            "--body-file",
            str(body_path),
        ],
    )
    if mcp_code == 2:
        print(mcp_out, file=sys.stderr)
        print("[pr_preflight] ERROR: MCP 影响入口不可用（git/base 等）", file=sys.stderr)
        return 2
    if mcp_code != 0:
        failures.append(mcp_out or "check_mcp_impact failed")

    if failures:
        print("[pr_preflight] FAILED — 请按下列错误修正后再提交，勿重复推无效正文：", file=sys.stderr)
        for item in failures:
            print(item, file=sys.stderr)
            print("---", file=sys.stderr)
        return 1

    print(
        "[pr_preflight] PASS — 正文格式、Issue/No-Issue、适用 MCP 影响已过本地同源预检；"
        "正式两项托管检查仍须在精确 H 上绿。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
