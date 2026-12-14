"""Build protected source records from an independent review and official readbacks."""
from __future__ import annotations

import fcntl
import os
import time
from dataclasses import asdict
from pathlib import Path

from scripts.hosting import strict_json_loads
from scripts.prod_agent import lightweight_release_bridge as bridge
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent import lightweight_release_source as source
from scripts.prod_agent.relay_protocol import (
    digest,
    hex_id,
    lock_file,
    positive,
    require,
    save_file,
)

RESOLUTION_KIND = "existing_authorization_source"
REPLY_FIELDS = {"kind", "event_sha256", "artifact_sha256"}
INSTRUCTION_FIELDS = {"kind", "resolution_kind", "resolution_event_sha256", "artifact_sha256",
                      "source_ref", "source_sha256", "verified_by", "verified_at"}


def event_payload(event):
    payload = strict_json_loads(event["payload_json"])
    require(isinstance(payload, dict), "native event payload is not an object")
    return payload


def select_event(events, command, fingerprint):
    require(hex_id(fingerprint, 64), "independent review must pin the official event")
    matching = [event for event in events if event.get("command") == command
                and lucy.instruction_event_digest(event) == fingerprint]
    require(len(matching) == 1, "reviewed native event is absent or ambiguous")
    return matching[0]


class Producer:
    """A projection builder. It has no grant-writing or publishing authority."""

    def __init__(self, review, work, forge_check=None, *, owner=None, clock=time.time):
        self.review, self.work, self.forge_check = review, work, forge_check
        self.owner, self.clock = owner, clock

    def build(self, key):
        decision = source.reviewed(self.review, key)
        owner, permit = decision["owner"], decision["permit"]
        require(self.owner is None or owner == self.owner, "review is for a different original owner")
        now = int(self.clock())
        require(permit["issued_at"] <= now < permit["expires_at"], "reviewed permit is outside its window")
        ticket_id, attempt = permit["ticket"], permit["target"]["attempt"]
        argv = ("ticket", "show", ticket_id, "--decisions", "--events", "--checkpoints")
        native = self.work.call(*argv)
        ticket, criteria, decisions, events, checkpoints = (native.get(key) for key in
            ("ticket", "criteria", "decisions", "events", "checkpoints"))
        require(isinstance(ticket, dict) and isinstance(decisions, list) and isinstance(events, list)
                and events and isinstance(checkpoints, list) and checkpoints and isinstance(checkpoints[-1], dict)
                and all(isinstance(event, dict) and event.get("ticket_id") == ticket_id for event in events),
                "formal ticket, decisions, events and checkpoints required")
        resume = self.work.call("resume", ticket_id)
        wait = source.exact(resume.get("result_wait"), lucy.WAKE_FIELDS, "formal result_wait is missing")
        binding = lucy.ResultWaitBinding(
            ticket_id=ticket_id, owner=owner, step_id=ticket.get("current_step_id"), goal_version=ticket.get("goal_version"),
            checkpoint_id=checkpoints[-1].get("checkpoint_id"), wait_revision=wait["wait_revision"],
            fallback_at_utc=wait["fallback_at_utc"],
        )
        require(ticket.get("ticket_id") == ticket_id and ticket.get("assignee") == owner
                and positive(binding.goal_version) and binding.goal_version == decision["goal_version"]
                and isinstance(binding.step_id, str) and binding.step_id
                and positive(binding.wait_revision) and binding.wait_revision == ticket.get("revision")
                and lucy.instruction_goal_digest(ticket, criteria) == decision["goal_sha256"]
                and digest(decisions) == decision["decisions_sha256"],
                "native goal, owner, revision or decisions differ from review")

        approval = {
            **permit, "repository_id": release.REPOSITORY_ID, "scope": source.SCOPE,
            "status": "approved", "paused": False, "owner": owner, "step_id": binding.step_id,
            "goal_version": binding.goal_version,
        }
        proof = self._evidence(decision["evidence"], permit, binding, events, approval, decision)
        record = {"version": 1, "approval": approval, "binding": asdict(binding),
                  "proof": asdict(proof) if proof is not None else None,
                  "authority": {**key, "sha256": digest(decision)}}
        source.approval_and_binding(record, attempt, now, fresh=True)
        source.instruction_proof(record["proof"], approval, permit, binding, now)

        native_bridge = lucy.LucyReleaseBridge(
            work_v2=self.work, owner=owner, result_directory=".", permit_reader=lambda _: permit,
            binding_reader=lambda _: binding, start_reader=None, relay_reader=None, report_reader=None,
            runtime_reader=None, github=None, report_actor_id=permit["actor_id"],
            instruction_proof_reader=(lambda _: proof) if proof is not None else None, clock=self.clock,
        )
        baseline = native_bridge._ticket(binding)
        live_ticket, live_resume, checkpoint, ordered, paused = baseline
        pending = native_bridge._wait(permit, binding, live_ticket, live_resume, checkpoint)
        require(not paused and pending["outcome"] is None and native_bridge._approved(
                    permit, binding, ordered, now if proof is not None else permit["issued_at"]),
                "native release authority or result_wait is inactive")
        if self.forge_check is not None:
            self.forge_check(permit)
        refreshed = self.work.call(*argv)
        require(all(refreshed.get(field) == native.get(field) for field in
                    ("ticket", "criteria", "decisions", "events", "checkpoints"))
                and native_bridge._ticket(binding) == baseline
                and source.reviewed(self.review, key) == decision, "authority changed during source production")
        source.approval_and_binding(record, attempt, int(self.clock()), fresh=True)
        wait_snapshot = {
            "ticket_id": ticket_id, "assignee": owner, "step_id": binding.step_id, "goal_version": binding.goal_version,
            "revision": binding.wait_revision, "checkpoint_id": binding.checkpoint_id,
            "state": live_ticket["state"], "drive": live_resume["drive"], "dispatch_paused": paused,
            "result_wait": pending,
        }
        return record, wait_snapshot

    def _evidence(self, evidence, permit, binding, events, approval, decision):
        artifact_id = permit["approval"]
        artifact = self.work.call("artifact", "show", artifact_id)
        require(artifact.get("artifact_id") == artifact_id and artifact.get("ticket_id") == permit["ticket"]
                and hex_id(evidence.get("artifact_sha256"), 64)
                and artifact.get("sha256") == evidence["artifact_sha256"], "reviewed artifact differs")
        if evidence.get("kind") == "reply":
            source.exact(evidence, REPLY_FIELDS, "protected reply authorization shape")
            reply = select_event(events, "ticket record-reply", evidence["event_sha256"])
            verified = event_payload(reply)
            require(reply.get("actor") == binding.owner and verified.get("ticket_id") == binding.ticket_id
                    and verified.get("answer_artifact") == artifact_id and verified.get("keep_waiting") is False
                    and artifact.get("kind") == "answer", "reviewed reply does not authorize this release")
            approval.update(decision_ref=verified.get("decision_ref"), answer_sha256=artifact["sha256"])
            return None

        source.exact(evidence, INSTRUCTION_FIELDS, "protected original instruction authorization shape")
        require(evidence["kind"] == source.INSTRUCTION and evidence["resolution_kind"] == RESOLUTION_KIND
                and artifact.get("kind") == "checkpoint" and artifact.get("producer") == binding.owner,
                "reviewed original instruction is incomplete")
        resolution = select_event(events, "human resolve", evidence["resolution_event_sha256"])
        require(lucy.original_resolution(resolution, events[0], binding.ticket_id, binding.goal_version)
                == (evidence["source_ref"], evidence["source_sha256"]),
                "reviewed original source differs from the native resolution")
        progress = [event for event in events if event.get("command") == "progress"
                    and event_payload(event).get("progress_artifact") == artifact_id]
        require(len(progress) == 1 and positive(resolution.get("event_seq"))
                and events[0].get("command") == "human create"
                and events[0]["event_seq"] < resolution["event_seq"] < progress[0]["event_seq"],
                "original instruction must resolve before the owner's progress proof")
        approval["approval_kind"] = source.INSTRUCTION
        return lucy.OriginalInstructionProof(
            version=1, status="approved", action="dailycheck-release", source_ref=evidence["source_ref"],
            source_sha256=evidence["source_sha256"], verified_by=evidence["verified_by"],
            verified_at=evidence["verified_at"], artifact_id=artifact_id, artifact_sha256=artifact["sha256"],
            first_event_sha256=lucy.instruction_event_digest(events[0]),
            resolution_event_sha256=evidence["resolution_event_sha256"],
            progress_event_sha256=lucy.instruction_event_digest(progress[0]), goal_sha256=decision["goal_sha256"],
            decisions_sha256=decision["decisions_sha256"], binding_sha256=digest(asdict(binding)),
            permit_sha256=digest(permit), valid_from=permit["issued_at"], expires_at=permit["expires_at"],
        )


def expected_delivery(record):
    approval, permit, binding = source.approval_and_binding(
        record, record["approval"]["target"]["attempt"], record["approval"]["issued_at"], fresh=False)
    require(approval["owner"] == binding.owner, "record owner changed")
    return {**bridge.admission_identity(permit, binding), "record_sha256": digest(record)}


class ManagedPublisher:
    """Write only a validated projection into the installed publisher's own directory."""

    def __init__(self, records):
        self.records = records

    def publish(self, record):
        attempt = record["approval"]["target"]["attempt"]
        directory = self.records.directory
        require(self.records.review is not None and self.records.uid == os.geteuid(),
                "existing protected publisher and independent review required")
        path = Path(directory) / (attempt + ".json")
        with lock_file(directory, attempt + ".publish.lock") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                old = self.records.read(attempt)
            except FileNotFoundError:
                pass
            else:
                require(old == record, "existing attempt record belongs to a different authority")
            save_file(path, record)
            require(self.records.read(attempt) == record, "protected published record readback differs")
        return expected_delivery(record)
