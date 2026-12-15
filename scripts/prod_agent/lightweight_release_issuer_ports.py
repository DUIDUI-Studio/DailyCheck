"""Installed issuer-only GitHub and VPS ports. No generic command or REST passthrough."""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import os
import re
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from scripts.hosting import AccessRole, HostingClient, HostingConfig, Provider, strict_json_loads
from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_github import _github_preconditions
from scripts.prod_agent.relay_protocol import (
    SYSTEM_ENV,
    canonical,
    checked_file,
    digest,
    hex_id,
    lock_file,
    positive,
    require,
)

SSH_COMMANDS = {"stage": "dailycheck-issuer-admission-stage-v1", "verify": "dailycheck-issuer-admission-verify-v1"}
SSH_MODES = {SSH_COMMANDS["stage"]: "vps-project", SSH_COMMANDS["verify"]: "vps-verify"}
GITHUB_MODES = {"preflight", "dispatch", "list", "read"}
HOST = "api.github.com"
API_URL = "https://" + HOST
API_VERSION = "2022-11-28"


def profile(path, fields):
    value = issuer.exact(issuer.transport.private_object(path), {"version", *fields}, "invalid issuer port profile")
    require(issuer.version_one(value["version"]), "invalid issuer port version")
    return value


def identifier(body):
    return issuer.request_id({"request_id": body.get("request_id")})


class AdmissionSSH:
    def __init__(self, endpoint, *, anchor=None):
        self.endpoint, self.anchor = endpoint, anchor
        issuer.exact(endpoint, {"host", "user", "port", "identity", "known_hosts"}, "invalid admission SSH profile")
        host, user, port = (endpoint[key] for key in ("host", "user", "port"))
        require(isinstance(host, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host)
                and isinstance(user, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user)
                and type(port) is int and 1 <= port <= 65535, "invalid admission SSH address")
        self.destination = f"{user}@{host}"

    def __call__(self, mode, body):
        issuer.request_id(body)
        require(mode in SSH_COMMANDS, "invalid admission SSH operation")
        identity = checked_file(self.endpoint["identity"], anchor=self.anchor)
        hosts = checked_file(self.endpoint["known_hosts"], anchor=self.anchor)
        require(identity != hosts, "separate SSH identity and host pin required")
        # OpenSSH expands tokens in some path settings. Permit only literal paths.
        require(all(not any(char in '%$"\\\r\n' for char in str(path)) for path in (identity, hosts)),
                "invalid literal admission SSH pin path")
        result = subprocess.run([
            "/usr/bin/ssh", "-F", "/dev/null", "-T", "-p", str(self.endpoint["port"]), "-i", str(identity),
            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f'UserKnownHostsFile="{hosts}"',
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=4",
            "-o", "ConnectionAttempts=1", "--", self.destination, SSH_COMMANDS[mode],
        ], input=canonical(body) + b"\n", env=SYSTEM_ENV, cwd="/", timeout=55,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
        require(result.returncode == 0, "VPS admission response unconfirmed")
        value = issuer.transport.document(BytesIO(result.stdout))
        issuer.exact(value, {"version", "permit_sha256", "binding_sha256", "checkpoint_id"},
                     "invalid VPS admission reply")
        require(issuer.version_one(value["version"]) and hex_id(value["permit_sha256"], 64)
                and hex_id(value["binding_sha256"], 64) and isinstance(value["checkpoint_id"], str)
                and issuer.CHECKPOINT.fullmatch(value["checkpoint_id"]), "invalid VPS admission reply identity")
        return value


def ingress(command, stdin, stdout, serve=issuer.serve):
    require(command in SSH_MODES, "unrecognized issuer SSH original command")
    return serve([SSH_MODES[command]], stdin, stdout)


def existing_gh_token(spec):
    issuer.exact(spec, {"path", "sha256"}, "invalid installed gh executable")
    require(hex_id(spec["sha256"], 64), "gh executable digest required")
    path = Path(spec["path"])
    file_owner = path.lstat().st_uid
    require(file_owner in {0, os.geteuid()}, "unprotected gh executable owner")
    path = protected_path(path, file_owner)
    require(path.is_file() and os.access(path, os.X_OK)
            and hashlib.sha256(path.read_bytes()).hexdigest() == spec["sha256"], "installed gh executable differs")
    env = {
        **SYSTEM_ENV, "HOME": str(lucy.owner_home()), "GH_HOST": "github.com",
        "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
    }
    result = subprocess.run(
        [str(path), "auth", "token", "--hostname", "github.com"], env=env, cwd="/", stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False,
    )
    require(result.returncode == 0 and re.fullmatch(rb"[A-Za-z0-9_\-]{1,1024}\n?", result.stdout),
            "existing GitHub login unavailable")
    return result.stdout.strip().decode("ascii")


class ActionsHTTPS:
    """One exchange on the fixed GitHub origin per call, without redirect or retry."""

    def __init__(self, token, workflow_path, *, connect=http.client.HTTPSConnection):
        require(re.fullmatch(re.escape(release.API) + r"/actions/workflows/[1-9][0-9]*", workflow_path),
                "invalid fixed GitHub workflow route")
        self.token, self.workflow_path, self.connect = token, workflow_path, connect

    def _exchange(self, method, path, body=None):
        headers = {
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION, "User-Agent": "dailycheck-release-issuer/1",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        with closing(self.connect(HOST, timeout=8)) as connection:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if method == "POST" or response.status != 200:
                return response.status, None
            return response.status, strict_json_loads(response.read(8193), max_bytes=8192)

    def actor(self):
        code, data = self._exchange("GET", "/user")
        require(code == 200 and isinstance(data, dict) and positive(data.get("id")),
                "existing GitHub actor unconfirmed")
        return data["id"]

    def dispatch(self, attempt):
        require(hex_id(attempt, 32), "invalid GitHub request ID")
        payload = {"ref": "main", "inputs": {"request_id": attempt}}
        status, _ = self._exchange("POST", self.workflow_path + "/dispatches", canonical(payload))
        return {"status_code": status}


class GitHubPort:
    def __init__(self, *, actors, reader, policy, permits, bindings, journal, source, work_v2, vps,
                 clock=time.time, anchor=None):
        self.actors, self.reader, self.policy = actors, reader, policy
        self.workflow_id = policy["workflow_id"]
        require(positive(self.workflow_id) and positive(policy["actor_id"]) and hex_id(policy["workflow_blob"], 40),
                "invalid installed Actions policy")
        self.workflow_path = f"{release.API}/actions/workflows/{self.workflow_id}"
        self.permits, self.bindings, self.journal = (
            issuer.private_directory(path, anchor) for path in (permits, bindings, journal)
        )
        self.source, self.work_v2, self.vps, self.clock, self.anchor = source, work_v2, vps, clock, anchor

    def _approval(self, attempt):
        value = self.source("approval", {"request_id": attempt})
        permit = issuer.protected_approval(value, attempt, int(self.clock()))
        require(value["owner"] == self.policy["owner"] and permit["actor_id"] == self.policy["actor_id"],
                "installed approval owner or actor differs")
        return value, permit

    def _permit(self, attempt):
        permit = release.validate_permit(issuer.transport.private_object(
            self.permits / f"{attempt}.json", anchor=self.anchor))
        require(permit["target"]["attempt"] == attempt and permit["actor_id"] == self.policy["actor_id"],
                "protected GitHub permit differs")
        return permit

    def _facts(self, permit):
        candidate = permit["target"]
        repo = self.reader.verify_repository()
        workflow = self.reader.get(self.workflow_path)
        blob = self.reader.get(f"{release.API}/contents/{release.WORKFLOW}?ref={candidate['base']}")
        commit = self.reader.get(f"{release.API}/git/commits/{candidate['head']}")
        actor = self.actors.actor()
        ready = _github_preconditions(self.reader, candidate["pr"], candidate["head"], candidate["base"])
        require(workflow.get("id") == self.workflow_id and workflow.get("path") == release.WORKFLOW
                and workflow.get("state") == "active" and blob.get("type") == "file"
                and blob.get("path") == release.WORKFLOW and commit.get("sha") == candidate["head"]
                and actor == permit["actor_id"] == self.policy["actor_id"], "GitHub workflow, commit or actor changed")
        return {
            "repository_id": repo["id"], "repository": repo["full_name"], "default_branch": repo["default_branch"],
            "workflow_id": workflow["id"], "workflow_blob": blob["sha"], "actor_id": actor,
            "pr_id": ready["pr_id"], "pr_node": ready["pr_node"], "ref": ready["head_ref"],
            "head": ready["head"], "base": ready["base"], "tree": commit["tree"]["sha"],
            "ci_run": ready["ci"]["run_id"], "ci_attempt": ready["ci"]["run_attempt"],
            "body_sha256": ready["body_sha256"],
        }

    def _list(self, body, attempt, permit):
        issuer.exact(body, {"request_id", "path", "params"}, "invalid GitHub list request")
        since = datetime.fromtimestamp(permit["issued_at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        params = {"branch": "main", "event": "workflow_dispatch", "created": f">={since}"}
        require(body["path"] == self.workflow_path + "/runs" and body["params"] == params,
                "GitHub list route or filter differs")
        self.reader.verify_repository()
        title = release.TITLE + attempt
        rows = self.reader.pages(body["path"], key="workflow_runs", params=params)
        return {"workflow_runs": [{"id": row["id"], "display_title": title}
                                  for row in rows if row.get("display_title") == title]}

    def _read(self, body, attempt, permit):
        issuer.exact(body, {"request_id", "path"}, "invalid GitHub read request")
        path = body["path"]
        require(isinstance(path, str), "invalid GitHub read path")
        blob_path = f"{release.API}/contents/{release.WORKFLOW}?ref={permit['target']['base']}"
        if path == blob_path:
            value = self.reader.get(path)
            return {key: value.get(key) for key in ("path", "type", "sha")}
        require(re.fullmatch(re.escape(release.API) + r"/actions/runs/[1-9][0-9]*", path),
                "GitHub read route is outside issuer scope")
        value = self.reader.get(path)
        require(value.get("display_title") == release.TITLE + attempt and value.get("workflow_id") == self.workflow_id,
                "GitHub read is not the original issuer run")
        fields = ("id", "workflow_id", "path", "head_branch", "head_sha", "event",
                  "run_attempt", "created_at", "display_title")
        return {key: value.get(key) for key in fields} | {
            key: {"id": (value.get(key) or {}).get("id")}
            for key in ("repository", "head_repository", "actor", "triggering_actor")
        }

    def _dispatch(self, body):
        issuer.exact(body, {"method", "path", "body"}, "invalid GitHub dispatch request")
        payload = issuer.exact(body["body"], {"ref", "inputs"}, "invalid GitHub dispatch body")
        attempt = issuer.request_id(payload["inputs"])
        require(body["method"] == "POST" and body["path"] == self.workflow_path + "/dispatches"
                and payload["ref"] == "main", "GitHub write route is outside issuer scope")
        with lock_file(self.journal, f"{attempt}.post.lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            permit = self._permit(attempt)
            intent = issuer.transport.private_object(self.journal / f"{attempt}.json", anchor=self.anchor)
            require(intent == {"version": 1, "permit_sha256": digest(permit), "state": "intent",
                               "workflow_id": self.workflow_id, "workflow_blob": self.policy["workflow_blob"]},
                    "fixed GitHub dispatch requires the original durable intent")
            post = self.journal / f"{attempt}.post.json"
            try:
                post.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("an outgoing POST may already have occurred")

            # Reuse the issuer's precise fact comparison, then refresh the native owner wait.
            release_gate = issuer.GitHubRequest(
                self, self.workflow_id,
                self.policy["workflow_blob"], self.policy["actor_id"],
            )
            release_gate.check(permit)
            approval, current = self._approval(attempt)
            require(current == permit, "GitHub dispatch approval changed")
            binding = issuer.read_binding(self.work_v2, approval, permit, clock=self.clock, source=self.source)
            stored_binding = issuer.transport.private_object(self.bindings / f"{attempt}.json", anchor=self.anchor)
            require(stored_binding == {"attempt": attempt, **asdict(binding)}
                    and self._approval(attempt) == (approval, permit), "GitHub dispatch waiting or approval changed")
            if self.vps is not None:
                require(canonical(self.vps("verify", {"request_id": attempt})) ==
                        canonical(issuer.projection(permit, binding)), "previous-generation VPS admission changed")
            issuer.publish_once(self.journal, post.name, intent, self.anchor)
            now = int(self.clock())
            require(permit["issued_at"] <= now < min(permit["expires_at"], release._epoch(binding.fallback_at_utc)),
                    "GitHub dispatch decision or wait expired")
            return self.actors.dispatch(attempt)

    def __call__(self, mode, body):
        require(mode in GITHUB_MODES and isinstance(body, dict), "invalid GitHub issuer operation")
        if mode == "dispatch":
            return self._dispatch(body)
        attempt = identifier(body)
        if mode == "preflight":
            _, permit = self._approval(attempt)
            target = permit["target"]
            require(body == {"pr": target["pr"], "head": target["head"], "base": target["base"],
                             "workflow_id": self.workflow_id, "request_id": attempt}, "preflight target differs")
            return self._facts(permit)
        permit = self._permit(attempt)
        return self._list(body, attempt, permit) if mode == "list" else self._read(body, attempt, permit)


def release_reader(token):
    return HostingClient(HostingConfig(Provider.GITHUB, API_URL, release.REPO, AccessRole.READ, token))


def installed_github():
    policy = profile(lucy.owner_profile("issuer.json"), {
        "owner", "workspace", "permit_dir", "binding_dir", "journal_dir", "source",
        "vps", "github", "workflow_id", "workflow_blob", "actor_id",
    })
    workspace = protected_path(Path(policy["workspace"]), os.geteuid())
    require(Path.cwd() == workspace, "start from the registered owner's workspace")
    require(positive(policy["workflow_id"]), "fixed workflow ID required")
    token = existing_gh_token(profile(lucy.owner_profile("issuer-github.json"), {"gh"})["gh"])
    actors = ActionsHTTPS(token, f"{release.API}/actions/workflows/{policy['workflow_id']}")
    reader = release_reader(token)
    return GitHubPort(actors=actors, reader=reader, policy=policy, permits=policy["permit_dir"],
                      bindings=policy["binding_dir"], journal=policy["journal_dir"],
                      source=issuer.InstalledPort(policy["source"]), work_v2=issuer.lucy.WorkV2(),
                      vps=issuer.InstalledPort(policy["vps"]))


def attach_instruction_reader(bridge, source):
    """Bind the result bridge to the installed source, with no proof in the session wire."""
    require(hasattr(bridge, "instruction_proof_reader"), "installed result bridge lacks original instruction support")

    def read(attempt):
        proof = issuer.read_instruction_proof(source, attempt)
        if proof is None:
            return None
        permit = bridge.permit_reader(attempt)
        binding = bridge.binding_reader(attempt)
        return proof if issuer.instruction_matches(proof, permit, binding) else None

    bridge.instruction_proof_reader = read
    return bridge


def result_owner(mode, body):
    attempt = issuer.request_id(body)
    require(hasattr(issuer.transport.Owner, "run"), "installed result owner session is unavailable")
    policy = profile(lucy.owner_profile("issuer.json"), {
        "owner", "workspace", "permit_dir", "binding_dir", "journal_dir", "source",
        "vps", "github", "workflow_id", "workflow_blob", "actor_id",
    })
    source = issuer.InstalledPort(policy["source"])

    class Owner(issuer.transport.Owner):
        def bridge(self, evidence_reader=None):
            return attach_instruction_reader(super().bridge(evidence_reader), source)

    owner = Owner()
    owner.check_workspace()
    require(all(owner.profile[key] == policy[key] for key in ("owner", "workspace", "permit_dir", "binding_dir")),
            "result bridge and issuer identity or directories differ")
    if mode == "owner-reconcile":
        return {"recorded_result": owner.bridge().read_recorded_result(attempt) is not None}
    return owner.run(attempt)


def owner_session_ingress(command, stdin, stdout, *, bridge, engine_factory):
    """The existing owner-session route has a separate fixed ingress and fresh admission guard."""
    expected = getattr(bridge, "SESSION_COMMAND", None)
    require(expected is not None and command == expected, "unrecognized issuer owner session command")
    bridge.vps_session(bridge.Frames(stdin, stdout), bridge.relay_profile(), engine_factory())


def serve(argv, stdin, stdout):
    require(len(argv) == 1, "fixed issuer port command required")
    mode = argv[0]
    if mode in ("ingress", "owner-session-ingress"):
        require(sys.platform == "linux" and os.geteuid() == 0, "installed relay identity required")
        command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
        if mode == "ingress":
            return ingress(command, stdin, stdout)
        from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine

        os.environ.update(DAILYCHECK_GITHUB_LANE="ordinary", DAILYCHECK_HOSTING_PROVIDER="github")
        owner_session_ingress(command, stdin, stdout, bridge=issuer.transport,
                              engine_factory=LightweightReleaseEngine)
        return False
    require(sys.platform == "darwin" and os.geteuid() != 0, "installed owner identity required")
    body = issuer.transport.document(stdin)
    if mode in ("owner-run", "owner-reconcile"):
        result = result_owner(mode, body)
        issuer.transport.write(stdout, result)
        return result.get("status") == "unknown"
    if mode in SSH_COMMANDS:
        port = AdmissionSSH(profile(lucy.owner_profile("issuer-ssh.json"), {"operator_ssh"})["operator_ssh"])
    else:
        require(mode in GITHUB_MODES, "invalid issuer port mode")
        port = installed_github()
    issuer.transport.write(stdout, port(mode, body))
    return False


if __name__ == "__main__":
    try:
        require(sys.flags.isolated, "installed isolated issuer port required")
        os.umask(0o077)
        failed = serve(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        issuer.transport.write(sys.stdout.buffer, {"status": "issuer_port_denied_or_unconfirmed"})
        failed = True
    raise SystemExit(int(failed))
