"""Owner-bound work-v2 approval and terminal receipt bridge for DailyCheck."""
from __future__ import annotations

import fcntl
import hashlib
import os
import pwd
import re
import stat
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from scripts.hosting import strict_json_loads
from scripts.prod_agent import lightweight_release_request as request
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import (
    canonical,
    digest,
    hex_id,
    lock_file,
    positive,
    require,
    save_file,
)

APPROVAL_QUERY = {"version", "nonce", "attempt", "ticket", "approval", "permit_sha256"}
RESULT_FIELDS = {"run_id", "candidate", "outcome", "evidence"}
TERMINAL_FIELDS = {"outcome", "phase", "target", "receipt", "publication", "actual_main", "result"}
WAKE_FIELDS = RESULT_FIELDS | {"wait_revision", "fallback_at_utc", "recorded_at_utc"}


def owner_home() -> Path:
    try:
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    except KeyError as exc:
        raise ValueError("registered Lucy account has no system user record") from exc
    require(home.is_absolute(), "registered Lucy account requires an absolute home")
    return home


def lucy_root() -> Path:
    return owner_home() / "Library/Application Support/LucyV2"


def owner_profile(name: str) -> Path:
    return lucy_root() / "dailycheck-release-bridge" / name


@dataclass(frozen=True)
class ResultWaitBinding:
    """Receipt pinned by the installed original owner when registering the wait."""

    ticket_id: str
    owner: str
    step_id: str
    goal_version: int
    checkpoint_id: str
    wait_revision: int
    fallback_at_utc: str


@dataclass(frozen=True)
class OriginalInstructionProof:
    """Current attestation from the protected issuer, never from the release wire."""

    version: int
    status: str
    action: str
    source_ref: str
    source_sha256: str
    verified_by: str
    verified_at: int
    artifact_id: str
    artifact_sha256: str
    first_event_sha256: str
    progress_event_sha256: str
    goal_sha256: str
    decisions_sha256: str
    binding_sha256: str
    permit_sha256: str
    valid_from: int
    expires_at: int
    resolution_event_sha256: str | None = None


def instruction_event_digest(event):
    """Digest an official ticket event using the original CLI payload bytes."""
    fields = ("event_seq", "ticket_id", "actor", "command", "revision_after", "at_utc", "payload_json")
    require(isinstance(event, dict) and all(field in event for field in fields),
            "original instruction event identity is missing")
    return digest({field: event[field] for field in fields})


def original_resolution(event, first, ticket_id, goal_version):
    """Verify the native original-source packet, returning only its digest and locator."""
    require(event.get("actor") == "human" and event.get("command") == "human resolve"
            and event.get("ticket_id") == ticket_id and first.get("ticket_id") == ticket_id
            and first.get("actor") == "human" and first.get("command") == "human create"
            and first["event_seq"] < event["event_seq"], "original human resolution event differs")
    event_data = strict_json_loads(event["payload_json"])
    require(isinstance(event_data, dict) and event_data.get("ticket_id") == ticket_id
            and isinstance(event_data.get("escalation_id"), str)
            and re.fullmatch(r"E-[0-9a-f]{32}", event_data["escalation_id"])
            and isinstance(event_data.get("resolution"), str), "original human resolution payload differs")
    resolved = strict_json_loads(event_data["resolution"])
    require(isinstance(resolved, dict)
            and {key for key in ("kind", "type") if key in resolved} in ({"kind"}, {"type"})
            and resolved.get("kind", resolved.get("type")) == "existing_authorization_source"
            and resolved.get("verified_by") == "JARVIS" and resolved.get("ticket_id") == ticket_id
            and positive(resolved.get("goal_version")) and resolved["goal_version"] == goal_version,
            "resolution is not the registered JARVIS authorization source")
    created = resolved.get("create_event")
    if isinstance(created, dict):
        allowed = {"event_seq", "ticket_id", "actor", "command", "revision_after", "at_utc"}
        require("event_seq" in created and created.keys() <= allowed
                and all(created[key] == first[key] for key in created), "original create event differs")
        created = created["event_seq"]
    require(positive(created) and created == first["event_seq"], "original create event differs")
    item = resolved.get("source")
    require(isinstance(item, dict) and set(item) == {
        "thread_id", "turn_id", "timestamp_utc", "role", "line", "text_sha256", "record_sha256", "text",
    } and item["role"] == "user" and positive(item["line"])
        and all(isinstance(item[k], str) and re.fullmatch(r"[A-Za-z0-9_-]+", item[k]) for k in ("thread_id", "turn_id"))
        and isinstance(item["text"], str) and bool(item["text"].strip())
        and isinstance(item["timestamp_utc"], str) and hex_id(item["text_sha256"], 64)
        and hex_id(item["record_sha256"], 64), "original user-source structure differs")
    original_time = datetime.fromisoformat(item["timestamp_utc"].replace("Z", "+00:00"))
    event_time = datetime.fromisoformat(event["at_utc"].replace("Z", "+00:00"))
    require(original_time.utcoffset() is not None and event_time.utcoffset() is not None
            and original_time.utcoffset().total_seconds() == 0
            and event_time.utcoffset().total_seconds() == 0 and original_time <= event_time,
            "original user-source time differs")
    source_ref = f"codex:{item['thread_id']}:{item['turn_id']}"
    checksum = hashlib.sha256(item["text"].encode("utf-8")).hexdigest()
    require(item["text_sha256"] == checksum and resolved.get("source_sha256", checksum) == checksum
            and resolved.get("source_ref", source_ref) == source_ref, "original user-source digest or locator differs")
    return source_ref, checksum


def instruction_goal_digest(ticket, criteria):
    """Bind the goal and acceptance definitions independently of progress status."""
    fields = ("criterion_id", "text", "check_kind", "label")
    require(isinstance(ticket.get("objective"), str) and ticket["objective"].strip()
            and positive(ticket.get("goal_version")) and isinstance(criteria, list) and bool(criteria)
            and all(isinstance(row, dict) and all(field in row for field in fields)
                    and row.get("ticket_id") == ticket.get("ticket_id")
                    and isinstance(row["criterion_id"], str) and bool(row["criterion_id"])
                    and isinstance(row["text"], str) and bool(row["text"])
                    and row["check_kind"] in ("manual", "artifact")
                    and (row["label"] is None or isinstance(row["label"], str)) for row in criteria),
            "original instruction goal definition is missing")
    require(len({row["criterion_id"] for row in criteria}) == len(criteria),
            "original instruction goal criteria are ambiguous")
    ordered = sorted(criteria, key=lambda row: row["criterion_id"])
    return digest({"objective": ticket["objective"], "goal_version": ticket["goal_version"],
                   "criteria": [{field: row[field] for field in fields} for row in ordered]})


class WorkV2:
    """Use the installed launcher identity and state. Test paths are injected in process."""

    def __init__(self, executable=None, state=None):
        if executable is None or state is None:
            root = lucy_root()
            if executable is None:
                executable = root / "bin/work-v2"
            if state is None:
                state = root / "state"
        self.executable, self.state = Path(executable), Path(state)
        require(self.executable.is_absolute() and self.state.is_absolute(),
                "absolute work-v2 executable and state are required")

    def call(self, *args):
        command = subprocess.run(
            [str(self.executable), "--state", str(self.state), *args],
            capture_output=True, timeout=15, check=False,
        )
        require(command.returncode == 0, f"work-v2 {args[0]} failed (exit {command.returncode})")
        response = strict_json_loads(command.stdout)
        require(isinstance(response, dict) and response.get("ok") is True
                and isinstance(response.get("data"), dict), f"work-v2 {args[0]} receipt is unconfirmed")
        return response["data"]

    def approval_artifact(self, ticket_id, artifact_id):
        return self._verified_artifact(ticket_id, artifact_id, kind="answer")

    def instruction_artifact(self, ticket_id, artifact_id, *, producer, sha256):
        self._verified_artifact(ticket_id, artifact_id, kind="checkpoint", producer=producer, sha256=sha256)

    def _verified_artifact(self, ticket_id, artifact_id, *, kind, producer=None, sha256=None):
        require(isinstance(artifact_id, str) and re.fullmatch(r"A-[0-9a-f]{32}", artifact_id),
                "formal approval has no artifact identity")
        artifact = self.call("artifact", "show", artifact_id)
        sha = artifact.get("sha256")
        require(artifact.get("artifact_id") == artifact_id and artifact.get("ticket_id") == ticket_id
                and artifact.get("kind") == kind and hex_id(sha, 64)
                and (producer is None or artifact.get("producer") == producer)
                and (sha256 is None or sha == sha256),
                "formal approval artifact identity is unconfirmed")
        path = self.state / "store" / "sha256" / sha[:2] / sha
        require(artifact.get("path") == str(path), "formal approval artifact path changed")
        # artifact show verified the immutable blob. Check the same bytes again
        # through a no-follow descriptor after the CLI exits.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            info = os.fstat(file.fileno())
            require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o222,
                    "formal approval artifact is mutable")
            if kind == "answer":
                raw = file.read(8193)
                matches = len(raw) <= 8192 and hashlib.sha256(raw).hexdigest() == sha
            else:
                checksum = hashlib.sha256()
                for block in iter(lambda: file.read(65536), b""):
                    checksum.update(block)
                matches = checksum.hexdigest() == sha
        require(matches, "formal approval artifact content changed")
        if kind == "answer":
            return raw


class ResultRecordUnconfirmed(ValueError):
    def __init__(self, recorded):
        super().__init__("Lucy result record response is unconfirmed; reconcile the original attempt")
        self.recorded = recorded


class LucyReleaseBridge:
    """Installed owner bridge with a private per-attempt result submission journal."""

    def __init__(self, *, work_v2, owner, result_directory, permit_reader, binding_reader,
                 start_reader, relay_reader, report_reader, runtime_reader, github, report_actor_id,
                 instruction_proof_reader=None, clock=time.time):
        require(bool(owner) and positive(report_actor_id), "protected owner and report actor required")
        self.work_v2 = work_v2
        self.owner = owner
        self.result_directory = Path(result_directory)
        self.permit_reader = permit_reader
        self.binding_reader = binding_reader
        self.start_reader = start_reader
        self.relay_reader = relay_reader
        self.report_reader = report_reader
        self.runtime_reader = runtime_reader
        self.github = github
        self.report_actor_id = report_actor_id
        self.instruction_proof_reader = instruction_proof_reader
        self.clock = clock

    def _release(self, attempt):
        require(hex_id(attempt, 32), "invalid release attempt")
        permit = request.validate_permit(self.permit_reader(attempt))
        require(permit["target"]["attempt"] == attempt, "protected release permit mismatch")
        binding = self.binding_reader(attempt)
        require(isinstance(binding, ResultWaitBinding) and binding.ticket_id == permit["ticket"]
                and binding.owner == self.owner and positive(binding.wait_revision)
                and positive(binding.goal_version) and bool(binding.step_id)
                and bool(binding.checkpoint_id) and bool(binding.fallback_at_utc),
                "protected result_wait binding mismatch")
        return permit, binding

    def _ticket(self, binding):
        data = self.work_v2.call("ticket", "show", binding.ticket_id, "--events", "--checkpoints")
        ticket, events, checkpoints = (data.get(key) for key in ("ticket", "events", "checkpoints"))
        resume = self.work_v2.call("resume", binding.ticket_id)
        require(isinstance(ticket, dict) and isinstance(events, list) and isinstance(checkpoints, list)
                and checkpoints and all(isinstance(row, dict) for row in checkpoints),
                "work-v2 ticket show requires ticket, events and checkpoints")
        require(ticket.get("ticket_id") == resume.get("ticket_id") == binding.ticket_id
                and ticket.get("assignee") == resume.get("assignee") == self.owner
                and positive(ticket.get("goal_version")) and ticket["goal_version"] == binding.goal_version
                and positive(ticket.get("revision")) and ticket["revision"] == resume.get("revision")
                and ticket.get("current_step_id") == resume.get("step_id")
                and "drive" in ticket and "drive" in resume and ticket["drive"] == resume["drive"],
                "Lucy owner, goal, revision or state is unconfirmed")
        paused = resume.get("dispatch_paused", False)
        require(type(paused) is bool, "invalid Lucy dispatch_paused field")
        ordered = []
        last = 0
        for event in events:
            require(isinstance(event, dict), "invalid Lucy ticket event")
            seq = event.get("event_seq")
            require(event.get("ticket_id") == binding.ticket_id and positive(seq) and seq > last
                    and isinstance(event.get("command"), str), "invalid Lucy ticket event history")
            if event["command"] in {"checkpoint", "ticket record-reply", "result record"}:
                data = strict_json_loads(event["payload_json"])
                require(isinstance(data, dict), "invalid Lucy ticket event payload")
                ordered.append((event, data))
            last = seq
        return ticket, resume, checkpoints[-1], ordered, paused

    def _wait(self, permit, binding, ticket, resume, checkpoint):
        require(checkpoint.get("checkpoint_id") == binding.checkpoint_id
                and checkpoint.get("ticket_id") == binding.ticket_id
                and checkpoint.get("step_id") == binding.step_id and checkpoint.get("then_mode") == "at"
                and checkpoint.get("by_role") == self.owner, "Lucy result_wait checkpoint changed")
        wait = resume.get("result_wait")
        require(isinstance(wait, dict) and set(wait) == WAKE_FIELDS
                and wait["run_id"] == f"dailycheck-release:{permit['target']['attempt']}"
                and wait["candidate"] == permit["target"]["head"]
                and type(wait["wait_revision"]) is int and wait["wait_revision"] == binding.wait_revision
                and wait["fallback_at_utc"] == binding.fallback_at_utc,
                "Lucy result_wait fields or binding mismatch")
        if wait["outcome"] is None:
            require(wait["evidence"] is None and wait["recorded_at_utc"] is None
                    and ticket.get("state") == "in_progress" and ticket["revision"] == binding.wait_revision
                    and ticket["current_step_id"] == binding.step_id and ticket["drive"] == "at"
                    and ticket.get("drive_at_utc") == binding.fallback_at_utc,
                    "Lucy result_wait is no longer current")
        return wait

    def _approved(self, permit, binding, events, cutoff):
        # The protected external authority adjudicates the exact permit scope.
        # The native event authenticates the answer artifact selected by it.
        replies = [(event, data) for event, data in events
                   if event["command"] == "ticket record-reply"
                   and data.get("answer_artifact") == permit["approval"]]
        if not replies:
            return self._instruction_approved(permit, binding, cutoff)
        if len(replies) != 1:
            return False
        event, reply = replies[0]
        escalation = reply.get("escalation_id")
        approval_checkpoint = reply.get("checkpoint_id")
        wait_sources = [entry for entry, data in events if entry["command"] == "checkpoint"
                        and entry["event_seq"] < event["event_seq"] and entry.get("actor") == self.owner
                        and data.get("checkpoint_id") == approval_checkpoint
                        and data.get("escalation_id") == escalation and data.get("drive") == "human"]
        if not (isinstance(approval_checkpoint, str) and isinstance(escalation, str)
                and re.fullmatch(r"E-[0-9a-f]{32}", escalation) and wait_sources):
            return False
        waits = [(entry, data) for entry, data in events if entry["command"] == "checkpoint"
                 and data.get("checkpoint_id") == binding.checkpoint_id]
        require(len(waits) == 1, "formal Lucy result_wait checkpoint event is missing")
        wait_event, wait = waits[0]
        wait_result = wait.get("result_wait") or {}
        require(wait_event.get("actor") == self.owner and wait.get("revision") == binding.wait_revision
                and wait.get("drive") == "at" and wait_result.get("wait_revision") == binding.wait_revision
                and wait_result.get("fallback_at_utc") == binding.fallback_at_utc
                and wait_result.get("run_id") == f"dailycheck-release:{permit['target']['attempt']}"
                and wait_result.get("candidate") == permit["target"]["head"],
                "formal Lucy result_wait checkpoint event differs from the protected binding")
        if event["event_seq"] >= wait_event["event_seq"]:
            return False
        source = reply.get("decision_ref")
        recorded_at = event.get("at_utc")
        if not (event.get("actor") == self.owner and reply.get("ticket_id") == binding.ticket_id
                and isinstance(recorded_at, str) and recorded_at.endswith("Z")
                and int(datetime.fromisoformat(recorded_at.replace("Z", "+00:00")).timestamp()) <= cutoff
                and isinstance(source, str) and re.fullmatch(r"codex:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", source)):
            return False
        self.work_v2.approval_artifact(binding.ticket_id, permit["approval"])
        return True

    def _instruction_approved(self, permit, binding, cutoff):
        if self.instruction_proof_reader is None:
            return False
        attempt = permit["target"]["attempt"]
        proof = self.instruction_proof_reader(attempt)
        if not (isinstance(proof, OriginalInstructionProof) and type(proof.version) is int and proof.version == 1
                and proof.status == "approved" and proof.action == "dailycheck-release"
                and proof.verified_by == binding.owner and positive(proof.verified_at)
                and isinstance(proof.source_ref, str)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*:[!-~]{1,256}", proof.source_ref)
                and all(hex_id(getattr(proof, key), 64) for key in (
                    "source_sha256", "artifact_sha256", "first_event_sha256", "progress_event_sha256",
                    "goal_sha256", "decisions_sha256", "binding_sha256", "permit_sha256"))
                and proof.artifact_id == permit["approval"] and proof.permit_sha256 == digest(permit)
                and proof.binding_sha256 == digest(asdict(binding))
                and positive(proof.valid_from) and positive(proof.expires_at)
                and proof.valid_from == permit["issued_at"] and proof.expires_at == permit["expires_at"]
                and (proof.resolution_event_sha256 is None or hex_id(proof.resolution_event_sha256, 64))
                and proof.valid_from <= cutoff < proof.expires_at and proof.verified_at <= cutoff):
            return False

        args = ("ticket", "show", binding.ticket_id, "--decisions", "--events", "--checkpoints")
        snapshot = self.work_v2.call(*args)
        if not self._instruction_history(snapshot, permit, binding, proof, cutoff):
            return False
        self.work_v2.instruction_artifact(binding.ticket_id, proof.artifact_id,
                                          producer=binding.owner, sha256=proof.artifact_sha256)
        latest = self.work_v2.call(*args)
        return (self._instruction_history(latest, permit, binding, proof, cutoff)
                and self.instruction_proof_reader(attempt) == proof)

    @staticmethod
    def _instruction_history(snapshot, permit, binding, proof, cutoff):
        ticket, decisions, events, checkpoints = (snapshot.get(key) for key in
                                                  ("ticket", "decisions", "events", "checkpoints"))
        require(isinstance(ticket, dict) and isinstance(decisions, list) and isinstance(events, list) and events
                and isinstance(checkpoints, list) and checkpoints and isinstance(checkpoints[-1], dict),
                "original instruction requires ticket, decisions, events and checkpoints")
        checkpoint = checkpoints[-1]
        if not (ticket.get("ticket_id") == binding.ticket_id and ticket.get("created_by") == "human"
                and ticket.get("assignee") == binding.owner and ticket.get("state") == "in_progress"
                and ticket.get("goal_version") == binding.goal_version and ticket.get("revision") == binding.wait_revision
                and ticket.get("current_step_id") == binding.step_id and ticket.get("drive") == "at"
                and ticket.get("drive_at_utc") == binding.fallback_at_utc
                and checkpoint.get("ticket_id") == binding.ticket_id and checkpoint.get("step_id") == binding.step_id
                and checkpoint.get("checkpoint_id") == binding.checkpoint_id and checkpoint.get("then_mode") == "at"
                and checkpoint.get("by_role") == binding.owner
                and instruction_goal_digest(ticket, snapshot.get("criteria")) == proof.goal_sha256
                and digest(decisions) == proof.decisions_sha256):
            return False
        last_seq = 0
        progress, waits = [], []
        for event in events:
            require(isinstance(event, dict), "invalid original instruction event")
            seq, command = event.get("event_seq"), event.get("command")
            require(event.get("ticket_id") == binding.ticket_id and positive(seq) and seq > last_seq
                    and isinstance(command, str), "invalid original instruction event history")
            last_seq = seq
            if command in ("human reassign", "accept", "human abandon"):
                return False
            if command in ("progress", "checkpoint", "ticket record-reply"):
                payload = strict_json_loads(event["payload_json"])
                require(isinstance(payload, dict), "invalid original instruction event payload")
                if command == "progress" and payload.get("progress_artifact") == proof.artifact_id:
                    progress.append((event, payload))
                if command == "checkpoint" and payload.get("checkpoint_id") == binding.checkpoint_id:
                    waits.append((event, payload))
                if command == "ticket record-reply" and payload.get("answer_artifact") == proof.artifact_id:
                    return False
        first = events[0]
        if not (first["command"] == "human create" and first.get("actor") == "human"
                and first.get("revision_after") == 1 and instruction_event_digest(first) == proof.first_event_sha256
                and len(progress) == len(waits) == 1):
            return False
        created = strict_json_loads(first["payload_json"])
        require(isinstance(created, dict) and created.get("ticket_id") == binding.ticket_id
                and created.get("assignee") == binding.owner and created.get("revision") == 1,
                "original instruction ticket creation differs from the bound owner")
        event, item = progress[0]
        wait_event, wait = waits[0]
        projection = None
        decision_time = proof.verified_at
        if proof.resolution_event_sha256 is not None:
            from scripts.prod_agent import lightweight_release_source as source

            resolutions = [entry for entry in events if entry["command"] == "human resolve"
                           and entry.get("actor") == "human"
                           and first["event_seq"] < entry["event_seq"] < wait_event["event_seq"]
                           and instruction_event_digest(entry) == proof.resolution_event_sha256]
            if len(resolutions) != 1:
                return False
            resolution = resolutions[0]
            original = resolution
            projection = source.release_projection(resolution)
            if projection is None:
                if resolution["event_seq"] >= event["event_seq"]:
                    return False
            else:
                target = permit["target"]
                key = {"approval_ref": f"{binding.ticket_id}:{projection['source_event_seq']}",
                       "head": target["head"]}
                effective, _ = source.native_authority(key, snapshot)
                originals = [entry for entry in events if entry["event_seq"] == projection["source_event_seq"]]
                if (effective != resolution or len(originals) != 1
                        or not projection["source_event_seq"] < event["event_seq"] < resolution["event_seq"]
                        or event["event_seq"] != projection["acceptance_event_seq"]
                        or proof.artifact_id != projection["acceptance_artifact"]
                        or proof.artifact_sha256 != projection["acceptance_sha256"]
                        or (target["base"], target["tree"]) != (projection["base"], projection["tree"])):
                    return False
                original = originals[0]
                decision_time = int(source.epoch(original["at_utc"]))
            if original_resolution(original, first, binding.ticket_id, binding.goal_version) != (
                proof.source_ref, proof.source_sha256,
            ):
                return False
        result_wait = wait.get("result_wait")
        recorded_at = event.get("at_utc")
        if not isinstance(recorded_at, str) or not recorded_at.endswith("Z"):
            return False
        recorded_time = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
        if projection is None:
            for decision in decisions:
                at = decision.get("at_utc") if isinstance(decision, dict) else None
                if not (isinstance(at, str) and at.endswith("Z") and decision.get("ticket_id") == binding.ticket_id
                        and datetime.fromisoformat(at.replace("Z", "+00:00")) <= recorded_time):
                    return False
        return (event.get("actor") == binding.owner and item.get("ticket_id") == binding.ticket_id
                and item.get("step_id") == binding.step_id and positive(item.get("revision"))
                and event.get("revision_after") == item["revision"] < binding.wait_revision
                and first["event_seq"] < event["event_seq"] < wait_event["event_seq"]
                and instruction_event_digest(event) == proof.progress_event_sha256
                and decision_time <= int(recorded_time.timestamp()) <= cutoff
                and wait_event.get("actor") == binding.owner and wait_event.get("revision_after") == binding.wait_revision
                and wait.get("ticket_id") == binding.ticket_id and wait.get("step_id") == binding.step_id
                and wait.get("drive") == "at" and wait.get("revision") == binding.wait_revision
                and isinstance(result_wait, dict) and result_wait.get("wait_revision") == binding.wait_revision
                and result_wait.get("fallback_at_utc") == binding.fallback_at_utc
                and result_wait.get("run_id") == f"dailycheck-release:{permit['target']['attempt']}"
                and result_wait.get("candidate") == permit["target"]["head"])

    def approval_verdict(self, query, *, closeout=False):
        """Check either live release authorization or the original terminal result wait."""
        require(isinstance(query, dict) and set(query) == APPROVAL_QUERY
                and type(query["version"]) is int and query["version"] == 1
                and hex_id(query["nonce"], 32) and hex_id(query["permit_sha256"], 64),
                "invalid release approval query")
        permit, binding = self._release(query["attempt"])
        require((query["ticket"], query["approval"], query["permit_sha256"]) ==
                (permit["ticket"], permit["approval"], digest(permit)),
                "release approval query does not match the protected permit")
        ticket, resume, checkpoint, events, paused = self._ticket(binding)
        wait = self._wait(permit, binding, ticket, resume, checkpoint)
        approved = (not paused and wait["outcome"] is None
                    and (closeout or self._approved(permit, binding, events, int(self.clock()))))
        if approved:
            require(self._release(query["attempt"]) == (permit, binding)
                    and self._ticket(binding) == (ticket, resume, checkpoint, events, paused),
                    "Lucy release changed during approval check")
        checked_at = int(self.clock())
        active = approved and (closeout or permit["issued_at"] <= checked_at < permit["expires_at"])
        return {**query, "active": active, "paused": paused, "checked_at": checked_at}

    def serve_approval(self, stdin, stdout):
        query = strict_json_loads(stdin.read(8193), max_bytes=8192)
        stdout.write(canonical(self.approval_verdict(query)) + b"\n")
        stdout.flush()

    def serve_result(self, stdin, stdout):
        notice = strict_json_loads(stdin.read(8193), max_bytes=8192)
        stdout.write(canonical(self.receive_result(notice)) + b"\n")
        stdout.flush()

    def _started(self, permit):
        intent = self.start_reader(permit["target"]["attempt"])
        require(isinstance(intent, dict) and intent.get("permit_sha256") == digest(permit)
                and positive(intent.get("request_run")) and positive(intent.get("start_intent_at"))
                and permit["issued_at"] <= intent["start_intent_at"] < permit["expires_at"],
                "protected start intent is unconfirmed")
        started_at = intent["start_intent_at"]
        if "approval_verdict" in intent:
            require(request.start_approval_matches(intent["approval_verdict"], permit, started_at),
                    "protected start approval is unconfirmed")
            return started_at, True
        return started_at, False

    def _terminal(self, permit, notice, started_at):
        candidate = permit["target"]
        status = self.relay_reader(candidate["attempt"])
        phase = notice["phase"]
        require(status.get("target") == candidate and status.get("phase") == phase
                and status.get("receipt") == notice["receipt"]
                and status.get("publication") == notice["publication"]
                and status.get("fixture", False) is False
                and positive(status.get("finished_at"))
                and started_at <= status["finished_at"] <= int(self.clock()),
                "protected relay terminal does not match the engine notice")
        if phase == "rejected":
            require(status.get("journal") == [] and status.get("failed_stage") == "candidate",
                    "release rejection before cutover is unconfirmed")

        repo = self.github.verify_repository()
        require(repo.get("id") == request.REPOSITORY_ID and repo.get("full_name") == request.REPO
                and repo.get("default_branch") == "main", "release repository changed")
        main = self.github.get(f"{request.API}/git/ref/heads/main")
        actual_main = main.get("object", {}).get("sha")
        pr = self.github.get(f"{request.API}/pulls/{candidate['pr']}")
        runtime = self.runtime_reader()
        comment, report = {}, {}
        if phase != "rejected":
            publication = status.get("publication") or {}
            comment_id = publication.get("comment_id")
            require(publication.get("state") == "linked" and positive(comment_id),
                    "release publication is unconfirmed")
            report = self.report_reader(candidate["attempt"])
            comment = self.github.get(f"{request.API}/issues/comments/{comment_id}")
        result = request.terminal_result(
            permit, status, actual_main=actual_main, live_runtime=runtime, remote_pr=pr,
            comment=comment, report_actor_id=self.report_actor_id, report_status=report,
        )
        require(self.relay_reader(candidate["attempt"]) == status,
                "protected relay terminal changed during readback")
        require(notice["actual_main"] == actual_main and notice["outcome"] == result["outcome"]
                and notice["result"] == result, "engine result differs from independent readback")
        return result

    def _receipt(self, permit, binding, started_at, *, reconcile=False, confirmed_report=False):
        ticket, resume, checkpoint, events, paused = self._ticket(binding)
        require(reconcile or not paused, "Lucy release is paused")
        key = {"ticket_id": binding.ticket_id, "checkpoint_id": binding.checkpoint_id,
               "run_id": f"dailycheck-release:{permit['target']['attempt']}",
               "candidate": permit["target"]["head"]}
        records = [(event, data) for event, data in events if event["command"] == "result record"
                   and all(data.get(field) == value for field, value in key.items())]
        require(len(records) <= 1, "Lucy result record history is ambiguous")
        recorded = None
        if records:
            event, recorded = records[0]
            require(event.get("actor") == self.owner, "Lucy result recorder differs from the bound owner")
        if reconcile and recorded is None:
            return None
        if checkpoint.get("checkpoint_id") == binding.checkpoint_id or recorded is None:
            wait = self._wait(permit, binding, ticket, resume, checkpoint)
            if recorded is None:
                require(wait["outcome"] is None
                        and (confirmed_report or self._approved(permit, binding, events, started_at)),
                        "Lucy release approval or result record is unconfirmed")
                return None
            require(wait["outcome"] == recorded.get("outcome") and wait["evidence"] == recorded.get("evidence")
                    and bool(wait["recorded_at_utc"]), "Lucy result_wait readback mismatch")
        require(recorded.get("outcome") in ("success", "failure")
                and isinstance(recorded.get("evidence"), str) and 0 < len(recorded["evidence"]) <= 500
                and recorded.get("duplicate") is False and type(recorded.get("made_due")) is bool,
                "Lucy result event receipt is unconfirmed")
        return {**key, "outcome": recorded["outcome"], "evidence": recorded["evidence"]}

    def _journal_path(self, attempt):
        require(hex_id(attempt, 32), "invalid release attempt")
        directory = protected_path(self.result_directory, os.geteuid(), private=True)
        return directory / f"{attempt}.record.json"

    def _read_journal(self, path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and info.st_nlink == 1 and not info.st_mode & 0o077,
                    "protected result submission journal changed")
            entry = strict_json_loads(stream.read(8193), max_bytes=8192)
        require(isinstance(entry, dict) and set(entry) == {"permit", "expected", "notice_sha256", "acknowledged"}
                and hex_id(entry["notice_sha256"], 64) and type(entry["acknowledged"]) is bool,
                "protected result submission journal changed")
        return entry

    def _reconcile_journal(self, attempt, entry):
        permit = request.validate_permit(entry["permit"])
        binding = self.binding_reader(attempt)
        expected = entry["expected"]
        require(permit["target"]["attempt"] == attempt and isinstance(binding, ResultWaitBinding)
                and permit["ticket"] == binding.ticket_id and binding.owner == self.owner
                and isinstance(expected, dict) and set(expected) == RESULT_FIELDS | {"ticket_id", "checkpoint_id"}
                and expected["ticket_id"] == binding.ticket_id
                and expected["checkpoint_id"] == binding.checkpoint_id
                and expected["run_id"] == f"dailycheck-release:{attempt}"
                and expected["candidate"] == permit["target"]["head"],
                "protected result submission binding changed")
        receipt = self._receipt(permit, binding, None, reconcile=True)
        require(receipt is None or receipt == expected, "Lucy result record conflicts")
        return receipt

    def read_recorded_result(self, attempt):
        """Read the original receipt, including while paused or after authorization revocation."""
        entry = self._read_journal(self._journal_path(attempt))
        if entry is not None:
            return self._reconcile_journal(attempt, entry)
        permit, binding = self._release(attempt)
        return self._receipt(permit, binding, None, reconcile=True)

    def receive_result(self, notice, *, readback_only=False):
        """Re-verify a terminal notice before handing the exact result bytes to work-v2."""
        require(isinstance(notice, dict) and set(notice) == TERMINAL_FIELDS
                and notice["phase"] in ("settled", "rolled_back", "rejected")
                and isinstance(notice["target"], dict), "engine terminal result is unconfirmed")
        attempt = notice["target"].get("attempt")
        journal = self._journal_path(attempt)
        with lock_file(journal.parent, f"{attempt}.record.lock") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            entry = self._read_journal(journal)
            if entry is not None:
                receipt = self._reconcile_journal(attempt, entry)
                require(digest(notice) == entry["notice_sha256"],
                        "engine result differs from the recorded release")
                if receipt is None:
                    raise ResultRecordUnconfirmed(False)
                if not entry["acknowledged"]:
                    save_file(journal, {**entry, "acknowledged": True})
                return {**receipt, "duplicate": True, "made_due": False}
            require(not readback_only, "no local result intent for readback")
            return self._record_new_result(notice, attempt, journal)

    def _record_new_result(self, notice, attempt, journal):
        permit, binding = self._release(attempt)
        require(notice["target"] == permit["target"], "engine terminal target changed")
        # A paused wait must stop before any new business action.
        ticket, resume, checkpoint, _, paused = self._ticket(binding)
        require(not paused, "Lucy release is paused")
        self._wait(permit, binding, ticket, resume, checkpoint)
        started_at, approved_start = self._started(permit)
        result = self._terminal(permit, notice, started_at)
        expected = {"ticket_id": binding.ticket_id, "checkpoint_id": binding.checkpoint_id, **result}
        with NamedTemporaryFile(dir=journal.parent, prefix="dailycheck-result-", suffix=".json") as file:
            file.write(canonical(result))
            file.flush()
            require(self._release(attempt) == (permit, binding), "protected release binding changed")
            receipt = self._receipt(permit, binding, started_at,
                                    confirmed_report=approved_start and notice["phase"] in {"settled", "rolled_back"})
            if receipt is not None:
                require(receipt == expected, "Lucy result record conflicts")
                return {**expected, "duplicate": True, "made_due": False}
            # The last read before submission catches a pause even if it was
            # applied while the original answer artifact was being checked.
            resume = self.work_v2.call("resume", binding.ticket_id)
            require(resume.get("dispatch_paused", False) is False
                    and resume.get("revision") == binding.wait_revision
                    and resume.get("ticket_id") == binding.ticket_id
                    and resume.get("assignee") == binding.owner,
                    "Lucy release paused or wait changed before submission")
            entry = {"permit": permit, "expected": expected, "notice_sha256": digest(notice), "acknowledged": False}
            save_file(journal, entry)
            try:
                receipt = self.work_v2.call("result", "record", binding.ticket_id, "--file", file.name)
                require(set(receipt) == set(expected) | {"duplicate", "made_due"}
                        and all(receipt[key] == value for key, value in expected.items())
                        and type(receipt["duplicate"]) is bool and type(receipt["made_due"]) is bool
                        and (not receipt["duplicate"] or not receipt["made_due"])
                        and self._reconcile_journal(attempt, entry) == expected,
                        "Lucy committed result readback mismatch")
                save_file(journal, {**entry, "acknowledged": True})
            except Exception as error:
                # A nonzero exit, malformed receipt, or timeout can follow a
                # committed write. Never call result record again for this intent.
                try:
                    recorded = self._reconcile_journal(attempt, entry) is not None
                except Exception:
                    recorded = False
                raise ResultRecordUnconfirmed(recorded) from error
            return receipt
