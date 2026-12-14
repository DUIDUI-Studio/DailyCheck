"""Unit tests for trusted affected-test selection (Issue #65)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.ci import select_affected_tests as sat


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "ci")
    (repo / "blueprints").mkdir()
    (repo / "tests").mkdir()
    (repo / "docs").mkdir()
    (repo / "mcp_server" / "service").mkdir(parents=True)
    (repo / "tests" / "mcp_server" / "test_service").mkdir(parents=True)
    (repo / "bot").mkdir()
    (repo / "tests" / "bot").mkdir(parents=True)
    (repo / "blueprints" / "items.py").write_text("X = 1\n")
    (repo / "blueprints" / "core.py").write_text("X = 1\n")
    (repo / "tests" / "test_items_route.py").write_text("def test_ok():\n    assert True\n")
    (repo / "tests" / "test_forecast_pure.py").write_text("def test_ok():\n    assert True\n")
    (repo / "mcp_server" / "service" / "canonical.py").write_text("X = 1\n")
    (repo / "tests" / "mcp_server" / "test_service" / "test_canonical.py").write_text(
        "def test_ok():\n    assert True\n"
    )
    (repo / "bot" / "agent.py").write_text("X = 1\n")
    (repo / "tests" / "bot" / "test_agent.py").write_text("def test_ok():\n    assert True\n")
    (repo / "docs" / "guide.md").write_text("# guide\n")
    (repo / "app.py").write_text("app = None\n")
    (repo / "config.py").write_text("CFG = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_single_blueprint_selects_module_tests(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "blueprints" / "items.py").write_text("X = 2\n")
    head = _commit(repo, "items")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "ok"
    assert selection["suite_mode"] == "affected"
    assert "tests/test_items_route.py" in selection["selected_paths"]
    assert "tests/test_forecast_pure.py" not in selection["selected_paths"]
    assert sat.pytest_argv(selection) == selection["selected_paths"]


@pytest.mark.parametrize("has_contract", [True, False])
def test_release_request_workflow_requires_its_exact_contract(tmp_path, has_contract):
    repo = _init_repo(tmp_path)
    contract = "tests/test_dailycheck_release_request_workflow.py"
    if has_contract:
        for related in sat.LIGHTWEIGHT_RELEASE_TESTS:
            (repo / related).write_text("def test_integration_contract(): pass\n")
        (repo / contract).write_text("def test_request_contract(): pass\n")
        _commit(repo, "add release request contract")
    base = _git(repo, "rev-parse", "HEAD")

    workflow = ".github/workflows/dailycheck-release-request.yml"
    (repo / workflow).parent.mkdir(parents=True)
    (repo / workflow).write_text("name: Release request fixture\n")
    head = _commit(repo, "add release request workflow")
    selection = sat.select(repo, base, head)
    assert selection["changed_paths"] == [workflow]
    if has_contract:
        assert selection["status"] == "ok"
        assert selection["suite_mode"] == "affected"
        assert set(selection["selected_paths"]) == {contract, *sat.LIGHTWEIGHT_RELEASE_TESTS}
    else:
        assert selection["status"] == "unmapped"
        assert selection["unmapped_paths"] == [workflow]

    assert sat.map_path(repo, ".github/workflows/dailycheck-release-request-copy.yml") == (None, None)


def test_cross_module_union(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "blueprints" / "items.py").write_text("X = 3\n")
    (repo / "mcp_server" / "service" / "canonical.py").write_text("X = 3\n")
    head = _commit(repo, "cross")
    selection = sat.select(repo, base, head)
    assert selection["suite_mode"] == "affected"
    paths = selection["selected_paths"]
    assert "tests/test_items_route.py" in paths
    assert "tests/mcp_server/test_service/test_canonical.py" in paths


def test_shared_config_is_explicit_full_not_silent(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "config.py").write_text("CFG = 2\n")
    head = _commit(repo, "config")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "ok"
    assert selection["suite_mode"] == "explicit_full"
    assert selection["selected_paths"] == ["tests/"]
    assert any(r.startswith("shared:config.py") for r in selection["reasons"])


def test_docs_only_skips_pytest(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "docs" / "guide.md").write_text("# updated\n")
    head = _commit(repo, "docs")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "ok"
    assert selection["suite_mode"] == "docs_only"
    assert selection["selected_paths"] == []
    assert sat.pytest_argv(selection) is None


def test_empty_diff_distinct_from_no_range(tmp_path):
    repo = _init_repo(tmp_path)
    tip = _git(repo, "rev-parse", "HEAD")
    empty = sat.select(repo, tip, tip)
    assert empty["status"] == "empty_diff"
    assert empty["suite_mode"] == "docs_only"
    missing = sat.select(repo, "0" * 40, tip)
    assert missing["status"] == "no_trusted_range"
    assert missing["suite_mode"] is None


def test_unmapped_path_hard_fails(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "mystery_module.py").write_text("X = 1\n")
    head = _commit(repo, "mystery")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "unmapped"
    assert selection["suite_mode"] is None
    assert "mystery_module.py" in selection["unmapped_paths"]
    with pytest.raises(ValueError):
        sat.pytest_argv(selection)


def test_unmapped_blueprint_without_tests_hard_fails(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "blueprints" / "core.py").write_text("X = 2\n")
    head = _commit(repo, "core")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "unmapped"
    assert "blueprints/core.py" in selection["unmapped_paths"]


def test_gitignore_is_process_docs_only(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / ".gitignore").write_text("*.pyc\n")
    _git(repo, "add", ".")
    base = _commit(repo, "ignore-base")
    (repo / ".gitignore").write_text("*.pyc\n.private/\n")
    head = _commit(repo, "ignore")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "ok"
    assert selection["suite_mode"] == "docs_only"
    assert selection["selected_paths"] == []
    assert any(r.startswith("process:.gitignore") for r in selection["reasons"])
    assert sat.pytest_argv(selection) is None


def test_pr_template_selects_its_two_contract_tests(tmp_path):
    repo = _init_repo(tmp_path)
    template = repo / ".github/PULL_REQUEST_TEMPLATE.md"
    template.parent.mkdir()
    paths = ["tests/test_mcp_impact_gate.py", "tests/test_pr_template_gate.py"]
    for path in paths:
        (repo / path).touch()
    base = _commit(repo, "Add template contract tests")
    template.write_text("# Updated PR template\n")
    head = _commit(repo, "Update PR template")
    selection = sat.select(repo, base, head)
    assert selection["suite_mode"] == "affected"
    assert sat.pytest_argv(selection) == paths


def test_deploy_systemd_without_tests_hard_fails(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "deploy" / "systemd").mkdir(parents=True)
    (repo / "deploy" / "systemd" / "dailycheck-app.service").write_text("[Service]\nExecStart=/bin/true\n")
    _git(repo, "add", ".")
    base = _commit(repo, "unit-base")
    (repo / "deploy" / "systemd" / "dailycheck-app.service").write_text(
        "[Service]\nExecStart=/opt/dailycheck/.venv/bin/python -m flask\n"
    )
    head = _commit(repo, "unit")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "unmapped"
    assert "deploy/systemd/dailycheck-app.service" in selection["unmapped_paths"]


def test_deploy_systemd_maps_stem_contract_test(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "deploy" / "systemd").mkdir(parents=True)
    (repo / "deploy" / "systemd" / "dailycheck-app.service").write_text("[Service]\nExecStart=/bin/true\n")
    (repo / "tests" / "test_dailycheck_app_service.py").write_text("def test_ok():\n    assert True\n")
    _git(repo, "add", ".")
    base = _commit(repo, "unit-base")
    (repo / "deploy" / "systemd" / "dailycheck-app.service").write_text(
        "[Service]\nExecStart=/opt/dailycheck/.venv/bin/python -m flask\n"
    )
    head = _commit(repo, "unit")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "ok"
    assert selection["suite_mode"] == "affected"
    assert "tests/test_dailycheck_app_service.py" in selection["selected_paths"]


def test_mjs_acceptance_script_requires_stem_tests(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "rd_center_carl_browser_verify.mjs").write_text("console.log(1)\n")
    _git(repo, "add", ".")
    base = _commit(repo, "mjs-base")
    (repo / "scripts" / "rd_center_carl_browser_verify.mjs").write_text("console.log(2)\n")
    head = _commit(repo, "mjs")
    missing = sat.select(repo, base, head)
    assert missing["status"] == "unmapped"
    assert "scripts/rd_center_carl_browser_verify.mjs" in missing["unmapped_paths"]
    (repo / "tests" / "test_rd_center_carl_browser_verify.py").write_text("def test_ok():\n    assert True\n")
    head2 = _commit(repo, "mjs-test")
    mapped = sat.select(repo, base, head2)
    assert mapped["status"] == "ok"
    assert mapped["suite_mode"] == "affected"
    assert "tests/test_rd_center_carl_browser_verify.py" in mapped["selected_paths"]


def test_three_dot_ignores_unrelated_main_files(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "feature")
    (repo / "blueprints" / "items.py").write_text("X = 9\n")
    head = _commit(repo, "feature-items")
    _git(repo, "checkout", "-")
    (repo / "tests" / "test_forecast_pure.py").unlink()
    _commit(repo, "main-deleted-forecast")
    selection = sat.select(repo, base, head)
    assert selection["suite_mode"] == "affected"
    assert "tests/test_items_route.py" in selection["selected_paths"]
    assert "tests/test_forecast_pure.py" not in selection["changed_paths"]


def test_bot_and_test_file_changes(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "bot" / "agent.py").write_text("X = 2\n")
    (repo / "tests" / "bot" / "test_agent.py").write_text("def test_ok():\n    assert 1\n")
    head = _commit(repo, "bot")
    selection = sat.select(repo, base, head)
    assert selection["suite_mode"] == "affected"
    assert "tests/bot/test_agent.py" in selection["selected_paths"]


def test_github_readiness_maps_to_native_contract_tests():
    repo = Path(__file__).resolve().parents[1]
    mapped, reason = sat.map_path(repo, "scripts/prod_agent/github_readiness.py")
    assert mapped is not None
    assert "tests/test_native_queue_contract.py" in mapped
    assert reason and reason.startswith("script:")


@pytest.mark.parametrize(("changed", "expected"), [
    (".github/workflows/ci.yml", "tests/test_ci_hosted_runtime.py"),
    (".github/workflows/dailycheck-release-request.yml", "tests/test_lightweight_release_request.py"),
    ("scripts/ci/select_affected_tests.py", "tests/test_select_affected_tests.py"),
    ("cli.py", "tests/test_master_db_migrate.py"),
    ("db/__init__.py", "tests/test_master_db_migrate.py"),
    ("permissions_manifest.py", "tests/test_route_permission_matrix.py"),
    ("tests/fixtures/mcp-declarations-sha256.json", "tests/test_mcp_registry.py"),
])
def test_control_paths_have_targeted_contracts(changed, expected):
    repo = Path(__file__).resolve().parents[1]
    mapped, reason = sat.map_path(repo, changed)
    assert mapped and expected in mapped and "tests/" not in mapped
    assert reason


def test_root_requirements_txt_is_explicit_full_not_docs(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "requirements.txt").write_text("flask==0\n")
    _git(repo, "add", ".")
    base = _commit(repo, "req-base")
    (repo / "requirements.txt").write_text("flask==1\n")
    head = _commit(repo, "req")
    selection = sat.select(repo, base, head)
    assert selection["status"] == "ok"
    assert selection["suite_mode"] == "explicit_full"
    assert selection["selected_paths"] == ["tests/"]


def test_mcp_tools_json_is_not_docs_only():
    repo = Path(__file__).resolve().parents[1]
    mapped, reason = sat.map_path(repo, "docs/integrations/dailycheck-mcp/tools.json")
    assert mapped is not None and mapped
    assert reason and reason.startswith("mcp_ledger:")
    assert not sat.is_docs_path("docs/integrations/dailycheck-mcp/tools.json")
    assert not sat.is_docs_path("requirements.txt")


@pytest.mark.parametrize("source", ["routing_mode.py", "scripts/check_routing_web_rollback.py"])
def test_routing_module_selects_existing_differently_named_test(tmp_path, source):
    repo = _init_repo(tmp_path)
    target = repo / "tests/test_routing_stockout_http.py"
    target.write_text("def test_routing(): pass\n")
    base = _commit(repo, "routing coverage")
    changed = repo / source
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("VERSION = 11\n")
    head = _commit(repo, "routing change")
    result = sat.select(repo, base, head)
    assert result["status"] == "ok"
    assert result["suite_mode"] == "affected"
    assert result["selected_paths"] == ["tests/test_routing_stockout_http.py"]
    target.unlink()
    assert sat.map_path(repo, source) == (None, None)


def test_mapping_audit_reports_unknown_without_running_code(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "routing_mode.py").write_text("raise RuntimeError('must not import')\n")
    (repo / "other_root.py").write_text("raise RuntimeError('must not import')\n")
    (repo / "tests/test_routing_stockout_http.py").write_text("raise RuntimeError('must not run')\n")
    _commit(repo, "tracked sources")
    audit = sat.audit_mappings(repo)
    assert "routing_mode.py" not in audit["unmapped_paths"]
    assert "other_root.py" in audit["unmapped_paths"]
    assert audit["status"] == "unmapped"
    assert sat.map_path(repo, "scripts/check_routing_unknown.py") == (None, None)


@pytest.mark.parametrize("changed,expected", [
    ("deploy/scripts/dailycheck-release-fixed", "tests/test_lightweight_release_engine.py"),
    ("deploy/scripts/lightweight-release-forge-auth", "tests/test_lightweight_release_forge.py"),
    ("deploy/scripts/lightweight-release-forge-source", "tests/test_lightweight_release_forge.py"),
    ("deploy/scripts/lightweight-release-worker-ingress", "tests/test_lightweight_release_cutover.py"),
    ("scripts/prod_agent/lightweight_release_cutover.py", "tests/test_lightweight_release_cutover.py"),
    ("scripts/prod_agent/lightweight_release_cutover_ingress.py", "tests/test_lightweight_release_cutover.py"),
    ("tests/test_lightweight_release_cutover.py", "tests/test_lightweight_release_cutover.py"),
    ("scripts/prod_agent/lightweight_release_forge.py", "tests/test_lightweight_release_forge.py"),
    ("scripts/prod_agent/lightweight_release_forge_source.py", "tests/test_lightweight_release_forge.py"),
    ("scripts/prod_agent/lightweight_release_handover.py", "tests/test_lightweight_release_handover.py"),
    ("scripts/prod_agent/lightweight_release_handover_baseline.py", "tests/test_lightweight_release_engine.py"),
    ("scripts/prod_agent/lightweight_release_handover_dependencies.py", "tests/test_lightweight_release_handover.py"),
    ("deploy/scripts/lightweight-release-issuer-owner", "tests/test_lightweight_release_issuer.py"),
    ("deploy/scripts/lightweight-release-issuer-vps", "tests/test_lightweight_release_issuer_ports.py"),
    ("scripts/prod_agent/lightweight_release_issuer.py", "tests/test_lightweight_release_issuer_instruction.py"),
    ("scripts/prod_agent/lightweight_release_issuer_ports.py", "tests/test_lightweight_release_bridge.py"),
    ("deploy/scripts/lightweight_release_source-owner", "tests/test_lightweight_release_source.py"),
    ("deploy/scripts/lightweight_release_source-admin", "tests/test_lightweight_release_source_run.py"),
    ("deploy/scripts/lightweight_release_source-manager", "tests/test_lightweight_release_source_run.py"),
    ("deploy/scripts/lightweight_release_source-operator", "tests/test_lightweight_release_source_run.py"),
    ("scripts/prod_agent/lightweight_release_source_operator.py", "tests/test_lightweight_release_bridge.py"),
    ("deploy/scripts/lightweight_release_source-receipt", "tests/test_lightweight_release_source_run.py"),
    ("deploy/scripts/lightweight_release_source-reviewed-vps", "tests/test_lightweight_release_source_run.py"),
    ("deploy/scripts/lightweight_release_source-run", "tests/test_lightweight_release_source_run.py"),
    ("scripts/prod_agent/lightweight_release_source_admin.py", "tests/test_lightweight_release_source_run.py"),
    ("scripts/prod_agent/lightweight_release_source_prepare.py", "tests/test_lightweight_release_source_run.py"),
    ("scripts/prod_agent/lightweight_release_source_run.py", "tests/test_lightweight_release_source_run.py"),
    ("deploy/scripts/lightweight_release_source-vps", "tests/test_lightweight_release_source.py"),
    ("scripts/prod_agent/lightweight_release_source.py", "tests/test_lightweight_release_issuer.py"),
    ("deploy/scripts/lightweight_release_bridge-owner", "tests/test_lightweight_release_bridge.py"),
    ("deploy/scripts/lightweight_release_bridge-vps-port", "tests/test_lightweight_release_bridge.py"),
    ("scripts/prod_agent/lightweight_release_lucy.py", "tests/test_lightweight_release_bridge.py"),
    ("scripts/prod_agent/relay_vps.py", "tests/test_relay_release_data.py"),
    ("scripts/prod_agent/relay_pipeline.py", "tests/test_relay_live_route.py"),
    ("scripts/prod_agent/relay_worker.py", "tests/test_relay_integration.py"),
    ("scripts/prod_agent/relay_v13.py", "tests/test_relay_v13.py"),
    ("scripts/prod_agent/relay_v13_linux.py", "tests/test_relay_v13.py"),
    ("scripts/blue_green/switch.sh", "tests/test_relay_v13_linux_chain.py"),
    ("scripts/blue_green/switch.sh", "tests/test_blue_green_deploy_lock.py"),
    ("scripts/blue_green/verify.sh", "tests/test_relay_v13_linux_chain.py"),
    ("tests/lightweight_release_replay/.gitignore", "tests/test_lightweight_release_replay.py"),
    ("tests/lightweight_release_replay/run.sh", "tests/test_lightweight_release_replay.py"),
    ("tests/lightweight_release_replay/replay.py", "tests/test_lightweight_release_replay.py"),
    ("tests/lightweight_release_replay/ports.py", "tests/test_lightweight_release_replay.py"),
    ("tests/lightweight_release_replay/forge.py", "tests/test_lightweight_release_replay.py"),
])
def test_lightweight_release_controls_select_pytest_collectable_paths(changed, expected):
    repo = Path(__file__).resolve().parents[1]
    selected, reason = sat.map_path(repo, changed)
    assert reason and expected in selected
    assert all(path.endswith(".py") and (repo / path).is_file() for path in selected)
