"""Exact post-observation candidate readback for protected status/finalize.

Installed production previously gated `_observed_candidate_manifest` to PR #85 /
generation 57 / attempt d940d12a… only. PR #88 needs the same exact-binding
path without that hard-gate, while gen57 remains compatible and write gates
(owned / settled deployed+receipt) stay unchanged.

This suite stubs `native_pipeline` so tests bind the exact installed
`relay_pipeline.py` bytes without requiring the full production companion set.
"""
from __future__ import annotations

import sys
import types
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

# Stub companion imports required by the installed relay_pipeline module surface.
class _ProtectedPipeline:
    pass


_NATIVE = types.ModuleType("scripts.prod_agent.native_pipeline")
_NATIVE.ProtectedPipeline = _ProtectedPipeline
for _name in (
    "RELEASE_MODES",
    "SHIPMENT_EXPORT_MCP_GID_KEY",
    "SHIPMENT_EXPORT_MCP_KEY",
    "SHIPMENT_EXPORT_MCP_PROFILE",
    "SHIPMENT_EXPORT_MCP_SOURCE",
    "SHIPMENT_EXPORT_PROFILE_KEY",
    "SHIPMENT_EXPORT_PROFILE_SOURCE",
    "SHIPMENT_EXPORT_WEB_PROFILE",
    "ensure_shipment_export_mcp_projection",
    "literal_tree",
    "parse_application_environment",
    "shipment_export_mcp_enabled",
    "shipment_export_mcp_gid",
    "shipment_export_web_gid",
    "verify_literal_release",
    "write_literal_release",
):
    setattr(_NATIVE, _name, object())
sys.modules["scripts.prod_agent.native_pipeline"] = _NATIVE

_PORTS = types.ModuleType("scripts.prod_agent.native_ports")
_PORTS.SystemdObserver = object
_PORTS.protected_path = lambda *a, **k: None
_PORTS.read_protected = lambda *a, **k: b""
sys.modules.setdefault("scripts.prod_agent.native_ports", _PORTS)

from scripts.prod_agent.relay_pipeline import RelayPipeline  # noqa: E402

GEN57_ATTEMPT = "d940d12a5ac3465ebf674e82af41bc3b"
PR88_ATTEMPT = "a1b2c3d4e5f6789012345678abcdef01"
HEAD_A = "dd1e0d48fda09cd85e76e5225f33b9e33727b536"
HEAD_B = "095b8a0d24c3764553fe99ac767a83be097f8101"
TREE_A = "21aa92ead0612eef481be64094d7d2c19ccec264"
TREE_B = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
RECEIPT = "11111111-2222-3333-4444-555555555555"
INSTALLED_PIPELINE = "4a90f0ef55cf69c7981d80d0bf676f3552c73b6ce745d34ae1b53b7f0e804ecb"


def _expected(*, pr=88, generation=58, attempt=PR88_ATTEMPT, head=HEAD_A, tree=TREE_A):
    return {
        "pr": pr,
        "pr_id": 9000 + pr,
        "pr_node": f"PR_kwdo{pr}",
        "head": head,
        "base": HEAD_B,
        "ref": "refs/heads/fix/issue-87-shipment-export-xlsx",
        "tree": tree,
        "attempt": attempt,
        "generation": generation,
        "source": "b" * 64,
    }


def _lock(expected):
    return {
        "attempt_id": expected["attempt"],
        "generation": expected["generation"],
        "pr": expected["pr"],
        "sha": expected["head"],
        "token": "c" * 32,
        "session": "d" * 32,
    }


def _state(expected, *, phase, lock="auto", receipt=RECEIPT, mutate_target=None,
           generation=None, deployed=None, outcome=None):
    target = deepcopy(expected)
    if mutate_target:
        target.update(mutate_target)
    if lock == "auto":
        lock = None if phase == "settled" else _lock(expected)
    row = {
        "phase": phase,
        "target": target,
        "receipt": receipt,
        "previous_deployed": {"pr": 85, "sha": HEAD_B, "generation": 57},
        "previous_last_attempt": None,
    }
    deployed = deployed if deployed is not None else (
        {
            "pr": expected["pr"],
            "sha": expected["head"],
            "generation": expected["generation"],
            "outcome_id": expected["attempt"],
        }
        if phase == "settled"
        else row["previous_deployed"]
    )
    outcome = outcome if outcome is not None else (
        {"result": "success", "public_receipt": receipt}
        if phase == "settled"
        else {}
    )
    return {
        "generation": expected["generation"] if generation is None else generation,
        "lock": lock,
        "deployed": deployed,
        "worker_relay": row,
        "outcomes": {expected["attempt"]: outcome} if outcome else {},
    }


def _pipeline(expected, state):
    owned_calls = []

    def owned(current):
        owned_calls.append(current)
        row, lock = current.get("worker_relay"), current.get("lock")
        if not isinstance(row, dict) or row["target"] != expected:
            raise ValueError("relay fence mismatch")
        if current["generation"] != expected["generation"]:
            raise ValueError("relay fence mismatch")
        if not isinstance(lock, dict):
            raise ValueError("relay fence mismatch")
        if lock.get("attempt_id") != expected["attempt"]:
            raise ValueError("relay fence mismatch")
        if lock.get("generation") != current["generation"]:
            raise ValueError("relay fence mismatch")
        if lock.get("pr") != expected["pr"] or lock.get("sha") != expected["head"]:
            raise ValueError("relay fence mismatch")
        return row, lock

    pipe = object.__new__(RelayPipeline)
    pipe.server = SimpleNamespace(
        expected=expected,
        state=lambda: state,
        owned=owned,
    )
    pipe._owned_calls = owned_calls
    return pipe


def _manifest(expected):
    return {
        "manifest": {
            "group_sha": expected["head"],
            "tree_sha": expected["tree"],
            "subject_pr_number": expected["pr"],
        }
    }


@pytest.mark.parametrize("phase", ["verified", "armed", "settlement_pending", "settled"])
def test_pr88_exact_binding_allows_post_observe_phases(phase):
    expected = _expected()
    state = _state(expected, phase=phase)
    pipe = _pipeline(expected, state)
    assert pipe._observed_candidate_manifest("green") == _manifest(expected)
    if phase == "settled":
        assert pipe._owned_calls == []
    else:
        assert len(pipe._owned_calls) == 1


def test_gen57_attempt_remains_compatible_under_general_binding():
    expected = _expected(pr=85, generation=57, attempt=GEN57_ATTEMPT, head=HEAD_B, tree=TREE_B)
    state = _state(expected, phase="settled")
    pipe = _pipeline(expected, state)
    assert pipe._observed_candidate_manifest("green") == _manifest(expected)


@pytest.mark.parametrize(
    "mutate",
    [
        {"head": HEAD_B},
        {"tree": TREE_B},
        {"attempt": "0" * 32},
        {"pr": 99},
    ],
)
def test_rejects_wrong_target_head_tree_attempt_or_pr(mutate):
    expected = _expected()
    state = _state(expected, phase="verified", mutate_target=mutate)
    pipe = _pipeline(expected, state)
    with pytest.raises(ValueError, match="post-observation target changed"):
        pipe._observed_candidate_manifest("green")


def test_rejects_wrong_generation():
    expected = _expected()
    state = _state(expected, phase="armed", generation=expected["generation"] + 1)
    pipe = _pipeline(expected, state)
    with pytest.raises(ValueError, match="post-observation target changed"):
        pipe._observed_candidate_manifest("green")


def test_rejects_wrong_lock_attempt_on_verified():
    expected = _expected()
    bad_lock = _lock(expected)
    bad_lock["attempt_id"] = "f" * 32
    state = _state(expected, phase="verified", lock=bad_lock)
    pipe = _pipeline(expected, state)
    with pytest.raises(ValueError, match="relay fence mismatch"):
        pipe._observed_candidate_manifest("green")


def test_rejects_wrong_settled_receipt():
    expected = _expected()
    state = _state(expected, phase="settled", receipt=RECEIPT)
    state["outcomes"][expected["attempt"]] = {
        "result": "success",
        "public_receipt": "00000000-0000-0000-0000-000000000000",
    }
    pipe = _pipeline(expected, state)
    with pytest.raises(ValueError, match="settled candidate readback changed"):
        pipe._observed_candidate_manifest("green")


def test_rejects_wrong_settled_deployed_head():
    expected = _expected()
    state = _state(
        expected,
        phase="settled",
        deployed={
            "pr": expected["pr"],
            "sha": HEAD_B,
            "generation": expected["generation"],
            "outcome_id": expected["attempt"],
        },
    )
    pipe = _pipeline(expected, state)
    with pytest.raises(ValueError, match="settled candidate readback changed"):
        pipe._observed_candidate_manifest("green")


def test_rejects_wrong_phase_falls_back_to_owner_gate(monkeypatch):
    expected = _expected()
    state = _state(expected, phase="rejected")
    pipe = _pipeline(expected, state)
    called = {}

    def fake_owned(candidate=None):
        called["yes"] = True
        raise ValueError("relay pipeline owner lost")

    monkeypatch.setattr(pipe, "_owned", fake_owned)
    with pytest.raises(ValueError, match="relay pipeline owner lost"):
        pipe._observed_candidate_manifest("green")
    assert called["yes"] is True


def test_non_green_role_keeps_owner_write_gate(monkeypatch):
    expected = _expected()
    state = _state(expected, phase="verified")
    pipe = _pipeline(expected, state)
    called = {}

    def fake_owned(candidate=None):
        called["yes"] = True
        return _manifest(expected)

    monkeypatch.setattr(pipe, "_owned", fake_owned)
    assert pipe._observed_candidate_manifest("blue") == _manifest(expected)
    assert called["yes"] is True


def test_hard_gate_removed_and_gen57_note_retained():
    import scripts.prod_agent.relay_pipeline as port

    source = Path(port.__file__).read_text()
    assert 'role != "green"' in source
    assert '("green", 85, 57, "d940d12a5ac3465ebf674e82af41bc3b")' not in source
    assert GEN57_ATTEMPT in source
    # Patch must not silently revert to the installed hard-gate bytes.
    import hashlib

    digest = hashlib.sha256(Path(port.__file__).read_bytes()).hexdigest()
    assert digest != INSTALLED_PIPELINE
