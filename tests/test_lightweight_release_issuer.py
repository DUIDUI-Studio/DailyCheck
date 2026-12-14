"""Synthetic issuer replay. All external ports are process-local fakes."""

import hashlib
import json
import subprocess
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from io import BytesIO

import pytest

from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent.relay_protocol import canonical, digest

ATTEMPT = "a" * 32
TICKET = "W2-000000-11111111"
OWNER = "synthetic-release-owner"
STEP = "synthetic-step"
CHECKPOINT = "P-" + "b" * 32
HUMAN_CHECKPOINT = "P-" + "c" * 32
ESCALATION = "E-" + "d" * 32
ARTIFACT = "A-" + "e" * 32
REF = "codex:synthetic-thread:synthetic-turn:synthetic-item"
NOW = 1_800_000_000
WORKFLOW_ID = 70
WORKFLOW_BLOB = "f" * 40
ACTOR = 13
RUN_ID = 73


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


class Fixture:
    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path.resolve()
        self.permits, self.bindings, self.journal, admissions = [
            self.root / name for name in ("permits", "bindings", "journal", "admissions")
        ]
        for directory in (self.permits, self.bindings, self.journal, admissions):
            directory.mkdir(mode=0o700)
        self.target = {
            "pr": 12, "head": "1" * 40, "base": "2" * 40, "ref": "refs/heads/fix/synthetic",
            "attempt": ATTEMPT, "source": "3" * 64, "generation": 6, "pr_id": 14, "pr_node": "PR_synthetic",
            "tree": "4" * 40,
        }
        answer = b"Synthetic fixture answer"
        sha = hashlib.sha256(answer).hexdigest()
        self.decision = {
            "version": 1, "ticket": TICKET, "approval": ARTIFACT, "target": self.target,
            "actor_id": ACTOR, "ci_run": 31, "ci_attempt": 2, "approved_body_sha256": "5" * 64,
            "runtime_base": "6" * 40, "issued_at": NOW - 10, "expires_at": NOW + 100,
            "repository_id": release.REPOSITORY_ID, "scope": issuer.SCOPE, "status": "approved", "paused": False,
            "owner": OWNER, "step_id": STEP, "goal_version": 2, "decision_ref": REF, "answer_sha256": sha,
        }
        self.wait = {
            "run_id": f"dailycheck-release:{ATTEMPT}", "candidate": self.target["head"],
            "wait_revision": 7, "fallback_at_utc": utc(NOW + 200), "outcome": None,
            "evidence": None, "recorded_at_utc": None,
        }
        self.binding = lucy.ResultWaitBinding(TICKET, OWNER, STEP, 2, CHECKPOINT, 7, self.wait["fallback_at_utc"])
        self.phonebook = {
            "ticket": {"ticket_id": TICKET, "assignee": OWNER, "current_step_id": STEP, "revision": 7,
                       "goal_version": 2, "state": "in_progress", "drive": "at",
                       "drive_at_utc": self.wait["fallback_at_utc"]},
            "checkpoints": [{"ticket_id": TICKET, "by_role": OWNER, "step_id": STEP, "then_mode": "at",
                             "checkpoint_id": CHECKPOINT}],
        }
        self.resume = {"ticket_id": TICKET, "assignee": OWNER, "step_id": STEP, "drive": "at",
                       "revision": 7, "result_wait": self.wait}
        self.events = [
            ("checkpoint", {"drive": "human", "checkpoint_id": HUMAN_CHECKPOINT, "escalation_id": ESCALATION}),
            ("ticket record-reply", {"ticket_id": TICKET, "checkpoint_id": HUMAN_CHECKPOINT, "escalation_id": ESCALATION,
                                     "answer_artifact": ARTIFACT, "decision_ref": REF, "keep_waiting": False}),
            ("checkpoint", {"drive": "at", "checkpoint_id": CHECKPOINT, "revision": 7,
                            "result_wait": deepcopy(self.wait)}),
        ]
        state = self.root / "synthetic-state"
        self.work = lucy.WorkV2(executable=self.root / "synthetic-work-v2", state=state)
        blob = state / "store" / "sha256" / sha[:2] / sha
        blob.parent.mkdir(parents=True)
        blob.write_bytes(answer)
        blob.chmod(0o444)
        self.artifact = {"artifact_id": ARTIFACT, "ticket_id": TICKET, "kind": "answer",
                         "sha256": sha, "path": str(blob)}
        monkeypatch.setattr(lucy.subprocess, "run", self.work_cli)
        self.now = NOW
        self.approval_calls = 0
        self.approval_updates = {}
        self.vps_decision = deepcopy(self.decision)
        self.vps_binding = asdict(self.binding)
        self.admission = issuer.VpsAdmission(admissions, self.vps_source, clock=lambda: self.now, anchor=self.root)
        self.facts = {
            "repository_id": release.REPOSITORY_ID, "repository": release.REPO, "default_branch": "main",
            "workflow_id": WORKFLOW_ID, "workflow_blob": WORKFLOW_BLOB, "actor_id": ACTOR,
            "pr_id": self.target["pr_id"], "pr_node": self.target["pr_node"], "ref": self.target["ref"],
            "head": self.target["head"], "base": self.target["base"], "tree": self.target["tree"],
            "ci_run": 31, "ci_attempt": 2, "body_sha256": "5" * 64,
        }
        self.run = {
            "id": RUN_ID, "workflow_id": WORKFLOW_ID, "path": release.WORKFLOW + "@refs/heads/main",
            "head_branch": "main", "head_sha": self.target["base"], "event": "workflow_dispatch", "run_attempt": 1,
            "repository": {"id": release.REPOSITORY_ID}, "head_repository": {"id": release.REPOSITORY_ID},
            "actor": {"id": ACTOR}, "triggering_actor": {"id": ACTOR}, "created_at": utc(NOW),
            "display_title": release.TITLE + ATTEMPT, "status": "queued",
        }
        self.rows = []
        self.workflow = {"sha": WORKFLOW_BLOB, "type": "file", "path": release.WORKFLOW}
        self.dispatches = []
        self.drop_dispatch = False
        self.calls = []
        self.ack = {"status_code": 204}
        self.owner = issuer.Issuer(
            owner=OWNER, directories=(self.permits, self.bindings, self.journal),
            source=self.source, work_v2=self.work, vps=self.vps,
            github=issuer.GitHubRequest(self.github, WORKFLOW_ID, WORKFLOW_BLOB, ACTOR),
            clock=lambda: self.now, anchor=self.root,
        )

    def work_cli(self, argv, **kwargs):
        assert argv[:3] == [str(self.work.executable), "--state", str(self.work.state)]
        assert kwargs == {"capture_output": True, "timeout": 15, "check": False}
        args = argv[3:]
        if args[:2] == ["ticket", "show"] and args[2] != TICKET:
            return subprocess.CompletedProcess(argv, 1, b"")
        if args == ["ticket", "show", TICKET, "--events", "--checkpoints"]:
            events = [
                {"event_seq": i, "command": command, "ticket_id": TICKET, "actor": OWNER,
                 "at_utc": utc(NOW - 20), "payload_json": json.dumps(payload)}
                for i, (command, payload) in enumerate(self.events, 1)
            ]
            data = {**self.phonebook, "events": events}
        elif args == ["resume", TICKET]:
            data = self.resume
        else:
            assert args == ["artifact", "show", ARTIFACT]
            data = self.artifact
        return subprocess.CompletedProcess(argv, 0, canonical({"ok": True, "data": data}))

    def source(self, mode, body):
        assert mode == "approval" and body == {"request_id": ATTEMPT}
        self.approval_calls += 1
        self.decision.update(self.approval_updates.get(self.approval_calls, {}))
        return deepcopy(self.decision)

    def vps_source(self, mode, body):
        assert mode == "admission" and body == {"request_id": ATTEMPT}
        return deepcopy({"approval": self.vps_decision, "binding": self.vps_binding})

    def vps(self, mode, body):
        assert body == {"request_id": ATTEMPT}
        self.calls.append(mode)
        return {"stage": self.admission.stage, "verify": self.admission.verify}[mode](body["request_id"])

    def github(self, mode, body):
        self.calls.append(mode)
        path = f"{release.API}/actions/workflows/{WORKFLOW_ID}"
        if mode == "preflight":
            assert body == {"pr": self.target["pr"], "head": self.target["head"],
                            "base": self.target["base"], "workflow_id": WORKFLOW_ID, "request_id": ATTEMPT}
            return deepcopy(self.facts)
        if mode == "list":
            assert body == {"request_id": ATTEMPT, "path": f"{path}/runs", "params": {
                "branch": "main", "event": "workflow_dispatch", "created": f">={utc(NOW - 10)}",
            }}
            return {"workflow_runs": deepcopy(self.rows)}
        if mode == "read":
            if body == {"request_id": ATTEMPT, "path": f"{release.API}/actions/runs/{RUN_ID}"}:
                return deepcopy(self.run)
            assert body == {"request_id": ATTEMPT,
                            "path": f"{release.API}/contents/{release.WORKFLOW}?ref={self.target['base']}"}
            return deepcopy(self.workflow)
        assert mode == "dispatch"
        assert body == {"method": "POST", "path": f"{path}/dispatches",
                        "body": {"ref": "main", "inputs": {"request_id": ATTEMPT}}}
        intent = json.loads((self.journal / f"{ATTEMPT}.json").read_bytes())
        assert intent["state"] == "intent"
        self.dispatches.append(body)
        if self.drop_dispatch:
            raise subprocess.TimeoutExpired("synthetic dispatch", 1)
        return deepcopy(self.ack)

    def discover(self):
        self.rows = [{"id": RUN_ID, "display_title": self.run["display_title"]}]


@pytest.fixture
def demo(tmp_path, monkeypatch):
    return Fixture(tmp_path, monkeypatch)


def test_issue_writes_bridge_compatible_permit_binding_and_independent_admission(demo):
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_accepted"}
    permit = release.read_permit(demo.permits, ATTEMPT, fixture_root=demo.root)
    assert permit == {"version": 1, **{key: demo.decision[key] for key in issuer.PERMIT_FIELDS}}
    assert json.loads((demo.bindings / f"{ATTEMPT}.json").read_bytes()) == {
        "attempt": ATTEMPT, **asdict(demo.binding),
    }
    exact_projection = {"version": 1, "permit_sha256": digest(permit), "binding_sha256": digest(asdict(demo.binding)),
                        "checkpoint_id": CHECKPOINT}
    assert demo.admission.verify(ATTEMPT, exact_projection) == exact_projection
    assert demo.calls == ["preflight", "stage", "verify", "preflight", "list", "dispatch", "list"]
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_accepted"}
    assert len(demo.dispatches) == 1


@pytest.mark.parametrize("mutation", [
    {"status": "test_passed"}, {"status": "revoked"}, {"paused": True}, {"scope": "test"},
    {"ticket": "W2-000000-22222222"}, {"owner": "synthetic-other"}, {"goal_version": 3},
    {"step_id": "changed-step"}, {"approval": "A-" + "c" * 32}, {"actor_id": 99}, {"answer_sha256": "9" * 64},
    {"decision_ref": "codex:synthetic-thread:other:item"}, {"expires_at": NOW},
    {"issued_at": NOW + 1}, {"ci_run": 999}, {"ci_attempt": 3}, {"version": True},
])
def test_invalid_scope_or_approval_cannot_dispatch(demo, mutation):
    demo.decision.update(mutation)
    with pytest.raises(ValueError):
        demo.owner.issue(ATTEMPT)
    assert not demo.dispatches and not list(demo.journal.glob("*.json"))


@pytest.mark.parametrize("field,value", [
    ("candidate", "9" * 40), ("run_id", "other"), ("wait_revision", 8),
    ("fallback_at_utc", utc(NOW - 1)), ("outcome", "success"), ("recorded_at_utc", utc(NOW)),
])
def test_changes_to_native_wait_block_issue(demo, field, value):
    demo.wait[field] = value
    with pytest.raises(ValueError):
        demo.owner.issue(ATTEMPT)
    assert not demo.dispatches


@pytest.mark.parametrize("field,value", [
    ("base", "9" * 40), ("head", "9" * 40), ("tree", "9" * 40), ("workflow_blob", "9" * 40),
    ("ci_run", 99), ("ci_attempt", 99), ("body_sha256", "9" * 64),
])
def test_changed_github_facts_block_issue(demo, field, value):
    demo.facts[field] = value
    with pytest.raises(ValueError, match="GitHub release evidence changed"):
        demo.owner.issue(ATTEMPT)
    assert not demo.calls.count("stage") and not demo.dispatches


def test_formal_pause_and_new_checkpoint_block_issue(demo):
    demo.resume["dispatch_paused"] = True
    with pytest.raises(ValueError, match="inactive"):
        demo.owner.issue(ATTEMPT)
    demo.resume.pop("dispatch_paused")
    demo.phonebook["checkpoints"][-1]["checkpoint_id"] = "P-" + "0" * 32
    with pytest.raises(ValueError, match="checkpoint event is missing"):
        demo.owner.issue(ATTEMPT)
    assert not demo.dispatches


def test_rechecks_external_revocation_between_staging_and_dispatch(demo):
    demo.approval_updates[3] = {"status": "revoked"}
    with pytest.raises(ValueError, match="inactive"):
        demo.owner.issue(ATTEMPT)
    assert not demo.dispatches and not list(demo.journal.glob("*.json"))


def test_vps_projects_its_own_record_and_rechecks_revocation(demo):
    demo.vps_binding["wait_revision"] = 8
    with pytest.raises(ValueError, match="VPS admission differs"):
        demo.owner.issue(ATTEMPT)
    assert not list(demo.permits.iterdir()) and not demo.dispatches
    demo.vps_decision["status"] = "revoked"
    with pytest.raises(ValueError, match="inactive"):
        demo.admission.verify(ATTEMPT)


def test_vps_immutable_projection_cannot_be_overwritten(demo):
    previous = demo.admission.stage(ATTEMPT)
    demo.vps_binding["wait_revision"] = 8
    with pytest.raises(ValueError, match="record differs"):
        demo.admission.stage(ATTEMPT)
    assert json.loads((demo.admission.directory / f"{ATTEMPT}.json").read_bytes()) == previous


def test_competing_local_permit_rejected_without_overwrite(demo):
    path = demo.permits / f"{ATTEMPT}.json"
    path.write_bytes(b'{"other":"synthetic"}')
    path.chmod(0o600)
    with pytest.raises(ValueError, match="record differs"):
        demo.owner.issue(ATTEMPT)
    assert path.read_bytes() == b'{"other":"synthetic"}' and not demo.dispatches


def test_lost_response_reconciles_after_expiry_without_resending(demo):
    demo.drop_dispatch = True
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_unknown"}
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_unknown"}
    demo.now = NOW + 400
    demo.discover()
    assert demo.owner.reconcile(ATTEMPT) == {"status": "dispatch_observed", "run_id": RUN_ID}
    assert len(demo.dispatches) == 1


def test_intent_survives_even_if_dispatch_process_never_returns(demo):
    demo.ack = {"status_code": 503}
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_unknown"}
    assert demo.owner.reconcile(ATTEMPT) == {"status": "dispatch_unknown"}
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_unknown"}
    assert len(demo.dispatches) == 1


def test_preexisting_run_has_no_issuer_intent_and_cannot_dispatch_again(demo):
    demo.discover()
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_conflict"}
    assert not demo.dispatches and demo.owner.reconcile(ATTEMPT) == {"status": "not_started"}


@pytest.mark.parametrize("change", ["actor", "triggering_actor", "base", "duplicate", "late", "rerun", "workflow"])
def test_run_reconciliation_rejects_unbound_or_multiple_runs(demo, change):
    demo.drop_dispatch = True
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_unknown"}
    demo.now = NOW + 400
    demo.discover()
    if change in {"actor", "triggering_actor"}:
        demo.run[change] = {"id": 999}
    elif change == "base":
        demo.run["head_sha"] = "9" * 40
    elif change == "duplicate":
        demo.rows.append({**demo.rows[0], "id": RUN_ID + 1})
    elif change == "late":
        demo.run["created_at"] = utc(NOW + 100)
    elif change == "rerun":
        demo.run["run_attempt"] = 2
    else:
        demo.workflow["sha"] = "9" * 40
    assert demo.owner.reconcile(ATTEMPT) == {"status": "dispatch_conflict"}
    assert len(demo.dispatches) == 1


def test_fixed_cli_rejects_caller_supplied_permit_path(demo):
    with pytest.raises(ValueError, match="request required"):
        issuer.serve(["issue"], BytesIO(canonical({"request_id": ATTEMPT, "permit_path": "/synthetic"})), BytesIO())


def test_bridge_admission_callback_rechecks_live_source(demo, monkeypatch):
    expected = demo.admission.stage(ATTEMPT)
    expected.pop("version")
    monkeypatch.setattr(issuer, "installed_vps", lambda: demo.admission)
    profile = {"admission_dir": str(demo.admission.directory)}
    issuer.verify_bridge_admission(profile, ATTEMPT, expected)
    with pytest.raises(ValueError, match="directories differ"):
        issuer.verify_bridge_admission({"admission_dir": str(demo.root)}, ATTEMPT, expected)
    demo.vps_decision["paused"] = True
    with pytest.raises(ValueError, match="inactive"):
        issuer.verify_bridge_admission(profile, ATTEMPT, expected)


def test_caller_interrupt_after_intent_keeps_post_fenced(demo, monkeypatch):
    dispatch = demo.owner.github.dispatch

    def interrupted(_attempt):
        raise SystemExit(7)

    monkeypatch.setattr(demo.owner.github, "dispatch", interrupted)
    with pytest.raises(SystemExit, match="7"):
        demo.owner.issue(ATTEMPT)
    monkeypatch.setattr(demo.owner.github, "dispatch", dispatch)
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_unknown"}
    assert not demo.dispatches


def test_reconcile_rejects_workflow_configuration_drift(demo):
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_accepted"}
    demo.owner.github.workflow_blob = "9" * 40
    with pytest.raises(ValueError, match="original workflow configuration"):
        demo.owner.reconcile(ATTEMPT)
    assert len(demo.dispatches) == 1


def test_human_create_without_record_reply_is_outside_this_increment(demo):
    demo.events[1] = ("ticket create", {"decision_ref": REF, "answer_artifact": ARTIFACT})
    with pytest.raises(ValueError, match="inactive"):
        demo.owner.issue(ATTEMPT)
    assert not demo.dispatches
