"""Machine risk classification for ordinary release observation floors."""
from __future__ import annotations

from scripts.prod_agent.release_risk import MINIMUM_HIGH, MINIMUM_LOW, classify_diff


def test_docs_and_static_are_low_risk():
    decision = classify_diff(["docs/DEV_ENV.md", "static/style.css", "templates/items.html"])
    assert decision.low_risk
    assert decision.minimum_observation_seconds == MINIMUM_LOW


def test_agent_framework_helper_is_low_risk():
    decision = classify_diff(["scripts/agent_framework/pr_preflight.py", "tests/test_pr_preflight.py"])
    assert decision.low_risk
    assert decision.minimum_observation_seconds == MINIMUM_LOW


def test_inventory_blueprint_keeps_high_floor():
    decision = classify_diff(["blueprints/items.py"])
    assert not decision.low_risk
    assert decision.minimum_observation_seconds == MINIMUM_HIGH
    assert any("blueprints/items.py" in reason for reason in decision.reasons)


def test_migration_and_permissions_keep_high_floor():
    decision = classify_diff(["migrations/2026_x.py", "permissions.py"])
    assert decision.minimum_observation_seconds == MINIMUM_HIGH


def test_releaser_and_switch_paths_keep_high_floor():
    decision = classify_diff(["scripts/prod_agent/relay_vps.py", "scripts/blue_green/switch.sh"])
    assert decision.minimum_observation_seconds == MINIMUM_HIGH


def test_dependency_manifests_are_high_risk():
    for path in ("requirements.txt", "requirements/prod.txt", "pyproject.toml"):
        decision = classify_diff([path])
        assert decision.minimum_observation_seconds == MINIMUM_HIGH, path


def test_dot_prefix_does_not_become_low_risk_via_lstrip():
    assert classify_diff([".templates/items.html"]).minimum_observation_seconds == MINIMUM_HIGH
    assert classify_diff(["./.github/workflows/ci.yml"]).minimum_observation_seconds == MINIMUM_HIGH


def test_unknown_path_is_fail_closed_high():
    decision = classify_diff(["mystery/tool.bin"])
    assert not decision.low_risk
    assert decision.minimum_observation_seconds == MINIMUM_HIGH
    assert any("unknown path" in reason for reason in decision.reasons)


def test_empty_diff_is_high_risk():
    decision = classify_diff([])
    assert decision.minimum_observation_seconds == MINIMUM_HIGH
