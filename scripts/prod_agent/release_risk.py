"""Classify ordinary release observation risk from the exact H/B path diff.

Low-risk candidates still use the protected relay path, exact version binding,
health/main-operation corroboration and rollbackability. They cancel the fixed
600-second timed observation window. Unknown or high-risk paths keep >=600s.

This module is fail-closed: any unrecognized path is high-risk.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

MINIMUM_HIGH = 600
MINIMUM_LOW = 0

# Exact or prefix paths that always require the original observation floor.
HIGH_RISK_PREFIXES = (
    "migrations/",
    "db/",
    "permissions.py",
    "permissions_manifest.py",
    "config.py",
    "app.py",
    "cli.py",
    "blueprints/",
    "mcp_server/",
    "bot/",
    "scripts/blue_green/",
    "scripts/prod_agent/",
    "scripts/hosting.py",
    "deploy/",
    ".github/workflows/",
    "docs/agent-framework/workflow.md",
    "docs/agent-framework/session-bootstrap.md",
    "docs/agent-framework/local-worker-relay.md",
    "docs/ARCHITECTURE.md",
    "docs/ARCHITECTURE_MAP.md",
    "docs/integrations/dailycheck-mcp/",
)

# Inventory / price write surfaces live under blueprints/ and mcp_server/ above.
# Pure docs/tests/static that are not in the high-risk set may be low-risk.
LOW_RISK_PREFIXES = (
    "README.md",
    "CHANGELOG.md",
    "docs/",
    "templates/",
    "static/",
    "tests/",
    "AGENT.md",
    "AGENTS.md",
    "CLAUDE.md",
    "pyproject.toml",
    "requirements",
    ".gitignore",
    ".gitattributes",
    ".claude/",
    "scripts/agent_framework/",
    "scripts/arch_touched_sections.py",
    "scripts/check_known_failures.py",
    "scripts/cleanup-merged-branches.sh",
    "scripts/mcp_contracts.py",
)


@dataclass(frozen=True)
class RiskDecision:
    mode: str  # "low" | "high"
    minimum_observation_seconds: int
    reasons: tuple[str, ...]
    paths: tuple[str, ...]

    @property
    def low_risk(self) -> bool:
        return self.mode == "low"


def _matches(path: str, rule: str) -> bool:
    if rule.endswith("/"):
        return path == rule[:-1] or path.startswith(rule)
    if path == rule:
        return True
    # Allow requirements*.txt style stems declared without extension.
    if not PurePosixPath(rule).suffix and path.startswith(rule):
        return True
    return False


def classify_paths(paths: list[str] | tuple[str, ...]) -> RiskDecision:
    normalized = tuple(sorted({p.replace("\\", "/").lstrip("./") for p in paths if p}))
    if not normalized:
        return RiskDecision(
            mode="high",
            minimum_observation_seconds=MINIMUM_HIGH,
            reasons=("empty or unknown H/B path diff",),
            paths=(),
        )

    reasons: list[str] = []
    for path in normalized:
        if any(_matches(path, rule) for rule in HIGH_RISK_PREFIXES):
            reasons.append(f"high-risk path: {path}")
            continue
        if any(_matches(path, rule) for rule in LOW_RISK_PREFIXES):
            continue
        reasons.append(f"unknown path treated as high-risk: {path}")

    if reasons:
        return RiskDecision(
            mode="high",
            minimum_observation_seconds=MINIMUM_HIGH,
            reasons=tuple(reasons),
            paths=normalized,
        )
    return RiskDecision(
        mode="low",
        minimum_observation_seconds=MINIMUM_LOW,
        reasons=("all changed paths are within the low-risk allowlist",),
        paths=normalized,
    )


def classify_diff(changed_paths: list[str] | tuple[str, ...]) -> RiskDecision:
    """Public alias used by relay callers."""
    return classify_paths(changed_paths)
