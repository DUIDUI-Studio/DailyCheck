"""Fixed issuer for an already adjudicated DailyCheck release decision."""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, fields
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode

from scripts.hosting import HostingError
from scripts.prod_agent import lightweight_release_bridge as transport
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import (
    SYSTEM_ENV,
    canonical,
    checked_file,
    digest,
    hex_id,
    lock_file,
    positive,
    require,
    save_file,
    sync_dir,
)

VPS_PROFILE = Path("/etc/dailycheck-relay/lightweight-release-issuer.json")
SCOPE = "dailycheck-production-release"
PERMIT_FIELDS = {
    "ticket", "approval", "target", "actor_id", "ci_run", "ci_attempt",
    "approved_body_sha256", "runtime_base", "issued_at", "expires_at",
}
APPROVAL_FIELDS = PERMIT_FIELDS | {
    "version", "repository_id", "scope", "status", "paused", "owner", "step_id",
    "goal_version",
}
REPLY_FIELDS = {"decision_ref", "answer_sha256"}
INSTRUCTION_KIND = "original_instruction"
CHECKPOINT = re.compile(r"P-[0-9a-f]{32}")


def exact(value, fields, message):
    require(isinstance(value, dict) and set(value) == fields, message)
    return value


def request_id(value):
    exact(value, {"request_id"}, "fixed issuer request required")
    require(hex_id(value["request_id"], 32), "invalid issuer request ID")
    return value["request_id"]


def version_one(value):
    return type(value) is int and value == 1


def protected_approval(value, attempt, now):
    """Project a permit from an authoritative, current decision; never infer consent."""
    require(isinstance(value, dict), "protected release decision shape")
    approval_fields = APPROVAL_FIELDS | ({"approval_kind"} if is_instruction(value) else REPLY_FIELDS)
    require(set(value) in (approval_fields, approval_fields | {"retry_of"}), "protected release decision shape")
    require(version_one(value["version"]) and value["repository_id"] == release.REPOSITORY_ID
            and value["scope"] == SCOPE and value["status"] == "approved" and value["paused"] is False
            and isinstance(value["owner"], str) and bool(value["owner"])
            and isinstance(value["step_id"], str) and bool(value["step_id"])
            and positive(value["goal_version"]), "protected release decision is inactive or outside scope")
    if not is_instruction(value):
        require(hex_id(value["answer_sha256"], 64) and isinstance(value["decision_ref"], str)
                and re.fullmatch(r"codex:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", value["decision_ref"]),
                "protected release decision is inactive or outside scope")
    permit_fields = PERMIT_FIELDS | ({"retry_of"} & value.keys())
    permit = release.validate_permit({"version": 1, **{key: value[key] for key in permit_fields}})
    require(permit["target"]["attempt"] == attempt, "protected release attempt changed")
    require(permit["issued_at"] <= now < permit["expires_at"], "protected release decision expired or premature")
    return permit


def is_instruction(approval):
    return approval.get("approval_kind") == INSTRUCTION_KIND


def read_instruction_proof(source, attempt):
    """Read only current protected proof, using the result module's exact dataclass."""
    require(hex_id(attempt, 32), "invalid original instruction request ID")
    proof_schema = getattr(lucy, "OriginalInstructionProof", None)
    require(proof_schema is not None, "installed result bridge lacks original instruction support")
    response = exact(source("instruction-proof", {"request_id": attempt}), {"proof"},
                     "invalid original instruction source envelope")
    if response["proof"] is None:
        return None
    value = exact(response["proof"], {field.name for field in fields(proof_schema)},
                  "invalid original instruction proof shape")
    return proof_schema(**value)


def instruction_matches(proof, permit, binding):
    """Validate the protected proof projection without inventing ledger evidence."""
    return (
        proof is not None and version_one(proof.version)
        and proof.status == "approved" and proof.action == "dailycheck-release"
        and isinstance(proof.source_ref, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*:[!-~]{1,256}", proof.source_ref)
        and positive(proof.verified_at) and proof.verified_by == binding.owner
        and all(hex_id(getattr(proof, key), 64) for key in (
            "source_sha256", "artifact_sha256", "first_event_sha256", "progress_event_sha256",
            "goal_sha256", "decisions_sha256", "binding_sha256", "permit_sha256"))
        and proof.artifact_id == permit["approval"] and proof.permit_sha256 == digest(permit)
        and proof.binding_sha256 == digest(asdict(binding))
        and positive(proof.valid_from) and positive(proof.expires_at)
        and proof.valid_from == permit["issued_at"] and proof.expires_at == permit["expires_at"]
    )


def check_binding(binding, approval, permit, now):
    require(binding.ticket_id == permit["ticket"] and binding.owner == approval["owner"]
            and binding.step_id == approval["step_id"] and positive(binding.goal_version)
            and binding.goal_version == approval["goal_version"] and positive(binding.wait_revision)
            and isinstance(binding.checkpoint_id, str) and CHECKPOINT.fullmatch(binding.checkpoint_id),
            "protected result_wait identity changed")
    require(release._epoch(binding.fallback_at_utc) > now, "result_wait fallback elapsed")
    return binding


def read_binding(work_v2, approval, permit, *, clock, source=None):
    """Derive the binding from the live owner session, then verify it via the result bridge."""
    ticket_id = permit["ticket"]
    data = work_v2.call("ticket", "show", ticket_id, "--events", "--checkpoints")
    resume = work_v2.call("resume", ticket_id)
    wait = exact(resume.get("result_wait"), lucy.WAKE_FIELDS, "formal result_wait is absent")
    checkpoints = data.get("checkpoints")
    require(isinstance(checkpoints, list) and checkpoints and isinstance(checkpoints[-1], dict),
            "formal result_wait checkpoint is absent")
    binding = check_binding(lucy.ResultWaitBinding(
        ticket_id=ticket_id, owner=resume.get("assignee"), step_id=resume.get("step_id"),
        goal_version=(data.get("ticket") or {}).get("goal_version"),
        checkpoint_id=checkpoints[-1].get("checkpoint_id"), wait_revision=wait["wait_revision"],
        fallback_at_utc=wait["fallback_at_utc"],
    ), approval, permit, int(clock()))

    proof_reader = {}
    if is_instruction(approval):
        require(source is not None and hasattr(lucy, "OriginalInstructionProof"),
                "installed result bridge lacks original instruction support")

        def read_proof(attempt):
            proof = read_instruction_proof(source, attempt)
            return proof if instruction_matches(proof, permit, binding) else None

        proof_reader["instruction_proof_reader"] = read_proof

    # Use the same formal event, immutable blob and pause checks as owner-run.
    bridge = lucy.LucyReleaseBridge(
        work_v2=work_v2, owner=binding.owner, result_directory=".", permit_reader=lambda _: permit,
        binding_reader=lambda _: binding, start_reader=None, relay_reader=None, report_reader=None,
        runtime_reader=None, github=None, report_actor_id=permit["actor_id"], clock=clock, **proof_reader,
    )
    snapshot = bridge._ticket(binding)
    ticket, current, checkpoint, events, paused = snapshot
    current_wait = bridge._wait(permit, binding, ticket, current, checkpoint)
    require(not paused and current_wait["outcome"] is None, "formal approval or result_wait is inactive")
    decisions = [reply for event, reply in events if event["command"] == "ticket record-reply"
                 and reply.get("answer_artifact") == permit["approval"]]
    if is_instruction(approval):
        require(not decisions, "original instruction cannot replace a formal reply")
        require(bridge._approved(permit, binding, events, int(clock())),
                "protected original instruction or result_wait is inactive")
    else:
        require(bridge._approved(permit, binding, events, permit["issued_at"]),
                "formal approval or result_wait is inactive")
        require(len(decisions) == 1 and decisions[0].get("decision_ref") == approval["decision_ref"]
                and decisions[0].get("keep_waiting") is False, "formal decision source changed")
        artifact = work_v2.call("artifact", "show", permit["approval"])
        require(artifact.get("artifact_id") == permit["approval"] and artifact.get("ticket_id") == ticket_id
                and artifact.get("kind") == "answer" and artifact.get("sha256") == approval["answer_sha256"],
                "approved answer bytes changed")
    require(bridge._ticket(binding) == snapshot, "formal result_wait readback changed")
    return check_binding(binding, approval, permit, int(clock()))


def projection(permit, binding):
    return {"version": 1, "permit_sha256": digest(permit), "binding_sha256": digest(asdict(binding)),
            "checkpoint_id": binding.checkpoint_id}


def private_directory(path, anchor):
    directory = protected_path(Path(path), os.geteuid(), anchor=anchor, private=True)
    require(directory.is_dir(), "private issuer directory required")
    return directory


def publish_once(directory, name, value, anchor):
    """Install an immutable-by-protocol record and compare any racing/prior write."""
    path = directory / name
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=".issuer-")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(canonical(value))
            file.flush()
            os.fsync(file.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary)
    sync_dir(directory)
    require(transport.private_object(path, anchor=anchor) == value, "protected issuer record differs")


class VpsAdmission:
    """Read the VPS's own authority; the owner session sends only an attempt ID here."""

    def __init__(self, directory, source, *, clock=time.time, anchor=None):
        self.directory = private_directory(directory, anchor)
        self.source, self.clock, self.anchor = source, clock, anchor

    def current(self, attempt):
        require(hex_id(attempt, 32), "invalid issuer request ID")
        envelope = exact(self.source("admission", {"request_id": attempt}), {"approval", "binding"},
                         "independent admission source shape")
        approval = envelope["approval"]
        permit = protected_approval(approval, attempt, int(self.clock()))
        fields = set(lucy.ResultWaitBinding.__dataclass_fields__)
        binding = lucy.ResultWaitBinding(**exact(envelope["binding"], fields, "independent result_wait shape"))
        check_binding(binding, approval, permit, int(self.clock()))
        if is_instruction(approval):
            proof = read_instruction_proof(self.source, attempt)
            now = int(self.clock())
            require(instruction_matches(proof, permit, binding)
                    and proof.valid_from <= now < proof.expires_at and proof.verified_at <= now
                    and canonical(self.source("admission", {"request_id": attempt})) == canonical(envelope),
                    "VPS original instruction proof is inactive")
        return projection(permit, binding)

    def stage(self, attempt):
        expected = self.current(attempt)
        publish_once(self.directory, f"{attempt}.json", expected, self.anchor)
        return self.verify(attempt, expected)

    def verify(self, attempt, expected=None):
        """Recheck source revocation and the exact file used by verify_admission."""
        current = self.current(attempt)
        require(expected is None or canonical(current) == canonical(expected), "VPS admission identity changed")
        require(transport.private_object(self.directory / f"{attempt}.json", anchor=self.anchor) == current,
                "VPS admission projection differs")
        return current


class GitHubRequest:
    """Fixed endpoints on the existing Actions identity adapter."""

    def __init__(self, port, workflow_id, workflow_blob, actor_id):
        require(positive(workflow_id) and hex_id(workflow_blob, 40) and positive(actor_id),
                "fixed GitHub identity required")
        self.port, self.workflow_id, self.workflow_blob, self.actor_id = port, workflow_id, workflow_blob, actor_id
        self.workflow = f"{release.API}/actions/workflows/{workflow_id}"

    def check(self, permit):
        require(permit["actor_id"] == self.actor_id, "approved workflow actor changed")
        candidate = permit["target"]
        expected = {
            "repository_id": release.REPOSITORY_ID, "repository": release.REPO, "default_branch": "main",
            "workflow_id": self.workflow_id, "workflow_blob": self.workflow_blob, "actor_id": self.actor_id,
            "pr_id": candidate["pr_id"], "pr_node": candidate["pr_node"], "ref": candidate["ref"],
            "head": candidate["head"], "base": candidate["base"], "tree": candidate["tree"],
            "ci_run": permit["ci_run"], "ci_attempt": permit["ci_attempt"],
            "body_sha256": permit["approved_body_sha256"],
        }
        fact = self.port("preflight", {"pr": candidate["pr"], "head": candidate["head"], "base": candidate["base"],
                                      "workflow_id": self.workflow_id, "request_id": candidate["attempt"]})
        require(isinstance(fact, dict) and canonical(fact) == canonical(expected), "GitHub release evidence changed")

    def dispatch(self, attempt):
        return self.port("dispatch", {"method": "POST", "path": f"{self.workflow}/dispatches",
                                     "body": {"ref": "main", "inputs": {"request_id": attempt}}})

    def find(self, permit, now):
        candidate = permit["target"]
        title = release.TITLE + candidate["attempt"]
        since = datetime.fromtimestamp(permit["issued_at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        found = exact(self.port("list", {"request_id": candidate["attempt"],
                                          "path": f"{self.workflow}/runs", "params": {
            "branch": "main", "event": "workflow_dispatch", "created": f">={since}",
        }}), {"workflow_runs"}, "invalid GitHub run listing")["workflow_runs"]
        require(isinstance(found, list) and all(isinstance(row, dict) for row in found), "invalid GitHub runs")
        matches = [row for row in found if row.get("display_title") == title]
        if not matches:
            return {"status": "dispatch_unknown"}
        if len(matches) != 1 or not positive(matches[0].get("id")):
            return {"status": "dispatch_conflict"}
        run_id = matches[0]["id"]
        run = self.port("read", {"request_id": candidate["attempt"], "path": f"{release.API}/actions/runs/{run_id}"})
        require(isinstance(run, dict), "invalid GitHub run readback")
        matches = (
            run.get("id") == run_id and run.get("workflow_id") == self.workflow_id
            and run.get("path") in (release.WORKFLOW, release.WORKFLOW + "@main",
                                    release.WORKFLOW + "@refs/heads/main")
            and run.get("head_branch") == "main" and run.get("head_sha") == candidate["base"]
            and run.get("event") == "workflow_dispatch" and run.get("run_attempt") == 1
            and (run.get("repository") or {}).get("id") == release.REPOSITORY_ID
            and (run.get("head_repository") or {}).get("id") == release.REPOSITORY_ID
            and (run.get("actor") or {}).get("id") == permit["actor_id"] == self.actor_id
            and (run.get("triggering_actor") or {}).get("id") == self.actor_id
            and run.get("display_title") == title
            and permit["issued_at"] <= release._epoch(run.get("created_at")) < permit["expires_at"]
            and release._epoch(run["created_at"]) <= now
        )
        if not matches:
            return {"status": "dispatch_conflict"}
        workflow = self.port("read", {"request_id": candidate["attempt"],
                                      "path": f"{release.API}/contents/{release.WORKFLOW}?" +
                                      urlencode({"ref": candidate["base"]})})
        require(isinstance(workflow, dict), "invalid GitHub workflow readback")
        if (workflow.get("path") != release.WORKFLOW or workflow.get("type") != "file"
                or workflow.get("sha") != self.workflow_blob):
            return {"status": "dispatch_conflict"}
        return {"status": "dispatch_observed", "run_id": run_id}


class Issuer:
    def __init__(self, *, owner, directories, source, work_v2, vps, github, clock=time.time, anchor=None):
        self.owner, self.source, self.work_v2 = owner, source, work_v2
        self.vps, self.github, self.clock, self.anchor = vps, github, clock, anchor
        self.permits, self.bindings, self.journal = (private_directory(path, anchor) for path in directories)
        require(len({self.permits, self.bindings, self.journal}) == 3, "issuer directories must be distinct")

    def approved(self, attempt):
        approval = self.source("approval", {"request_id": attempt})
        permit = protected_approval(approval, attempt, int(self.clock()))
        require(approval["owner"] == self.owner, "protected release owner changed")
        binding = read_binding(self.work_v2, approval, permit, clock=self.clock, source=self.source)
        require(canonical(self.source("approval", {"request_id": attempt})) == canonical(approval),
                "protected release decision changed during readback")
        return approval, permit, binding

    def reconcile(self, attempt):
        require(hex_id(attempt, 32), "invalid issuer request ID")
        path = self.journal / f"{attempt}.json"
        try:
            record = transport.private_object(path, anchor=self.anchor)
        except FileNotFoundError:
            return {"status": "not_started"}
        exact(record, {"version", "permit_sha256", "state", "workflow_id", "workflow_blob"},
              "invalid dispatch intent")
        permit = release.validate_permit(transport.private_object(self.permits / path.name, anchor=self.anchor))
        require(version_one(record["version"]) and record["permit_sha256"] == digest(permit)
                and permit["target"]["attempt"] == attempt and record["state"] in ("intent", "accepted"),
                "dispatch intent does not match the protected permit")
        require(record["workflow_id"] == self.github.workflow_id and record["workflow_blob"] == self.github.workflow_blob,
                "dispatch intent requires its original workflow configuration")
        try:
            result = self.github.find(permit, int(self.clock()))
        except (OSError, HostingError, TypeError, ValueError, AttributeError, subprocess.SubprocessError):
            result = {"status": "dispatch_unknown"}
        if result["status"] == "dispatch_unknown" and record["state"] == "accepted":
            return {"status": "dispatch_accepted"}
        return result

    def issue(self, attempt):
        require(hex_id(attempt, 32), "invalid issuer request ID")
        path = self.journal / f"{attempt}.json"
        with lock_file(self.journal, f"{attempt}.lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            prior = self.reconcile(attempt)
            if prior["status"] != "not_started":
                return prior
            approval, permit, binding = self.approved(attempt)
            self.github.check(permit)
            expected = projection(permit, binding)
            if self.vps is not None:
                require(canonical(self.vps("stage", {"request_id": attempt})) == canonical(expected),
                        "independent VPS admission differs")
            publish_once(self.permits, path.name, permit, self.anchor)
            publish_once(self.bindings, path.name, {"attempt": attempt, **asdict(binding)}, self.anchor)

            if self.vps is not None:
                require(canonical(self.vps("verify", {"request_id": attempt})) == canonical(expected),
                        "VPS admission changed")
            self.github.check(permit)
            if self.github.find(permit, int(self.clock()))["status"] != "dispatch_unknown":
                return {"status": "dispatch_conflict"}
            require(self.approved(attempt) == (approval, permit, binding), "release decision or wait changed")
            record = {"version": 1, "permit_sha256": digest(permit), "state": "intent",
                      "workflow_id": self.github.workflow_id, "workflow_blob": self.github.workflow_blob}
            publish_once(self.journal, path.name, record, self.anchor)
            now = int(self.clock())
            if not permit["issued_at"] <= now < min(permit["expires_at"], release._epoch(binding.fallback_at_utc)):
                return {"status": "dispatch_unknown"}
            try:
                ack = self.github.dispatch(attempt)
            except (OSError, HostingError, ValueError, subprocess.SubprocessError):
                return self.reconcile(attempt)
            if ack == {"status_code": 204}:
                save_file(path, {**record, "state": "accepted"})
            return self.reconcile(attempt)


class InstalledPort:
    """Run one reviewed absolute executable using JSON, with no caller-supplied program or credentials."""

    def __init__(self, config):
        exact(config, {"path", "sha256"}, "invalid installed issuer port")
        require(hex_id(config["sha256"], 64), "installed issuer port pin required")
        self.path, self.pin = Path(config["path"]), config["sha256"]

    def __call__(self, mode, body):
        path = checked_file(self.path, private=False, pin=self.pin)
        require(os.access(path, os.X_OK), "installed issuer port is not executable")
        env = dict(SYSTEM_ENV)
        if thread := os.environ.get("CODEX_THREAD_ID"):
            env["CODEX_THREAD_ID"] = thread
        result = subprocess.run([str(path), mode], input=canonical(body), env=env,
                                capture_output=True, timeout=60, check=False)
        require(result.returncode == 0, "installed issuer port response unconfirmed")
        return transport.document(BytesIO(result.stdout), limit=transport.MAX_EVIDENCE)


def installed_vps():
    require(sys.platform == "linux" and os.geteuid() == 0, "installed relay identity required")
    profile = exact(transport.private_object(VPS_PROFILE), {"version", "source", "admission_dir"},
                    "invalid VPS issuer profile")
    require(version_one(profile["version"]), "invalid VPS issuer profile version")
    return VpsAdmission(profile["admission_dir"], InstalledPort(profile["source"]))


def verify_bridge_admission(profile, attempt, expected):
    """Compatible with vps_session(admission=...) and rechecks live authority at each gate."""
    exact(expected, {"permit_sha256", "binding_sha256", "checkpoint_id"}, "invalid bridge admission query")
    vps = installed_vps()
    require(Path(profile["admission_dir"]) == vps.directory, "bridge and issuer admission directories differ")
    vps.verify(attempt, {"version": 1, **expected})


def serve(argv, stdin, stdout):
    require(len(argv) == 1, "fixed issuer command required")
    mode = argv[0]
    attempt = request_id(transport.document(stdin))
    if mode in ("vps-project", "vps-verify"):
        vps = installed_vps()
        result = vps.stage(attempt) if mode == "vps-project" else vps.verify(attempt)
    else:
        require(mode in ("issue", "reconcile") and sys.platform == "darwin" and os.geteuid() != 0,
                "installed original release owner required")
        profile = exact(transport.private_object(lucy.owner_profile("issuer.json")), {
            "version", "owner", "workspace", "permit_dir", "binding_dir", "journal_dir",
            "source", "vps", "github", "workflow_id", "workflow_blob", "actor_id",
        }, "invalid owner issuer profile")
        require(version_one(profile["version"]), "invalid owner issuer profile version")
        workspace = protected_path(Path(profile["workspace"]), os.geteuid())
        require(Path.cwd() == workspace, "start from the registered owner's workspace")
        issuer = Issuer(
            owner=profile["owner"], directories=(profile["permit_dir"], profile["binding_dir"], profile["journal_dir"]),
            source=InstalledPort(profile["source"]), work_v2=lucy.WorkV2(), vps=InstalledPort(profile["vps"]),
            github=GitHubRequest(InstalledPort(profile["github"]), profile["workflow_id"], profile["workflow_blob"],
                                 profile["actor_id"]),
        )
        result = issuer.issue(attempt) if mode == "issue" else issuer.reconcile(attempt)
    transport.write(stdout, result)
    return result.get("status") in {"dispatch_unknown", "dispatch_conflict", "not_started"}


if __name__ == "__main__":
    try:
        require(sys.flags.isolated, "installed isolated issuer required")
        os.umask(0o077)
        failed = serve(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        transport.write(sys.stdout.buffer, {"status": "issuer_denied_or_unconfirmed"})
        failed = True
    raise SystemExit(int(failed))
