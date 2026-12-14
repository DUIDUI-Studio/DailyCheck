"""Issuer proof checks against the integrated result implementation."""

import hashlib
import json
import subprocess
from copy import deepcopy
from dataclasses import asdict

import pytest

from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_issuer_ports as ports
from scripts.prod_agent import lightweight_release_lucy as result
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent.relay_protocol import canonical, digest
from tests.test_lightweight_release_issuer import (
    ARTIFACT,
    ATTEMPT,
    CHECKPOINT,
    NOW,
    OWNER,
    STEP,
    TICKET,
    utc,
)
from tests.test_lightweight_release_issuer import demo as demo


class Instruction:
    def __init__(self, demo, monkeypatch):
        self.demo = demo
        demo.work = result.WorkV2(executable=demo.work.executable, state=demo.work.state)
        demo.owner.work_v2 = demo.work
        demo.phonebook["ticket"].update(created_by="human", objective="Synthetic maintenance")
        self.criteria = [{"ticket_id": TICKET, "criterion_id": "C1", "text": "Inspect candidate",
                          "check_kind": "manual", "label": None}]
        self.decisions = []
        self.events = [
            self.event(1, "human create", "human", 1, {"ticket_id": TICKET, "assignee": OWNER, "revision": 1}),
            self.event(2, "progress", OWNER, 6, {"ticket_id": TICKET, "step_id": STEP, "revision": 6,
                                               "progress_artifact": ARTIFACT}),
            self.event(3, "checkpoint", OWNER, 7, {"ticket_id": TICKET, "step_id": STEP, "revision": 7,
                                                 "checkpoint_id": CHECKPOINT, "drive": "at",
                                                 "result_wait": deepcopy(demo.wait)}),
        ]
        del demo.decision["answer_sha256"], demo.decision["decision_ref"]
        demo.decision["approval_kind"] = issuer.INSTRUCTION_KIND
        demo.vps_decision = deepcopy(demo.decision)
        raw = b"Synthetic progress checkpoint confirming a verified original source"
        sha = hashlib.sha256(raw).hexdigest()
        blob = demo.work.state / "store" / "sha256" / sha[:2] / sha
        blob.parent.mkdir(parents=True)
        blob.write_bytes(raw)
        blob.chmod(0o444)
        demo.artifact.update(kind="checkpoint", producer=OWNER, sha256=sha, path=str(blob))
        binding = self.binding()
        permit = issuer.protected_approval(demo.decision, ATTEMPT, NOW)
        self.proof = asdict(result.OriginalInstructionProof(
            version=1, status="approved", action="dailycheck-release", source_ref="codex:synthetic-original",
            source_sha256=hashlib.sha256(b"synthetic formal instruction").hexdigest(), verified_by=OWNER,
            verified_at=NOW - 25, artifact_id=ARTIFACT, artifact_sha256=sha,
            first_event_sha256=result.instruction_event_digest(self.events[0]),
            progress_event_sha256=result.instruction_event_digest(self.events[1]),
            goal_sha256=result.instruction_goal_digest(demo.phonebook["ticket"], self.criteria),
            decisions_sha256=digest(self.decisions), binding_sha256=digest(asdict(binding)),
            permit_sha256=digest(permit), valid_from=permit["issued_at"], expires_at=permit["expires_at"],
        ))
        self.calls = []
        monkeypatch.setattr(result.subprocess, "run", self.work_cli)
        demo.owner.source = self.source
        demo.admission.source = self.vps_source

    @staticmethod
    def event(seq, command, actor, revision, payload):
        return {"event_seq": seq, "ticket_id": TICKET, "actor": actor, "command": command,
                "revision_after": revision, "at_utc": utc(NOW - 30 + seq * 4), "payload_json": json.dumps(payload)}

    def binding(self):
        return result.ResultWaitBinding(**asdict(self.demo.binding))

    def work_cli(self, argv, **kwargs):
        args = argv[3:]
        if args[:2] == ["ticket", "show"]:
            assert argv[:3] == [str(self.demo.work.executable), "--state", str(self.demo.work.state)]
            assert args[2:] in ([TICKET, "--decisions", "--events", "--checkpoints"],
                                [TICKET, "--events", "--checkpoints"])
            data = {**self.demo.phonebook, "events": self.events, "criteria": self.criteria,
                    "decisions": self.decisions}
            return subprocess.CompletedProcess(argv, 0, canonical({"ok": True, "data": data}))
        return self.demo.work_cli(argv, **kwargs)

    def source(self, mode, body):
        assert body == {"request_id": ATTEMPT}
        self.calls.append(("owner", mode))
        if mode == "instruction-proof":
            return {"proof": deepcopy(self.proof)}
        return self.demo.source(mode, body)

    def vps_source(self, mode, body):
        assert body == {"request_id": ATTEMPT}
        self.calls.append(("vps", mode))
        if mode == "instruction-proof":
            return {"proof": deepcopy(self.proof)}
        return self.demo.vps_source(mode, body)


@pytest.fixture
def original(demo, monkeypatch):
    return Instruction(demo, monkeypatch)


def test_integrated_result_accepts_protected_original_instruction_for_issuer_and_result_owner(original):
    demo = original.demo
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_accepted"}
    assert ("owner", "instruction-proof") in original.calls and ("vps", "instruction-proof") in original.calls
    permit = release.read_permit(demo.permits, ATTEMPT, fixture_root=demo.root)
    binding = original.binding()
    bridge = result.LucyReleaseBridge(
        work_v2=demo.work, owner=OWNER, result_directory=demo.root, permit_reader=lambda _: permit,
        binding_reader=lambda _: binding, start_reader=None, relay_reader=None, report_reader=None,
        runtime_reader=None, github=None, report_actor_id=permit["actor_id"], clock=lambda: NOW,
    )
    ports.attach_instruction_reader(bridge, original.source)
    query = {"version": 1, "nonce": "a" * 32, "attempt": ATTEMPT, "ticket": TICKET,
             "approval": ARTIFACT, "permit_sha256": digest(permit)}
    assert bridge.approval_verdict(query)["active"]
    original.proof["status"] = "revoked"
    assert not bridge.approval_verdict(query)["active"]
    with pytest.raises(ValueError, match="VPS original instruction proof is inactive"):
        demo.admission.verify(ATTEMPT)


@pytest.mark.parametrize("mutation", [
    None, {"status": "revoked"}, {"source_sha256": "wrong"}, {"goal_sha256": "a" * 64},
    {"binding_sha256": "a" * 64}, {"permit_sha256": "a" * 64}, {"decisions_sha256": "a" * 64},
])
def test_human_create_cannot_supply_missing_or_changed_proof(original, mutation):
    if mutation is None:
        original.proof = None
    else:
        original.proof.update(mutation)
    with pytest.raises(ValueError, match="original instruction"):
        original.demo.owner.issue(ATTEMPT)
    assert not original.demo.dispatches


def test_original_instruction_cannot_override_a_matching_formal_reply(original):
    original.events[1] = original.event(2, "ticket record-reply", OWNER, 6, {"answer_artifact": ARTIFACT})
    with pytest.raises(ValueError, match="cannot replace a formal reply"):
        original.demo.owner.issue(ATTEMPT)
    assert not original.demo.dispatches


def test_integrated_result_legacy_record_reply_does_not_require_a_new_proof(demo):
    # Both authority fakes reject any attempt to call the new instruction-proof mode.
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_accepted"}
