"""Fixed read ports for previously adjudicated DailyCheck release authorizations."""
from __future__ import annotations

import os
import pwd
import re
import stat
import sys
import time
from dataclasses import asdict, fields
from datetime import datetime
from itertools import pairwise
from pathlib import Path

from scripts.hosting import strict_json_loads
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import canonical, digest, hex_id, positive, require

VPS_PROFILE = Path("/etc/dailycheck-relay/lightweight-release-source.json")
MAX_RECORD = 32768
SCOPE = "dailycheck-production-release"
REPLY = {"decision_ref", "answer_sha256"}
INSTRUCTION = "original_instruction"
APPROVAL_METADATA = {"repository_id", "scope", "status", "paused", "owner", "step_id", "goal_version"}
BINDING_FIELDS = {field.name for field in fields(lucy.ResultWaitBinding)}
PROOF_FIELDS = {field.name for field in fields(lucy.OriginalInstructionProof)}
OWNER_RECORD = {"version", "approval", "binding", "proof"}
VPS_RECORD = OWNER_RECORD | {"administrator", "observed_at", "valid_until", "wait"}
REVIEW_METADATA = {"approval_ref", "head", "sha256"}
REVIEW_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{1,159}")


def exact(value, keys, message):
    require(isinstance(value, dict) and set(value) == keys, message)
    return value


def version(value):
    return type(value) is int and value == 1


def review_request(value):
    exact(value, {"approval_ref", "head"}, "review reference and exact version required")
    require(isinstance(value["approval_ref"], str) and REVIEW_REF.fullmatch(value["approval_ref"])
            and hex_id(value["head"], 40), "invalid review reference or version")
    return value


def reviewed(review, key):
    value = exact(review("review", review_request(key)), {
        "version", "approval_ref", "status", "scope", "owner", "goal_version", "goal_sha256",
        "decisions_sha256", "permit", "evidence",
    }, "protected independent review shape")
    permit = release.validate_permit(value["permit"])
    require(version(value["version"]) and value["status"] == "approved" and value["scope"] == SCOPE
            and value["approval_ref"] == key["approval_ref"] and permit["target"]["head"] == key["head"]
            and isinstance(value["owner"], str) and value["owner"] and positive(value["goal_version"])
            and hex_id(value["goal_sha256"], 64) and hex_id(value["decisions_sha256"], 64)
            and isinstance(value["evidence"], dict), "independent review is inactive or differs")
    return value


def native_reference(key):
    match = re.fullmatch(r"(W2-[0-9]{6}-[A-F0-9]{8}):([1-9][0-9]*)", review_request(key)["approval_ref"])
    require(match is not None, "release authorization must name the original Lucy event")
    return match[1], int(match[2])


def event_payload(event):
    payload = strict_json_loads(event["payload_json"])
    require(isinstance(payload, dict), "native event payload is not an object")
    return payload


def resolution_packet(event):
    if event["command"] != "human resolve":
        return None
    note = event_payload(event).get("resolution")
    if not isinstance(note, str) or not note.lstrip().startswith("{"):
        return None
    try:
        packet = strict_json_loads(note)
    except ValueError:
        return None
    return packet if isinstance(packet, dict) else None


def release_projection(event):
    packet = resolution_packet(event)
    return packet if packet is not None and packet.get("kind") == "dailycheck_release_binding" else None


def exact_scope_deadline(scope, head):
    require(isinstance(scope, dict) and set(scope) in ({"action", "head"}, {"action", "head", "expires_at"})
            and scope["action"] == SCOPE and scope["head"] == head, "original instruction scope differs")
    deadline = scope.get("expires_at")
    require("expires_at" not in scope or positive(deadline), "original authorization deadline is invalid")
    return deadline


def authority_event(event):
    command = event["command"]
    return command.startswith("human ") or command in {
        "ticket record-reply", "ticket edit", "handoff", "accept", "decline", "revoke", "advance", "finish",
    }


def release_review_digest(events, decisions):
    """Commit to the control history after the original source and before its binding."""
    return digest({"events": [lucy.instruction_event_digest(e) for e in events if authority_event(e)],
                   "decisions": decisions})


def accepted_progress(events, artifact_id):
    return [event for event in events if event["command"] == "progress"
            and event_payload(event).get("progress_artifact") == artifact_id]


def check_release_projection(event, packet, original, earlier, decisions, ticket, head):
    fields = {"version", "kind", "verified_by", "ticket_id", "goal_version", "action",
              "source_event_seq", "source_event_sha256", "reviewed_history_sha256",
              "head", "base", "tree", "acceptance_event_seq", "acceptance_artifact", "acceptance_sha256"}
    details = event_payload(event)
    escalation = details.get("escalation_id")
    require(set(packet) in (fields, fields | {"expires_at"}) and version(packet["version"])
            and event.get("actor") == "human" and event["actor"] == original["actor"]
            and details.get("ticket_id") == ticket["ticket_id"] and isinstance(escalation, str)
            and re.fullmatch(r"E-[0-9a-f]{32}", escalation)
            and packet["verified_by"] == "JARVIS" and packet["action"] == SCOPE
            and packet["ticket_id"] == ticket["ticket_id"] and positive(packet["goal_version"])
            and packet["goal_version"] == ticket["goal_version"]
            and positive(packet["source_event_seq"]) and packet["source_event_seq"] == original["event_seq"]
            and packet["source_event_sha256"] == lucy.instruction_event_digest(original)
            and ("expires_at" not in packet or positive(packet["expires_at"])),
            "release binding does not attest the original formal authorization")
    require(packet["head"] == head and all(hex_id(packet[field], 40) for field in ("head", "base", "tree")),
            "release binding version differs")
    require(packet["reviewed_history_sha256"] == release_review_digest(earlier, decisions),
            "Lucy authority changed or was superseded since source review")
    artifact = packet["acceptance_artifact"]
    require(isinstance(artifact, str) and re.fullmatch(r"A-[0-9a-f]{32}", artifact)
            and hex_id(packet["acceptance_sha256"], 64) and positive(packet["acceptance_event_seq"]),
            "engineering acceptance identity is incomplete")
    progress = accepted_progress(earlier, artifact)
    require(len(progress) == 1 and progress[0]["event_seq"] == packet["acceptance_event_seq"]
            and progress[0].get("actor") == ticket["assignee"]
            and event_payload(progress[0]).get("ticket_id") == ticket["ticket_id"]
            and event_payload(progress[0]).get("step_id") == ticket["current_step_id"],
            "release binding requires one exact engineering acceptance")


def native_authority(key, native):
    """Resolve one live binding, or the original exact-scope authority."""
    ticket_id, seq = native_reference(key)
    ticket, decisions, events = (native.get(field) for field in ("ticket", "decisions", "events"))
    require(isinstance(ticket, dict) and ticket.get("ticket_id") == ticket_id
            and isinstance(decisions, list) and isinstance(events, list), "formal Lucy authority is missing")
    require(all(isinstance(row, dict) and row.get("ticket_id") == ticket_id
                and positive(row.get("event_seq")) and isinstance(row.get("command"), str) for row in events)
            and all(a["event_seq"] < b["event_seq"] for a, b in pairwise(events)),
            "invalid Lucy event history")
    selected = [row for row in events if row["event_seq"] == seq]
    require(len(selected) == 1, "original Lucy authorization event is absent or ambiguous")
    original = event = selected[0]
    projections = [(row, packet) for row in events if row["event_seq"] > seq
                   and (packet := release_projection(row)) is not None and packet.get("source_event_seq") == seq]
    require(len(projections) <= 1, "original authorization already has a release binding")
    require(all(isinstance(row, dict) and row.get("ticket_id") == ticket_id
                and epoch(row["at_utc"]) > 0 for row in decisions), "invalid Lucy decisions")
    if projections:
        event, packet = projections[0]
        lucy.original_resolution(original, events[0], ticket_id, ticket["goal_version"])
        original_packet = strict_json_loads(event_payload(original)["resolution"])
        if "dailycheck_release" in original_packet:
            deadline = exact_scope_deadline(original_packet["dailycheck_release"], key["head"])
            require(deadline is None or (positive(packet.get("expires_at")) and packet["expires_at"] <= deadline),
                    "release binding extends the original authorization deadline")
        else:
            directive = re.fullmatch(r"dailycheck-production-release ([0-9a-f]{40})",
                                     original_packet["source"]["text"].strip())
            require(directive is None or directive[1] == key["head"], "original instruction scope differs")
        earlier = [row for row in events if seq < row["event_seq"] < event["event_seq"]]
        require(not any((resolved := resolution_packet(row)) is not None
                        and resolved.get("kind") == "dailycheck_release_revocation"
                        and resolved.get("source_event_seq") == seq for row in earlier),
                "original Lucy authorization was revoked")
        check_release_projection(event, packet, original, earlier, decisions, ticket, key["head"])
    else:
        require(all(epoch(row["at_utc"]) <= epoch(event["at_utc"]) for row in decisions),
                "original Lucy authorization changed or was superseded")
    require(not any(row["event_seq"] > event["event_seq"] and authority_event(row) for row in events),
            "original Lucy authorization changed or was superseded")
    return event, {
        **key, "event_sha256": lucy.instruction_event_digest(event),
        "goal_sha256": lucy.instruction_goal_digest(ticket, native.get("criteria")),
        "decisions_sha256": digest(decisions),
    }


def epoch(value):
    require(isinstance(value, str) and value.endswith("Z"), "invalid protected wait time")
    return datetime.fromisoformat(value[:-1] + "+00:00").timestamp()


def private_document(path, uid, *, anchor=None):
    path = protected_path(Path(path), uid, anchor=anchor, private=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600, "invalid protected source publisher or file")
        raw = stream.read(MAX_RECORD + 1)
        after = os.fstat(stream.fileno())
        require((info.st_size, info.st_mtime_ns, info.st_ctime_ns) ==
                (after.st_size, after.st_mtime_ns, after.st_ctime_ns), "protected source changed while reading")
    value = strict_json_loads(raw, max_bytes=MAX_RECORD)
    require(isinstance(value, dict), "invalid protected source document")
    return value


def approval_and_binding(record, attempt, now, *, fresh):
    approval = record["approval"]
    require(isinstance(approval, dict) and version(approval.get("version"))
            and approval.get("repository_id") == release.REPOSITORY_ID
            and approval.get("scope") == SCOPE and approval.get("status") == "approved"
            and approval.get("paused") is False and isinstance(approval.get("owner"), str) and approval["owner"]
            and isinstance(approval.get("step_id"), str) and approval["step_id"]
            and positive(approval.get("goal_version")), "adjudicated release approval is inactive")
    instruction = approval.get("approval_kind") == INSTRUCTION
    if not instruction:
        ref = approval.get("decision_ref")
        require(isinstance(ref, str) and re.fullmatch(r"codex:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", ref)
                and hex_id(approval.get("answer_sha256"), 64), "adjudicated reply identity is incomplete")
    metadata = APPROVAL_METADATA | ({"approval_kind"} if instruction else REPLY)
    require(metadata <= approval.keys(), "invalid adjudicated approval projection")
    permit = release.validate_permit({key: val for key, val in approval.items() if key not in metadata})
    require(permit["target"]["attempt"] == attempt and permit["issued_at"] <= now
            and (not fresh or now < permit["expires_at"]), "adjudicated permit is outside its window")
    binding = lucy.ResultWaitBinding(**exact(record["binding"], BINDING_FIELDS, "invalid protected wait binding"))
    require(binding.ticket_id == permit["ticket"] and binding.owner == approval["owner"]
            and binding.step_id == approval["step_id"] and positive(binding.goal_version)
            and binding.goal_version == approval["goal_version"] and positive(binding.wait_revision)
            and isinstance(binding.checkpoint_id, str) and re.fullmatch(r"P-[0-9a-f]{32}", binding.checkpoint_id),
            "protected wait does not bind the adjudicated release")
    fallback = epoch(binding.fallback_at_utc)
    require(not fresh or now < fallback, "formal result wait fallback elapsed")
    return approval, permit, binding


def instruction_proof(value, approval, permit, binding, now):
    if approval.get("approval_kind") != INSTRUCTION:
        require(value is None, "reply approval has an unexpected instruction proof")
        return None
    require(isinstance(value, dict) and set(value) in (PROOF_FIELDS, PROOF_FIELDS - {"resolution_event_sha256"}),
            "invalid adjudicated instruction proof")
    proof = lucy.OriginalInstructionProof(**value)
    require(version(proof.version) and proof.status == "approved" and proof.action == "dailycheck-release"
            and isinstance(proof.source_ref, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*:[!-~]{1,256}", proof.source_ref)
            and positive(proof.verified_at) and proof.verified_at <= now and proof.verified_by == binding.owner
            and all(hex_id(getattr(proof, key), 64) for key in (
                "source_sha256", "artifact_sha256", "first_event_sha256", "progress_event_sha256",
                "goal_sha256", "decisions_sha256", "binding_sha256", "permit_sha256",
            ))
            and proof.artifact_id == permit["approval"] and proof.permit_sha256 == digest(permit)
            and proof.binding_sha256 == digest(asdict(binding))
            and (proof.resolution_event_sha256 is None or hex_id(proof.resolution_event_sha256, 64))
            and positive(proof.valid_from) and positive(proof.expires_at)
            and proof.valid_from == permit["issued_at"] and proof.expires_at == permit["expires_at"],
            "adjudicated instruction proof is inactive or changed")
    return proof


def verify_review_binding(value, current, attempt, *, now=None):
    authority = value["authority"]
    require(version(value["version"]) and authority == {
        "approval_ref": current["approval_ref"], "head": current["permit"]["target"]["head"], "sha256": digest(current)
    } and current["permit"]["target"]["attempt"] == attempt, "protected independent review changed")
    _, permit, binding = approval_and_binding(value, attempt, int(time.time()) if now is None else now, fresh=False)
    require(permit == current["permit"] and binding.owner == current["owner"]
            and binding.goal_version == current["goal_version"], "record differs from independent review")
    evidence = current["evidence"]
    if value["approval"].get("approval_kind") == INSTRUCTION:
        proof = value["proof"]
        require(evidence.get("kind") == INSTRUCTION and isinstance(proof, dict)
                and hex_id(proof.get("resolution_event_sha256"), 64)
                and all(proof.get(key) == evidence.get(key) for key in (
                    "source_ref", "source_sha256", "verified_by", "verified_at", "artifact_sha256",
                    "resolution_event_sha256",
                )) and proof.get("goal_sha256") == current["goal_sha256"]
                and proof.get("decisions_sha256") == current["decisions_sha256"],
                "managed original instruction differs from the formal human resolution")
    else:
        require(evidence.get("kind") == "reply" and value["proof"] is None
                and value["approval"].get("answer_sha256") == evidence.get("artifact_sha256"),
                "managed reply differs from the exact reviewed answer")


class Records:
    """Read one publisher-owned private record; request data selects only the attempt."""

    def __init__(self, directory, uid, keys, *, anchor=None, review=None):
        self.directory = protected_path(Path(directory), uid, anchor=anchor, private=True)
        require(self.directory.is_dir(), "protected source directory is unavailable")
        self.uid, self.keys, self.anchor = uid, keys, anchor
        self.review = review

    def read(self, attempt):
        require(hex_id(attempt, 32), "invalid source request ID")
        value = private_document(self.directory / f"{attempt}.json", self.uid, anchor=self.anchor)
        keys = self.keys | ({"authority"} if self.review else set())
        require(set(value) == keys or (self.review is None and self.keys == OWNER_RECORD
                and set(value) == keys | {"native"}), "unexpected protected source record fields")
        require(version(value["version"]), "invalid protected source record version")
        if self.review is not None:
            authority = exact(value["authority"], REVIEW_METADATA, "protected record has no review binding")
            key = {field: authority[field] for field in ("approval_ref", "head")}
            current = reviewed(self.review, key)
            verify_review_binding(value, current, attempt)
        return value


class OwnerSource:
    def __init__(self, records, owner, work_v2, *, clock=time.time, native_only=False):
        self.records, self.owner, self.work_v2, self.clock = records, owner, work_v2, clock
        self.native_only = native_only

    def _read(self, attempt, *, fresh):
        record = self.records.read(attempt)
        now = int(self.clock())
        approval, permit, binding = approval_and_binding(record, attempt, now, fresh=fresh)
        require(binding.owner == self.owner and (not self.native_only or "native" in record),
                "protected record does not bind the installed Lucy owner and source")
        return record, approval, permit, binding, instruction_proof(record["proof"], approval, permit, binding, now)

    def proof(self, attempt):
        try:
            original, _, _, _, proof = self._read(attempt, fresh=False)
        except FileNotFoundError:
            return None
        require(self.records.read(attempt) == original, "owner instruction authority changed")
        return proof

    def approval(self, attempt):
        record, approval, permit, binding, proof = self._read(attempt, fresh=True)
        # Use the same live, native evidence checks as the owner result path.
        bridge = lucy.LucyReleaseBridge(
            work_v2=self.work_v2, owner=self.owner, result_directory=".",
            permit_reader=lambda _: permit, binding_reader=lambda _: binding,
            start_reader=None, relay_reader=None, report_reader=None, runtime_reader=None,
            github=None, report_actor_id=permit["actor_id"], clock=self.clock,
            instruction_proof_reader=self.proof if proof is not None else None,
        )
        if "native" in record:
            key = {field: record["native"][field] for field in ("approval_ref", "head")}
            args = ("ticket", "show", permit["ticket"], "--decisions", "--events", "--checkpoints")
            event, authority = native_authority(key, self.work_v2.call(*args))
            require(authority == record["native"] and key["head"] == permit["target"]["head"],
                    "original Lucy release authorization changed")
        snapshot = bridge._ticket(binding)
        ticket, resume, checkpoint, events, paused = snapshot
        wait = bridge._wait(permit, binding, ticket, resume, checkpoint)
        require(not paused and wait["outcome"] is None, "formal owner result wait is inactive")
        replies = [reply for event, reply in events if event["command"] == "ticket record-reply"
                   and reply.get("answer_artifact") == permit["approval"]]
        if proof is None:
            require(len(replies) == 1 and replies[0].get("decision_ref") == approval["decision_ref"]
                    and replies[0].get("keep_waiting") is False, "formal reply differs from protected approval")
            artifact = self.work_v2.call("artifact", "show", permit["approval"])
            require(artifact.get("artifact_id") == permit["approval"] and artifact.get("ticket_id") == permit["ticket"]
                    and artifact.get("kind") == "answer" and artifact.get("sha256") == approval["answer_sha256"],
                    "formal answer artifact differs from protected approval")
        else:
            require(not replies, "original instruction cannot replace the formal reply")
        require(bridge._approved(permit, binding, events, int(self.clock()) if proof else permit["issued_at"]),
                "formal owner approval is unconfirmed")
        require(bridge._ticket(binding) == snapshot and self._read(attempt, fresh=True)[0] == record,
                "owner approval or result wait changed")
        if "native" in record:
            require(native_authority(key, self.work_v2.call(*args)) == (event, authority),
                    "original Lucy release authorization changed during readback")
        return approval


class VpsSource:
    def __init__(self, records, administrator, *, clock=time.time):
        self.records, self.administrator, self.clock = records, administrator, clock

    def validate_snapshot(self, record, attempt, now):
        require(record["administrator"] == self.administrator and positive(record["observed_at"])
                and positive(record["valid_until"]) and record["observed_at"] <= now < record["valid_until"],
                "independent administrator attestation is inactive")
        approval, permit, binding = approval_and_binding(record, attempt, now, fresh=True)
        require(permit["issued_at"] <= record["observed_at"]
                and record["valid_until"] <= min(permit["expires_at"], epoch(binding.fallback_at_utc)),
                "independent wait snapshot exceeds formal authority")
        expected_wait = {
            "ticket_id": binding.ticket_id, "assignee": binding.owner, "step_id": binding.step_id,
            "goal_version": binding.goal_version, "revision": binding.wait_revision, "checkpoint_id": binding.checkpoint_id,
            "state": "in_progress", "drive": "at", "dispatch_paused": False, "result_wait": {
                "run_id": f"dailycheck-release:{attempt}", "candidate": permit["target"]["head"],
                "wait_revision": binding.wait_revision, "fallback_at_utc": binding.fallback_at_utc,
                "outcome": None, "evidence": None, "recorded_at_utc": None,
            },
        }
        require(canonical(record["wait"]) == canonical(expected_wait), "independent formal wait snapshot differs")
        proof = instruction_proof(record["proof"], approval, permit, binding, record["observed_at"])
        return approval, binding, proof

    def _read(self, attempt):
        record = self.records.read(attempt)
        validated = self.validate_snapshot(record, attempt, int(self.clock()))
        require(self.records.read(attempt) == record and int(self.clock()) < record["valid_until"],
                "independent administrator source changed")
        return validated

    def proof(self, attempt):
        return self._read(attempt)[2]

    def admission(self, attempt):
        approval, binding, _ = self._read(attempt)
        return {"approval": approval, "binding": asdict(binding)}


def installed_owner():
    require(sys.platform == "darwin" and os.geteuid() != 0, "existing owner identity required")
    uid = os.geteuid()
    profile = private_document(lucy.owner_profile("owner-source.json"), uid)
    keys = {"version", "owner", "workspace", "records"}
    require(set(profile) == keys, "invalid installed owner source profile")
    require(version(profile["version"]) and isinstance(profile["owner"], str) and bool(profile["owner"])
            and Path.cwd() == protected_path(Path(profile["workspace"]), uid),
            "registered owner source workspace required")
    return OwnerSource(Records(profile["records"], uid, OWNER_RECORD), profile["owner"], lucy.WorkV2(), native_only=True)


def installed_vps():
    require(sys.platform == "linux" and os.geteuid() == 0, "existing relay identity required")
    profile = private_document(VPS_PROFILE, 0)
    keys = {"version", "administrator", "records"}
    require(set(profile) in (keys, keys | {"review"}), "invalid installed administrator source profile")
    require(version(profile["version"]) and isinstance(profile["administrator"], str)
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", profile["administrator"]),
            "existing administrator account required")
    account = pwd.getpwnam(profile["administrator"])
    # The kernel owner of the directory and each file must match the
    # installation's existing account. The JSON label is never its identity.
    return VpsSource(Records(profile["records"], account.pw_uid, VPS_RECORD, review=installed_review(profile)),
                     account.pw_name)


def installed_review(profile):
    if "review" not in profile:
        return None
    from scripts.prod_agent.lightweight_release_issuer import InstalledPort

    return InstalledPort(profile["review"])


def owner_instruction_proof(attempt):
    """Optional result-bridge reader using the same fixed owner authority."""
    try:
        return installed_owner().proof(attempt)
    except FileNotFoundError:
        return None


def serve(side, argv, stdin, stdout):
    require(len(argv) == 1, "fixed source mode required")
    mode = argv[0]
    allowed = {"owner": {"approval", "instruction-proof"}, "vps": {"admission", "instruction-proof"}}
    require(side in allowed and mode in allowed[side], "unsupported fixed source mode")
    body = exact(strict_json_loads(stdin.read(8193), max_bytes=8192), {"request_id"}, "fixed source request required")
    attempt = body["request_id"]
    require(hex_id(attempt, 32), "invalid source request ID")
    source = installed_owner() if side == "owner" else installed_vps()
    if mode == "instruction-proof":
        proof = source.proof(attempt)
        data = {"proof": asdict(proof) if proof else None}
    elif mode == "approval":
        data = source.approval(attempt)
    else:
        data = source.admission(attempt)
    stdout.write(canonical(data) + b"\n")
    stdout.flush()


def main():
    require(sys.flags.isolated and len(sys.argv) == 3, "installed isolated source entry required")
    serve(sys.argv[1], sys.argv[2:], sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # The port's caller gets a bounded status only. Raw authorization and
        # provenance never enter diagnostics or an owner-run request.
        sys.stdout.buffer.write(b'{"status":"source_denied_or_unconfirmed"}\n')
        raise SystemExit(1) from None
