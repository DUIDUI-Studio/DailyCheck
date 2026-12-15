"""Installed owner launcher and fixed-command transport for the release bridge."""
from __future__ import annotations

import hashlib
import http.client
import os
import re
import secrets
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from scripts.blue_green.deploy_report import PublicDeployFacts, render_public
from scripts.hosting import AccessRole, HostingClient, HostingConfig, Provider, strict_json_loads
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as request
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import (
    SYSTEM_ENV,
    canonical,
    checked_file,
    digest,
    hex_id,
    positive,
    require,
    sync_dir,
    target,
)

PROXY_PROFILE = Path("/etc/dailycheck-relay/lucy-bridge-transport.json")
FIXED_RELEASE = PROXY_PROFILE.with_name("dailycheck-release-fixed")
SESSION_COMMAND = "dailycheck-release-owner-session-v1"
DECISIONS = ("approval", "terminal-closeout")
CALLBACKS = (*DECISIONS, "result")
FRAME_TIMEOUT = 4500
MAX_WIRE = 8192
MAX_EVIDENCE = 32768
TERMINALS = ("settled", "rolled_back", "rejected")
BINDING_FIELDS = set(lucy.ResultWaitBinding.__dataclass_fields__)


def document(stream, limit=MAX_WIRE):
    value = strict_json_loads(stream.read(limit + 1), max_bytes=limit)
    require(isinstance(value, dict), "bridge object required")
    return value


def write(stream, value):
    stream.write(canonical(value) + b"\n")
    stream.flush()


def private_object(path, *, anchor=None):
    path = checked_file(path, anchor=anchor)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and not info.st_mode & 0o077, "bridge private file changed")
        return document(stream)


def owner_message(mode, value):
    if mode in DECISIONS:
        require(set(value) == lucy.APPROVAL_QUERY and type(value["version"]) is int
                and value["version"] == 1 and hex_id(value["nonce"], 32)
                and hex_id(value["attempt"], 32) and hex_id(value["permit_sha256"], 64)
                and isinstance(value["ticket"], str) and re.fullmatch(r"W2-[0-9]{6}-[A-F0-9]{8}", value["ticket"])
                and isinstance(value["approval"], str) and re.fullmatch(r"A-[0-9a-f]{32}", value["approval"]),
                "invalid fixed approval message")
    else:
        require(mode == "result" and set(value) == lucy.TERMINAL_FIELDS
                and value["phase"] in TERMINALS and isinstance(value["result"], dict)
                and set(value["result"]) == lucy.RESULT_FIELDS, "invalid fixed result message")
        candidate, result, phase = target(value["target"]), value["result"], value["phase"]
        publication = value["publication"]
        url = f"https://github.com/{request.REPO}/pull/{candidate['pr']}"
        if phase == "rejected":
            require(publication is None, "unexpected publication for rejection")
        else:
            require(isinstance(publication, dict) and set(publication) == {"state", "comment_id"}
                    and publication["state"] == "linked" and positive(publication["comment_id"]),
                    "invalid terminal publication identity")
            url += f"#issuecomment-{publication['comment_id']}"
        receipt = value["receipt"]
        outcome = "success" if phase == "settled" else "failure"
        require(hex_id(value["actual_main"], 40) and isinstance(receipt, str)
                and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", receipt)
                and result["run_id"] == f"dailycheck-release:{candidate['attempt']}"
                and result["candidate"] == candidate["head"] and result["outcome"] == value["outcome"] == outcome
                and isinstance(result["evidence"], str) and re.fullmatch(
                    rf"{phase} [0-9a-f]{{40}} {receipt} {re.escape(url)}", result["evidence"]),
                "invalid fixed result evidence")
    return value


class FixedSSH:
    """Use the existing Worker identity and its exact ForceCommand."""

    def __init__(self, endpoint, *, anchor=None):
        require(isinstance(endpoint, dict) and set(endpoint) ==
                {"host", "user", "port", "identity", "known_hosts"}, "invalid fixed SSH profile")
        host, user, port = (endpoint[k] for k in ("host", "user", "port"))
        require(isinstance(host, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host)
                and isinstance(user, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user)
                and type(port) is int and 1 <= port <= 65535, "invalid fixed SSH address")
        self.destination = f"{user}@{host}"
        self.port = port
        self.endpoint = endpoint
        self.anchor = anchor

    @contextmanager
    def session(self):
        identity = checked_file(self.endpoint["identity"], anchor=self.anchor)
        hosts = checked_file(self.endpoint["known_hosts"], anchor=self.anchor)
        require(identity != hosts, "separate SSH identity and host pin required")
        require(all(not any(char in '%$"\\\r\n' for char in str(path)) for path in (identity, hosts)),
                "invalid literal SSH pin path")
        process = subprocess.Popen([
            "/usr/bin/ssh", "-F", "/dev/null", "-T", "-p", str(self.port), "-i", str(identity),
            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f'UserKnownHostsFile="{hosts}"',
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=4",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            "--", self.destination, SESSION_COMMAND,
        ], env=SYSTEM_ENV, cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            yield Frames(process.stdout, process.stdin)
            process.stdin.close()
            require(process.wait(timeout=10) == 0, "fixed SSH session did not close cleanly")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            process.stdin.close()
            process.stdout.close()


class Frames:
    """One bounded NDJSON message per line, with timed pipe reads and writes."""

    def __init__(self, stdin, stdout):
        self.reader, self.writer = stdin.fileno(), stdout.fileno()
        os.set_blocking(self.reader, False)
        os.set_blocking(self.writer, False)
        self.buffer = bytearray()

    def recv(self, timeout):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            require(remaining > 0 and select.select([self.reader], [], [], remaining)[0],
                    "bridge frame read timed out")
            data = os.read(self.reader, MAX_EVIDENCE + 1 - len(self.buffer))
            require(data, "bridge frame ended before newline")
            self.buffer.extend(data)
            require(len(self.buffer) <= MAX_EVIDENCE, "bridge frame too large")
        line, _, rest = self.buffer.partition(b"\n")
        self.buffer = rest
        return document_bytes(bytes(line), MAX_EVIDENCE)

    def send(self, value):
        pending = memoryview(canonical(value) + b"\n")
        require(len(pending) <= MAX_EVIDENCE, "bridge frame too large")
        deadline = time.monotonic() + 8
        while pending:
            remaining = deadline - time.monotonic()
            require(remaining > 0 and select.select([], [self.writer], [], remaining)[1],
                    "bridge frame write timed out")
            pending = pending[os.write(self.writer, pending):]


def document_bytes(raw, limit):
    value = strict_json_loads(raw, max_bytes=limit)
    require(isinstance(value, dict), "bridge object required")
    return value


def frame(session, seq, kind, payload):
    return {"version": 1, "session": session, "seq": seq, "kind": kind, "payload": payload}


def unpack(value, session, seq, kinds):
    require(isinstance(value, dict) and set(value) == {"version", "session", "seq", "kind", "payload"}
            and type(value["version"]) is int and value["version"] == 1
            and value["session"] == session and hex_id(session, 32)
            and type(value["seq"]) is int and value["seq"] == seq
            and value["kind"] in kinds and isinstance(value["payload"], dict),
            "bridge session frame does not match")
    return value["kind"], value["payload"]


class PublicGitHubRead(HostingClient):
    """Credential-free GET of fixed public evidence using the bounded paginator."""

    def __init__(self):
        super().__init__(HostingConfig(Provider.GITHUB, "https://api.github.com", request.REPO, AccessRole.READ, ""))

    def request(self, method, path):
        require(method == "GET" and re.fullmatch(
            re.escape(request.API) + r"(?:/git/ref/heads/main|/pulls/[1-9][0-9]*|/issues/comments/[1-9][0-9]*"
            rf"|/issues/[1-9][0-9]*/comments\?per_page={self.PER_PAGE}&page=[1-9][0-9]*)?", path),
            "unexpected GitHub public read request")
        connection = http.client.HTTPSConnection("api.github.com", timeout=8)
        try:
            connection.request("GET", path, headers={
                "Accept": "application/vnd.github+json", "User-Agent": "DailyCheck-release-readback",
            })
            response = connection.getresponse()
            require(response.status == 200, "GitHub public evidence unavailable")
            data = strict_json_loads(response.read(self.MAX_BYTES + 1), max_bytes=self.MAX_BYTES)
            return data, response.getheader("Link", "")
        finally:
            connection.close()

    def verify_repository(self):
        repo = super().verify_repository()
        require(repo.get("private") is False and repo.get("visibility") == "public",
                "public release repository required")
        return repo

def project_evidence(attempt, value):
    """Restrict the installed engine evidence to the fields required on the wire."""
    require(hex_id(attempt, 32) and isinstance(value, dict)
            and set(value) == {"start", "relay", "report", "runtime"}, "unexpected VPS evidence fields")
    start, relay, report, runtime = (value[k] for k in ("start", "relay", "report", "runtime"))
    start_fields = {"permit_sha256", "request_run", "start_intent_at"}
    require(isinstance(start, dict) and set(start) in (start_fields, start_fields | {"approval_verdict"})
            and hex_id(start["permit_sha256"], 64) and positive(start["request_run"])
            and positive(start["start_intent_at"]), "invalid VPS start evidence")
    if "approval_verdict" in start:
        approval = start["approval_verdict"]
        require(isinstance(approval, dict) and set(approval) == request.START_APPROVAL_FIELDS,
                "invalid VPS start approval evidence")
    require(isinstance(relay, dict) and relay.get("phase") in TERMINALS and relay.get("fixture") is False
            and target(relay.get("target"))["attempt"] == attempt and positive(relay.get("finished_at"))
            and isinstance(relay.get("receipt"), str)
            and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", relay["receipt"]),
            "VPS evidence does not bind a non-fixture terminal attempt")
    require(isinstance(report, dict) and isinstance(runtime, dict)
            and set(runtime) == {"web_sha", "mcp_sha", "healthy", "identity"}
            and runtime["healthy"] is True and hex_id(runtime["web_sha"], 40)
            and hex_id(runtime["mcp_sha"], 40) and hex_id(runtime["identity"], 64),
            "invalid VPS route evidence")
    phase, candidate = relay["phase"], relay["target"]
    status = {key: relay[key] for key in ("target", "phase", "receipt", "fixture", "finished_at")}
    if phase == "rejected":
        require(not report and relay.get("publication") is None and relay.get("journal") == []
                and relay.get("failed_stage") == "candidate", "invalid pre-cutover rejection evidence")
        status.update(publication=None, journal=[], failed_stage="candidate")
    else:
        require(report.get("target") == candidate and report.get("phase") == phase
                and isinstance(relay.get("publication"), dict) and relay.get("live") is True,
                "invalid VPS terminal report")
        pub = report.get("publication") or {}
        facts = pub.get("facts") or {}
        comment_id = pub.get("comment_id")
        require(pub.get("state") == "linked" and positive(comment_id) and hex_id(pub.get("outcome"), 64)
                and relay["publication"] == {"state": "linked", "comment_id": comment_id}
                and facts.get("pr") == candidate["pr"] and facts.get("sha") == candidate["head"]
                and facts.get("receipt") == relay["receipt"] and type(facts.get("rc")) is int,
                "VPS terminal publication binding changed")
        report = {"phase": phase, "target": candidate, "publication": {
            "state": "linked", "comment_id": comment_id, "outcome": pub["outcome"],
            "facts": asdict(PublicDeployFacts(**facts)),
        }}
        status.update(publication=relay["publication"], live=True)
        if phase == "settled":
            observed, remote = relay.get("observed") or {}, relay.get("remote") or {}
            require(observed.get("sha") == remote.get("main") == remote.get("head") == candidate["head"]
                    and hex_id(observed.get("identity"), 64) and remote.get("pr_id") == candidate["pr_id"]
                    and remote.get("pr_node") == candidate["pr_node"]
                    and positive(relay.get("observation_seconds")) and positive(relay.get("samples")),
                    "invalid VPS settlement observation")
            status.update(observed={key: observed[key] for key in ("sha", "identity")},
                          remote={key: remote[key] for key in ("main", "head", "pr_id", "pr_node")},
                          observation_seconds=relay["observation_seconds"], samples=relay["samples"])
        else:
            restored = relay.get("rollback_runtime") or {}
            require(hex_id(restored.get("sha"), 40) and hex_id(restored.get("identity"), 64),
                    "invalid VPS rollback observation")
            status["rollback_runtime"] = {key: restored[key] for key in ("sha", "identity")}
    return {"start": start, "relay": status, "report": report, "runtime": runtime}


def vps_evidence(attempt, pin):
    require(hex_id(attempt, 32) and hex_id(pin, 64), "fixed evidence request or pin is invalid")
    launcher = checked_file(FIXED_RELEASE, private=False, pin=pin)
    child = subprocess.run([str(launcher), "evidence"],
                           input=canonical({"request_id": attempt}) + b"\n",
                           env=SYSTEM_ENV, cwd="/", timeout=38, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, check=True)
    result = project_evidence(attempt, document_bytes(child.stdout, MAX_EVIDENCE))
    return {**result, "forge": forge_evidence(result, PublicGitHubRead())}


def forge_evidence(evidence, forge):
    """Public identity and comment digest; raw GitHub responses stay on the VPS."""
    relay = evidence["relay"]
    candidate = relay["target"]
    repo = forge.verify_repository()
    main = forge.get(f"{request.API}/git/ref/heads/main")
    pr = forge.get(f"{request.API}/pulls/{candidate['pr']}")
    result = {
        "repo": {key: repo.get(key) for key in ("id", "full_name", "default_branch")},
        "main": {"object": {"sha": main.get("object", {}).get("sha")}},
        "pr": {key: pr.get(key) for key in ("id", "node_id", "merged", "merge_commit_sha")},
        "comment": None,
    }
    result["pr"]["head"] = {"sha": pr.get("head", {}).get("sha")}
    if relay["phase"] != "rejected":
        comment_id = relay["publication"]["comment_id"]
        comment = forge.get(f"{request.API}/issues/comments/{comment_id}")
        body = comment.get("body")
        require(isinstance(body, str), "public release comment is missing")
        result["comment"] = {
            "id": comment.get("id"), "user": {"id": comment.get("user", {}).get("id")},
            "issue_url": comment.get("issue_url"), "payload_sha256": request._payload_digest(body),
        }
    return result


class Evidence:
    """Guard the installed VPS evidence wire and expose only the fields Lucy uses."""

    def __init__(self, evidence_reader, permit_reader):
        self.evidence_reader = evidence_reader
        self.permit_reader = permit_reader
        self.attempt = None
        self.snapshot = None
        self.relay_observed = False

    def _read(self, attempt):
        permit = self.permit_reader(attempt)
        require(callable(self.evidence_reader), "no active protected evidence session")
        value = self.evidence_reader(attempt)
        require(isinstance(value, dict) and set(value) == {"start", "relay", "report", "runtime", "forge"},
                "unexpected protected evidence envelope")
        raw = {k: v for k, v in value.items() if k != "forge"}
        projected = project_evidence(attempt, raw)
        require(raw == projected and raw["start"]["permit_sha256"] == digest(permit)
                and raw["relay"]["target"] == permit["target"], "VPS evidence wire or local permit binding changed")
        start = projected["start"]
        if "approval_verdict" in start:
            require(request.start_approval_matches(start["approval_verdict"], permit, start["start_intent_at"]),
                    "VPS start approval differs from the original permit")
        forge = value["forge"]
        require(isinstance(forge, dict) and set(forge) == {"repo", "main", "pr", "comment"}
                and all(isinstance(forge[key], dict) for key in ("repo", "main", "pr")),
                "invalid fixed GitHub evidence")
        return {**projected, "forge": forge}

    def start(self, attempt):
        self.snapshot = self._read(attempt)
        self.attempt = attempt
        self.relay_observed = False
        return self.snapshot["start"]

    def relay(self, attempt):
        require(self.attempt == attempt and self.snapshot is not None, "VPS terminal snapshot is unbound")
        # A second fresh SSH read after the forge checks verifies continuity.
        if self.relay_observed:
            require(self._read(attempt) == self.snapshot, "VPS evidence changed during readback")
        self.relay_observed = True
        return self.snapshot["relay"]

    def report(self, attempt):
        require(self.attempt == attempt and self.snapshot is not None, "VPS report snapshot is unbound")
        return self.snapshot["report"]

    def runtime(self):
        require(self.snapshot is not None, "VPS runtime snapshot is unbound")
        return self.snapshot["runtime"]

    def verify_repository(self):
        require(self.snapshot is not None, "VPS forge snapshot is unbound")
        return self.snapshot["forge"]["repo"]

    def get(self, path):
        require(self.snapshot is not None, "VPS forge snapshot is unbound")
        forge = self.snapshot["forge"]
        candidate = self.snapshot["relay"]["target"]
        if path == f"{request.API}/git/ref/heads/main":
            return forge["main"]
        if path == f"{request.API}/pulls/{candidate['pr']}":
            return forge["pr"]
        publication = self.snapshot["report"].get("publication") or {}
        comment_id = publication.get("comment_id")
        require(positive(comment_id) and path == f"{request.API}/issues/comments/{comment_id}",
                "unexpected fixed GitHub evidence read")
        comment = forge["comment"]
        require(isinstance(comment, dict) and set(comment) == {"id", "user", "issue_url", "payload_sha256"},
                "invalid fixed comment evidence")
        facts = PublicDeployFacts(**publication["facts"])
        body = render_public(facts)
        require(request._payload_digest(body) == comment["payload_sha256"],
                "GitHub comment digest does not match the typed report")
        return {key: comment[key] for key in ("id", "user", "issue_url")} | {"body": body}


class Owner:
    def __init__(self, path=None, *, anchor=None, work_v2=None, github=None):
        if path is None:
            path = lucy.owner_profile("owner.json")
        self.profile = private_object(path, anchor=anchor)
        require(set(self.profile) == {
            "version", "owner", "workspace", "permit_dir", "binding_dir", "result_dir",
            "operator_ssh", "report_actor_id",
        } and type(self.profile["version"]) is int and self.profile["version"] == 1
            and isinstance(self.profile["owner"], str) and self.profile["owner"]
            and positive(self.profile["report_actor_id"]), "invalid protected owner profile")
        self.anchor = anchor
        require(work_v2 is None or anchor is not None, "work-v2 test replacement requires a fixture anchor")
        self.work_v2 = work_v2 if work_v2 is not None else lucy.WorkV2()
        self.github = github
        self.live_approval = None

    def _directory(self, key):
        directory = protected_path(Path(self.profile[key]), os.geteuid(), anchor=self.anchor, private=True)
        require(directory.is_dir(), "protected bridge directory required")
        return directory

    def permit(self, attempt):
        require(hex_id(attempt, 32), "invalid protected permit attempt")
        value = request.validate_permit(private_object(
            self._directory("permit_dir") / f"{attempt}.json", anchor=self.anchor))
        require(value["target"]["attempt"] == attempt, "protected permit file mismatch")
        return value

    def binding(self, attempt):
        require(hex_id(attempt, 32), "invalid protected wait attempt")
        value = private_object(self._directory("binding_dir") / f"{attempt}.json", anchor=self.anchor)
        require(set(value) == BINDING_FIELDS | {"attempt"} and value.pop("attempt") == attempt,
                "protected wait binding file mismatch")
        return lucy.ResultWaitBinding(**value)

    def bridge(self, evidence_reader=None):
        from scripts.prod_agent.lightweight_release_source import owner_instruction_proof

        evidence = Evidence(evidence_reader, self.permit)
        return lucy.LucyReleaseBridge(
            work_v2=self.work_v2, owner=self.profile["owner"], result_directory=self._directory("result_dir"),
            permit_reader=self.permit, binding_reader=self.binding, start_reader=evidence.start,
            relay_reader=evidence.relay, report_reader=evidence.report, runtime_reader=evidence.runtime,
            github=self.github if self.github is not None else evidence, report_actor_id=self.profile["report_actor_id"],
            instruction_proof_reader=owner_instruction_proof,
        )

    def check_workspace(self):
        path = Path(self.profile["workspace"])
        protected_path(path, os.geteuid(), anchor=self.anchor)
        require(Path.cwd() == path, "start the bridge from the registered owner's workspace")

    def release_facts(self, pr):
        require(positive(pr), "exact PR number required")
        session = secrets.token_hex(16)
        with FixedSSH(self.profile["operator_ssh"], anchor=self.anchor).session() as channel:
            channel.send(frame(session, 0, "facts", {"pr": pr}))
            _, facts = unpack(channel.recv(12), session, 1, ("facts_reply",))
        return facts

    def read_original_terminal(self, permit, *, run_id=None):
        """Recover only a previously started terminal; this session has no write callbacks."""
        permit = request.validate_permit(permit)
        attempt = permit["target"]["attempt"]
        binding = self.binding(attempt)
        require(binding.ticket_id == permit["ticket"] and binding.owner == self.profile["owner"],
                "original terminal read does not bind the owner")
        identity = admission_identity(permit, binding)
        session = secrets.token_hex(16)
        ssh = FixedSSH(self.profile["operator_ssh"], anchor=self.anchor)
        with ssh.session() as channel:
            channel.send(frame(session, 0, "open", {"mode": "terminal-read", "permit": permit,
                **{key: val for key, val in identity.items() if key != "version"}}))
            kind, payload = unpack(channel.recv(85), session, 1, ("terminal-evidence", "finish"))
            if kind == "finish":
                require(payload == {"status": "unknown"}, "unexpected terminal-read receipt")
                return None
        evidence = Evidence(lambda _: payload, lambda _: permit)
        start = evidence.start(attempt)
        status = evidence.relay(attempt)
        require(run_id is None or start["request_run"] == run_id, "terminal run differs from the original workflow run")
        require(permit["issued_at"] <= start["start_intent_at"] < permit["expires_at"]
                and start["start_intent_at"] <= status["finished_at"], "terminal did not follow the original start")
        repo = evidence.verify_repository()
        require(repo == {"id": request.REPOSITORY_ID, "full_name": request.REPO, "default_branch": "main"},
                "terminal repository differs from the approved repository")
        pr = evidence.get(f"{request.API}/pulls/{permit['target']['pr']}")
        main = evidence.get(f"{request.API}/git/ref/heads/main")
        report = evidence.report(attempt)
        comment = (evidence.get(f"{request.API}/issues/comments/{status['publication']['comment_id']}")
                   if status["phase"] != "rejected" else {})
        result = request.terminal_result(permit, status, actual_main=main["object"]["sha"],
                                         live_runtime=evidence.runtime(), remote_pr=pr, comment=comment,
                                         report_status=report, report_actor_id=self.profile["report_actor_id"])
        return {"status": "terminal_read_only", "phase": status["phase"], "outcome": result["outcome"]}

    def approval_verdict(self, query):
        if self.live_approval is None:
            require(self.anchor is not None, "original Lucy approval source is unavailable")
            return self.bridge().approval_verdict(query)
        from scripts.prod_agent.lightweight_release_issuer import protected_approval

        owner_message("approval", query)
        attempt = query["attempt"]
        approval = self.live_approval(attempt)
        now = int(time.time())
        permit = protected_approval(approval, attempt, now)
        bound_message("approval", query, permit)
        require(permit == self.permit(attempt) and approval["owner"] == self.profile["owner"],
                "original Lucy release approval differs")
        return {**query, "active": True, "paused": False, "checked_at": now}

    def closeout_verdict(self, query):
        return self.bridge().approval_verdict(query, closeout=True)

    def run(self, attempt, *, receipt_only=False, started_only=False, terminal_only=False):
        require(hex_id(attempt, 32) and sum((receipt_only, started_only, terminal_only)) <= 1,
                "invalid owner release mode or request ID")
        local = self.bridge()
        entry = local._read_journal(local._journal_path(attempt))
        binding = self.binding(attempt)
        ack_only = entry is not None
        require(ack_only or not receipt_only, "no original result submission for receipt-only recovery")
        if ack_only:
            recorded = local._reconcile_journal(attempt, entry)
            if recorded is None:
                raise lucy.ResultRecordUnconfirmed(False)
            permit = entry["permit"]
        else:
            permit = self.permit(attempt)
            check = self.closeout_verdict if terminal_only else self.approval_verdict
            verdict = check(approval_query(permit))
            require(verdict["active"] and not verdict["paused"], "Lucy approval or wait is inactive")
        require(binding.ticket_id == permit["ticket"] and binding.owner == self.profile["owner"],
                "owner release binding differs from the permit")
        ssh = FixedSSH(self.profile["operator_ssh"], anchor=self.anchor)
        with ssh.session() as channel:
            return owner_session(self, channel, permit, binding, ack_only=ack_only,
                                 started_only=started_only, terminal_only=terminal_only and not ack_only)


def approval_query(permit):
    return {"version": 1, "nonce": secrets.token_hex(16), "attempt": permit["target"]["attempt"],
            "ticket": permit["ticket"], "approval": permit["approval"], "permit_sha256": digest(permit)}


def admission_identity(permit, binding):
    """Stable digest projection for the existing formal permit publisher."""
    require(isinstance(binding, lucy.ResultWaitBinding) and binding.ticket_id == permit["ticket"],
            "formal checkpoint does not bind the permit ticket")
    return {"version": 1, "permit_sha256": digest(permit), "binding_sha256": digest(asdict(binding)),
            "checkpoint_id": binding.checkpoint_id}


def bound_message(mode, value, permit):
    owner_message(mode, value)
    if mode in DECISIONS:
        require(value["attempt"] == permit["target"]["attempt"] and value["ticket"] == permit["ticket"]
                and value["approval"] == permit["approval"] and value["permit_sha256"] == digest(permit),
                "approval request differs from the session permit")
    else:
        require(value["target"] == permit["target"], "result request differs from the session permit")


def owner_session(owner, channel, permit, binding, *, ack_only=False, started_only=False, terminal_only=False):
    session = secrets.token_hex(16)
    identity = admission_identity(permit, binding)
    permit_sha = identity["permit_sha256"]
    mode = ("ack-only" if ack_only else "terminal-only" if terminal_only
            else "started-only" if started_only else "run")
    opening = {"mode": mode, "permit": permit,
               **{key: val for key, val in identity.items() if key != "version"}}
    channel.send(frame(session, 0, "open", opening))
    attempt = permit["target"]["attempt"]
    confirmed = ack_only
    deadline = time.monotonic() + FRAME_TIMEOUT
    seq = 1
    while True:
        kind, payload = unpack(channel.recv(max(0, deadline - time.monotonic())), session, seq,
                               (*CALLBACKS, "finish"))
        if kind == "finish":
            require(set(payload) == {"status"} and payload["status"] in ("delivered", "waiting", "unknown")
                    and (payload["status"] != "delivered" or confirmed), "unconfirmed session result")
            return payload
        bound_message(kind, payload, permit)

        def evidence_reader(attempt_id, seq=seq):
            require(not ack_only and attempt_id == attempt, "evidence read escaped the session")
            channel.send(frame(session, seq, "evidence", {"attempt": attempt, "permit_sha256": permit_sha}))
            return unpack(channel.recv(43), session, seq, ("evidence_reply",))[1]

        if kind in DECISIONS:
            require(not ack_only and (not terminal_only or kind == "terminal-closeout"),
                    "session cannot answer this release decision")
            try:
                require(owner.binding(attempt) == binding, "protected wait binding changed")
                check = owner.closeout_verdict if kind == "terminal-closeout" else owner.approval_verdict
                verdict = check(payload)
            except (OSError, ValueError, subprocess.SubprocessError):
                verdict = {**payload, "active": False, "paused": False, "checked_at": int(time.time())}
            channel.send(frame(session, seq, kind + "_reply", verdict))
        else:
            require(not terminal_only or payload["phase"] in {"settled", "rolled_back"},
                    "terminal closeout cannot record another outcome")
            require(owner.binding(attempt) == binding, "protected wait binding changed")
            try:
                receipt = owner.bridge(evidence_reader).receive_result(payload, readback_only=ack_only)
            except lucy.ResultRecordUnconfirmed:
                channel.send(frame(session, seq, "result_reply", {"status": "unconfirmed"}))
            else:
                confirmed = True
                channel.send(frame(session, seq, "result_reply", {"status": "confirmed", "receipt": receipt}))
        seq += 1


class VpsExchange:
    """Carry bound release decisions and results over the original session."""

    def __init__(self, channel, session, permit, checkpoint_id, evidence_reader):
        self.channel, self.session = channel, session
        self.permit, self.checkpoint_id = permit, checkpoint_id
        self.evidence_reader = evidence_reader
        self.approval_guard = None
        self.seq = 1

    def callback(self, kind, payload):
        require(kind in CALLBACKS, "unexpected callback")
        bound_message(kind, payload, self.permit)
        seq = self.seq
        self.seq += 1
        self.channel.send(frame(self.session, seq, kind, payload))
        if kind in DECISIONS:
            answer = unpack(self.channel.recv(8), self.session, seq, (kind + "_reply",))[1]
            now = int(time.time())
            require(set(answer) == set(payload) | {"active", "paused", "checked_at"}
                    and all(answer[key] == val for key, val in payload.items())
                    and type(answer["active"]) is bool and type(answer["paused"]) is bool
                    and type(answer["checked_at"]) is int and now - 9 <= answer["checked_at"] <= now,
                    "unconfirmed approval response")
            if answer["active"] and not answer["paused"]:
                if self.approval_guard is not None:
                    self.approval_guard()
            return answer
        deadline = time.monotonic() + 112
        while True:
            mode, answer = unpack(self.channel.recv(max(0, deadline - time.monotonic())),
                                  self.session, seq, ("evidence", "result_reply"))
            if mode == "result_reply":
                require(set(answer) == {"status", "receipt"} and answer["status"] == "confirmed"
                        and isinstance(answer["receipt"], dict)
                        and answer["receipt"].get("checkpoint_id") == self.checkpoint_id,
                        "owner result receipt unconfirmed")
                return answer["receipt"]
            attempt = self.permit["target"]["attempt"]
            require(answer == {"attempt": attempt, "permit_sha256": digest(self.permit)},
                    "evidence request differs from the session permit")
            self.channel.send(frame(self.session, seq, "evidence_reply", self.evidence_reader(attempt)))

    def finish(self, status):
        self.channel.send(frame(self.session, self.seq, "finish", {"status": status}))


def callback_path(profile, attempt):
    require(hex_id(attempt, 32), "invalid callback attempt")
    directory = protected_path(Path(profile["callback_dir"]), os.geteuid(), private=True)
    path = directory / f"{attempt}.sock"
    require(directory.is_dir() and len(os.fsencode(path)) <= 100, "invalid private VPS callback directory")
    return path


def local_callback(profile, kind, value):
    owner_message(kind, value)
    attempt = value["attempt"] if kind in DECISIONS else value["target"]["attempt"]
    path = callback_path(profile, attempt)
    info = path.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077, "private VPS callback is unavailable")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(9 if kind in DECISIONS else 116)
        channel.connect(str(path))
        with channel.makefile("wb") as stream:
            write(stream, {"kind": kind, "payload": value})
        channel.shutdown(socket.SHUT_WR)
        with channel.makefile("rb") as stream:
            response = document(stream)
    require(set(response) == {"ok", "payload"} and response["ok"] is True
            and isinstance(response["payload"], dict), "release session callback unconfirmed")
    return response["payload"]


def serve_callback(connection, exchange, *, ack_only):
    try:
        with connection.makefile("rb") as stream:
            value = document(stream)
        require(set(value) == {"kind", "payload"} and value["kind"] in CALLBACKS
                and isinstance(value["payload"], dict) and (not ack_only or value["kind"] == "result"),
                "invalid private VPS callback")
        answer = {"ok": True, "payload": exchange.callback(value["kind"], value["payload"])}
    except Exception:
        answer = {"ok": False}
    with connection.makefile("wb") as stream:
        write(stream, answer)


class CallbackNotSettled(ValueError):
    """The broker still owns the wire, so the session cannot emit a final frame."""


@contextmanager
def callbacks(profile, exchange, *, ack_only):
    path = callback_path(profile, exchange.permit["target"]["attempt"])
    stopped = threading.Event()
    # The process owns this per-attempt socket only for the duration of SSH.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        identity = path.lstat()
        server.listen(2)
        server.settimeout(0.25)

        def consume():
            while not stopped.is_set():
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                with connection:
                    connection.settimeout(2)
                    try:
                        serve_callback(connection, exchange, ack_only=ack_only)
                    except OSError:
                        continue

        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        try:
            yield
        finally:
            stopped.set()
            server.close()
            worker.join(timeout=3)
            if os.path.samestat(identity, path.lstat()):
                path.unlink()
            if worker.is_alive():
                raise CallbackNotSettled("release callback has not settled")


def publish_permit(directory, permit):
    """Leave an identical permit in place and reject any competing file."""
    directory = protected_path(Path(directory), os.geteuid(), private=True)
    attempt = permit["target"]["attempt"]
    path = directory / f"{attempt}.json"
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=".session-permit-")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(canonical(permit))
            file.flush()
            os.fsync(file.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary)
    sync_dir(directory)
    require(private_object(path) == permit, "installed or existing permit readback differs")


def admission_binding(profile, attempt, expected, *, publish=False, anchor=None):
    """Freeze the session identity once in the protected VPS admission directory."""
    from scripts.prod_agent.lightweight_release_issuer import private_directory, publish_once

    directory = private_directory(profile["admission_dir"], anchor)
    name = f"{attempt}.json"
    if publish:
        publish_once(directory, name, {"version": 1, **expected}, anchor)
    require(private_object(directory / name, anchor=anchor) == {"version": 1, **expected},
            "original permit or checkpoint differs")


def release_facts(engine, pr):
    """Read only the existing deployment state and root-owned source registration."""
    from scripts.blue_green import deploy_state
    from scripts.prod_agent.lightweight_release_forge import installed_source

    require(positive(pr), "exact PR number required")
    before = deploy_state.load_state(engine.state_dir, strict=True)
    require(before["lock"] is None and before.get("native_queue") is None
            and not deploy_state.native_blocked(engine.state_dir, before), "current deployment is fenced")
    deployed = (before.get("deployed") or {}).get("sha")
    require(hex_id(deployed, 40), "current deployed version is unconfirmed")
    source, verify = installed_source()
    binding = source.candidate({"repository_id": request.REPOSITORY_ID, "pr": pr})
    require(hashlib.sha256(verify()).hexdigest() == engine.profile_sha256,
            "Worker facts do not use the installed engine profile")
    after = deploy_state.load_state(engine.state_dir, strict=True)
    require(after == before and not deploy_state.native_blocked(engine.state_dir, after),
            "release baseline changed during lookup")
    return {"runtime_base": deployed, "generation": before["generation"] + 1,
            "source": binding["source_sha256"]}


def vps_session(channel, profile, engine, *, publisher=publish_permit, admission=admission_binding,
                broker=callbacks, evidence_reader=None, facts_reader=release_facts):
    opening = channel.recv(12)
    session = opening.get("session")
    kind, value = unpack(opening, session, 0, ("open", "facts"))
    if kind == "facts":
        require(set(value) == {"pr"} and positive(value["pr"]), "invalid facts request")
        channel.send(frame(session, 1, "facts_reply", facts_reader(engine, value["pr"])))
        return
    fields = {"mode", "permit", "permit_sha256", "binding_sha256", "checkpoint_id"}
    require(set(value) == fields
            and value["mode"] in ("run", "ack-only", "started-only", "terminal-only", "terminal-read")
            and hex_id(value["binding_sha256"], 64)
            and isinstance(value["checkpoint_id"], str) and re.fullmatch(r"P-[0-9a-f]{32}", value["checkpoint_id"]),
            "invalid fixed release open frame")
    permit = request.validate_permit(value["permit"])
    require(value["permit_sha256"] == digest(permit), "session permit digest mismatch")
    attempt = permit["target"]["attempt"]
    ack_only = value["mode"] == "ack-only"
    started_only = value["mode"] == "started-only"
    terminal_only = value["mode"] == "terminal-only"
    def read_evidence(key):
        if evidence_reader is not None:
            return evidence_reader(key)
        return vps_evidence(key, profile["evidence_program_sha256"])

    if value["mode"] == "terminal-read":
        # This branch never acquires the engine writer lock, invokes drive,
        # opens a callback broker or sends an approval/receipt action.
        try:
            with closing(engine._claims(read_only=True)) as con:
                prior = engine._prior_claim(con, attempt)
            require(prior is not None and prior[0] == permit and positive(prior[2]),
                    "original started attempt is unconfirmed")
            projected = read_evidence(attempt)
            require(projected.get("start", {}).get("permit_sha256") == digest(permit)
                    and projected["start"].get("request_run") == prior[1]
                    and projected["start"].get("start_intent_at") == prior[2]
                    and projected.get("relay", {}).get("target") == permit["target"],
                    "original terminal does not bind the durable start")
        except Exception:
            channel.send(frame(session, 1, "finish", {"status": "unknown"}))
        else:
            channel.send(frame(session, 1, "terminal-evidence", projected))
        return

    exchange = VpsExchange(channel, session, permit, value["checkpoint_id"], read_evidence)
    try:
        with engine._engine_lock():
            if value["mode"] == "run":
                engine.check_dispatch_actor(permit)
            expected = {key: value[key] for key in ("permit_sha256", "binding_sha256", "checkpoint_id")}
            if started_only or terminal_only:
                admission(profile, attempt, expected)
            if ack_only or started_only or terminal_only:
                with closing(engine._claims(read_only=True)) as con:
                    prior = engine._prior_claim(con, attempt)
                require(prior is not None and prior[0] == permit and positive(prior[1]) and positive(prior[2])
                        and permit["issued_at"] <= prior[2] < permit["expires_at"],
                        "no original started attempt for readback")
            if ack_only:
                notice = engine._read_delivery_file(engine._driver_record(attempt, "notice"))
                bound_message("result", notice, permit)
                with broker(profile, exchange, ack_only=True):
                    ack = engine._delivery(permit, notice)
                    require(ack.get("checkpoint_id") == value["checkpoint_id"],
                            "persisted receipt does not match the owner checkpoint")
                status = "delivered"
            else:
                engine.authority_program("release_approval_checker")
                engine.authority_program("release_result_receiver")
                decision = "terminal-closeout" if terminal_only else "approval"
                verdict = exchange.callback(decision, approval_query(permit))
                now = int(time.time())
                require(verdict["active"] and not verdict["paused"]
                        and (terminal_only or permit["issued_at"] <= now < permit["expires_at"]),
                        "owner release decision inactive")
                if not started_only and not terminal_only:
                    admission(profile, attempt, expected, publish=True)
                    publisher(engine.permit_dir, permit)
                exchange.approval_guard = lambda: admission(profile, attempt, expected)
                with broker(profile, exchange, ack_only=False):
                    result = engine._drive(permit, terminal_only=True) if terminal_only else engine._drive(permit)
                status = result["outcome"] if result["outcome"] in ("delivered", "waiting") else "unknown"
    except CallbackNotSettled:
        raise
    except Exception:
        status = "unknown"
    exchange.finish(status)


def relay_profile():
    profile = private_object(PROXY_PROFILE)
    fields = {"version", "admission_dir", "callback_dir", "evidence_program_sha256"}
    require(set(profile) == fields
            and type(profile["version"]) is int and profile["version"] == 1
            and hex_id(profile["evidence_program_sha256"], 64), "invalid protected VPS bridge profile")
    return profile


def serve(argv, stdin, stdout):
    require(len(argv) == 1, "fixed bridge command required")
    mode = argv[0]
    if mode in ("vps-session", "vps-approval", "vps-result"):
        require(sys.platform == "linux" and os.geteuid() == 0, "installed relay identity required")
        profile = relay_profile()
        if mode != "vps-session":
            query = document(stdin)
            kind = mode[4:]
            if kind == "approval" and query.get("purpose") == "terminal-closeout":
                kind = query.pop("purpose")
                write(stdout, {**local_callback(profile, kind, query), "purpose": kind})
            else:
                write(stdout, local_callback(profile, kind, query))
        else:
            from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine

            os.environ.update(DAILYCHECK_GITHUB_LANE="ordinary", DAILYCHECK_HOSTING_PROVIDER="github")
            vps_session(Frames(stdin, stdout), profile, LightweightReleaseEngine())
        return
    raise ValueError("unsupported VPS bridge command")


def main():
    require(sys.flags.isolated, "installed isolated bridge required")
    os.umask(0o077)
    serve(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    try:
        main()
    except lucy.ResultRecordUnconfirmed as error:
        write(sys.stdout.buffer, {"status": "result_record_unconfirmed", "recorded": error.recorded})
        raise SystemExit(1) from None
    except Exception:
        write(sys.stdout.buffer, {"status": "bridge_denied_or_unconfirmed"})
        raise SystemExit(1) from None
