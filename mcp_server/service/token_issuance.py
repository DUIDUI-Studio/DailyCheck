"""Expand MCP permission codes into audit path lists and validate issuance."""
from __future__ import annotations

import json
from collections.abc import Iterable

from mcp_server.protocol.issuance_packages import ISSUANCE_PACKAGES
from mcp_server.protocol.registry import REGISTRY
from permissions_manifest import PERMISSION_CATALOG, TOKEN_SCOPED_PERMS


def parse_permission_codes(raw: str | None) -> list[str]:
    """Parse comma-separated codes; raise ValueError on unknown codes."""
    if raw is None:
        return []
    text = raw.strip()
    if not text:
        return []
    codes = [c.strip() for c in text.split(",") if c.strip()]
    unknown = sorted({c for c in codes if c not in PERMISSION_CATALOG})
    if unknown:
        raise ValueError(f"unknown permission codes: {unknown}")
    seen: set[str] = set()
    out: list[str] = []
    for c in codes:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def codes_for_package(package: str) -> list[str]:
    pkg = ISSUANCE_PACKAGES.get(package)
    if pkg is None:
        raise ValueError(f"unknown issuance package: {package}")
    if pkg.get("token_kind") != "classic":
        raise ValueError(f"package {package} is policy-only; use policy issuance")
    codes = list(pkg.get("permission_codes") or [])
    unknown = sorted({c for c in codes if c not in PERMISSION_CATALOG})
    if unknown:
        raise ValueError(f"package {package} has unknown codes: {unknown}")
    return codes


def tool_granted(entry, held: set[str]) -> bool:
    codes = set(entry.permission_codes)
    if not codes:
        return False
    if entry.permission_match == "any":
        return bool(codes & held)
    return codes <= held


def expand_paths_for_codes(codes: Iterable[str]) -> tuple[list[str], list[str]]:
    """Derive read/write path lists from classic tool grants (audit + dual-read)."""
    held = set(codes)
    reads: list[str] = []
    writes: list[str] = []
    for entry in REGISTRY:
        if entry.policy_only or not tool_granted(entry, held):
            continue
        target = writes if entry.mode == "write" else reads
        path = entry.access.path
        if path not in target:
            target.append(path)
        # Handlers for store-orders / item-lifecycle OR exact path with trailing slash.
        if (
            "<" not in path
            and not path.endswith("/")
            and (
                path.startswith("/api/v1/store-orders")
                or path.startswith("/api/v1/item-lifecycle")
            )
        ):
            alt = path + "/"
            if alt not in target:
                target.append(alt)
    return reads, writes


def permission_codes_json(codes: Iterable[str]) -> str:
    return json.dumps(list(codes), ensure_ascii=False)


def assert_new_classic_token_codes(codes: list[str]) -> None:
    """Phase C: new classic tokens must carry at least one catalog permission code."""
    if not codes:
        raise ValueError(
            "new classic tokens require --permissions or --package (path-only forbidden)"
        )
    unknown = sorted({c for c in codes if c not in PERMISSION_CATALOG})
    if unknown:
        raise ValueError(f"unknown permission codes: {unknown}")


def token_scoped_hint(codes: Iterable[str]) -> list[str]:
    """Return TOKEN_SCOPED codes present (for UI hints)."""
    return sorted(set(codes) & TOKEN_SCOPED_PERMS)
