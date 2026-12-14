#!/usr/bin/env python3
"""Select pytest paths from a trusted base...head diff.

Fail closed: missing compare range, git failures, and unmapped paths error.
Never silently fall back to a full suite. Explicit shared-config rules may
select the full tree with suite_mode=explicit_full and a named reason.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

SHA = re.compile(r"(?!0{40})[0-9a-f]{40}")
SUITE_MODES = frozenset({"docs_only", "affected", "explicit_full"})
STATUSES = frozenset({"ok", "empty_diff", "no_trusted_range", "unmapped"})

DOC_SUFFIXES = {".md", ".rst", ".txt", ".adoc"}
DOC_PREFIXES = ("docs/", "reports/")
DOC_NAMES = frozenset({
    "readme.md", "license", "license.md", "changelog.md", "agents.md",
    "claude.md", "agent.md", "contributing.md",
})
# Repo/process metadata with no runtime import surface: select nothing (docs_only-
# compatible empty contribution). Never used to silence application/deploy code.
PROCESS_EXACT = frozenset({
    ".gitignore",
    ".gitattributes",
    ".editorconfig",
    ".mailmap",
})
CODE_SUFFIXES = {".py", ".sql", ".html", ".js", ".css", ".yml", ".yaml", ".toml",
                 ".cfg", ".ini", ".sh", ".json", ".mjs", ".service"}
DEPENDENCY_NAMES = frozenset({
    "pyproject.toml", "setup.cfg", "pipfile", "pipfile.lock", "poetry.lock",
    "uv.lock", "pdm.lock", "pylock.toml", "pip.conf", ".python-version",
    "environment.yml", "environment.yaml", "conda-lock.yml", "requirements.txt",
})
EXPLICIT_FULL_EXACT = frozenset({
    "app.py", "config.py", "permissions.py", "wsgi.py", "requirements.txt",
    "tests/conftest.py",
    "tests/known_failures.txt",
})
EXPLICIT_FULL_CONFTTEST = re.compile(r"^tests/.+/conftest\.py$")
SCRIPT_CODE_SUFFIXES = {".py", ".mjs", ".js", ".sh"}
CI_SELF_TESTS = (
    "tests/test_ci_hosted_runtime.py",
    "tests/test_trusted_ci_producer.py",
    "tests/test_native_queue_contract.py",
    "tests/test_ci_artifact_handoff.py",
    "tests/test_ci_pytest_summary.py",
    "tests/test_ci_portability.py",
    "tests/test_ci_base_admission.py",
    "tests/test_ci_report_helpers.py",
    "tests/test_pytest_gate_completeness.py",
    "tests/test_permission_coverage_gate.py",
    "tests/test_select_affected_tests.py",
    "tests/test_mcp_full_suite_gates.py",
)


# Source/test associations are explicit when names differ.
# Keep this in the approved producer closure, never in candidate configuration.
MODULE_TEST_RULES = {
    "pr_template": {
        "sources": frozenset({".github/PULL_REQUEST_TEMPLATE.md"}),
        "tests": ("tests/test_pr_template_gate.py", "tests/test_mcp_impact_gate.py"),
    },
    "access_packages": {
        "sources": frozenset({"access_packages.py", "permission_catalog.py", "blueprints/access_admin.py"}),
        "tests": (
            "tests/test_access_packages.py", "tests/test_mcp_permission_codes_auth.py",
            "tests/test_gene_source_po_nocost.py", "tests/test_gene_inbound_mcp_writes.py",
        ),
    },
    "routing_stockout": {
        "sources": frozenset({"routing_mode.py", "scripts/check_routing_web_rollback.py"}),
        "tests": ("tests/test_routing_stockout_http.py",),
    },
}


LIGHTWEIGHT_RELEASE_TESTS = (
    "tests/test_lightweight_release_request.py",
    "tests/test_lightweight_release_engine.py",
    "tests/test_lightweight_release_cutover.py",
    "tests/test_lightweight_release_handover.py",
    "tests/test_lightweight_release_forge.py",
    "tests/test_lightweight_release_lucy.py",
    "tests/test_lightweight_release_bridge.py",
    "tests/test_lightweight_release_issuer.py",
    "tests/test_lightweight_release_issuer_instruction.py",
    "tests/test_lightweight_release_issuer_ports.py",
    "tests/test_lightweight_release_source.py",
    "tests/test_lightweight_release_source_run.py",
    "tests/test_lightweight_release_replay.py",
)
RELAY_TESTS = (
    "tests/test_blue_green_deploy_lock.py",
    "tests/test_relay_integration.py",
    "tests/test_relay_live_route.py",
    "tests/test_relay_protected.py",
    "tests/test_relay_release_data.py",
    "tests/test_relay_v13.py",
    "tests/test_relay_v13_linux_chain.py",
)
MODULE_TEST_RULES["lightweight_release"] = {
    "sources": frozenset({
        ".github/workflows/dailycheck-release-request.yml",
        "scripts/prod_agent/lightweight_release_bridge.py",
        "scripts/prod_agent/lightweight_release_cutover.py",
        "scripts/prod_agent/lightweight_release_cutover_ingress.py",
        "scripts/prod_agent/lightweight_release_engine.py",
        "scripts/prod_agent/lightweight_release_forge.py",
        "scripts/prod_agent/lightweight_release_forge_source.py",
        "scripts/prod_agent/lightweight_release_handover.py",
        "scripts/prod_agent/lightweight_release_handover_baseline.py",
        "scripts/prod_agent/lightweight_release_handover_dependencies.py",
        "scripts/prod_agent/lightweight_release_issuer.py",
        "scripts/prod_agent/lightweight_release_issuer_ports.py",
        "scripts/prod_agent/lightweight_release_lucy.py",
        "scripts/prod_agent/lightweight_release_request.py",
        "scripts/prod_agent/lightweight_release_source.py",
        "scripts/prod_agent/lightweight_release_source_admin.py",
        "scripts/prod_agent/lightweight_release_source_operator.py",
        "scripts/prod_agent/lightweight_release_source_prepare.py",
        "scripts/prod_agent/lightweight_release_source_run.py",
        "deploy/scripts/dailycheck-release-fixed",
        "deploy/scripts/lightweight-release-forge-auth",
        "deploy/scripts/lightweight-release-forge-source",
        "deploy/scripts/lightweight-release-worker-ingress",
        "deploy/scripts/lightweight-release-issuer-owner",
        "deploy/scripts/lightweight-release-issuer-vps",
        "deploy/scripts/lightweight_release_bridge-owner",
        "deploy/scripts/lightweight_release_bridge-vps-port",
        "deploy/scripts/lightweight_release_source-admin",
        "deploy/scripts/lightweight_release_source-manager",
        "deploy/scripts/lightweight_release_source-operator",
        "deploy/scripts/lightweight_release_source-owner",
        "deploy/scripts/lightweight_release_source-receipt",
        "deploy/scripts/lightweight_release_source-reviewed-vps",
        "deploy/scripts/lightweight_release_source-run",
        "deploy/scripts/lightweight_release_source-vps",
    }),
    "tests": LIGHTWEIGHT_RELEASE_TESTS,
}
MODULE_TEST_RULES["protected_relay"] = {
    "sources": frozenset({
        "deploy/scripts/dailycheck-relay-ssh",
        "deploy/scripts/dailycheck-relay-worker",
        "scripts/prod_agent/relay_pipeline.py",
        "scripts/prod_agent/relay_vps.py",
        "scripts/prod_agent/relay_worker.py",
        "scripts/prod_agent/relay_protocol.py",
        "scripts/prod_agent/relay_v13.py",
        "scripts/prod_agent/relay_v13_linux.py",
        "scripts/blue_green/switch.sh",
        "scripts/blue_green/verify.sh",
    }),
    "tests": RELAY_TESTS + LIGHTWEIGHT_RELEASE_TESTS,
}


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def resolve_sha(repo: Path, value: str) -> str:
    if not value or not isinstance(value, str):
        raise ValueError("missing compare sha")
    resolved = _git(repo, "rev-parse", "--verify", value).strip()
    if not SHA.fullmatch(resolved):
        raise ValueError(f"invalid compare sha: {value}")
    return resolved


def changed_paths(repo: Path, base: str, head: str) -> list[str]:
    """Three-dot diff plus rename both sides (fail closed on git errors)."""
    three = [p for p in _git(repo, "diff", "--name-only", "-z", f"{base}...{head}").split("\0") if p]
    both = [p for p in _git(
        repo, "diff", "--no-renames", "--name-only", "-z", f"{base}...{head}"
    ).split("\0") if p]
    return sorted(set(three) | set(both))


def is_process_path(path: str) -> bool:
    return path in PROCESS_EXACT


def is_docs_path(path: str) -> bool:
    file = PurePosixPath(path)
    name = file.name.lower()
    # Dependency manifests and machine ledgers are never pure documentation.
    if is_dependency_path(path):
        return False
    if name in DOC_NAMES:
        return True
    if path.startswith(DOC_PREFIXES):
        # Architecture map / machine ledgers are not pure docs for selection.
        if path in {
            "docs/ARCHITECTURE_MAP.md",
            "docs/integrations/dailycheck-mcp/registry.json",
            "docs/integrations/dailycheck-mcp/tools.json",
        } or path.startswith("docs/integrations/dailycheck-mcp/"):
            return False
        return True
    return file.suffix.lower() in DOC_SUFFIXES and not path.startswith((
        "tests/", "scripts/", "blueprints/", "mcp_server/", "bot/", "db/", "deploy/",
        ".github/",
    ))


def is_dependency_path(path: str) -> bool:
    file = PurePosixPath(path)
    name = file.name.lower()
    if name in DEPENDENCY_NAMES:
        return True
    if re.fullmatch(r"(?:requirements|constraints).*\.(?:txt|in)", name):
        return True
    return bool({"requirements", "constraints"} & set(file.parts[:-1]))


def is_explicit_full(path: str) -> str | None:
    if path in EXPLICIT_FULL_EXACT:
        return f"shared:{path}"
    if is_dependency_path(path):
        return f"dependency:{path}"
    if EXPLICIT_FULL_CONFTTEST.fullmatch(path):
        return f"conftest:{path}"
    if path.startswith("tests/") and path.endswith("/__init__.py"):
        return f"tests_package:{path}"
    return None


def existing(repo: Path, paths: list[str]) -> list[str]:
    return [p for p in paths if (repo / p).is_file() or (repo / p).is_dir()]


def test_globs(repo: Path, *patterns: str) -> list[str]:
    return sorted({file.relative_to(repo).as_posix()
                   for pattern in patterns for file in repo.glob(pattern) if file.is_file()})


def map_database(repo: Path, path: str) -> list[str] | None:
    stem = PurePosixPath(path).stem
    if path.startswith("migrations/") and stem != "__init__":
        direct = test_globs(repo, f"tests/test_*{stem}*.py")
        if direct:
            return sorted(set(direct + ["tests/test_migration_runner.py"]))
    direct = test_globs(repo, "tests/test_*migrat*.py", "tests/test_*db*.py",
                        "tests/test_*schema*.py", "tests/test_external_warehouse_paths.py")
    if (repo / "tests/mcp_server/test_data").is_dir():
        direct.append("tests/mcp_server/test_data/")
    return direct or None


def map_blueprint(repo: Path, path: str) -> list[str] | None:
    stem = PurePosixPath(path).stem
    if stem.endswith("_pure"):
        stem = stem[: -len("_pure")]
    patterns = [f"tests/test_{stem}*.py", f"tests/test_{stem}_*.py"]
    hits: list[str] = []
    for pattern in patterns:
        hits.extend(str(p.relative_to(repo)) for p in repo.glob(pattern))
    # Route / HTTP / pure variants often use the stem as a token.
    hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_*{stem}*.py"))
    unique = sorted(set(hits))
    return unique or None


def map_mcp(repo: Path, path: str) -> list[str] | None:
    parts = PurePosixPath(path).parts
    if path in {"mcp_server/main.py", "mcp_server/__main__.py", "mcp_server/__init__.py",
                "mcp_server/protocol/server.py", "mcp_server/protocol/registry.py"}:
        return ["tests/mcp_server/", "tests/test_mcp_registry.py", "tests/test_mcp_impact_gate.py",
                "tests/test_mcp_full_suite_gates.py"]
    if len(parts) >= 3 and parts[0] == "mcp_server" and parts[1] == "service":
        stem = PurePosixPath(parts[-1]).stem
        candidate = f"tests/mcp_server/test_service/test_{stem}.py"
        hits = [candidate] if (repo / candidate).exists() else []
        hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_mcp_{stem}*.py"))
        return sorted(set(hits)) or ["tests/mcp_server/test_service/"]
    if len(parts) >= 3 and parts[0] == "mcp_server" and parts[1] == "data":
        stem = PurePosixPath(parts[-1]).stem
        candidate = f"tests/mcp_server/test_data/test_{stem}.py"
        return [candidate] if (repo / candidate).exists() else ["tests/mcp_server/test_data/"]
    if len(parts) >= 4 and parts[0] == "mcp_server" and parts[1] == "protocol":
        return ["tests/mcp_server/test_protocol/", "tests/test_mcp_registry.py"]
    if path.startswith("mcp_server/"):
        return ["tests/mcp_server/"]
    return None


def map_bot(repo: Path, path: str) -> list[str] | None:
    stem = PurePosixPath(path).stem
    if stem.endswith("_pure"):
        stem = stem[: -len("_pure")]
    hits = [str(p.relative_to(repo)) for p in repo.glob(f"tests/bot/test_{stem}*.py")]
    hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_bot_{stem}*.py"))
    if path.startswith("blueprints/bot_admin"):
        hits.extend(["tests/test_bot_admin.py", "tests/test_bot_admin_migration.py"])
    return sorted(set(hits)) or None


def map_scripts(repo: Path, path: str) -> list[str] | None:
    if path.startswith("scripts/ci/") or path == "scripts/check_known_failures.py":
        return list(CI_SELF_TESTS)
    if path.startswith("scripts/agent_framework/"):
        name = PurePosixPath(path).stem
        mapping = {
            "check_mcp_impact": ["tests/test_mcp_impact_gate.py"],
            "check_redlines": ["tests/test_redlines_gate.py"] if (repo / "tests/test_redlines_gate.py").exists() else [],
            "check_pr_hygiene": ["tests/test_pr_hygiene_gate.py"] if (repo / "tests/test_pr_hygiene_gate.py").exists() else [],
            "check_reports": ["tests/test_pr_template_gate.py"] if (repo / "tests/test_pr_template_gate.py").exists() else [],
            "mcp_contracts": ["tests/test_mcp_registry.py"],
        }
        for key, targets in mapping.items():
            if key in name and targets:
                return targets
        # Unknown agent-framework helper: refuse silent full suite.
        return None
    if path in {"scripts/arch_map.py", "scripts/arch_digest.py"}:
        return ["tests/test_arch_map.py", "tests/test_route_permission_matrix.py"]
    if path.startswith("scripts/prod_agent/"):
        stem = PurePosixPath(path).stem
        special = {
            "github_readiness": [
                "tests/test_native_queue_contract.py",
                "tests/test_github_transport.py",
            ],
            "native_queue": ["tests/test_native_queue_contract.py"],
            "native_ports": ["tests/test_native_queue_contract.py", "tests/test_native_preparation.py"],
            "native_gate": ["tests/test_native_queue_contract.py"],
            "native_prepare": ["tests/test_native_preparation.py"],
            "native_pipeline": ["tests/test_native_protected_pipeline.py"],
        }
        hits = list(special.get(stem, []))
        hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_{stem}*.py"))
        hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_*{stem}*.py"))
        hits.extend(str(p.relative_to(repo)) for p in repo.glob("tests/test_native_*.py"))
        return sorted(set(hits)) or None
    if path.startswith("scripts/blue_green/"):
        # Deploy/prod scripts keep broad related suites when named tests exist.
        stem = PurePosixPath(path).stem
        hits = [str(p.relative_to(repo)) for p in repo.glob(f"tests/test_{stem}*.py")]
        hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_*{stem}*.py"))
        hits.extend(str(p.relative_to(repo)) for p in repo.glob("tests/test_blue_green_*.py"))
        hits.extend(str(p.relative_to(repo)) for p in repo.glob("tests/test_verify_*.py"))
        return sorted(set(hits)) or None
    # Acceptance / helper scripts: require stem-matched tests (fail closed).
    if path.startswith("scripts/") and PurePosixPath(path).suffix.lower() in SCRIPT_CODE_SUFFIXES:
        stem = PurePosixPath(path).stem
        hits = [str(p.relative_to(repo)) for p in repo.glob(f"tests/test_{stem}*.py")]
        return sorted(set(hits)) or None
    return None


def map_deploy(repo: Path, path: str) -> list[str] | None:
    """Map deploy unit/config files to explicit contract tests (fail closed)."""
    stem = PurePosixPath(path).stem
    # Unit names use hyphens; pytest modules use underscores.
    tokens = sorted({stem, stem.replace("-", "_")})
    hits: list[str] = []
    for token in tokens:
        hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_{token}*.py"))
        hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_*{token}*.py"))
    if path.startswith("deploy/systemd/") and path.endswith(".service"):
        hits.extend(str(p.relative_to(repo)) for p in repo.glob("tests/test_systemd*.py"))
        hits.extend(str(p.relative_to(repo)) for p in repo.glob("tests/test_deploy_systemd*.py"))
    return sorted(set(hits)) or None


def map_path(repo: Path, path: str) -> tuple[list[str] | None, str | None]:
    """Return (selected_paths_or_None, reason_or_unmapped_None)."""
    # Shared/dependency rules must win before docs suffix heuristics (.txt etc.).
    reason = is_explicit_full(path)
    if reason:
        return ["tests/"], reason
    if path == ".github/workflows/dailycheck-release-request.yml":
        tests = ["tests/test_dailycheck_release_request_workflow.py"]
        # Retain the release module's coverage when its sources are integrated.
        release_rule = MODULE_TEST_RULES.get("lightweight_release")
        if release_rule and path in release_rule["sources"]:
            tests.extend(release_rule["tests"])
        if not all((repo / test).is_file() for test in tests):
            return None, None
        return tests, f"ci_workflow:{path}"
    for module, rule in MODULE_TEST_RULES.items():
        if path in rule["sources"]:
            tests = list(rule["tests"])
            if not tests or not all((repo / test).is_file() for test in tests):
                return None, None
            return tests, f"module:{module}:{path}"
    if path in PROCESS_EXACT:
        return [], f"process:{path}"
    if path == ".github/workflows/ci.yml":
        return list(CI_SELF_TESTS), f"ci_workflow:{path}"
    if path == "cli.py":
        paths = test_globs(repo, "tests/test_*cli*.py", "tests/test_master_db_migrate.py",
                           "tests/test_bot_admin_migration.py")
        return (paths, f"cli:{path}") if paths else (None, None)
    if path == "permissions_manifest.py":
        paths = test_globs(repo, "tests/test_*permission*.py", "tests/test_mcp_registry.py",
                           "tests/test_owner_approvals.py", "tests/test_ops_dashboard.py")
        return (paths, f"permissions:{path}") if paths else (None, None)
    if path.startswith(("db/", "migrations/")):
        paths = map_database(repo, path)
        return (paths, f"database:{path}") if paths else (None, None)
    if path == "tests/fixtures/mcp-declarations-sha256.json":
        return ["tests/test_mcp_registry.py", "tests/test_mcp_impact_gate.py"], f"mcp_fixture:{path}"
    if path.startswith("tests/fixtures/"):
        fixture = PurePosixPath(path).name
        consumers = [test for test in test_globs(repo, "tests/**/test_*.py")
                     if fixture in (repo / test).read_text(encoding="utf-8")]
        return (consumers, f"fixture:{path}") if consumers else (None, None)
    if path in {
        "docs/integrations/dailycheck-mcp/registry.json",
        "docs/integrations/dailycheck-mcp/tools.json",
    } or path.startswith("docs/integrations/dailycheck-mcp/"):
        return ["tests/test_mcp_registry.py", "tests/test_mcp_impact_gate.py",
                "tests/test_mcp_list_pagination.py"], f"mcp_ledger:{path}"
    if is_docs_path(path):
        return [], f"docs:{path}"
    if path.startswith("tests/lightweight_release_replay/"):
        test = "tests/test_lightweight_release_replay.py"
        return ([test], f"replay_fixture:{path}") if (repo / test).is_file() else (None, None)
    if path.startswith("tests/"):
        return [path], f"test:{path}"
    if path.startswith("blueprints/"):
        mapped = map_blueprint(repo, path)
        return (mapped, f"blueprint:{path}") if mapped else (None, None)
    if path.startswith("mcp_server/"):
        mapped = map_mcp(repo, path)
        return (mapped, f"mcp:{path}") if mapped else (None, None)
    if path.startswith("bot/"):
        mapped = map_bot(repo, path)
        return (mapped, f"bot:{path}") if mapped else (None, None)
    if path.startswith("templates/"):
        area = PurePosixPath(path).parts[1] if len(PurePosixPath(path).parts) > 1 else ""
        hits = ["tests/test_nav_integration.py"] if (repo / "tests/test_nav_integration.py").exists() else []
        if area:
            hits.extend(str(p.relative_to(repo)) for p in repo.glob(f"tests/test_{area}*.py"))
        return (sorted(set(hits)), f"template:{path}") if hits else (None, None)
    if path.startswith("static/"):
        hits = ["tests/test_nav_integration.py"] if (repo / "tests/test_nav_integration.py").exists() else []
        return (hits, f"static:{path}") if hits else (None, None)
    if path.startswith("scripts/"):
        mapped = map_scripts(repo, path)
        return (mapped, f"script:{path}") if mapped else (None, None)
    if path.startswith("deploy/"):
        mapped = map_deploy(repo, path)
        return (mapped, f"deploy:{path}") if mapped else (None, None)
    if path in {"docs/ARCHITECTURE_MAP.md"}:
        return ["tests/test_arch_map.py", "tests/test_route_permission_matrix.py"], f"arch_map:{path}"
    if path == "docs/integrations/dailycheck-mcp/registry.json":
        return ["tests/test_mcp_registry.py", "tests/test_mcp_impact_gate.py"], f"mcp_ledger:{path}"
    # Non-test Python/SQL outside known trees cannot be silently ignored or expanded.
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in {".py", ".sql"} or path.startswith((
        "deploy/", ".github/", "permissions", "config"
    )):
        return None, None
    if suffix in CODE_SUFFIXES:
        return None, None
    # Unknown non-code asset with no rule: fail closed.
    return None, None


def select(repo: Path, base: str, head: str) -> dict:
    try:
        base_sha = resolve_sha(repo, base)
        head_sha = resolve_sha(repo, head)
    except (RuntimeError, ValueError) as exc:
        return {
            "version": 1,
            "status": "no_trusted_range",
            "suite_mode": None,
            "base_sha": base,
            "head_sha": head,
            "changed_paths": [],
            "selected_paths": [],
            "reasons": [f"no_trusted_range:{exc}"],
            "error": str(exc),
        }
    try:
        paths = changed_paths(repo, base_sha, head_sha)
    except RuntimeError as exc:
        return {
            "version": 1,
            "status": "no_trusted_range",
            "suite_mode": None,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "changed_paths": [],
            "selected_paths": [],
            "reasons": [f"diff_failed:{exc}"],
            "error": str(exc),
        }

    if not paths:
        selection = {
            "version": 1,
            "status": "empty_diff",
            "suite_mode": "docs_only",
            "base_sha": base_sha,
            "head_sha": head_sha,
            "changed_paths": [],
            "selected_paths": [],
            "reasons": ["empty_diff"],
            "error": None,
        }
        selection["selection_sha256"] = digest({
            k: selection[k] for k in (
                "version", "status", "suite_mode", "base_sha", "head_sha",
                "changed_paths", "selected_paths", "reasons",
            )
        })
        return selection

    selected: set[str] = set()
    reasons: list[str] = []
    unmapped: list[str] = []
    wants_full = False
    only_docs = True

    for path in paths:
        mapped, reason = map_path(repo, path)
        if mapped is None:
            unmapped.append(path)
            only_docs = False
            continue
        if reason:
            reasons.append(reason)
        # Process metadata contributes no pytest paths; treat like docs for suite mode.
        if not (is_docs_path(path) or is_process_path(path)):
            only_docs = False
        if mapped == ["tests/"]:
            wants_full = True
            selected.add("tests/")
        else:
            selected.update(mapped)

    if unmapped:
        return {
            "version": 1,
            "status": "unmapped",
            "suite_mode": None,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "changed_paths": paths,
            "selected_paths": [],
            "reasons": reasons,
            "error": "unmapped paths: " + ", ".join(unmapped),
            "unmapped_paths": unmapped,
        }

    if wants_full:
        suite_mode = "explicit_full"
        selected_paths = ["tests/"]
    elif only_docs or not selected:
        suite_mode = "docs_only"
        selected_paths = []
        if not reasons:
            reasons = ["docs_only"]
    else:
        suite_mode = "affected"
        selected_paths = existing(repo, sorted(selected))
        if not selected_paths:
            return {
                "version": 1,
                "status": "unmapped",
                "suite_mode": None,
                "base_sha": base_sha,
                "head_sha": head_sha,
                "changed_paths": paths,
                "selected_paths": [],
                "reasons": reasons,
                "error": "mapped tests missing on head tree",
                "unmapped_paths": sorted(selected),
            }

    selection = {
        "version": 1,
        "status": "ok",
        "suite_mode": suite_mode,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "changed_paths": paths,
        "selected_paths": selected_paths,
        "reasons": reasons,
        "error": None,
    }
    selection["selection_sha256"] = digest({
        k: selection[k] for k in (
            "version", "status", "suite_mode", "base_sha", "head_sha",
            "changed_paths", "selected_paths", "reasons",
        )
    })
    return selection


def pytest_argv(selection: dict) -> list[str] | None:
    """Return pytest path args, or None when pytest must not run."""
    if selection.get("status") != "ok" and selection.get("status") != "empty_diff":
        raise ValueError(selection.get("error") or selection.get("status") or "invalid selection")
    mode = selection.get("suite_mode")
    if mode == "docs_only":
        return None
    if mode == "explicit_full":
        return ["tests/"]
    if mode == "affected":
        paths = selection.get("selected_paths") or []
        if not paths:
            raise ValueError("affected selection has no pytest paths")
        return list(paths)
    raise ValueError(f"unsupported suite_mode: {mode}")


def audit_mappings(repo: Path) -> dict:
    """List tracked paths without a mapping; never execute tests or import code."""
    paths = sorted(set(filter(None, _git(repo, "ls-files", "-z").split("\0"))))
    missing = [path for path in paths if map_path(repo, path)[0] is None]
    return {"status": "unmapped" if missing else "ok", "checked_paths": len(paths),
            "unmapped_paths": missing}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--audit-mappings", action="store_true",
                        help="list tracked unmapped paths without running tests")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--require-ok", action="store_true",
                        help="exit 1 on unmapped/no_trusted_range")
    args = parser.parse_args(argv)
    if args.audit_mappings:
        if args.base or args.head:
            parser.error("--audit-mappings cannot be combined with --base/--head")
        audit = audit_mappings(args.repo.resolve())
        text = json.dumps(audit, ensure_ascii=False, sort_keys=True, indent=2)
        if args.json_out:
            args.json_out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return int(args.require_ok and audit["status"] != "ok")
    if not args.base or not args.head:
        parser.error("--base and --head are required for diff selection")
    selection = select(args.repo.resolve(), args.base, args.head)
    text = json.dumps(selection, ensure_ascii=False, sort_keys=True, indent=2)
    if args.json_out:
        args.json_out.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    if args.require_ok and selection.get("status") not in {"ok", "empty_diff"}:
        print(selection.get("error") or selection["status"], file=sys.stderr)
        return 1
    if selection.get("suite_mode") not in SUITE_MODES | {None}:
        return 1
    if selection.get("status") not in STATUSES:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
