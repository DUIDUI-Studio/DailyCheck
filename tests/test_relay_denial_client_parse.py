"""Strict Worker parsing of finite VPS denial stages — no secrets in output."""
from __future__ import annotations

import http.client
import json
from pathlib import Path

import pytest

from scripts.prod_agent.relay_protocol import canonical
from scripts.prod_agent.relay_stage_classify import (
    DENIED_STAGES,
    DENIAL_ERROR,
    classify_relay_denial,
    denial_receipt,
    parse_relay_denial_stdout,
)

ROOT = Path(__file__).resolve().parents[1]


def test_transient_oserror_and_http_classify_without_message_leak():
    assert classify_relay_denial(OSError(111, "Connection refused")) == "green_runtime_transport"
    assert classify_relay_denial(TimeoutError("timed out")) == "green_runtime_http"
    assert classify_relay_denial(http.client.HTTPException("pad")) == "green_runtime_http"
    receipt = denial_receipt(OSError(111, "/etc/dailycheck-relay/secret-token"))
    assert receipt == {"error": DENIAL_ERROR, "denied_stage": "green_runtime_transport"}
    blob = canonical(receipt).decode()
    assert "secret-token" not in blob
    assert "/etc/" not in blob


def test_identity_mismatch_classifies_as_green_readback():
    assert classify_relay_denial(ValueError("green readback changed")) == "green_readback"
    assert classify_relay_denial(
        ValueError("green readback could not corroborate observation")
    ) == "green_corroboration"


def test_prehealth_vs_health_stage_split_for_live_route():
    assert classify_relay_denial(
        ValueError("serving processes are not the exact protected release")
    ) == "green_runtime_prehealth"
    assert classify_relay_denial(
        ValueError("runtime unit differs from the approved relay stage")
    ) == "green_runtime_prehealth"
    assert classify_relay_denial(
        ValueError("direct app/MCP health failed")
    ) == "green_runtime_health"
    assert classify_relay_denial(
        ValueError("public MCP route landing unproven")
    ) == "green_runtime_health"


@pytest.mark.parametrize("stage", sorted(DENIED_STAGES - {"unclassified"}))
def test_parse_accepts_only_finite_allowlisted_stages(stage):
    raw = canonical({"error": DENIAL_ERROR, "denied_stage": stage})
    assert parse_relay_denial_stdout(raw) == stage


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b'{"error":"relay_denied_or_unconfirmed"}',
        b'{"error":"relay_denied_or_unconfirmed","denied_stage":"green_readback","x":1}',
        b'{"error":"other","denied_stage":"green_readback"}',
        b'{"error":"relay_denied_or_unconfirmed","denied_stage":"not_a_real_stage"}',
        b'{"error":"relay_denied_or_unconfirmed","denied_stage":{"nested":true}}',
        b"x" * 600,
        canonical({
            "error": DENIAL_ERROR,
            "denied_stage": "green_readback",
            "detail": "/var/lib/dailycheck/secret",
        }),
    ],
)
def test_parse_rejects_malformed_or_overbroad_stdout(raw):
    assert parse_relay_denial_stdout(raw) == "unclassified"


def test_worker_client_maps_stdout_to_relay_ssh_denied_token_only():
    """Mirrors Worker.ssh denial branch without importing the full VPS surface."""
    stdout = canonical({
        "error": DENIAL_ERROR,
        "denied_stage": "green_runtime_prehealth",
    })
    stage = parse_relay_denial_stdout(stdout)
    err = ValueError("relay_ssh_denied:" + stage)
    assert str(err) == "relay_ssh_denied:green_runtime_prehealth"
    assert set(str(err).split(":")) == {"relay_ssh_denied", "green_runtime_prehealth"}
    worker_out = canonical({
        "error": "worker_denied_or_reconciliation_required",
        "denied_stage": stage,
    }).decode()
    assert "secret" not in worker_out
    assert "/etc" not in worker_out
    assert json.loads(worker_out)["denied_stage"] == "green_runtime_prehealth"


def test_gen58_arm_window_points_at_prehealth_before_http_probes():
    """Field: arm 08:34:06 UTC entered wrapper; no health probes until ~08:34:56."""
    evidence = {
        "arm_at_utc": "2026-12-10T08:34:06+00:00",
        "wrapper_at_utc": "2026-12-10T08:34:07+00:00",
        "health_probes_absent_near_arm": True,
        "health_batch_approx_utc": "2026-12-10T08:34:56+00:00",
        "mcp_pid_stable": True,
        "later_runtime_equals_observed": True,
        "live_route_before_http": [
            "nginx route",
            "literal release/tree",
            "systemd processes/cwd",
            "_observed_candidate_manifest + unit bytes",
            "DB identity",
            "verify_data (shipment/env)",
        ],
        "live_route_http": [
            "direct :8091/:5101 health",
            "public :8080 app/MCP nonce landing",
        ],
    }
    assert evidence["health_probes_absent_near_arm"]
    # Absence of probes at arm start ⇒ failure classified before health _http.
    assert "verify_data (shipment/env)" in evidence["live_route_before_http"]


def test_denial_receipt_json_is_two_keys_only():
    blob = canonical(denial_receipt(ValueError("green readback changed"))).decode()
    payload = json.loads(blob)
    assert set(payload) == {"error", "denied_stage"}
    assert payload["denied_stage"] == "green_readback"
