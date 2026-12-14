"""C4 permission-coverage merge-admission gate: executable counterexamples.

Each required rejection case is a runnable test that must FAIL the gate, plus
acceptance cases (valid addition, compatible baseline), fail-closed detector
limits, real-Git merge-base plumbing, the required-path hook and test selection.

Most policy cases drive the pure ``assess`` with synthetic discovery/evidence so
they are independent of the application tree; a few real-Git tests exercise the
actual ``check``/``main`` plumbing end to end.
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.ci import candidate_binding, merge_group, trusted_producer
from scripts.ci import permission_coverage as gate

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ci/permission_coverage.py"
PASSED = {
    "tests/test_store.py::test_bulk_approve_allow",
    "tests/test_store.py::test_bulk_approve_deny",
    "tests/test_store.py::test_cost_masked",
    "tests/test_store.py::test_warehouse_isolated",
}


# ---------------------------------------------------------------------------
# Synthetic discovery / evidence helpers (pure-policy counterexamples).
# ---------------------------------------------------------------------------

def make_disc(new_endpoints=(), new_tools=(), new_perms=(), new_decorators=(),
              dynamic=False, added_lines=None, matrix=None, ledger=None):
    catalog = {
        "order.create": {"category": "order", "risk": "normal", "description": "create"},
        "order.approve": {"category": "order", "risk": "critical", "description": "approve"},
    }
    packages = {
        "staff": frozenset({"order.create"}),
        "manager": frozenset({"order.create", "order.approve"}),
    }
    base_matrix = {"store.existing": "perm:order.create"}
    if matrix is not None:
        base_matrix = matrix
    return {
        "before": {"route_matrix": {"store.existing": "perm:order.create"},
                   "catalog": dict(catalog), "packages": dict(packages),
                   "platform_only": frozenset()},
        "after": {"route_matrix": dict(base_matrix), "catalog": catalog,
                  "packages": packages, "platform_only": frozenset({"admin.user.manage"}),
                  "configurable": {"WEB_CODES": {"order.approve"}, "MCP_CODES": {"order.approve"}},
                  "tool_codes": {"store_review": {"order.approve"}}},
        "ledger_after": ledger if ledger is not None else {
            "known_tool": {"access": {"path": "/api/v1/x", "warehouse_scope": "token"},
                           "handler": "mcp_server.protocol.tools.known:known_impl"}},
        "new_endpoints": set(new_endpoints), "new_tools": set(new_tools),
        "new_perms": set(new_perms), "new_decorators": set(new_decorators),
        "dynamic_registration": dynamic, "added_lines": added_lines or {},
        "changed_paths": [],
    }


@pytest.fixture()
def ctx(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_store.py").write_text(
        "def test_bulk_approve_allow():\n    assert True\n\n"
        "def test_bulk_approve_deny():\n    assert True\n\n"
        "def test_cost_masked():\n    assert True\n\n"
        "def test_warehouse_isolated():\n    assert True\n", encoding="utf-8")
    return {"selected_paths": ["tests/"], "suite_mode": "explicit_full",
            "known_ids": set(), "failed_files": set(), "passed_nodeids": set(PASSED)}, tmp_path


def entry(**overrides):
    base = {
        "action": "store.bulk_approve",
        "channel": "web",
        "permission": "order.approve",
        "web_endpoint": "store.bulk_approve",
        "mcp_tool": None,
        "absent_channel_reason": "Web-only：审批仅在管理台操作，MCP 暂不开放",
        "admin_configurable": True,
        "tests": {"positive": ["tests/test_store.py::test_bulk_approve_allow"],
                  "negative": ["tests/test_store.py::test_bulk_approve_deny"]},
        "sensitive_fields": {"required": False, "tests": [], "reason": "不涉及成本/售价字段"},
        "warehouse_isolation": {"required": False, "tests": [], "reason": "单仓操作，无跨仓数据"},
        "evidence": ["python -m pytest tests/test_store.py: 2 passed"],
    }
    base.update(overrides)
    return base


def body(*entries):
    payload = {"version": 1, "actions": list(entries)}
    return f"{gate.START}\n```json\n{json.dumps(payload, ensure_ascii=False)}\n```\n{gate.END}"


def assess(disc, context, root, *entries):
    return gate.assess(body(*entries), disc, context, root)


# ---------------------------------------------------------------------------
# Acceptance: valid additions and compatible baseline.
# ---------------------------------------------------------------------------

def test_valid_web_only_addition_accepted(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.existing": "perm:order.create",
                             "store.bulk_approve": "perm:order.approve"})
    findings, limits = assess(disc, context, root, entry())
    assert findings == []
    assert any("unscannable" in limit for limit in limits)  # honest detector limit


def test_valid_mcp_only_addition_accepted(ctx):
    context, root = ctx
    ledger = {"known_tool": {"access": {"path": "/x", "warehouse_scope": "token"}},
              "store_review": {"access": {"path": "/api/v1/store-orders/<id>/review",
                                          "warehouse_scope": "all participating warehouses"},
                               "handler": "mcp_server.protocol.tools.store_order:review_impl"}}
    disc = make_disc(new_tools={"store_review"}, ledger=ledger)
    e = entry(action="store_review", channel="mcp", permission="order.approve",
              web_endpoint=None, mcp_tool="store_review",
              absent_channel_reason="MCP-only：远程 Agent 审批，Web 已有等价页面不重复开放")
    findings, _ = assess(disc, context, root, e)
    assert findings == []


def test_valid_web_mcp_addition_accepted(ctx):
    context, root = ctx
    ledger = {"store_review": {"access": {"path": "/api/v1/store-orders/<id>/review",
                                          "warehouse_scope": "all participating warehouses"},
                               "handler": "mcp_server.protocol.tools.store_order:review_impl"}}
    disc = make_disc(new_endpoints={"store.bulk_approve"}, new_tools={"store_review"},
                     matrix={"store.bulk_approve": "perm:order.approve"}, ledger=ledger)
    e = entry(channel="web+mcp", web_endpoint="store.bulk_approve", mcp_tool="store_review",
              absent_channel_reason=None)
    findings, _ = assess(disc, context, root, e)
    assert findings == []


def test_compatible_baseline_without_declaration_accepted(ctx):
    context, root = ctx
    findings, limits = gate.assess("", make_disc(), context, root)
    assert findings == [] and limits == []


def test_docs_and_tests_only_without_declaration_accepted(ctx):
    context, root = ctx
    disc = make_disc()
    disc["changed_paths"] = ["docs/guide.md", "tests/test_store.py"]
    assert gate.assess("", disc, context, root) == ([], [])


# ---------------------------------------------------------------------------
# Required rejection: missing permission action.
# ---------------------------------------------------------------------------

def test_new_endpoint_without_declaration_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = gate.assess("", disc, context, root)
    assert any("lacks coverage declaration" in f for f in findings)


def test_new_mcp_tool_without_declaration_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_tools={"store_review"})
    findings, _ = gate.assess("", disc, context, root)
    assert any("new MCP tool lacks coverage declaration" in f for f in findings)


def test_declared_permission_not_registered_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root, entry(permission="invented.perm"))
    assert any("not admin-configurable" in f or "contradicts route intent" in f for f in findings)


def test_unknown_action_rejected(ctx):
    context, root = ctx
    findings, _ = assess(make_disc(), context, root, entry(action="store.ghost"))
    assert any("unknown action" in f for f in findings)


# ---------------------------------------------------------------------------
# Required rejection: absent channel without explicit reason.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reason", [None, "", "  ", "待填", "TODO", "N/A"])
def test_absent_channel_without_reason_rejected(ctx, reason):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root, entry(absent_channel_reason=reason))
    assert any("absent channel without explicit reason" in f for f in findings)


# ---------------------------------------------------------------------------
# Required rejection: incoherent Web/MCP mapping.
# ---------------------------------------------------------------------------

def test_web_action_with_mcp_tool_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root, entry(mcp_tool="known_tool"))
    assert any("incoherent Web/MCP mapping" in f for f in findings)


def test_web_mcp_missing_tool_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root,
                         entry(channel="web+mcp", mcp_tool="not_registered",
                               absent_channel_reason=None))
    assert any("mcp_tool not in registry ledger" in f for f in findings)


def test_permission_contradicts_route_intent_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root, entry(permission="order.create"))
    assert any("contradicts route intent" in f for f in findings)


# ---------------------------------------------------------------------------
# Required rejection: missing admin configurability.
# ---------------------------------------------------------------------------

def test_admin_configurable_false_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root, entry(admin_configurable=False))
    assert any("missing admin configurability" in f for f in findings)


def test_permission_only_in_tests_not_runtime_rejected(ctx):
    context, root = ctx
    # A seeded built-in role does not demonstrate dynamic administration.
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    disc["after"]["configurable"] = {"MCP_CODES": {"order.approve"}}
    findings, _ = assess(disc, context, root, entry())
    assert any("not admin-configurable at runtime" in f for f in findings)


# ---------------------------------------------------------------------------
# Required rejection: missing positive and negative tests.
# ---------------------------------------------------------------------------

def test_missing_positive_tests_rejected():
    e = entry(tests={"positive": [], "negative": ["tests/test_store.py::test_bulk_approve_deny"]})
    with pytest.raises(ValueError):
        gate.declaration(body(e))  # schema requires nonempty nodeids


def test_missing_negative_tests_rejected():
    e = entry(tests={"positive": ["tests/test_store.py::test_bulk_approve_allow"], "negative": []})
    with pytest.raises(ValueError):
        gate.declaration(body(e))


def test_positive_negative_overlap_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    same = ["tests/test_store.py::test_bulk_approve_allow"]
    findings, _ = assess(disc, context, root, entry(tests={"positive": same, "negative": same}))
    assert any("overlap" in f for f in findings)


def test_coverage_test_not_selected_rejected(ctx):
    context, root = ctx
    context["selected_paths"] = ["tests/test_other.py"]
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root, entry())
    assert any("not selected" in f for f in findings)


def test_coverage_test_known_failure_rejected(ctx):
    context, root = ctx
    context["known_ids"] = {"tests/test_store.py::test_bulk_approve_deny"}
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root, entry())
    assert any("known failure" in f for f in findings)


def test_coverage_test_failing_this_run_rejected(ctx):
    context, root = ctx
    context["failed_files"] = {"tests/test_store.py"}
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    findings, _ = assess(disc, context, root, entry())
    assert any("failed in this run" in f for f in findings)


# ---------------------------------------------------------------------------
# Required rejection: missing sensitive-field / warehouse-isolation tests.
# ---------------------------------------------------------------------------

def test_sensitive_boundary_required_without_tests_rejected():
    e = entry(sensitive_fields={"required": True, "tests": [], "reason": None})
    with pytest.raises(ValueError):
        gate.declaration(body(e))


def test_warehouse_boundary_required_without_tests_rejected():
    e = entry(warehouse_isolation={"required": True, "tests": [], "reason": None})
    with pytest.raises(ValueError):
        gate.declaration(body(e))


def test_sensitive_boundary_touched_but_declared_not_required_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"},
                     added_lines={"blueprints/store.py": ["cost = row['unit_cost']"]})
    findings, _ = assess(disc, context, root, entry())
    assert any("sensitive_fields boundary touched" in f for f in findings)


def test_warehouse_boundary_touched_but_declared_not_required_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"},
                     added_lines={"blueprints/store.py": ["scope = warehouse_id"]})
    findings, _ = assess(disc, context, root, entry())
    assert any("warehouse_isolation boundary touched" in f for f in findings)


def test_boundary_required_with_valid_tests_accepted(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"},
                     added_lines={"blueprints/store.py": ["cost = row['unit_cost']",
                                                          "scope = warehouse_id"]})
    e = entry(sensitive_fields={"required": True,
                                "tests": ["tests/test_store.py::test_cost_masked"], "reason": None},
              warehouse_isolation={"required": True,
                                   "tests": ["tests/test_store.py::test_warehouse_isolated"],
                                   "reason": None})
    findings, _ = assess(disc, context, root, e)
    assert findings == []


# ---------------------------------------------------------------------------
# Independent discovery: decorators / new permission codes / dynamic registration.
# ---------------------------------------------------------------------------

def test_new_route_decorator_not_registered_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_decorators={"sneaky_route"})
    findings, _ = gate.assess("", disc, context, root)
    assert any("not registered in ROUTE_MATRIX" in f for f in findings)


def test_new_permission_code_unreferenced_rejected(ctx):
    context, root = ctx
    disc = make_disc(new_perms={"order.approve"})
    findings, _ = gate.assess("", disc, context, root)
    assert any("new permission code not covered" in f for f in findings)


def test_dynamic_add_url_rule_fails_closed(ctx):
    context, root = ctx
    disc = make_disc(dynamic=True)
    findings, limits = gate.assess("", disc, context, root)
    assert any("add_url_rule" in f for f in findings)
    assert any("add_url_rule" in limit for limit in limits)


# ---------------------------------------------------------------------------
# Declaration schema / fail-closed parsing.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    f"{gate.START}{{}}{gate.END}",
    f"{gate.END}{gate.START}",
    gate.START + gate.START + gate.END,
    f'{gate.START}\n```json\n{{"version":1,"version":1,"actions":[]}}\n```\n{gate.END}',
    f'{gate.START}\n```json\n{{"version":2,"actions":[]}}\n```\n{gate.END}',
    f'{gate.START}\n```json\n{{"version":1,"actions":[]}}\n```\n{gate.END}',
])
def test_malformed_declaration_fails_even_without_new_actions(text, ctx):
    context, root = ctx
    findings, _ = gate.assess(text, make_disc(), context, root)
    assert findings


def test_declaration_placeholder_evidence_rejected():
    with pytest.raises(ValueError):
        gate.declaration(body(entry(evidence=["待填"])))


def test_declaration_unknown_field_rejected():
    with pytest.raises(ValueError):
        gate.declaration(body(entry(extra="x")))


def test_declaration_bad_channel_rejected():
    with pytest.raises(ValueError):
        gate.declaration(body(entry(channel="both")))


# ---------------------------------------------------------------------------
# Manifest reading: data-only AST, fail-closed on unsupported syntax.
# ---------------------------------------------------------------------------

def test_load_manifest_matches_runtime_manifest():
    import permissions_manifest as pm
    data = gate.load_manifest(ROOT, "HEAD")
    assert data["route_matrix"] == pm.ROUTE_MATRIX
    assert data["catalog"] == pm.PERMISSION_CATALOG
    assert {k: set(v) for k, v in data["packages"].items()} == \
           {k: set(v) for k, v in pm.ROLE_PACKAGES.items()}
    assert set(data["platform_only"]) == set(pm.PLATFORM_ONLY_PERMS)


def test_load_manifest_unsupported_syntax_fails_closed(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    (tmp_path / "permissions_manifest.py").write_text(
        "ROUTE_MATRIX = {k: v for k, v in something()}\n"
        "PERMISSION_CATALOG = {}\nROLE_PACKAGES = {}\nPLATFORM_ONLY_PERMS = frozenset()\n",
        encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "x"], check=True)
    with pytest.raises(ValueError):
        gate.load_manifest(tmp_path, "HEAD")


def test_load_manifest_missing_file_fails_closed(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    (tmp_path / "x.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "x"], check=True)
    with pytest.raises(ValueError):
        gate.load_manifest(tmp_path, "HEAD")


# ---------------------------------------------------------------------------
# Real-Git plumbing: merge-base, fail-closed references, end-to-end.
# ---------------------------------------------------------------------------

MANIFEST_BASE = textwrap.dedent('''\
    PERMISSION_CATALOG = {
        "order.create": {"category": "order", "risk": "normal", "description": "create"},
        "order.approve": {"category": "order", "risk": "critical", "description": "approve"},
    }
    ROLE_PACKAGES = {
        "staff": frozenset({"order.create"}),
        "manager": frozenset({"order.create", "order.approve"}),
    }
    PLATFORM_ONLY_PERMS = frozenset()
    def perm(code):
        return f"perm:{code}"
    ROUTE_MATRIX = {
        "store.existing": perm("order.create"),
    }
''')


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True,
                          check=True).stdout.strip()


def commit(root, message):
    git(root, "add", ".")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "permissions_manifest.py").write_text(MANIFEST_BASE, encoding="utf-8")
    (tmp_path / "permission_catalog.py").write_text(
        'WEB_CODES = frozenset({"order.approve"})\nMCP_CODES = frozenset()\n', encoding="utf-8")
    (tmp_path / "config.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "blueprints").mkdir()
    (tmp_path / "blueprints/store.py").write_text(
        "from flask import Blueprint\nbp = Blueprint('store', __name__)\n"
        "@bp.route('/existing')\ndef existing():\n    return 'ok'\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_permission_matrix.py").write_text("def test_x():\n    assert True\n",
                                                              encoding="utf-8")
    (tmp_path / "tests/test_store.py").write_text(
        "def test_bulk_approve_allow():\n    assert True\n\n"
        "def test_bulk_approve_deny():\n    assert True\n", encoding="utf-8")
    ledger = {"schema_version": 1, "tools": [
        {"name": "known_tool", "access": {"path": "/x", "warehouse_scope": "token"},
         "handler": "mcp_server.protocol.tools.known:known_impl"}]}
    (tmp_path / "docs/integrations/dailycheck-mcp").mkdir(parents=True)
    (tmp_path / "docs/integrations/dailycheck-mcp/registry.json").write_text(
        json.dumps(ledger), encoding="utf-8")
    commit(tmp_path, "base")
    return tmp_path


def write_evidence(repo):
    (repo / "reports").mkdir(exist_ok=True)
    (repo / "reports/pytest-evidence.json").write_text(json.dumps({
        "schema_version": 1, "pytest_exit": 0, "selected": 2, "selected_unique": 2,
        "completed": 2, "uncompleted": [], "unexpected": [],
        "counts": {"passed": 2, "failed": 0, "skipped": 0, "xfailed": 0, "xpassed": 0, "error": 0},
        "failed_nodeids": [], "error_nodeids": [],
        "passed_nodeids": sorted(node for node in PASSED if "bulk_approve" in node),
    }), encoding="utf-8")


def add_valid_feature(repo):
    git(repo, "checkout", "-qb", "feature")
    manifest = MANIFEST_BASE.replace(
        '"store.existing": perm("order.create"),',
        '"store.existing": perm("order.create"),\n        "store.bulk_approve": perm("order.approve"),')
    (repo / "permissions_manifest.py").write_text(manifest, encoding="utf-8")
    (repo / "blueprints/store.py").write_text(
        "from flask import Blueprint\nbp = Blueprint('store', __name__)\n"
        "@bp.route('/existing')\ndef existing():\n    return 'ok'\n"
        "@bp.route('/bulk-approve', methods=['POST'])\ndef bulk_approve():\n    return 'ok'\n",
        encoding="utf-8")
    (repo / "config.py").write_text("value = 2\n", encoding="utf-8")
    commit(repo, "add bulk approve")
    write_evidence(repo)


def cli(repo, text, base="main"):
    path = repo.parent / f"{repo.name}-body.md"
    path.write_text(text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--base", base, "--body-file", str(path),
         "--reports-dir", str(repo / "reports")],
        cwd=repo, text=True, capture_output=True, check=False)


def test_real_git_valid_addition_passes(repo):
    base = git(repo, "rev-parse", "HEAD")
    add_valid_feature(repo)
    result = cli(repo, body(entry()))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"merge-base={base}" in result.stdout


def test_real_git_missing_declaration_rejected(repo):
    add_valid_feature(repo)
    assert cli(repo, "").returncode == 1


def test_real_git_merge_base_when_main_advances(repo):
    base = git(repo, "rev-parse", "HEAD")
    add_valid_feature(repo)
    git(repo, "checkout", "-q", "main")
    (repo / "config.py").write_text("value = 99\n", encoding="utf-8")
    git(repo, "add", "config.py")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "unrelated main change")
    git(repo, "checkout", "-q", "feature")
    result = cli(repo, body(entry()))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"merge-base={base}" in result.stdout


def test_real_git_bad_base_fails_closed(repo):
    add_valid_feature(repo)
    assert cli(repo, body(entry()), "does-not-exist").returncode == 2


def test_real_git_missing_evidence_fails_closed(repo):
    add_valid_feature(repo)
    (repo / "reports/pytest-evidence.json").unlink()
    assert cli(repo, body(entry())).returncode == 2


def test_real_git_incomplete_evidence_fails_closed(repo):
    add_valid_feature(repo)
    (repo / "reports/pytest-evidence.json").write_text(json.dumps({
        "session": {"selected": 2, "completed": 1, "uncompleted": ["tests/test_store.py::x"],
                    "failed_nodeids": [], "error_nodeids": []}}), encoding="utf-8")
    assert cli(repo, body(entry())).returncode == 2


# ---------------------------------------------------------------------------
# Required-path hook and test selection (no new optional check).
# ---------------------------------------------------------------------------

def test_hook_lives_in_pinned_required_report_producer():
    producer = (ROOT / "scripts/ci/trusted_producer.py").read_text(encoding="utf-8")
    manifest = json.loads((ROOT / "scripts/ci/producer_manifest.json").read_text(encoding="utf-8"))
    assert "scripts/ci/permission_coverage.py" in manifest["files"]
    assert "check_permissions(" in producer
    assert "runner.capture(candidate, binding, kind, args.context," in producer


@pytest.mark.parametrize(("event", "case"), [
    ("pull_request", "valid"), ("merge_group", "valid"),
    ("pull_request", "mapping"), ("merge_group", "mapping"),
    ("pull_request", "reason"), ("merge_group", "reason"),
    ("pull_request", "test"), ("merge_group", "test"),
    ("pull_request", "head"), ("pull_request", "body"),
    ("merge_group", "head"), ("merge_group", "body"),
    ("merge_group", "epoch"), ("merge_group", "candidate"),
])
def test_required_reports_use_automatic_coverage(repo, monkeypatch, capsys, event, case):
    base = git(repo, "rev-parse", "HEAD")
    add_valid_feature(repo)
    head = git(repo, "rev-parse", "HEAD")
    tested = head
    if event == "merge_group":
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "--no-ff", "-qm", "queue integration", head)
        tested = git(repo, "rev-parse", "HEAD")
    declaration = body(entry(absent_channel_reason=None) if case == "reason" else entry())
    if case == "mapping":
        declaration = ""
    evidence = json.loads((repo / "reports/pytest-evidence.json").read_text())
    if case == "test":
        evidence["passed_nodeids"].remove("tests/test_store.py::test_bulk_approve_deny")

    binding = {"CI_BASE_SHA": base, "tested_sha": tested}
    envelope = {"binding": binding, "text": "test output", "evidence": evidence}
    upstream = {"envelope": envelope, "producer": {}, "obligations": {"docs_only": False}}
    event_file = repo / "event.json"
    event_payload = {
        "pull_request": {"number": 42, "head": {"sha": head, "ref": "feature"}, "body": declaration}
    }
    original = {}
    if event == "merge_group":
        repository = {"id": merge_group.REPOSITORY_ID, "node_id": merge_group.REPOSITORY_NODE,
                      "full_name": merge_group.REPOSITORY}
        group_ref = "refs/heads/gh-readonly-queue/main/fixture"
        event_payload = {"action": "checks_requested", "repository": repository, "merge_group": {
            "head_sha": tested, "head_ref": group_ref, "base_sha": base, "base_ref": "refs/heads/main",
        }}
        member = {
            "number": 42, "node_id": "PR_fixture", "base_sha": base, "head_sha": head,
            "head_ref": "feature", "body_sha256": merge_group.digest(declaration),
            "queue_entry_id": "entry", "position_at_creation": 1, "integration_sha": tested,
        }
        original = {
            "version": 1, "repository": merge_group.REPOSITORY, "repository_id": merge_group.REPOSITORY_ID,
            "repository_node_id": merge_group.REPOSITORY_NODE, "queue_id": "queue",
            "subject_entry_id": "entry", "subject_pr_number": 42, "creation_base_sha": base,
            "group_sha": tested, "tree_sha": git(repo, "rev-parse", "HEAD^{tree}"),
            "parents": [base, head], "expected_predecessor_sha": base, "group_ref": group_ref,
            "event_delivery_id": "1", "members": [member],
        }
    event_file.write_text(json.dumps(event_payload))
    manifest_path = "scripts/ci/producer_manifest.json"
    manifest = (ROOT / manifest_path).read_bytes()
    authority = repo / "authority"
    for path in [manifest_path, *json.loads(manifest)["files"]]:
        dest = authority / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, dest)
    for package in ("scripts", "scripts/ci", "scripts/agent_framework"):
        (authority / package / "__init__.py").touch()
    for key, value in {
        "CI_ROOT": str(repo),
        "CI_EVENT": event,
        # The hosted producer sets these. Let monkeypatch restore them on exit.
        "GIT_CONFIG_COUNT": "0",
        "GIT_CONFIG_KEY_0": "",
        "GIT_CONFIG_VALUE_0": "",
        "CI_RUN_ID": "1",
        "GITHUB_EVENT_PATH": str(event_file),
        "CI_PRODUCER_MANIFEST_BLOB": trusted_producer.blob_id(manifest),
        "NATIVE_TEST_B64": base64.b64encode(json.dumps(upstream).encode()).decode(),
        "UPSTREAM_RESULT": "success",
        "UPSTREAM_MEMBER_MANIFEST_B64": base64.b64encode(json.dumps(original).encode()).decode(),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NATIVE_QUEUE_READ_TOKEN", "pr-metadata-only")
    if event == "merge_group":
        # Change the simulated live facts only after the real permission check has run.
        coverage_finished = False
        check = gate.check

        def check_then_change_live_facts(*args, **kwargs):
            nonlocal coverage_finished
            result = check(*args, **kwargs)
            coverage_finished = True
            return result

        class Reader(merge_group.QueueReader):
            def entries(self):
                queue = "rebuilt" if coverage_finished and case == "epoch" else "queue"
                current = head if coverage_finished and case == "candidate" else tested
                return queue, [{"id": "entry", "headCommit": {"oid": current},
                                "pullRequest": {"number": 42}}]

            def public_pr(self, number):
                current = base if coverage_finished and case == "head" else head
                text = declaration + "\nChanged outside the declaration."
                if not coverage_finished or case != "body":
                    text = declaration
                identity = {"id": merge_group.REPOSITORY_ID}
                return {"number": number, "node_id": "PR_fixture",
                        "head": {"sha": current, "repo": identity},
                        "base": {"repo": identity}, "body": text}

        monkeypatch.setattr(gate, "check", check_then_change_live_facts)
        monkeypatch.setattr(merge_group, "QueueReader", Reader)
        monkeypatch.setenv("CI_MEMBER_MANIFEST", "")
    else:
        live_head = base if case == "head" else head
        live_body = declaration + "\nEdited outside the declaration." if case == "body" else declaration
        monkeypatch.setattr(merge_group, "QueueReader", lambda token: SimpleNamespace(
            public_pr=lambda _number: {"head": {"sha": live_head}, "body": live_body}))

    class ReportGenerationReached(Exception):
        pass

    def capture(_candidate, _binding, kind, _context, _argv, _env, **_kwargs):
        assert kind == "report-generate"
        raise ReportGenerationReached

    monkeypatch.chdir(repo)
    monkeypatch.setattr(trusted_producer, "AUTHORITY", authority)
    monkeypatch.setattr(candidate_binding, "binding", lambda: binding)
    monkeypatch.setattr(trusted_producer, "snapshot", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(trusted_producer, "ensure_approved_runtime", lambda *_: "fixture-image")
    monkeypatch.setattr(trusted_producer, "DockerCapture", lambda *_args, **_kwargs:
                        SimpleNamespace(capture=capture))
    monkeypatch.setattr(trusted_producer, "attest", lambda *_: upstream)
    monkeypatch.setattr(trusted_producer, "validate_producer", lambda *_: None)

    args = SimpleNamespace(context="agent-framework-reports", docker="docker",
                           docker_config=None, docker_host=None)
    if case == "valid":
        with pytest.raises(ReportGenerationReached):
            trusted_producer.job(args)
    elif case in {"head", "body", "epoch", "candidate"}:
        message = "permission coverage PR head or body changed"
        if event == "merge_group":
            message = "member changed during CI" if case in {"head", "body"} else "group rebuilt/dequeued"
        with pytest.raises(ValueError, match=message):
            trusted_producer.job(args)
    else:
        with pytest.raises(ValueError, match="permission coverage gate failed"):
            trusted_producer.job(args)
        diagnostic = {"mapping": "lacks coverage declaration",
                      "reason": "absent channel without explicit reason",
                      "test": "test_bulk_approve_deny"}
        assert diagnostic[case] in capsys.readouterr().out


def test_required_jobs_unchanged_two_checks():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    jobs = set(re.findall(r"^  ([a-z-]+):$", workflow.split("jobs:\n", 1)[1], re.M))
    assert jobs == {"test", "agent-framework-reports"}


def test_selector_maps_new_module_and_test():
    from scripts.ci import select_affected_tests as selector
    mapped, _ = selector.map_path(ROOT, "scripts/ci/permission_coverage.py")
    assert mapped is not None
    mapped_test, _ = selector.map_path(ROOT, "tests/test_permission_coverage_gate.py")
    assert mapped_test == ["tests/test_permission_coverage_gate.py"]


def test_exact_pass_does_not_credit_a_skipped_or_missing_node(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"},
                     matrix={"store.bulk_approve": "perm:order.approve"})
    context["passed_nodeids"] = {"tests/test_store.py::test_bulk_approve_allow"}
    findings, _ = assess(disc, context, root, entry())
    assert findings == [
        "coverage test has no exact passed node in this run: tests/test_store.py::test_bulk_approve_deny"
    ]


def test_mcp_ledger_presence_cannot_hide_a_different_runtime_permission(ctx):
    context, root = ctx
    disc = make_disc(new_endpoints={"store.bulk_approve"}, new_tools={"store_review"},
                     matrix={"store.bulk_approve": "perm:order.approve"},
                     ledger={"store_review": {"access": {"path": "/review", "warehouse_scope": "token"}}})
    disc["after"]["tool_codes"]["store_review"] = {"order.create"}
    declaration = entry(channel="web+mcp", mcp_tool="store_review", absent_channel_reason=None)
    findings, _ = assess(disc, context, root, declaration)
    assert "declared permission contradicts MCP tool authorization: store_review" in findings


def test_new_alias_on_an_existing_view_requires_coverage(repo):
    path = repo / "blueprints/store.py"
    path.write_text(path.read_text().replace("@bp.route('/existing')", "@bp.get('/alias')\n@bp.route('/existing')"))
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "add alias without permission coverage")
    found = gate.discover(repo, base, head)
    assert found["new_decorators"] == {"store.existing"}
    findings, _ = gate.assess("", found, None, repo)
    assert "new Web entrypoint lacks coverage declaration: store.existing" in findings


def test_object_scoped_permission_only_counts_for_its_registered_web_action(ctx):
    context, root = ctx
    endpoint = "recipe_cost.recipe_submit"
    code = "recipe.rd.scoped.edit"
    disc = make_disc(matrix={endpoint: "perm:recipe.rd.edit"})
    disc["after"]["catalog"][code] = {"risk": "normal"}
    config = disc["after"]["configurable"]
    config["RD_SCOPED_CODES"] = {code}
    config["RD_SCOPED_ACTIONS"] = {endpoint: code}
    declaration = entry(action=endpoint, web_endpoint=endpoint, permission=code)
    findings, _ = assess(disc, context, root, declaration)
    assert findings == []
    config["RD_SCOPED_ACTIONS"] = {"recipe_cost.recipe_approve": code}
    findings, _ = assess(disc, context, root, declaration)
    assert f"declared permission contradicts route intent: {endpoint}" in findings
    assert f"permission not admin-configurable at runtime: {endpoint} ({code})" in findings


def mcp_entry(tool, code, **overrides):
    return entry(**{
        "action": tool,
        "channel": "mcp",
        "permission": code,
        "web_endpoint": None,
        "mcp_tool": tool,
        "warehouse_isolation": {"required": True,
                                "tests": ["tests/test_store.py::test_warehouse_isolated"], "reason": None},
        **overrides,
    })


def mcp_disc(tool, code, *, policy_action=None):
    ledger = {tool: {"mode": "read", "access": {"method": "GET", "path": "/api/v1/example",
                                               "warehouse_scope": "one explicit warehouse"},
                     "handler": "mcp_server.protocol.tools.example:some_impl"}}
    binding = {tool: ("Registration AST", None, policy_action, policy_action is not None)}
    codes = () if policy_action else (code,)
    disc = make_disc(ledger=ledger, new_perms={code})
    disc.update(base="base", head="head", ledger_before=ledger.copy())
    disc["before"].update(grants=None, registry_bindings=binding.copy(), registry_core=gate.REGISTRY_CORE)
    disc["after"].update(registry_bindings=binding, grants={tool: (codes, "all")},
                         runtime_blobs=gate.FIELD_RUNTIME.copy(), registry_core=gate.REGISTRY_CORE,
                         tool_codes={tool: codes}, MCP_CODES={code},
                         POLICY_CODES={tool: code} if policy_action else {})
    disc["after"]["configurable"]["MCP_CODES"].add(code)
    disc["after"]["catalog"][code] = {}
    return disc


@pytest.fixture()
def lifecycle_fields():
    tool, base_code = "item_lifecycle_update", "item.lifecycle.update"
    disc = mcp_disc(tool, base_code)
    after = disc["after"]
    conditions = []
    method, path = gate.FIELD_PATHS[tool]
    disc["ledger_after"][tool] = {
        "handler": f"mcp_server.protocol.tools.item_lifecycle:{tool}_impl", "mode": "write",
        "access": {"method": method, "path": path, "path_enforcement": "handler", "warehouse_scope": "source"},
    }
    after["field_routes"] = {tool: (f"item_lifecycle.{tool}_impl", method, path, "handler")}
    after.update(FIELD_GRANTS={}, _PRICE_WRITE_CODES={}, DEPENDENCIES={}, ACTOR_CODES=set())
    for field, service_field, code in (
        ("item.lifecycle.unit_cost", "unit_cost", "item.lifecycle.cost.edit"),
        ("item.lifecycle.store_supply_price", "selling_price", "item.lifecycle.store_supply.edit"),
    ):
        after["_PRICE_WRITE_CODES"][service_field] = code
        after["FIELD_GRANTS"][field] = {"channels": ["mcp"], "write": code, "managed_actor_write": code}
        after["DEPENDENCIES"][code] = [base_code]
        after["ACTOR_CODES"].add(code)
        after["catalog"][code] = {}
        after["configurable"]["MCP_CODES"].add(code)
        disc["new_perms"].add(code)
        conditions.append({
            "field": field, "operation": "write", "permission": code,
            "tests": {"positive": ["tests/test_store.py::test_cost_masked"],
                      "negative": ["tests/test_store.py::test_warehouse_isolated"]},
        })
    declaration = mcp_entry(tool, base_code, field_conditions=conditions,
                            sensitive_fields={"required": True,
                                              "tests": ["tests/test_store.py::test_cost_masked"], "reason": None})
    return disc, declaration


def test_conditional_fields_cover_multiple_codes_without_a_global_tool_grant(ctx, lifecycle_fields):
    context, root = ctx
    disc, declaration = lifecycle_fields
    assert assess(disc, context, root, declaration)[0] == []
    plain = {key: value for key, value in declaration.items() if key != "field_conditions"}
    assert set(gate.requested_coverage_tests([body(declaration)])) == PASSED
    findings, _ = assess(disc, context, root, plain)
    assert sum("new permission code not covered" in finding for finding in findings) == 2


@pytest.mark.parametrize("case", ["unknown_field", "wrong_operation", "actor_mismatch", "service_mismatch",
                                  "unrelated_tool", "required_globally", "any_match", "duplicate", "no_scope"])
def test_field_claim_requires_exact_conditional_runtime_mapping(ctx, lifecycle_fields, case):
    context, root = ctx
    disc, declaration = lifecycle_fields
    after = disc["after"]
    first = declaration["field_conditions"][0]
    if case == "unknown_field":
        first["field"] = "item.lifecycle.margin"
    elif case == "wrong_operation":
        first["operation"] = "read"
    elif case == "actor_mismatch":
        after["FIELD_GRANTS"][first["field"]]["managed_actor_write"] = "another.code"
    elif case == "service_mismatch":
        after["_PRICE_WRITE_CODES"]["unit_cost"] = first["permission"] + ".other"
    elif case == "unrelated_tool":
        declaration["mcp_tool"] = "purchase_receive"
    elif case == "required_globally":
        after["tool_codes"][declaration["action"]] += (first["permission"],)
    elif case == "any_match":
        after["grants"][declaration["action"]] = ((declaration["permission"],), "any")
    elif case == "duplicate":
        declaration["field_conditions"].append(first.copy())
    else:
        declaration["warehouse_isolation"] = entry()["warehouse_isolation"]
    findings, _ = assess(disc, context, root, declaration)
    assert any("field condition" in finding or "warehouse_isolation" in finding for finding in findings)


def test_field_tests_must_have_same_run_exact_polarities(ctx, lifecycle_fields):
    context, root = ctx
    disc, declaration = lifecycle_fields
    tests = declaration["field_conditions"][0]["tests"]
    tests["negative"] = tests["positive"] + ["tests/test_store.py::test_cost_masked[wrong]"]
    findings, _ = assess(disc, context, root, declaration)
    assert any("overlap: item_lifecycle_update item.lifecycle.unit_cost write" in f for f in findings)
    assert any("no exact passed node" in f and "item.lifecycle.unit_cost write" in f for f in findings)


@pytest.fixture(params=["legacy_tool_grant", "policy_only"])
def authority(request, monkeypatch):
    kind = request.param
    if kind == "legacy_tool_grant":
        tool, code, action = "canonical_claim", "canonical.claim", None
    else:
        tool, code, action = "routing_pause_item", "routing.pause", "routing.pause"
    disc = mcp_disc(tool, code, policy_action=action)
    disc["after"]["MCP_CODES"].remove(code)
    disc["after"]["configurable"]["MCP_CODES"].remove(code)
    monkeypatch.setattr(gate, "_blob", lambda *_: next(iter(gate.POLICY_DISPATCH_BLOBS)))
    monkeypatch.setattr(gate, "_git", lambda *_: "")
    declaration = mcp_entry(tool, code, admin_configurable=False,
                            non_delegable_reason="Existing token authority with original warehouse guard",
                            existing_authority={"kind": kind, "policy_action": action})
    return disc, declaration


def test_existing_authority_accepts_unchanged_tool_with_matching_declaration(ctx, authority):
    context, root = ctx
    disc, declaration = authority
    assert assess(disc, context, root, declaration)[0] == []
    plain = {key: value for key, value in declaration.items() if key != "existing_authority"}
    assert any("missing admin configurability" in f for f in assess(disc, context, root, plain)[0])


@pytest.mark.parametrize("change", ["new_tool", "path", "mode", "scope", "runtime_registration",
                                    "managed", "actor", "role_package", "web_route",
                                    "new_grant", "base_grant", "grant_match"])
def test_existing_authority_refuses_scope_or_grant_expansion(ctx, authority, change):
    context, root = ctx
    disc, declaration = authority
    after = disc["after"]
    code, tool = declaration["permission"], declaration["mcp_tool"]
    head = disc["ledger_after"][tool]
    if change == "new_tool":
        del disc["ledger_before"][tool]
    elif change in {"path", "scope"}:
        key = "path" if change == "path" else "warehouse_scope"
        disc["ledger_after"][tool] = {**head, "access": {**head["access"], key: "different"}}
    elif change == "mode":
        disc["ledger_after"][tool] = {**head, "mode": "write"}
    elif change == "runtime_registration":
        after["registry_bindings"][tool] = ("Modified registration", None, None, False)
    elif change == "managed":
        after["MCP_CODES"].add(code)
    elif change == "actor":
        after["ACTOR_CODES"] = {code}
    elif change == "role_package":
        after["packages"]["manager"] = {code}
    elif change == "web_route":
        after["route_matrix"]["store.existing"] = f"perm:{code}"
    elif change == "new_grant":
        after["tool_codes"]["new_tool"] = {code}
    elif change == "base_grant":
        disc["before"]["grants"] = {tool: (("different.code",), "all")}
    else:
        after["grants"][tool] = (after["grants"][tool][0], "any")
    findings, _ = assess(disc, context, root, declaration)
    assert any("does not match frozen authority" in f for f in findings)


def test_policy_authority_requires_the_original_dispatch_and_action(ctx, authority, monkeypatch):
    context, root = ctx
    disc, declaration = authority
    if declaration["existing_authority"]["kind"] == "legacy_tool_grant":
        declaration["existing_authority"] = {"kind": "policy_only", "policy_action": "routing.pause"}
    else:
        monkeypatch.setattr(gate, "_blob", lambda *_: "unreviewed dispatch")
    assert any("does not match frozen authority" in f for f in assess(disc, context, root, declaration)[0])


def test_aggregate_cannot_substitute_a_passing_test_file(repo):
    member = git(repo, "rev-parse", "HEAD")
    test = repo / "tests/test_store.py"
    test.write_text(test.read_text() + "\n# another PR changed the test file\n")
    tested = commit(repo, "merge group candidate")
    context = {"selected_paths": ["tests/"], "known_ids": set(), "failed_files": set(),
               "passed_nodeids": PASSED, "member_head": member, "tested_head": tested}
    assert "differs at declared and tested revision" in gate._test_ok(
        "tests/test_store.py::test_bulk_approve_allow", context, repo)


def test_aggregate_cannot_substitute_authority_inputs(repo, monkeypatch):
    member = git(repo, "rev-parse", "HEAD")
    catalog = repo / "permission_catalog.py"
    catalog.write_text(catalog.read_text() + '\nACTOR_CODES = frozenset({"canonical.claim"})\n')
    tested = commit(repo, "merge group widens assignment")
    monkeypatch.setattr(gate, "discover", lambda *args, **kwargs: {"ledger_after": {}})
    declaration = mcp_entry("canonical_claim", "canonical.claim", admin_configurable=False,
                            non_delegable_reason="Existing classic token only",
                            existing_authority={"kind": "legacy_tool_grant", "policy_action": None})
    _, findings, _ = gate.check(repo, member, member, body(declaration), repo / "reports",
                               tested_sha=tested)
    assert len(findings) == 1 and findings[0].endswith("revision: permission_catalog.py")


def test_new_legacy_code_requires_every_frozen_tool_pair(ctx):
    context, root = ctx
    tool, code = "procurement_store", "procurement.view"
    disc = mcp_disc(tool, code)
    after = disc["after"]
    after["MCP_CODES"].clear()
    after["configurable"]["MCP_CODES"].discard(code)
    other = "procurement_hub"
    record = disc["ledger_after"][tool]
    disc["ledger_before"][other] = disc["ledger_after"][other] = record
    for snapshot in (disc["before"], after):
        snapshot["registry_bindings"][other] = snapshot["registry_bindings"][tool]
    after["grants"][other] = after["grants"][tool]
    after["tool_codes"][other] = after["tool_codes"][tool]
    declaration = mcp_entry(tool, code, admin_configurable=False,
                            non_delegable_reason="Existing path-bound classic token access",
                            existing_authority={"kind": "legacy_tool_grant", "policy_action": None})
    findings, _ = assess(disc, context, root, declaration)
    assert findings == ["missing applicable MCP authority: procurement_hub (procurement.view, legacy_tool_grant)"]
    other_declaration = {**declaration, "action": other, "mcp_tool": other}
    assert assess(disc, context, root, declaration, other_declaration)[0] == []


def test_read_field_code_requires_list_detail_and_update_receipt(ctx, lifecycle_fields):
    context, root = ctx
    disc, update = lifecycle_fields
    after = disc["after"]
    field = "item.lifecycle.unit_cost"
    code = "item.lifecycle.cost.view"
    tool = update["action"]
    after["catalog"][code] = {}
    after["configurable"]["MCP_CODES"].add(code)
    after["ACTOR_CODES"].add(code)
    after["DEPENDENCIES"][code] = [update["permission"]]
    after["FIELD_GRANTS"][field].update(read=code, managed_actor_read=code)
    after["_PRICE_READ_CODES"] = {"unit_cost": code}
    disc["new_perms"].add(code)
    update["field_conditions"].append({
        **update["field_conditions"][0], "operation": "read", "permission": code,
    })
    assert gate._field_matches(update, update["field_conditions"][-1], disc)
    findings, _ = assess(disc, context, root, update)
    assert findings == [
        f"missing applicable field condition: {name} {field} read ({code})"
        for name in ("item_lifecycle_detail", "item_lifecycle_list")
    ]
    # Even without a new permission key or a body, a changed shared guard
    # activates every registered field mapping for re-review.
    disc["new_perms"].clear()
    disc["before"]["catalog"] = after["catalog"].copy()
    disc["changed_paths"] = [gate.AUTH_PARSER]
    required, _, _ = gate._required_mappings(disc)
    assert (tool, field, "read", code) in required
    assert ("item_lifecycle_list", field, "read", code) in required


@pytest.mark.parametrize("substitute", ["handler", "service"])
def test_field_route_cannot_substitute_registry_handler_or_service(repo, lifecycle_fields, substitute):
    disc, declaration = lifecycle_fields
    tool = declaration["action"]
    method, path = gate.FIELD_PATHS[tool]
    registry = repo / gate.REGISTRY
    registry.parent.mkdir(parents=True)
    source = f"""
from mcp_server.protocol.tools import item_lifecycle

REGISTRY = (
    ToolRegistration(tool=Tool(name={tool!r}), handler=item_lifecycle.{tool}_impl,
                     access=AccessContract({method!r}, {path!r}, "handler", "source")),
)
"""
    registry.write_text(source)
    member = commit(repo, "reviewed handler binding")
    after = disc["after"]
    _, after["field_routes"], _ = gate._registry_bindings(repo, member, require_grants=False)
    assert gate._field_matches(declaration, declaration["field_conditions"][0], disc)
    if substitute == "handler":
        # Change the real registration while leaving the truthful-looking ledger untouched.
        registry.write_text(source.replace(f"item_lifecycle.{tool}_impl", "item_lifecycle.item_lifecycle_create_impl"))
        changed = commit(repo, "substituted handler")
        _, after["field_routes"], _ = gate._registry_bindings(repo, changed, require_grants=False)
    else:
        service = repo / gate.FIELD_SERVICE
        service.parent.mkdir(parents=True)
        service.write_text("def update_item(*args):\n    return {'applied': True}\n")
        changed = commit(repo, "substituted field service")
        after["runtime_blobs"][gate.FIELD_SERVICE] = gate._blob(repo, changed, gate.FIELD_SERVICE)
    assert not gate._field_matches(declaration, declaration["field_conditions"][0], disc)


@pytest.mark.parametrize("fixture", ["conftest.py", "tests/conftest.py", "tests/support/factory.py",
                                     "scripts/testing_support.py", "static/test_support.json"])
def test_aggregate_cannot_substitute_shared_fixtures(repo, fixture):
    member = git(repo, "rev-parse", "HEAD")
    helper = repo / fixture
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.write_text("def substitute(): return True\n")
    tested = commit(repo, "substitute shared test dependency")
    declaration = mcp_entry("canonical_claim", "canonical.claim", admin_configurable=False,
                            non_delegable_reason="Existing classic token only",
                            existing_authority={"kind": "legacy_tool_grant", "policy_action": None})
    assert git(repo, "rev-parse", f"{member}:tests/test_store.py") == git(
        repo, "rev-parse", f"{tested}:tests/test_store.py")
    _, findings, _ = gate.check(repo, member, member, body(declaration), repo / "reports", tested_sha=tested)
    assert len(findings) == 1 and findings[0].endswith(f"revision: {fixture}")


def test_existing_code_reopens_coverage_after_shared_authority_changes(ctx, authority):
    context, root = ctx
    disc, declaration = authority
    disc["new_perms"].clear()
    disc["before"] = disc["after"].copy()
    assert gate.assess("", disc, context, root)[0] == []
    disc["changed_paths"].append(gate.AUTH_PARSER)
    assert gate.assess("", disc, context, root)[0] == [
        f'missing applicable MCP authority: {declaration["action"]} '
        f'({declaration["permission"]}, {declaration["existing_authority"]["kind"]})'
    ]
    disc["after"]["runtime_blobs"][gate.AUTH_PARSER] = "unreviewed parser"
    assert any("does not match frozen authority" in finding
               for finding in assess(disc, context, root, declaration)[0])
