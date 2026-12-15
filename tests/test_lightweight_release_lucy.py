import ast
import hashlib
import os
import socket
import subprocess
import sys
import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.hosting import strict_json_loads
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as request
from scripts.prod_agent.relay_protocol import canonical, digest, positive, require

TICKET = "W2-000000-00000000"
OWNER = "synthetic-owner"
CHECKPOINT = "P-" + "1" * 32
ARTIFACT = "A-" + "2" * 32
APPROVAL_WAIT = "P-" + "3" * 32
ESCALATION = "E-" + "4" * 32
STEP = "S-" + "8" * 32
ACTOR = 25
RECEIPT = "12345678-1234-1234-1234-123456789abc"
FALLBACK = "2026-12-30T00:00:00.000Z"


def test_owner_entry_rejects_uid_without_system_account(monkeypatch, tmp_path):
    from scripts.prod_agent.lightweight_release_bridge import Owner

    def missing(_uid):
        raise KeyError("no system account")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lucy.pwd, "getpwuid", missing)
    with pytest.raises(ValueError, match="no system user record"):
        Owner()
    with pytest.raises(ValueError, match="no system user record"):
        lucy.WorkV2()
    injected = lucy.WorkV2(tmp_path / "work-v2", tmp_path / "state")
    assert injected.state == tmp_path / "state"

    # Re-import from a fresh process so developer systems with a passwd entry
    # still catch import-time lookups.
    script = """
import pwd
import sys
def missing(uid):
    raise KeyError(uid)
pwd.getpwuid = missing
sys.path.insert(0, sys.argv[1])
from scripts.prod_agent import lightweight_release_cutover_ingress, lightweight_release_forge, lightweight_release_source_run
lightweight_release_cutover_ingress.verify_contracts()
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", script, str(Path(__file__).resolve().parents[1])],
                   check=True, capture_output=True, timeout=15)


class Fixture:
    def __init__(self, root, monkeypatch):
        self.root = root.resolve()
        self.work = lucy.WorkV2(self.root / "work-v2", self.root / "state")
        self.permit = {
            "version": 1, "ticket": TICKET, "approval": ARTIFACT,
            "target": {"attempt": "7" * 32, "pr": 99, "pr_id": 14, "pr_node": "P_14",
                       "base": "b" * 40, "head": "c" * 40, "tree": "d" * 40,
                       "generation": 6, "ref": "refs/heads/fix/example", "source": "e" * 64},
            "actor_id": 12, "ci_run": 32, "ci_attempt": 2, "approved_body_sha256": "3" * 64,
            "runtime_base": "5" * 40, "issued_at": int(time.time()) - 2000,
            "expires_at": int(time.time()) + 300,
        }
        self.target = self.permit["target"]
        self.intent = {"permit_sha256": digest(self.permit), "request_run": 41,
                       "start_intent_at": self.permit["issued_at"] + 1}
        self.binding = lucy.ResultWaitBinding(TICKET, OWNER, STEP, 2, CHECKPOINT, 9, FALLBACK)
        self.ticket = {"ticket_id": TICKET, "assignee": OWNER, "state": "in_progress",
                       "goal_version": 2, "revision": 9, "current_step_id": STEP,
                       "drive": "at", "drive_at_utc": FALLBACK}
        self.checkpoint = {"checkpoint_id": CHECKPOINT, "ticket_id": TICKET, "step_id": STEP,
                           "by_role": OWNER, "then_mode": "at"}
        self.wait = {"run_id": "dailycheck-release:" + self.target["attempt"],
                     "candidate": self.target["head"], "wait_revision": 9, "fallback_at_utc": FALLBACK,
                     "outcome": None, "evidence": None, "recorded_at_utc": None}
        self.paused = None  # Real resume omits dispatch_paused while unpaused.
        self.resume_overrides = {}
        self.record_calls = 0
        self.after_terminal = None
        self.record_without_commit = False
        self.drop_ack = False
        self.artifact_quote = "已完成测试，同意发布这个候选。"
        self.events = []
        self.event("checkpoint", {"human_wait": {"kind": "test", "waiting_on": "human"},
                                  "escalation_id": ESCALATION, "checkpoint_id": APPROVAL_WAIT,
                                  "drive": "human"})
        self.event("ticket record-reply", {"ticket_id": TICKET, "checkpoint_id": APPROVAL_WAIT,
                                          "escalation_id": ESCALATION, "keep_waiting": False,
                                          "answer_artifact": ARTIFACT, "quote": self.artifact_quote,
                                          "decision_ref": "codex:synthetic-thread:turn:item"})
        self.event("checkpoint", {"checkpoint_id": CHECKPOINT, "drive": "at", "revision": 9,
                                  "result_wait": deepcopy(self.wait)})
        raw = self.artifact_quote.encode()
        sha = hashlib.sha256(raw).hexdigest()
        self.blob = self.work.state / "store" / "sha256" / sha[:2] / sha
        self.blob.parent.mkdir(parents=True)
        self.blob.write_bytes(raw)
        self.blob.chmod(0o444)
        self.artifact = {"artifact_id": ARTIFACT, "ticket_id": TICKET, "kind": "answer",
                         "sha256": sha, "path": str(self.blob)}
        self.terminal("settled")
        directory = self.root / "results"
        directory.mkdir(mode=0o700)
        monkeypatch.setattr(lucy, "protected_path", lambda path, owner, *, private:
                            lucy_protected_path(path, owner, anchor=self.root, private=private))
        monkeypatch.setattr(lucy.subprocess, "run", self.command)
        self.bridge = lucy.LucyReleaseBridge(
            work_v2=self.work, owner=OWNER, result_directory=directory,
            permit_reader=lambda attempt: self.permit,
            binding_reader=lambda attempt: self.binding, start_reader=lambda attempt: self.intent,
            relay_reader=lambda attempt: self.status, report_reader=lambda attempt: self.report,
            runtime_reader=lambda: self.runtime, github=self, report_actor_id=ACTOR,
        )

    def event(self, command, data, *, actor=OWNER, revision=None):
        self.events.append({"ticket_id": TICKET, "event_seq": len(self.events) + 1, "actor": actor,
                            "command": command, "payload_json": canonical(data).decode(),
                            "revision_after": revision,
                            "at_utc": datetime.fromtimestamp(self.permit["issued_at"], timezone.utc)
                            .isoformat().replace("+00:00", "Z")})

    def change_after_terminal(self, callback):
        terminal = self.bridge._terminal

        def changing(*args):
            result = terminal(*args)
            callback()
            return result

        self.bridge._terminal = changing

    def command(self, argv, **kwargs):
        assert argv[:3] == [str(self.work.executable), "--state", str(self.work.state)]
        assert "--as" not in argv and "--token-file" not in argv
        args = argv[3:]
        if args == ["resume", TICKET]:
            data = {"ticket_id": TICKET, "assignee": self.ticket["assignee"], "step_id": STEP,
                    "revision": self.ticket["revision"], "drive": self.ticket["drive"],
                    **self.resume_overrides}
            if self.paused is not None:
                data["dispatch_paused"] = self.paused
            if self.wait:
                data["result_wait"] = self.wait
        elif args == ["ticket", "show", TICKET, "--events", "--checkpoints"]:
            data = {"ticket": self.ticket, "events": self.events, "checkpoints": [self.checkpoint]}
        elif args == ["ticket", "show", TICKET, "--decisions", "--events", "--checkpoints"]:
            data = {"ticket": self.ticket, "events": self.events, "checkpoints": [self.checkpoint],
                    "criteria": self.criteria, "decisions": self.decisions}
        elif args == ["artifact", "show", ARTIFACT]:
            data = self.artifact
        else:
            assert args[:4] == ["result", "record", TICKET, "--file"]
            assert len(args) == 5
            self.record_calls += 1
            if self.record_without_commit:
                return SimpleNamespace(returncode=1, stdout=b"")
            result = strict_json_loads(Path(args[4]).read_bytes())
            assert set(result) == lucy.RESULT_FIELDS
            assert (result["run_id"], result["candidate"]) == (self.wait["run_id"], self.wait["candidate"])
            data = {"ticket_id": TICKET, "checkpoint_id": CHECKPOINT, **result,
                    "duplicate": False, "made_due": True}
            self.wait.update(outcome=result["outcome"], evidence=result["evidence"], recorded_at_utc=FALLBACK)
            self.ticket.update(drive="continue", revision=10, drive_at_utc=None)
            self.event("result record", data)
            if self.drop_ack:
                return SimpleNamespace(returncode=1, stdout=b"")
        return SimpleNamespace(returncode=0, stdout=canonical({"ok": True, "data": data}))

    def verify_repository(self):
        return {"id": request.REPOSITORY_ID, "full_name": request.REPO, "default_branch": "main"}

    def get(self, path):
        return {f"{request.API}/git/ref/heads/main": {"object": {"sha": self.main}},
                f"{request.API}/pulls/99": self.pr, f"{request.API}/issues/comments/50": self.comment}[path]

    def terminal(self, phase):
        success = phase == "settled"
        sha = self.target["head"] if success else self.permit["runtime_base"]
        self.main = self.target["head"] if success else self.target["base"]
        identity = "6" * 64
        publication = {"state": "linked", "comment_id": 50} if phase != "rejected" else None
        self.status = {"target": self.target, "phase": phase, "receipt": RECEIPT, "finished_at": int(time.time()),
                       "live": True, "fixture": False, "publication": publication,
                       "observed": {"sha": sha, "identity": identity},
                       "rollback_runtime": {"sha": sha, "identity": identity},
                       "remote": {"head": self.target["head"], "main": self.main, "pr_id": 14, "pr_node": "P_14"},
                       "observation_seconds": 600, "samples": 2, "failed_stage": "candidate", "journal": []}
        self.runtime = {"web_sha": sha, "mcp_sha": sha, "healthy": True, "identity": identity}
        self.pr = {"id": 14, "node_id": "P_14", "head": {"sha": self.target["head"]},
                   "merged": success, "merge_commit_sha": sha if success else None}
        body = f"<!-- deploy-publication:v1 repo={request.REPOSITORY_ID} pr=99 head={self.target['head']} receipt={RECEIPT} -->"
        self.comment = {"id": 50, "user": {"id": ACTOR}, "issue_url": f"https://api.github.com{request.API}/issues/99",
                        "body": body}
        self.report = {"phase": phase, "target": self.target, "publication": {
            "state": "linked", "comment_id": 50,
            "facts": {"pr": 99, "sha": self.target["head"], "receipt": RECEIPT, "rc": 0 if success else 1},
            "outcome": digest({"target": self.target, "payload": request._payload_digest(body), "receipt": RECEIPT}),
        }}
        result = request.terminal_result(
            self.permit, self.status, actual_main=self.main, live_runtime=self.runtime, remote_pr=self.pr,
            comment=self.comment, report_actor_id=ACTOR, report_status=self.report,
        )
        self.notice = deepcopy({"outcome": result["outcome"], "phase": phase, "target": self.target,
                                "receipt": RECEIPT, "publication": publication,
                                "actual_main": self.main, "result": result})

    def query(self):
        return {"version": 1, "nonce": "9" * 32, "attempt": self.target["attempt"],
                "ticket": TICKET, "approval": self.permit["approval"], "permit_sha256": digest(self.permit)}


lucy_protected_path = lucy.protected_path


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("network unavailable in the release bridge test")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    return Fixture(tmp_path, monkeypatch)


def test_checker_wire_exact_and_nonce_bound(fixture):
    query = fixture.query()
    stream = BytesIO()
    fixture.bridge.serve_approval(BytesIO(canonical(query)), stream)
    verdict = strict_json_loads(stream.getvalue())
    assert verdict == {**query, "active": True, "paused": False, "checked_at": verdict["checked_at"]}
    with pytest.raises(ValueError, match="protected permit"):
        fixture.bridge.approval_verdict({**query, "permit_sha256": "0" * 64})


def test_approval_denies_pause_expiry_and_unapproved_scope(fixture):
    fixture.paused = True
    verdict = fixture.bridge.approval_verdict(fixture.query())
    assert verdict["paused"] is True and verdict["active"] is False
    fixture.paused = None
    fixture.bridge.clock = lambda: fixture.permit["expires_at"]
    assert fixture.bridge.approval_verdict(fixture.query())["active"] is False
    fixture.bridge.clock = time.time
    fixture.events[1]["command"] = "human reply"
    assert fixture.bridge.approval_verdict(fixture.query())["active"] is False


def test_permit_uses_answer_artifact_not_wait_escalation(fixture):
    assert fixture.bridge.approval_verdict(fixture.query())["active"] is True
    fixture.permit["approval"] = "A-" + ESCALATION[2:]
    assert fixture.bridge.approval_verdict(fixture.query())["active"] is False
    fixture.permit["approval"] = ESCALATION
    with pytest.raises(ValueError, match="approval reference"):
        fixture.bridge.approval_verdict(fixture.query())


def test_permit_scope_cannot_be_reconstructed_from_a_reply(fixture):
    fixture.bridge.permit_reader = lambda attempt: None
    with pytest.raises(ValueError, match="permit shape"):
        fixture.bridge.approval_verdict(fixture.query())


@pytest.fixture
def human_instruction(fixture):
    fixture.ticket.update(created_by="human", goal_version=1, objective="Synthetic release maintenance",
                          title="Synthetic title that claims approval")
    fixture.binding = replace(fixture.binding, goal_version=1)
    fixture.criteria = [{"ticket_id": TICKET, "criterion_id": "C1", "text": "Verify exact synthetic deployment",
                         "check_kind": "manual", "label": None, "status": "pending"}]
    fixture.decisions = []
    fixture.events.clear()
    fixture.event("human create", {"ticket_id": TICKET, "assignee": OWNER, "step_id": STEP,
                                  "drive": "start", "revision": 1}, actor="human", revision=1)
    fixture.event("progress", {"ticket_id": TICKET, "step_id": STEP, "revision": 8,
                               "progress_artifact": ARTIFACT}, revision=8)
    fixture.event("checkpoint", {"ticket_id": TICKET, "step_id": STEP, "checkpoint_id": CHECKPOINT,
                                 "drive": "at", "revision": 9, "result_wait": deepcopy(fixture.wait)}, revision=9)
    source = b"synthetic original instruction, authenticated by the test issuer"
    # The native progress blob is distinct from the original source. Neither
    # originates from a real user or grants any permission outside this fixture.
    raw = b"Synthetic progress verifying an original source, with no recorded answer."
    sha = hashlib.sha256(raw).hexdigest()
    fixture.blob = fixture.work.state / "store" / "sha256" / sha[:2] / sha
    fixture.blob.parent.mkdir(parents=True, exist_ok=True)
    fixture.blob.write_bytes(raw)
    fixture.blob.chmod(0o444)
    fixture.artifact.update(kind="checkpoint", producer=OWNER, sha256=sha, path=str(fixture.blob))
    fixture.proof = lucy.OriginalInstructionProof(
        version=1, status="approved", action="dailycheck-release", source_ref="codex:synthetic-thread:turn:item",
        source_sha256=hashlib.sha256(source).hexdigest(), verified_by=OWNER, verified_at=fixture.permit["issued_at"],
        artifact_id=ARTIFACT, artifact_sha256=sha,
        first_event_sha256=lucy.instruction_event_digest(fixture.events[0]),
        progress_event_sha256=lucy.instruction_event_digest(fixture.events[1]),
        goal_sha256=lucy.instruction_goal_digest(fixture.ticket, fixture.criteria),
        decisions_sha256=digest(fixture.decisions), binding_sha256=digest(asdict(fixture.binding)),
        permit_sha256=digest(fixture.permit), valid_from=fixture.permit["issued_at"], expires_at=fixture.permit["expires_at"],
    )
    fixture.proof_calls = []

    def proof_reader(attempt):
        fixture.proof_calls.append(attempt)
        return fixture.proof

    fixture.bridge.instruction_proof_reader = proof_reader
    return fixture


def test_original_instruction_accepts_human_create_and_checkpoint_artifact(human_instruction):
    f = human_instruction
    verdict = f.bridge.approval_verdict(f.query())
    assert verdict["active"] is True and verdict["paused"] is False
    assert f.proof_calls == [f.target["attempt"]] * 2
    f.bridge.clock = lambda: f.permit["expires_at"] + 10
    assert f.bridge.approval_verdict(f.query())["active"] is False
    assert f.bridge.receive_result(f.notice)["outcome"] == "success"
    assert f.record_calls == 1


def test_creation_title_text_and_progress_cannot_authorize_without_protected_proof(human_instruction):
    f = human_instruction
    f.bridge.instruction_proof_reader = None
    assert f.bridge.approval_verdict(f.query())["active"] is False
    with pytest.raises(ValueError, match="invalid release approval query"):
        f.bridge.approval_verdict({**f.query(), "instruction_proof": asdict(f.proof)})
    with pytest.raises(ValueError, match="approval or result record"):
        f.bridge.receive_result(f.notice)
    assert f.record_calls == 0


def test_old_record_reply_does_not_consult_the_new_proof_reader(fixture):
    def reject_unused(attempt):
        pytest.fail("record-reply route must not consult the optional issuer port")

    fixture.bridge.instruction_proof_reader = reject_unused
    assert fixture.bridge.approval_verdict(fixture.query())["active"] is True
    fixture.events[0]["actor"] = "different"
    assert fixture.bridge.approval_verdict(fixture.query())["active"] is False


@pytest.mark.parametrize(("field", "value"), [
    ("status", "revoked"), ("action", "inspect-only"), ("source_ref", "unverified text"),
    ("source_sha256", "missing"), ("verified_by", "different"), ("verified_at", 9_000_000_000),
    ("artifact_id", "A-" + "7" * 32), ("goal_sha256", "7" * 64), ("first_event_sha256", "7" * 64),
    ("progress_event_sha256", "7" * 64), ("binding_sha256", "7" * 64), ("permit_sha256", "7" * 64),
    ("valid_from", 1), ("expires_at", 9_000_000_000),
])
def test_original_instruction_proof_rejects_invalid_or_revoked_scope(human_instruction, field, value):
    f = human_instruction
    f.proof = replace(f.proof, **{field: value})
    assert f.bridge.approval_verdict(f.query())["active"] is False


@pytest.mark.parametrize("change", ["new_decision", "new_goal", "new_criterion", "reassigned", "first_actor",
                                    "progress_removed", "wrong_progress_step", "checkpoint_removed", "wrong_candidate"])
def test_original_instruction_rejects_current_ticket_or_chain_changes(human_instruction, change):
    f = human_instruction
    if change == "new_decision":
        f.decisions.append({"decision_seq": 1, "ticket_id": TICKET, "text": "synthetic replacement"})
    elif change == "new_goal":
        f.ticket["objective"] = "different synthetic goal"
    elif change == "new_criterion":
        f.criteria[0]["text"] = "different acceptance definition"
    elif change == "reassigned":
        f.event("human reassign", {"ticket_id": TICKET, "assignee": "different"}, actor="human", revision=10)
        f.event("human reassign", {"ticket_id": TICKET, "assignee": OWNER}, actor="human", revision=11)
    elif change == "first_actor":
        f.events[0]["actor"] = OWNER
    elif change == "progress_removed":
        f.events.pop(1)
    elif change == "wrong_progress_step":
        data = strict_json_loads(f.events[1]["payload_json"])
        data["step_id"] = "S-" + "9" * 32
        f.events[1]["payload_json"] = canonical(data).decode()
        f.proof = replace(f.proof, progress_event_sha256=lucy.instruction_event_digest(f.events[1]))
    elif change == "checkpoint_removed":
        f.events.pop()
    else:
        f.target["tree"] = "1" * 40
    assert f.bridge.approval_verdict(f.query())["active"] is False
    assert f.record_calls == 0


def test_original_instruction_cannot_repin_a_later_decision(human_instruction):
    f = human_instruction
    later = datetime.fromtimestamp(f.permit["issued_at"] + 1, timezone.utc).isoformat().replace("+00:00", "Z")
    f.decisions.append({"decision_seq": 1, "ticket_id": TICKET, "text": "later decision", "at_utc": later})
    f.proof = replace(f.proof, decisions_sha256=digest(f.decisions))
    assert f.bridge.approval_verdict(f.query())["active"] is False


@pytest.mark.parametrize("change", ["kind", "producer", "ticket_id", "sha256", "mutable", "blob_content"])
def test_original_instruction_artifact_must_be_pinned_to_native_progress(human_instruction, change):
    f = human_instruction
    if change == "mutable":
        f.blob.chmod(0o644)
    elif change == "blob_content":
        f.blob.chmod(0o644)
        f.blob.write_bytes(b"different immutable bytes")
        f.blob.chmod(0o444)
    else:
        f.artifact[change] = {"kind": "answer", "producer": "different", "ticket_id": "W2-000000-BBBBBBBB",
                              "sha256": "6" * 64}[change]
    with pytest.raises(ValueError, match="artifact"):
        f.bridge.approval_verdict(f.query())


@pytest.mark.parametrize("change", ["revocation", "decision"])
def test_original_instruction_pause_and_changes_at_readback(human_instruction, monkeypatch, change):
    f = human_instruction
    f.paused = True
    verdict = f.bridge.approval_verdict(f.query())
    assert verdict["paused"] is True and verdict["active"] is False and f.proof_calls == []
    f.paused = None
    original = f.work.instruction_artifact

    def change_after_read(*args, **kwargs):
        original(*args, **kwargs)
        if change == "revocation":
            f.proof = replace(f.proof, status="revoked")
        else:
            f.decisions.append({"decision_seq": 1, "ticket_id": TICKET, "text": "new synthetic decision"})

    monkeypatch.setattr(f.work, "instruction_artifact", change_after_read)
    assert f.bridge.approval_verdict(f.query())["active"] is False
    f.terminal("rejected")  # Unreported candidate rejection still requires historical authority.
    with pytest.raises(ValueError, match="approval or result record"):
        f.bridge.receive_result(f.notice)
    assert f.record_calls == 0


@pytest.mark.parametrize("change", ["wait", "goal", "owner", "checkpoint", "artifact", "revision", "pause_field"])
def test_checker_rejects_missing_or_changed_cli_fields(fixture, change):
    if change == "wait":
        fixture.wait = None
    elif change == "goal":
        fixture.ticket.pop("goal_version")
    elif change == "owner":
        fixture.ticket["assignee"] = "different"
    elif change == "checkpoint":
        fixture.checkpoint["checkpoint_id"] = APPROVAL_WAIT
    elif change == "artifact":
        fixture.artifact["ticket_id"] = "W2-000000-00000001"
    elif change == "revision":
        fixture.ticket["revision"] += 1
    else:
        fixture.paused = "false"
    with pytest.raises(ValueError):
        fixture.bridge.approval_verdict(fixture.query())


@pytest.mark.parametrize("phase", ["settled", "rolled_back", "rejected"])
def test_result_native_receipt_readback_and_idempotency(fixture, phase):
    fixture.terminal(phase)
    fixture.bridge.clock = lambda: fixture.permit["expires_at"] + 60
    stream = BytesIO()
    fixture.bridge.serve_result(BytesIO(canonical(fixture.notice)), stream)
    receipt = strict_json_loads(stream.getvalue())
    expected = {"ticket_id": TICKET, "checkpoint_id": CHECKPOINT, **fixture.notice["result"]}
    assert receipt == {**expected, "duplicate": False, "made_due": True}
    assert fixture.bridge.read_recorded_result(fixture.target["attempt"]) == expected
    assert fixture.bridge.receive_result(fixture.notice) == {**expected, "duplicate": True, "made_due": False}
    assert fixture.record_calls == 1
    fixture.checkpoint["checkpoint_id"] = "P-" + "a" * 32
    fixture.wait = None
    assert fixture.bridge.read_recorded_result(fixture.target["attempt"]) == expected


@pytest.mark.parametrize("evidence", ["start", "status", "fixture", "runtime", "main", "pr", "comment",
                                      "receipt", "notice", "unknown", "journal", "pause", "revision"])
def test_uncertain_or_stale_result_does_not_call_record(fixture, evidence):
    if evidence == "start":
        fixture.intent["start_intent_at"] = fixture.permit["expires_at"]
    elif evidence == "status":
        fixture.status["phase"] = "verified"
    elif evidence == "fixture":
        fixture.status["fixture"] = True
    elif evidence == "runtime":
        fixture.runtime["mcp_sha"] = "a" * 40
    elif evidence == "main":
        fixture.main = fixture.target["base"]
    elif evidence == "pr":
        fixture.pr["node_id"] = "P_15"
    elif evidence == "comment":
        fixture.comment["body"] += "\nchanged"
    elif evidence == "receipt":
        fixture.notice["receipt"] = "unconfirmed"
    elif evidence == "notice":
        fixture.notice["result"]["evidence"] = "self-attestation"
    elif evidence == "unknown":
        fixture.notice = {"outcome": "unknown", "phase": "verified", "target": fixture.target}
    elif evidence == "journal":
        fixture.terminal("rejected")
        fixture.status["journal"] = [{"stage": "switch"}]
    elif evidence == "pause":
        fixture.change_after_terminal(lambda: setattr(fixture, "paused", True))
    elif evidence == "revision":
        fixture.change_after_terminal(lambda: fixture.ticket.update(revision=10))
    with pytest.raises(ValueError):
        fixture.bridge.receive_result(fixture.notice)
    assert fixture.record_calls == 0


def test_lost_ack_reads_original_result_without_duplicate_write(fixture):
    fixture.drop_ack = True
    with pytest.raises(lucy.ResultRecordUnconfirmed) as caught:
        fixture.bridge.receive_result(fixture.notice)
    assert caught.value.recorded is True
    fixture.paused = True
    assert fixture.bridge.read_recorded_result(fixture.target["attempt"])["outcome"] == "success"
    recovered = fixture.bridge.receive_result(fixture.notice)
    assert recovered["duplicate"] is True and recovered["made_due"] is False
    assert fixture.record_calls == 1


def test_unknown_write_without_result_never_retries(fixture):
    fixture.record_without_commit = True
    with pytest.raises(lucy.ResultRecordUnconfirmed) as caught:
        fixture.bridge.receive_result(fixture.notice)
    assert caught.value.recorded is False
    assert fixture.bridge.read_recorded_result(fixture.target["attempt"]) is None
    with pytest.raises(lucy.ResultRecordUnconfirmed):
        fixture.bridge.receive_result(fixture.notice)
    assert fixture.record_calls == 1


@pytest.mark.parametrize("phase", ["settled", "rolled_back", "rejected"])
def test_isolated_engine_methods_interoperate(fixture, monkeypatch, phase):
    """Optional co-test of the two real engine methods with only synthetic ports."""
    path = os.environ.get("DC_LUCY_ENGINE_CONTRACT", str(
        Path(__file__).resolve().parents[1] / "scripts/prod_agent/lightweight_release_engine.py"))
    tree = ast.parse(Path(path).read_text())
    names = {"current_approval", "_publish_terminal", "_authority_verdict", "_read_permit_if_present"}
    methods = [method for node in tree.body if isinstance(node, ast.ClassDef)
               for method in node.body if isinstance(method, ast.FunctionDef) and method.name in names]
    assert {method.name for method in methods} == names
    fixture.terminal(phase)
    record_failure = []

    def checker(argv, *, input, env, cwd, stdout, stderr, timeout, check):
        assert argv == ["/synthetic/checker"] and cwd == "/" and timeout == 10 and check
        traced = BytesIO()
        fixture.bridge.serve_approval(BytesIO(input), traced)
        return SimpleNamespace(stdout=traced.getvalue())

    monkeypatch.setattr(request, "record_retryable_failure", lambda *args, **kwargs: record_failure.append(args))
    scope = {"checked_file": lambda *args, **kwargs: "/synthetic/checker",
             "secrets": SimpleNamespace(token_hex=lambda size: "9" * 32),
             "time": time, "subprocess": SimpleNamespace(run=checker, PIPE=-1, DEVNULL=-3),
             "SYSTEM_ENV": {}, "strict_json_loads": strict_json_loads, "canonical": canonical,
             "MAX_REQUEST": 8192, "digest": digest, "require": require, "positive": positive,
             "AccessRole": SimpleNamespace(READ="read"), "release_request": request,
             "closing": nullcontext}
    exec(compile(ast.Module(body=methods, type_ignores=[]), path, "exec"), scope)
    engine = SimpleNamespace(fixture=None, profile={"release_approval_checker": "fixed",
                                                    "release_approval_checker_sha256": "7" * 64,
                                                    "report_actor_id": ACTOR},
                             _read_permit=lambda attempt: fixture.permit, _claims=lambda: None,
                             authority_program=lambda name: "/synthetic/checker",
                             _locked=lambda worker: (SimpleNamespace(fileno=lambda: 4, close=lambda: None),
                                                     SimpleNamespace(close=lambda: None)))
    for name in ("_authority_verdict", "_read_permit_if_present"):
        setattr(engine, name, scope[name].__get__(engine))
    assert scope["current_approval"](engine, fixture.permit)
    fixture.paused = True
    for name in ("_authority_verdict", "_read_permit_if_present"):
        setattr(engine, name, scope[name].__get__(engine))
    assert scope["current_approval"](engine, fixture.permit) is False
    fixture.paused = None
    worker = SimpleNamespace(expected=fixture.target, report=lambda guard: fixture.status,
                             client=lambda *args: (fixture, None), pr=f"{request.API}/pulls/99",
                             main=f"{request.API}/git/ref/heads/main", root=request.API,
                             remote=lambda client, *, merged: {"main": fixture.main},
                             ssh=lambda op: fixture.report)
    server = SimpleNamespace(status=lambda: fixture.status,
                             publication=lambda envelope, *, frozen: fixture.report,
                             runtime=lambda role: {"sha": fixture.runtime["web_sha"],
                                                   "identity": fixture.runtime["identity"]})
    notice = scope["_publish_terminal"](engine, worker, fixture.permit, server, fixture.status)
    assert notice == fixture.notice
    assert bool(record_failure) is (phase != "settled")
    assert fixture.bridge.receive_result(notice)["outcome"] == fixture.notice["outcome"]


@pytest.mark.parametrize("closed_by", ["expired", "revoked"])
@pytest.mark.parametrize("phase", ["rolled_back", "settled"])
def test_closed_authority_records_an_independently_confirmed_report(human_instruction, closed_by, phase):
    f = human_instruction
    verdict = f.bridge.approval_verdict(f.query())
    assert verdict["active"] is True
    f.intent.update(start_intent_at=verdict["checked_at"], approval_verdict=verdict)
    f.terminal(phase)
    if closed_by == "expired":
        f.bridge.clock = lambda: f.permit["expires_at"] + 1
    else:
        f.proof = replace(f.proof, status="revoked")
    assert f.bridge.approval_verdict(f.query())["active"] is False
    assert f.bridge.approval_verdict(f.query(), closeout=True)["active"] is True
    f.bridge.instruction_proof_reader = None
    assert f.bridge.receive_result(f.notice)["outcome"] == ("failure" if phase == "rolled_back" else "success")
    assert f.record_calls == 1


@pytest.mark.parametrize("tamper", ["different-permit", "checked-after-start", "paused", "closeout-verdict"])
def test_terminal_cannot_substitute_a_different_start_approval(human_instruction, tamper):
    f = human_instruction
    verdict = f.bridge.approval_verdict(f.query())
    assert verdict["active"] is True
    started_at = verdict["checked_at"]
    if tamper == "different-permit":
        verdict["permit_sha256"] = "0" * 64
    elif tamper == "checked-after-start":
        verdict["checked_at"] += 1
    elif tamper == "paused":
        verdict["paused"] = True
    else:
        verdict["purpose"] = "terminal-closeout"
    f.intent.update(start_intent_at=started_at, approval_verdict=verdict)
    f.terminal("settled")
    with pytest.raises(ValueError, match="protected start approval is unconfirmed"):
        f.bridge.receive_result(f.notice)
    assert f.record_calls == 0


@pytest.mark.parametrize("fault", ["paused", "stale-wait", "unknown-terminal"])
def test_revoked_rollback_preserves_result_wait_and_evidence_gates(human_instruction, fault):
    f = human_instruction
    f.terminal("rolled_back")
    f.proof = replace(f.proof, status="revoked")
    if fault == "paused":
        f.paused = True
        assert f.bridge.approval_verdict(f.query(), closeout=True)["active"] is False
    elif fault == "stale-wait":
        f.ticket["revision"] += 1
    else:
        f.status["phase"] = "rollback_started"
    with pytest.raises(ValueError):
        f.bridge.receive_result(f.notice)
    assert f.record_calls == 0
