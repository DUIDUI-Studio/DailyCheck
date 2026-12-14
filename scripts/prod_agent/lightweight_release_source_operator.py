"""Release authorization registry for the existing operator and Worker channels."""
from __future__ import annotations

import fcntl
import os
import re
import secrets
import select
import socket
import stat
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path

from scripts.hosting import AccessRole, HostingClient, HostingConfig, Provider
from scripts.prod_agent import lightweight_release_bridge as bridge
from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_issuer_ports as ports
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent import lightweight_release_source as source
from scripts.prod_agent import lightweight_release_source_admin as admin
from scripts.prod_agent.lightweight_release_source_prepare import Producer, expected_delivery
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import (
    STATE_PATH,
    SYSTEM_ENV,
    canonical,
    checked_file,
    digest,
    hex_id,
    lock_file,
    require,
    secure_profile,
    sign,
    verify,
)

OPERATOR_PROFILE = source.OWNER_PROFILE.with_name("source-operator.json")
WORKER_PROFILE = source.OWNER_PROFILE.with_name("source-worker.json")
WORKER_FIELDS = {"ssh_host", "ssh_user", "ssh_port", "ssh_identity", "ssh_known_hosts", "worker_signing_key"}
MANAGEMENT_ENTRY = "/usr/local/sbin/lightweight_release_source-operator"
WORKER_COMMAND = "dailycheck-reviewed-source-worker-v1"
SESSION_OP = "dailycheck-reviewed-source-owner-session-v1"
REVIEW_LAUNCHER = "deploy/scripts/lightweight_release_source-reviewed-vps"
REVIEW_PROGRAM = STATE_PATH.with_name("lightweight_release_source-reviewed-vps")


class OperatorRegistry:
    """The root management ingress is the issuer of record. Worker queries never write grants."""

    def __init__(self, directory, target, owner, facts, *, clock=time.time, anchor=None):
        self.directory = issuer.private_directory(directory, anchor)
        self.target, self.owner, self.facts = target, owner, facts
        self.uid, self.clock, self.anchor = os.geteuid(), clock, anchor
        require(target.records.uid == self.uid and target.records.review is not None,
                "registry requires protected root records and live review")

    def _files(self, key):
        admin.reference(key)
        name = digest(key)
        return name, self.directory / (name + ".json"), self.directory / (name + ".revoked")

    def _record(self, key, material, now, observed):
        material = source.exact(material, {"grant", "record", "wait"}, "invalid operator snapshot")
        grant = source.reviewed(lambda *_: material["grant"], key)
        permit = grant["permit"]
        require(permit["ticket"] == admin.reference(key)[0] and grant["owner"] == self.owner,
                "operator authority is outside the registered ticket or owner")
        attempt = permit["target"]["attempt"]
        record = source.exact(material["record"], source.OWNER_RECORD | {"authority"}, "invalid operator record")
        _, _, binding = source.approval_and_binding(record, attempt, now, fresh=True)
        source.verify_review_binding(record, grant, attempt, now=now)
        expected = expected_delivery(record)
        require(expected["permit_sha256"] == digest(permit), "operator permit differs")
        until = min(permit["expires_at"], int(source.epoch(binding.fallback_at_utc)))
        candidate = {**record, "administrator": self.target.administrator, "observed_at": observed,
                     "valid_until": until, "wait": material["wait"]}
        self.target.validate_snapshot(candidate, attempt, now)
        return attempt, expected, candidate

    def active(self, key):
        _, path, revoked = self._files(key)
        require(not revoked.exists(), "operator authority is revoked")
        entry = source.exact(source.private_document(path, self.uid, anchor=self.anchor),
                             {"key", "observed_at", "material"}, "invalid protected operator registry entry")
        require(entry["key"] == key, "operator registry key differs")
        now = int(self.clock())
        attempt, _, expected = self._record(key, entry["material"], now, entry["observed_at"])
        current = source.private_document(self.target.records.directory / f"{attempt}.json",
                                          self.uid, anchor=self.target.records.anchor)
        require(current == expected and not revoked.exists() and int(self.clock()) < expected["valid_until"],
                "operator registry is incomplete, expired or revoked")
        return entry["material"]["grant"], expected["valid_until"]

    def read(self, key):
        return self.active(key)[0]

    def update(self, body):
        source.exact(body, {"kind", "key", "material"}, "fixed operator registry update required")
        kind, key, material = body["kind"], body["key"], body["material"]
        name, path, revoked = self._files(key)
        with lock_file(self.directory, name + ".lock") as key_lock:
            fcntl.flock(key_lock.fileno(), fcntl.LOCK_EX)
            if kind == "revoke":
                require(material is None, "revocation accepts only the original key")
                issuer.publish_once(self.directory, revoked.name, {"key": key}, self.anchor)
                return {"status": "revoked"}

            require(kind == "publish" and not revoked.exists(), "operator authority is revoked or unsupported")
            now = int(self.clock())
            try:
                prior = source.private_document(path, self.uid, anchor=self.anchor)
            except FileNotFoundError:
                prior = {"key": key, "observed_at": now, "material": material}
            require(prior.get("key") == key and prior.get("material") == material,
                    "operator authority is already registered with different material")
            attempt, expected, record = self._record(key, material, now, prior["observed_at"])
            directory = self.target.records.directory
            with lock_file(directory, attempt + ".publish.lock") as attempt_lock:
                fcntl.flock(attempt_lock.fileno(), fcntl.LOCK_EX)
                try:
                    current = source.private_document(directory / f"{attempt}.json",
                                                      self.uid, anchor=self.target.records.anchor)
                except FileNotFoundError:
                    permit = material["grant"]["permit"]
                    target = permit["target"]
                    require(self.facts(target["pr"]) == {"runtime_base": permit["runtime_base"],
                            "generation": target["generation"], "source": target["source"]},
                            "operator snapshot differs from current protected VPS release facts")
                    live = int(self.clock())
                    require(live < record["valid_until"], "operator snapshot elapsed before registration")
                else:
                    require(current == record, "attempt is already registered to a different authority")
                # Readers need both files. A partial write is repairable only with identical material.
                issuer.publish_once(self.directory, path.name, prior, self.anchor)
                issuer.publish_once(directory, f"{attempt}.json", record, self.target.records.anchor)
            require(self.read(key) == material["grant"], "registered authority readback differs")
            return expected


def invoke_ssh(arguments, body, *, env):
    result = subprocess.run(arguments, input=canonical(body) + b"\n", env=env, cwd="/", timeout=55,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
    return bridge.document(BytesIO(result.stdout), limit=bridge.MAX_EVIDENCE)


class OperatorSSH:
    """Reuse the independently authorized management alias and its existing SSH authentication."""

    def __init__(self, spec):
        source.exact(spec, {"config", "host", "known_hosts", "host_key_alias"},
                     "existing management SSH configuration required")
        host = spec["host"]
        require(isinstance(host, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host),
                "fixed management SSH alias required")
        self.host = host
        self.config = checked_file(spec["config"], private=False)
        self.host_key_alias = spec["host_key_alias"]
        self.hosts = checked_file(spec["known_hosts"], private=False)
        require(isinstance(self.host_key_alias, str)
                and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,252}", self.host_key_alias)
                and all(char not in str(self.hosts) for char in '%$"\\\r\n'),
                "literal management host-key alias and known_hosts required")

    def command(self, mode):
        require(mode in ("facts", "update", "watch"), "fixed management command required")
        return [
            "/usr/bin/ssh", "-F", str(self.config), "-T", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f'UserKnownHostsFile="{self.hosts}"',
            "-o", f"HostKeyAlias={self.host_key_alias}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
            "-o", "ControlPath=none", "-o", "ConnectTimeout=8",
            "--", self.host, MANAGEMENT_ENTRY, mode,
        ]

    def environment(self):
        env = dict(SYSTEM_ENV)
        if os.environ.get("SSH_AUTH_SOCK"):
            env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
        return env

    def call(self, mode, body):
        require(mode in ("facts", "update"), "fixed management request required")
        return invoke_ssh(self.command(mode), body, env=self.environment())

    def watch(self, key, work, stdout):
        with subprocess.Popen(self.command("watch"), env=self.environment(), cwd="/", stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                local_watch(bridge.Frames(child.stdout, child.stdin), key, work, stdout)
            finally:
                if child.poll() is None:
                    child.terminate()


class WorkerAuthority:
    def __init__(self, policy, *, anchor=None):
        self.key = checked_file(policy["worker_signing_key"], anchor=anchor)
        endpoint = {field: policy["ssh_" + field] for field in ("host", "user", "port", "identity", "known_hosts")}
        self.transport = ports.AdmissionSSH(endpoint, anchor=anchor)
        self.identity = checked_file(endpoint["identity"], anchor=anchor)
        self.hosts = checked_file(endpoint["known_hosts"], anchor=anchor)
        require(endpoint["user"] != "root" and len({self.key, self.identity, self.hosts}) == 3
                and all(not any(char in '%$"\\\r\n' for char in str(path)) for path in (self.identity, self.hosts)),
                "separate registered Worker signing and transport required")
        self.port = endpoint["port"]

    def envelope(self, body):
        return {**body, "signature": sign(body, self.key)}

    def review(self, key):
        key = source.review_request(key)
        signed = self.envelope({"op": WORKER_COMMAND, "key": key, "nonce": secrets.token_hex(16)})
        value = invoke_ssh([
            "/usr/bin/ssh", "-F", "/dev/null", "-T", "-p", str(self.port), "-i", str(self.identity),
            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f'UserKnownHostsFile="{self.hosts}"',
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=8",
            "--", self.transport.destination, WORKER_COMMAND,
        ], signed, env=SYSTEM_ENV)
        source.exact(value, {"nonce", "grant"}, "invalid registered Worker readback")
        require(value["nonce"] == signed["nonce"], "Worker readback nonce differs")
        return source.reviewed(lambda *_: value["grant"], key)


def installed_worker():
    return WorkerAuthority(admin.profile(WORKER_PROFILE, WORKER_FIELDS))


def registered_signers(policy):
    legacy, _ = secure_profile(STATE_PATH, None)
    require(policy.get("worker_signers") == legacy.get("worker_signers") and policy.get("worker_signers"),
            "Worker signer must match the registered relay signer")
    return checked_file(policy["worker_signers"])


def relay_settings():
    policy = admin.intake_policy()
    registered_signers(policy)
    require(bridge.relay_profile().get("require_worker_signature") is True,
            "operator registry requires Worker proof on active release sessions")
    binding_port = admin.installed_binding_port()
    return policy, lambda number: admin.relay_facts(number, binding_source=binding_port)


def installed_registry(policy, facts):
    from scripts.prod_agent.lightweight_release_handover_dependencies import LAUNCHER_AUTHORITY

    target = source.installed_vps()
    review = target.records.review
    require(review is not None and review.path == REVIEW_PROGRAM,
            "operator registry requires its fixed read-only review program")
    checked_file(LAUNCHER_AUTHORITY / REVIEW_LAUNCHER, private=False, pin=review.pin)
    launcher = checked_file(review.path, private=False, pin=review.pin)
    require(os.access(launcher, os.X_OK), "fixed review program is not executable")
    return OperatorRegistry(policy["receipts"], target, policy["owner"], facts)


def worker_verify(body):
    signers = registered_signers(admin.intake_policy())
    directory = issuer.private_directory(bridge.relay_profile()["callback_dir"], None)
    verify(dict(body), signers, directory)


def session_request(session, opening, challenge):
    return {"op": SESSION_OP, "session": session, "challenge": challenge, **{
        key: opening[key] for key in ("mode", "permit_sha256", "binding_sha256", "checkpoint_id")
    }}


def worker_lookup(value, registry, verify_worker):
    source.exact(value, {"op", "key", "nonce", "signature"}, "fixed Worker permit query required")
    require(value["op"] == WORKER_COMMAND and hex_id(value["nonce"], 32), "invalid Worker permit query")
    verify_worker(value)
    return {"nonce": value["nonce"], "grant": registry.read(value["key"])}


def operator_action(mode, value, administrator, remote):
    if mode == "revoke":
        key = source.review_request(value)
        require(remote.call("update", {"kind": "revoke", "key": key, "material": None}) == {"status": "revoked"},
                "operator revocation is unconfirmed")
        return {"status": "revoked"}
    source.exact(value, {"approval_ref", "head", "expires_at", "original"} |
                 ({"review_sha256"} if mode == "attest" else set()), "fixed operator review input required")
    body = {key: val for key, val in value.items() if key != "review_sha256"}
    key, material = administrator.prepare(body)
    checksum = digest(material)
    permit = material["grant"]["permit"]
    if mode == "preview":
        target = permit["target"]
        return {"status": "review_required", "review_sha256": checksum, "scope": source.SCOPE,
                "head": key["head"], "pr": target["pr"], "base": target["base"], "tree": target["tree"],
                "source_sha256": target["source"], "generation": target["generation"], "runtime_base": permit["runtime_base"],
                "ci_run": permit["ci_run"], "ci_attempt": permit["ci_attempt"], "expires_at": permit["expires_at"]}
    require(mode == "attest" and value["review_sha256"] == checksum, "operator must confirm the exact reviewed scope")
    require(remote.call("update", {"kind": "publish", "key": key, "material": material})
            == expected_delivery(material["record"]), "VPS operator registration is unconfirmed")
    return {"status": "authority_published"}


def watch_socket(profile, attempt, *, anchor=None):
    require(hex_id(attempt, 32), "invalid operator watch attempt")
    directory = issuer.private_directory(profile["callback_dir"], anchor)
    path = directory / f"{attempt}.admin.sock"
    require(len(os.fsencode(path)) <= 100, "operator callback directory path is too long")
    return path


def check_live(profile, query, *, clock=time.time, anchor=None):
    bridge.owner_message("approval", query)
    path = watch_socket(profile, query["attempt"], anchor=anchor)
    info = path.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "independent live operator source is unavailable")
    requested_at = int(clock())
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(6)
        client.connect(str(path))
        with client.makefile("wb") as writer, client.makefile("rb") as reader:
            bridge.write(writer, query)
            client.shutdown(socket.SHUT_WR)
            answer = bridge.document(reader)
    now = int(clock())
    require(set(answer) == set(query) | {"active", "checked_at"}
            and all(answer[key] == val for key, val in query.items()) and answer["active"] is True
            and type(answer["checked_at"]) is int and requested_at <= answer["checked_at"] <= now <= requested_at + 6,
            "independent live operator approval is unconfirmed")


def local_watch(channel, key, work, stdout):
    key = source.review_request(key)
    channel.send(key)
    start = channel.recv(15)
    source.exact(start, {"grant"}, "operator watch must read the protected registry")
    grant = source.reviewed(lambda *_: start["grant"], key)
    permit = grant["permit"]
    producer = Producer(lambda *_: grant, work)
    bridge.write(stdout, {"status": "operator_watch_ready"})
    while True:
        request = channel.recv(max(1, permit["expires_at"] - int(time.time()) + 5))
        if request == {"status": "closed"}:
            return
        bridge.owner_message("approval", request)
        require((request["attempt"], request["ticket"], request["approval"], request["permit_sha256"])
                == (permit["target"]["attempt"], permit["ticket"], permit["approval"], digest(permit)),
                "live operator query differs from the registered permit")
        try:
            producer.build(key)
        except (OSError, ValueError, subprocess.SubprocessError):
            active = False
        else:
            active = True
        channel.send({**request, "active": active, "checked_at": int(time.time())})


def serve_watch(channel, profile, registry, key, *, anchor=None, clock=time.time):
    grant, until = registry.active(key)
    permit = grant["permit"]
    path = watch_socket(profile, permit["target"]["attempt"], anchor=anchor)
    with lock_file(path.parent, path.name + ".lock") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            old = path.lstat()
        except FileNotFoundError:
            pass
        else:
            require(stat.S_ISSOCK(old.st_mode) and old.st_uid == os.geteuid(), "invalid old operator socket")
            path.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            try:
                path.chmod(0o600)
                listener.listen(1)
                listener.settimeout(0.5)
                channel.send({"grant": grant})
                while int(clock()) < until:
                    if select.select([channel.reader], [], [], 0)[0]:
                        # No data is expected between challenges. A closed or invalid stream ends the watch.
                        return
                    try:
                        conn, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with conn, conn.makefile("rb") as reader, conn.makefile("wb") as writer:
                        try:
                            conn.settimeout(5)
                            request = bridge.document(reader)
                            bridge.owner_message("approval", request)
                            require(registry.read(key) == grant
                                    and (request["attempt"], request["permit_sha256"])
                                    == (permit["target"]["attempt"], digest(permit)),
                                    "live approval escaped the registered authority")
                            channel.send(request)
                            answer = channel.recv(5)
                            require(registry.read(key) == grant, "live authority changed")
                            bridge.write(writer, answer)
                        except (OSError, ValueError):
                            # Late replies cannot be consumed as the answer to a later challenge.
                            return
                channel.send({"status": "closed"})
            finally:
                path.unlink(missing_ok=True)



def mac_operator(mode, value):
    policy = admin.profile(OPERATOR_PROFILE, {"workspace", "operator_ssh", "actor_id"})
    require(Path.cwd() == protected_path(Path(policy["workspace"]), os.geteuid()),
            "registered workflow management workspace required")
    remote = OperatorSSH(policy["operator_ssh"])
    if mode == "revoke":
        return operator_action(mode, value, None, remote)
    gh = ports.profile(ports.GITHUB_PROFILE, {"gh"})
    token = ports.existing_gh_token(gh["gh"])
    reader = HostingClient(HostingConfig(Provider.GITHUB, ports.API_URL, release.REPO, AccessRole.READ, token))
    operator = admin.Administrator(lucy.WorkV2(), lambda head: admin.exact_github(reader, head),
                                   lambda number: remote.call("facts", {"pr": number}), policy["actor_id"])
    return operator_action(mode, value, operator, remote)


def serve(argv, stdin, stdout):
    require(len(argv) == 1, "fixed operator or Worker mode required")
    mode = argv[0]
    if mode == "watch":
        require(sys.platform == "linux" and os.geteuid() == 0, "existing VPS root management entry required")
        channel = bridge.Frames(stdin, stdout)
        key = channel.recv(15)
        policy, facts = relay_settings()
        serve_watch(channel, bridge.relay_profile(), installed_registry(policy, facts), key)
        return
    value = bridge.document(stdin, limit=bridge.MAX_EVIDENCE)
    if mode in {"preview", "attest", "revoke", "worker-review", "watch-local"}:
        require(sys.platform == "darwin" and os.geteuid() != 0, "existing local release identity required")
        if mode == "worker-review":
            data = installed_worker().review(value)
        elif mode == "watch-local":
            policy = admin.profile(OPERATOR_PROFILE, {"workspace", "operator_ssh", "actor_id"})
            require(Path.cwd() == protected_path(Path(policy["workspace"]), os.geteuid()),
                    "registered workflow management workspace required")
            OperatorSSH(policy["operator_ssh"]).watch(value, lucy.WorkV2(), stdout)
            return
        else:
            data = mac_operator(mode, value)
    else:
        require(sys.platform == "linux" and os.geteuid() == 0, "existing VPS root entry required")
        policy, facts = relay_settings()
        if mode == "facts":
            source.exact(value, {"pr"}, "fixed operator facts query required")
            data = facts(value["pr"])
        else:
            registry = installed_registry(policy, facts)
            if mode == "update":
                data = registry.update(value)
            elif mode == "review":
                data = registry.read(value)
            else:
                require(mode == "worker-ingress" and os.environ.get("SSH_ORIGINAL_COMMAND") == WORKER_COMMAND,
                        "fixed Worker ingress required")
                data = worker_lookup(value, registry, worker_verify)
    bridge.write(stdout, data)


if __name__ == "__main__":
    try:
        require(sys.flags.isolated, "fixed isolated operator or Worker authority required")
        os.umask(0o077)
        serve(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        bridge.write(sys.stdout.buffer, {"status": "operator_authority_denied_or_unconfirmed"})
        raise SystemExit(1) from None
