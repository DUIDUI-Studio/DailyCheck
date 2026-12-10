"""Post-observe status/finalize live readback contracts for protected releases.

Gen57/#85 settlement evidence is attempt-scoped and does not substitute for a
later PR #88 attempt. Production still needs the candidate-standby promoted
observe binding before switch, or status/finalize never reach a verified row.
"""
from __future__ import annotations

from pathlib import Path

from scripts.prod_agent import relay_pipeline as port
from scripts.prod_agent import relay_vps


def test_status_and_finalize_phases_require_live_green_corroboration():
    source = Path(relay_vps.__file__).read_text()
    # status() after verified/armed/settlement_pending/settled
    assert 'phase in {"verified", "armed", "settlement_pending", "settled"}' in source
    assert 'self.runtime("green") == row["observed"]' in source
    assert "green readback could not corroborate observation" in source
    # action() arm/settle/confirm also re-read green against the same observation
    assert 'require(self.runtime("green") == row["observed"], "green readback changed")' in source


def test_candidate_standby_before_switch_is_promoted_not_preview():
    """Without this binding, promote→observe→switch fails before verified."""
    binding = port._runtime_observation_stage(
        "candidate-standby",
        {"source_db": "/var/lib/dailycheck/db", "green_db": "/var/lib/dailycheck/green-db"},
        996, 993)
    assert binding["isolated"] is False
    assert binding["dry_run"] == "false"
    assert str(binding["database"]) == "/var/lib/dailycheck/db"
    assert binding["app_uid"] == 996


def test_gen57_attempt_receipt_is_not_reusable_as_other_attempt_identity():
    """Attempt id and generation gate ownership; other PRs need their own row."""
    source = Path(relay_vps.__file__).read_text()
    assert 'lock["attempt_id"] == self.expected["attempt"]' in source
    assert 'row["target"] != self.expected' in source
    assert 'state["generation"] == self.expected["generation"]' in source
