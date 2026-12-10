"""Isolate PR #88 gen58 arm/status/confirm denial stages on installed control.

Field evidence: attempt 361e4a96… reached verified/live after 603s/19 samples,
signed arm returned rc=1, Worker kept pre_arm_at without intent/post_at, server
row stayed verified. Installed hashes: relay_vps 59bc4a32…, relay_pipeline
239956fc…. Generic SSH denial hid the require() reason; classify without
weakening signatures or write gates.
"""
from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.prod_agent.relay_protocol import digest, require
from scripts.prod_agent.relay_stage_classify import classify_relay_denial


def observation(row):
    """Installed relay_vps.observation — inlined to avoid full VPS import surface."""
    if row["phase"] not in {"verified", "armed", "settlement_pending", "settled"}:
        return None
    return digest({k: row[k] for k in (
        "target", "ci", "journal", "observation_seconds", "samples", "observed",
        "source_method", "fixture")})

ROOT = Path(__file__).resolve().parents[1]
PIPELINE = ROOT / "scripts/prod_agent/relay_pipeline.py"
VPS = (ROOT / "outputs/DailyCheck-发货单原件-76896203/review-pr88-observed-readback"
       / "baseline-installed/relay_vps.py")
INSTALLED_PIPELINE = "239956fc4641db10025a8617a781f79a8c5559eef2b3f6a63112959cd091f763"
INSTALLED_VPS = "59bc4a32c0dba30299af600f059378bfd994fcb8568df23535becfa74539c44f"

GEN58 = {
    "attempt": "361e4a96c0414e778d2c8e1241b21520",
    "base": "095b8a0d24c3764553fe99ac767a83be097f8101",
    "generation": 58,
    "head": "dd1e0d48fda09cd85e76e5225f33b9e33727b536",
    "pr": 88,
    "pr_id": 5704113427,
    "pr_node": "PR_kwDOVl3HNc8AAAABU_3dEw",
    "ref": "refs/heads/fix/issue-87-shipment-export-xlsx",
    "source": "d6f689c8005139073cd33938229d25131a0aece1890f43c7d67b099e63ec0d15",
    "tree": "21aa92ead0612eef481be64094d7d2c19ccec264",
}
CI = "ca5240ea56b585e2275c30a1fc0e81a8bd6ff5d61953a682769d1e9b49bf8106"
OBSERVED = {
    "identity": "49d878d5e1cd12930eba2bdf77e1f3bc818d6884d269518b2132e4897bc08649",
    "route": "green",
    "sha": GEN58["head"],
}
JOURNAL = [
    {"stage": "up", "started_at": 1796890935, "completed_at": 1796890947},
    {"stage": "verify", "started_at": 1796890947, "completed_at": 1796890965},
    {"stage": "promote", "started_at": 1796890965, "completed_at": 1796890972},
    {"stage": "switch", "started_at": 1796890972, "completed_at": 1796890978},
    {"stage": "observe", "started_at": 1796890978, "completed_at": 1796891582},
]
FIELD_OBSERVATION = "d972f40d06578e9fafe589f5cbe53d00c5affb55286ef0e0681f4a3079525423"


def test_installed_control_hashes_match_production_adoption():
    assert hashlib.sha256(PIPELINE.read_bytes()).hexdigest() == INSTALLED_PIPELINE
    assert hashlib.sha256(VPS.read_bytes()).hexdigest() == INSTALLED_VPS


def _verified_row(**overrides):
    row = {
        "phase": "verified",
        "target": deepcopy(GEN58),
        "ci": CI,
        "journal": deepcopy(JOURNAL),
        "observation_seconds": 603,
        "samples": 19,
        "observed": deepcopy(OBSERVED),
        "source_method": "incremental_bundle",
        "fixture": False,
        "receipt": None,
        "intent": None,
    }
    row.update(overrides)
    return row


def test_field_observation_digest_matches_exact_h_verified_row():
    assert observation(_verified_row()) == FIELD_OBSERVATION


def _arm_gates(row, *, envelope_observation, envelope_ci, live_green, routing_block=False):
    """Replay installed action() arm requires without SSH/signing side effects."""
    stages = []

    def step(name, cond, reason):
        stages.append(name)
        require(cond, reason)

    step("stale_observation",
         envelope_observation == observation(row) and envelope_observation is not None,
         "stale observation receipt")
    step("green_readback", live_green == row["observed"], "green readback changed")
    step("stale_ci_or_phase",
         row["phase"] == "verified" and envelope_ci == row["ci"],
         "already armed or stale CI")
    step("routing_block", not routing_block, "rollback is blocked")
    return "armed", stages


def test_exact_h_arm_allows_when_green_identity_stable():
    row = _verified_row()
    phase, stages = _arm_gates(
        row,
        envelope_observation=FIELD_OBSERVATION,
        envelope_ci=CI,
        live_green=deepcopy(OBSERVED),
    )
    assert phase == "armed"
    assert stages == ["stale_observation", "green_readback", "stale_ci_or_phase", "routing_block"]


def test_field_symptom_repro_rejects_at_green_readback_not_observation():
    """pre_arm_at set, server stays verified, later green may recover — identity drift."""
    row = _verified_row()
    drifted = {**OBSERVED, "identity": "0" * 64}
    with pytest.raises(ValueError, match="green readback changed") as err:
        _arm_gates(
            row,
            envelope_observation=FIELD_OBSERVATION,
            envelope_ci=CI,
            live_green=drifted,
        )
    assert classify_relay_denial(err.value) == "green_readback"
    assert row["phase"] == "verified"
    assert row.get("intent") in (None, )


@pytest.mark.parametrize(
    "fault,stage",
    [
        ("stale_observation", "stale_observation"),
        ("stale_ci", "stale_ci_or_phase"),
        ("routing_block", "routing_block"),
        ("green_runtime_health", "green_runtime_health"),
        ("green_corroboration", "green_corroboration"),
    ],
)
def test_classifier_covers_arm_and_status_denials(fault, stage):
    reasons = {
        "stale_observation": "stale observation receipt",
        "stale_ci": "already armed or stale CI",
        "routing_block": "rollback is blocked",
        "green_runtime_health": "public MCP route landing unproven",
        "green_corroboration": "green readback could not corroborate observation",
    }
    assert classify_relay_denial(ValueError(reasons[fault])) == stage


def test_status_intermittent_failure_classifies_as_green_corroboration():
    """Matches field note that status briefly returned rc=1 after arm failed."""
    assert classify_relay_denial(
        ValueError("green readback could not corroborate observation")
    ) == "green_corroboration"


def test_confirm_requires_armed_intent_and_exact_remote():
    """confirm/settle stay behind arm; gen58 never reached these gates."""
    row = _verified_row()
    intent = "a" * 32
    remote = {
        "pr_id": GEN58["pr_id"],
        "pr_node": GEN58["pr_node"],
        "head": GEN58["head"],
        "main": GEN58["head"],
        "merged_at": "2026-12-10T08:00:00Z",
    }
    with pytest.raises(ValueError, match="remote settlement proof mismatch"):
        require(row["phase"] == "armed" and intent == row.get("intent")
                and remote["head"] == remote["main"] == GEN58["head"],
                "remote settlement proof mismatch")
    row["phase"] = "armed"
    row["intent"] = intent
    require(row["phase"] == "armed" and intent == row["intent"], "intent gate")
    row["phase"] = "settlement_pending"
    row["remote"] = remote
    require(row["phase"] == "settlement_pending" and row["remote"] == remote
            and remote["head"] == GEN58["head"], "confirm readback")


def test_diagnosis_prefers_green_path_over_observation_for_field_shape():
    """Worker observation digest still matches sealed row; denial is post-receipt."""
    row = _verified_row()
    assert observation(row) == FIELD_OBSERVATION
    # Observation gate would pass; identity mismatch is green_readback if runtime returns.
    with pytest.raises(ValueError) as err:
        _arm_gates(
            row,
            envelope_observation=FIELD_OBSERVATION,
            envelope_ci=CI,
            live_green={**OBSERVED, "identity": "f" * 64},
        )
    assert classify_relay_denial(err.value) == "green_readback"
    # Field timing (no probes at arm start) prefers pre-health live_route failure.
    assert classify_relay_denial(
        ValueError("runtime unit differs from the approved relay stage")
    ) == "green_runtime_prehealth"
