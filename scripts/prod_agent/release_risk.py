"""Classify ordinary release observation risk from the exact H/B path diff.

Low-risk candidates still use the protected relay path, exact version binding,
health/main-operation corroboration and rollbackability. They cancel the fixed
600-second timed observation window. Unknown or high-risk paths keep >=600s.

This module is fail-closed: any unrecognized path is high-risk.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

MINIMUM_HIGH = 600
MINIMUM_LOW = 0

DEPENDENCY_NAMES = {
    "pyproject.toml", "setup.cfg", "pipfile", "pipfile.lock", "poetry.lock",
    "uv.lock", "pdm.lock", "pylock.toml", "pip.conf", ".python-version",
    "environment.yml", "environment.yaml", "conda-lock.yml",
}
DEPENDENCY_FILE_RE = re.compile(r"(?:requirements|constraints).*\.(?:txt|in)$", re.I)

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

# Pure docs/tests/static/templates helpers may cancel the timed window.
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


def normalize_path(path: str) -> str:
    text = path.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("/"):
        text = text[1:]
    return text


def _matches(path: str, rule: str) -> bool:
    if rule.endswith("/"):
        return path == rule[:-1] or path.startswith(rule)
    return path == rule


def _dependency_path(path: str) -> bool:
    file = PurePosixPath(path)
    name = file.name.lower()
    if name in DEPENDENCY_NAMES or DEPENDENCY_FILE_RE.fullmatch(name):
        return True
    return bool({"requirements", "constraints"} & set(file.parts[:-1]))


def classify_paths(paths: list[str] | tuple[str, ...]) -> RiskDecision:
    normalized = tuple(sorted({normalize_path(p) for p in paths if p and normalize_path(p)}))
    if not normalized:
        return RiskDecision(
            mode="high",
            minimum_observation_seconds=MINIMUM_HIGH,
            reasons=("empty or unknown H/B path diff",),
            paths=(),
        )

    reasons: list[str] = []
    for path in normalized:
        if _dependency_path(path) or any(_matches(path, rule) for rule in HIGH_RISK_PREFIXES):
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


def paths_from_z_diff(payload: bytes) -> list[str]:
    """Parse ``git diff -z --name-only`` output into normalized paths."""
    if not payload.endswith(b"\0") or payload == b"\0":
        raise ValueError("empty observation risk change set")
    parts = payload.split(b"\0")
    if parts[-1:] != [b""] or len(parts) < 2:
        raise ValueError("empty observation risk change set")
    paths = []
    for raw in parts[:-1]:
        try:
            paths.append(raw.decode())
        except UnicodeDecodeError as exc:
            raise ValueError("observation risk path is not valid UTF-8") from exc
    return paths
