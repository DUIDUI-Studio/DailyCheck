"""Administrator-side authority production and outbound signed source delivery."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path

from scripts.blue_green import deploy_state
from scripts.hosting import AccessRole, HostingClient, HostingConfig, Provider, strict_json_loads
from scripts.prod_agent import lightweight_release_bridge as bridge
from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_issuer_ports as ports
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent import lightweight_release_source as source
from scripts.prod_agent.lightweight_release_source_prepare import (
    RESOLUTION_KIND,
    Producer,
    event_payload,
    expected_delivery,
)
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
    save_file,
)

ADMIN = source.OWNER_PROFILE.with_name("source-admin.json")
INTAKE = Path("/etc/dailycheck-relay/lightweight-source-admin.json")
NAMESPACE = "dailycheck-reviewed-source-v1"
ADMIN_COMMAND = "dailycheck-reviewed-source-publish-v1"
FACTS_COMMAND = "dailycheck-reviewed-source-facts-v1"
MAC_TRUST = Path("/private/etc/dailycheck-source-administrator-trust.json")
VPS_TRUST = Path("/etc/dailycheck-relay/lightweight-source-administrator-trust.json")
RECEIPT_COMMAND = "dailycheck-reviewed-source-receipt-v1"
REF = re.compile(r"(W2-[0-9]{6}-[A-F0-9]{8}):([1-9][0-9]*)")


def reference(key):
    match = REF.fullmatch(source.review_request(key)["approval_ref"])
    require(match is not None, "review reference must name the official ticket event")
    return match[1], int(match[2])


def key_for(grant):
    return {"approval_ref": grant["approval_ref"], "head": grant["permit"]["target"]["head"]}


class SigningTrustUnavailable(Exception):
    """The optional Mac signing trust is absent. It cannot be replaced by owner data."""


class SignedReview:
    """An existing administrator signing key stays on Mac. Only public verification is needed on VPS."""

    def __init__(self, policy, directory, *, signer=None, anchor=None):
        source.exact(policy, {"version", "allowed_signers", "signers_sha256", "administrator", "administrator_uid",
                              "administrator_key_sha256", "owner", "owner_uid", "owner_key_sha256"},
                     "invalid installed source signer policy")
        require(source.version(policy["version"]) and isinstance(policy["administrator"], str)
                and re.fullmatch(r"[A-Za-z0-9._@-]+", policy["administrator"])
                and isinstance(policy["owner"], str) and policy["owner"] and policy["owner"] != policy["administrator"]
                and positive(policy["administrator_uid"]) and positive(policy["owner_uid"])
                and policy["administrator_uid"] != policy["owner_uid"]
                and all(hex_id(policy[field], 64) for field in
                        ("signers_sha256", "administrator_key_sha256", "owner_key_sha256"))
                and policy["administrator_key_sha256"] != policy["owner_key_sha256"],
                "administrator and requester identity or keys are not independent")
        self.policy, self.directory, self.anchor, self.signer = policy, directory, anchor, signer

    @staticmethod
    def key_digest(public):
        parts = public.split()
        require(len(parts) >= 2 and re.fullmatch(rb"[A-Za-z0-9@._+-]+", parts[0]), "invalid enrolled public key")
        return hashlib.sha256(base64.b64decode(parts[1], validate=True)).hexdigest()

    def allowed_signers(self):
        trust_uid = os.geteuid() if self.anchor is not None else 0
        path = protected_path(Path(self.policy["allowed_signers"]), trust_uid, anchor=self.anchor)
        with path.open("rb") as stream:
            raw = stream.read(8193)
        require(len(raw) <= 8192 and hashlib.sha256(raw).hexdigest() == self.policy["signers_sha256"],
                "independent administrator trust pin changed")
        entries = [line.split() for line in raw.splitlines() if line and not line.startswith(b"#")]
        require(len(entries) == 1 and len(entries[0]) == 3
                and entries[0][0] == self.policy["administrator"].encode("ascii")
                and self.key_digest(b" ".join(entries[0][1:])) == self.policy["administrator_key_sha256"],
                "allowed signers do not bind the independent administrator key")
        return raw

    def sign(self, payload):
        require(self.signer is not None and os.geteuid() == self.policy["administrator_uid"],
                "existing independent administrator signing account required")
        key = checked_file(self.signer, anchor=self.anchor)
        public = subprocess.run(["/usr/bin/ssh-keygen", "-y", "-f", str(key)], input=b"", env=SYSTEM_ENV,
                                capture_output=True, timeout=8, check=True)
        require(self.key_digest(public.stdout) == self.policy["administrator_key_sha256"],
                "administrator key does not match independent enrollment")
        result = subprocess.run(["/usr/bin/ssh-keygen", "-Y", "sign", "-f", str(key), "-n", NAMESPACE],
                                input=canonical(payload), env=SYSTEM_ENV, capture_output=True, timeout=15, check=True)
        envelope = {"payload": payload, "signature": result.stdout.decode("ascii")}
        self.verify(envelope)
        return envelope

    def verify_owner_transport(self, owner, identity):
        require(owner == self.policy["owner"] and os.geteuid() == self.policy["owner_uid"],
                "requester is outside the enrolled owner authority")
        installed = checked_file(identity, anchor=self.anchor)
        public = subprocess.run(["/usr/bin/ssh-keygen", "-y", "-f", str(installed)], input=b"", env=SYSTEM_ENV,
                                capture_output=True, timeout=8, check=True)
        require(self.key_digest(public.stdout) == self.policy["owner_key_sha256"],
                "owner transport key does not match independent enrollment")

    def verify(self, envelope):
        source.exact(envelope, {"payload", "signature"}, "signed administrator delivery shape")
        signature = envelope["signature"]
        require(isinstance(signature, str) and 0 < len(signature) < 4096
                and signature.startswith("-----BEGIN SSH SIGNATURE-----\n"), "invalid administrator signature")
        pins = self.allowed_signers()
        with tempfile.NamedTemporaryFile(dir=self.directory) as file, tempfile.NamedTemporaryFile(dir=self.directory) as allowed:
            file.write(signature.encode("ascii"))
            file.flush()
            allowed.write(pins)
            allowed.flush()
            subprocess.run(["/usr/bin/ssh-keygen", "-Y", "verify", "-f", allowed.name,
                            "-I", self.policy["administrator"], "-n", NAMESPACE, "-s", file.name],
                           input=canonical(envelope["payload"]), env=SYSTEM_ENV, capture_output=True,
                           timeout=15, check=True)
        payload = source.exact(envelope["payload"], {"version", "administrator", "kind", "key", "observed_at", "material"},
                               "signed authority payload shape")
        require(source.version(payload["version"]) and payload["administrator"] == self.policy["administrator"]
                and payload["kind"] in ("publish", "revoke") and positive(payload["observed_at"]),
                "signed authority administrator differs")
        reference(payload["key"])
        if payload["kind"] == "publish":
            require(isinstance(payload["material"], dict) and isinstance(payload["material"].get("grant"), dict)
                    and payload["material"]["grant"].get("owner") == self.policy["owner"],
                    "signed administrator approval is for a different enrolled owner")
        return payload


class ReviewedStore:
    """Signed receipt cache. A revocation tombstone defeats replay of older signed approvals."""

    def __init__(self, directory, signatures, *, clock=time.time, anchor=None):
        self.directory = issuer.private_directory(directory, anchor)
        self.signatures, self.clock, self.anchor = signatures, clock, anchor

    def paths(self, key):
        reference(key)
        base = digest(key)
        return self.directory / (base + ".json"), self.directory / (base + ".revoked"), base

    def review(self, mode, key):
        require(mode == "review", "fixed reviewed receipt read required")
        return self._current(key)[1]["material"]["grant"]

    def export(self, key, owner):
        signed, payload = self._current(key)
        require(payload["material"]["grant"]["owner"] == owner, "receipt is for a different registered owner")
        return signed

    def _current(self, key):
        path, revoked, _ = self.paths(key)
        require(not revoked.exists(), "independent authorization is revoked")
        signed = source.private_document(path, os.geteuid(), anchor=self.anchor)
        payload = self.signatures.verify(signed)
        require(payload["kind"] == "publish" and payload["key"] == key and not revoked.exists(),
                "reviewed receipt differs or was revoked")
        grant = payload["material"]["grant"]
        source.reviewed(lambda *_: grant, key)
        return signed, payload

    def apply(self, envelope, *, records=None, administrator=None):
        payload = self.signatures.verify(envelope)
        key = payload["key"]
        path, revoked, name = self.paths(key)
        now = int(self.clock())
        require(payload["observed_at"] <= now, "administrator observation is in the future")
        with lock_file(self.directory, name + ".lock") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if payload["kind"] == "revoke":
                require(payload["material"] is None, "revocation body differs")
                save_file(revoked, envelope)
                return {"status": "revoked"}

            require(not revoked.exists(), "independent authorization is revoked")
            material = source.exact(payload["material"], {"grant", "record", "wait"}, "invalid administrator snapshot")
            grant = source.reviewed(lambda *_: material["grant"], key)
            record = source.exact(material["record"], source.OWNER_RECORD | {"authority"}, "invalid administrator record")
            attempt = grant["permit"]["target"]["attempt"]
            *_, binding = source.approval_and_binding(record, attempt, now, fresh=True)
            expected = expected_delivery(record)
            require(record["authority"] == {**key, "sha256": digest(grant)}
                    and expected["permit_sha256"] == digest(grant["permit"])
                    and binding.owner == grant["owner"] and binding.goal_version == grant["goal_version"],
                    "administrator grant does not bind the signed records")
            until = min(grant["permit"]["expires_at"], int(source.epoch(binding.fallback_at_utc)))
            require(grant["permit"]["issued_at"] <= payload["observed_at"] <= now < until,
                    "administrator formal snapshot has expired")
            try:
                existing = self.signatures.verify(source.private_document(path, os.geteuid(), anchor=self.anchor))
            except FileNotFoundError:
                pass
            else:
                require(existing["material"] == material, "existing signed authority differs")
            if records is not None:
                require(administrator and records.uid == os.geteuid(), "existing independent VPS publisher required")
                value = {**record, "administrator": administrator, "observed_at": payload["observed_at"],
                         "valid_until": until, "wait": material["wait"]}
                record_path = records.directory / (attempt + ".json")
                with lock_file(records.directory, attempt + ".publish.lock") as writer:
                    fcntl.flock(writer.fileno(), fcntl.LOCK_EX)
                    try:
                        prior = source.private_document(record_path, records.uid, anchor=records.anchor)
                    except FileNotFoundError:
                        prior = None
                    require(prior is None or all(prior.get(field) == val for field, val in record.items()),
                            "attempt is already bound to a different administrator snapshot")
                    # Both files are needed by admission; a partial write fails closed.
                    save_file(path, envelope)
                    save_file(record_path, value)
                    source.VpsSource(records, administrator, clock=self.clock).admission(attempt)
            else:
                save_file(path, envelope)
            return expected


def exact_github(reader, head):
    root = release.API
    linked = reader.pages(f"{root}/commits/{head}/pulls")
    prs = [row for row in linked if row.get("state") == "open" and (row.get("head") or {}).get("sha") == head
           and (row.get("base") or {}).get("ref") == "main"]
    require(len(prs) == 1 and positive(prs[0].get("number")), "reviewed H has no unique open main PR")
    pr = prs[0]["number"]
    main = reader.get(f"{root}/git/ref/heads/main")
    base = (main.get("object") or {}).get("sha")
    require(main.get("ref") == "refs/heads/main" and hex_id(base, 40), "GitHub main readback differs")
    facts = _github_preconditions(reader, pr, head, base)
    commit = reader.get(f"{root}/git/commits/{head}")
    tree = (commit.get("tree") or {}).get("sha")
    require(commit.get("sha") == head and hex_id(tree, 40), "reviewed tree identity differs")
    return pr, base, tree, facts


class Administrator:
    """Derive an exact proposal from formal events, live wait, GitHub and protected VPS facts."""

    def __init__(self, work, github, relay, actor_id, clock=time.time):
        self.work, self.github, self.relay, self.actor_id, self.clock = work, github, relay, actor_id, clock

    def prepare(self, value):
        source.exact(value, {"approval_ref", "head", "expires_at", "original"}, "administrator reference and scope required")
        key = {field: value[field] for field in ("approval_ref", "head")}
        ticket_id, seq = reference(key)
        native = self.work.call("ticket", "show", ticket_id, "--decisions", "--events", "--checkpoints")
        ticket = native["ticket"]
        owner = ticket["assignee"]
        item = [row for row in native["events"] if row.get("event_seq") == seq and row.get("ticket_id") == ticket_id]
        require(len(item) == 1, "official approval resolution is missing")
        event = item[0]
        details = event_payload(event)
        resume = self.work.call("resume", ticket_id)
        wait = resume.get("result_wait") or {}
        run_id = wait.get("run_id")
        require(isinstance(run_id, str) and re.fullmatch(r"dailycheck-release:[0-9a-f]{32}", run_id)
                and wait.get("candidate") == key["head"], "no formal exact release result wait")
        attempt = run_id.split(":", 1)[1]
        if event["command"] == "ticket record-reply":
            require(value["original"] is None and event["actor"] == owner
                    and details.get("ticket_id") == ticket_id and details.get("keep_waiting") is False,
                    "formal reply does not bind the original owner")
            artifact_id = details.get("answer_artifact")
            evidence = {"kind": "reply", "event_sha256": lucy.instruction_event_digest(event)}
        else:
            require(event["command"] == "human resolve" and event["actor"] == "human",
                    "an original instruction requires the independent human resolution")
            source_ref, source_sha256 = lucy.original_resolution(event, native["events"][0], ticket_id,
                                                                ticket["goal_version"])
            original = value["original"]
            if original is not None:
                source.exact(original, {"artifact_id"}, "optional original progress identity")
            candidates = [event_payload(row).get("progress_artifact") for row in native["events"]
                          if row.get("command") == "progress" and row.get("actor") == owner
                          and seq < row["event_seq"] and event_payload(row).get("step_id") == resume.get("step_id")]
            selected = [aid for aid in candidates if original is None or aid == original["artifact_id"]]
            require(len(selected) == 1 and isinstance(selected[0], str),
                    "original resolution has no unique owner progress artifact")
            artifact_id = selected[0]
            evidence = {"kind": source.INSTRUCTION, "resolution_kind": RESOLUTION_KIND,
                        "resolution_event_sha256": lucy.instruction_event_digest(event),
                        "source_ref": source_ref, "source_sha256": source_sha256,
                        "verified_at": int(source.epoch(event["at_utc"])), "verified_by": owner}
        artifact = self.work.call("artifact", "show", artifact_id)
        require(artifact.get("ticket_id") == ticket_id and artifact.get("artifact_id") == artifact_id
                and hex_id(artifact.get("sha256"), 64), "resolved evidence artifact differs")
        evidence["artifact_sha256"] = artifact["sha256"]
        pr, base, tree, github = self.github(key["head"])
        relay = source.exact(self.relay(pr), {"runtime_base", "generation", "source"}, "protected VPS baseline facts")
        issued = int(source.epoch(event["at_utc"]))
        require(positive(value["expires_at"]) and issued <= self.clock() < value["expires_at"],
                "existing authorization validity is missing or elapsed")
        permit = release.validate_permit({
            "version": 1, "ticket": ticket_id, "approval": artifact_id, "actor_id": self.actor_id,
            "issued_at": issued, "expires_at": value["expires_at"], "runtime_base": relay["runtime_base"],
            "ci_run": github["ci"]["run_id"], "ci_attempt": github["ci"]["run_attempt"],
            "approved_body_sha256": github["body_sha256"],
            "target": {"attempt": attempt, "pr": pr, "base": base, "head": key["head"], "tree": tree,
                       "ref": github["head_ref"], "source": relay["source"], "generation": relay["generation"],
                       "pr_id": github["pr_id"], "pr_node": github["pr_node"]},
        })
        require(github["head"] == key["head"] and github["base"] == base, "GitHub facts drifted")
        grant = {"version": 1, "approval_ref": key["approval_ref"], "status": "approved", "scope": source.SCOPE,
                 "owner": owner, "goal_version": ticket["goal_version"],
                 "goal_sha256": lucy.instruction_goal_digest(ticket, native["criteria"]),
                 "decisions_sha256": digest(native["decisions"]), "permit": permit, "evidence": evidence}
        record, pending = Producer(lambda *_: grant, self.work, clock=self.clock).build(key)
        return key, {"grant": grant, "record": record, "wait": pending}


def relay_facts(pr, *, binding_source):
    from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine

    require(positive(pr), "exact PR number required")
    engine = LightweightReleaseEngine()
    state = deploy_state.load_state(engine.state_dir, strict=True)
    require(state["lock"] is None and not deploy_state.native_blocked(engine.state_dir, state),
            "current relay deployment is fenced")
    deployed = state.get("deployed") or {}
    require(hex_id(deployed.get("sha"), 40), "actual in-service baseline is unconfirmed")
    query = {"repository_id": release.REPOSITORY_ID, "pr": pr}
    binding = source.exact(binding_source("candidate-binding", query), set(query) | {"provider", "source_sha256"},
                           "fixed VPS binding projection differs")
    require(binding["repository_id"] == query["repository_id"] and binding["pr"] == pr
            and binding["provider"] == "github" and hex_id(binding["source_sha256"], 64),
            "fixed VPS source binding does not match the candidate")
    current = deploy_state.load_state(engine.state_dir, strict=True)
    require(current == state and not deploy_state.native_blocked(engine.state_dir, current),
            "release baseline or fence changed during candidate lookup")
    return {"runtime_base": deployed["sha"], "generation": state["generation"] + 1,
            "source": binding["source_sha256"]}


def installed_binding_port():
    from scripts.prod_agent.lightweight_release_forge import SOURCE_LAUNCHER, SOURCE_PROGRAM
    from scripts.prod_agent.lightweight_release_handover_dependencies import LAUNCHER_AUTHORITY

    config = intake_policy().get("binding_source")
    require(config is not None, "fixed candidate binding source is unavailable")
    port = issuer.InstalledPort(config)
    require(port.path == SOURCE_PROGRAM, "fixed candidate binding source path differs")
    checked_file(LAUNCHER_AUTHORITY / SOURCE_LAUNCHER, private=False, pin=port.pin)
    return port


def profile(path, fields):
    value = source.exact(source.private_document(path, os.geteuid()), {"version", *fields},
                         "fixed source administrator profile")
    require(source.version(value["version"]), "invalid source administrator profile")
    return value


def intake_policy():
    fields = {"version", "receipts", "owner"}
    value = source.private_document(INTAKE, 0)
    require(fields <= value.keys() <= fields | {"binding_source", "worker_signers"}
            and source.version(value["version"]),
            "fixed VPS administrator authority configuration")
    return value


class Outbound:
    """Two exact commands on the existing outbound operator transport."""

    def __init__(self, endpoint):
        from scripts.prod_agent.lightweight_release_issuer_ports import AdmissionSSH

        self.ssh = AdmissionSSH(endpoint)

    def call(self, mode, body):
        commands = {"facts": FACTS_COMMAND, "publish": ADMIN_COMMAND, "receipt": RECEIPT_COMMAND}
        require(mode in commands, "unsupported fixed administrator transport mode")
        spec = self.ssh.endpoint
        identity = checked_file(spec["identity"])
        hosts = checked_file(spec["known_hosts"])
        require(identity != hosts and all(not any(char in '%$"\\\r\n' for char in str(path))
                                           for path in (identity, hosts)), "literal protected SSH paths required")
        child = subprocess.run([
            "/usr/bin/ssh", "-F", "/dev/null", "-T", "-p", str(spec["port"]), "-i", str(identity),
            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f'UserKnownHostsFile="{hosts}"',
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=4", "-o", "ConnectionAttempts=1",
            "--", self.ssh.destination, commands[mode],
        ], input=canonical(body) + b"\n", env=SYSTEM_ENV, cwd="/", timeout=55,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
        return bridge.document(BytesIO(child.stdout), limit=bridge.MAX_EVIDENCE)


def reader_store():
    require((sys.platform == "linux" and os.geteuid() == 0)
            or (sys.platform == "darwin" and os.geteuid() != 0), "existing signed receipt reader identity required")
    on_vps = sys.platform == "linux"
    try:
        trust_path = protected_path(VPS_TRUST if on_vps else MAC_TRUST, 0)
    except FileNotFoundError as error:
        if sys.platform == "darwin":
            raise SigningTrustUnavailable from error
        raise
    with trust_path.open("rb") as stream:
        trust = strict_json_loads(stream.read(8193), max_bytes=8192)
    policy = intake_policy() if on_vps else profile(ADMIN.with_name("source-review-cache.json"), {"receipts"})
    directory = issuer.private_directory(policy["receipts"], None)
    signed = SignedReview(trust, directory)
    if on_vps:
        require(policy["owner"] == trust["owner"], "installed receipt scope differs from root trust")
    else:
        require(os.geteuid() in (trust["owner_uid"], trust["administrator_uid"]),
                "current account is not enrolled in independent release trust")
    return ReviewedStore(directory, signed)


def mac_admin():
    require(sys.platform == "darwin" and os.geteuid() != 0, "existing Mac administrator identity required")
    policy = profile(ADMIN, {"workspace", "signing_key", "operator_ssh", "actor_id"})
    require(Path.cwd() == protected_path(Path(policy["workspace"]), os.geteuid())
            and positive(policy["actor_id"]), "registered administrator workspace required")
    cache = reader_store()
    require(os.geteuid() == cache.signatures.policy["administrator_uid"], "existing administrator account required")
    cache.signatures.signer = policy["signing_key"]
    remote = Outbound(policy["operator_ssh"])
    gh = ports.profile(ports.GITHUB_PROFILE, {"gh"})
    token = ports.existing_gh_token(gh["gh"])
    reader = HostingClient(HostingConfig(Provider.GITHUB, ports.API_URL, release.REPO, AccessRole.READ, token))
    return Administrator(lucy.WorkV2(), lambda head: exact_github(reader, head),
                         lambda number: remote.call("facts", {"pr": number}), policy["actor_id"]), cache, remote


def admin_action(mode, value, admin, cache, remote, *, clock=time.time):
    if mode == "revoke":
        key = source.review_request(value)
        payload = {"version": 1, "administrator": cache.signatures.policy["administrator"], "kind": "revoke",
                   "key": key, "observed_at": int(clock()), "material": None}
        envelope = cache.signatures.sign(payload)
        # The local tombstone closes issue immediately. Retry the same signed
        # revocation if the remote receipt is lost.
        cache.apply(envelope)
        require(remote.call("publish", envelope) == {"status": "revoked"}, "VPS revocation is unconfirmed")
        return {"status": "revoked"}

    require(isinstance(value, dict), "administrator input must be structured")
    body = dict(value)
    reviewed_digest = body.pop("review_sha256", None)
    key, material = admin.prepare(body)
    confirmation = digest(material)
    candidate = material["grant"]["permit"]["target"]
    if mode == "preview":
        require(reviewed_digest is None, "preview cannot approve a release")
        permit = material["grant"]["permit"]
        return {"status": "review_required", "head": candidate["head"], "pr": candidate["pr"],
                "ci_run": permit["ci_run"], "ci_attempt": permit["ci_attempt"],
                "expires_at": permit["expires_at"], "review_sha256": confirmation}

    require(mode == "attest" and reviewed_digest == confirmation,
            "administrator must confirm the exact reviewed scope")
    payload = {"version": 1, "administrator": cache.signatures.policy["administrator"], "kind": "publish",
               "key": key, "observed_at": int(clock()), "material": material}
    envelope = cache.signatures.sign(payload)
    expected = expected_delivery(material["record"])
    require(remote.call("publish", envelope) == expected, "VPS independently signed snapshot is unconfirmed")
    require(cache.apply(envelope) == expected, "local signed review is unconfirmed")
    return {"status": "authority_published"}


def serve(argv, stdin, stdout):
    require(len(argv) == 1, "fixed source administrator action required")
    mode = argv[0]
    value = bridge.document(stdin, limit=bridge.MAX_EVIDENCE)
    if mode == "review":
        result = reader_store().review(mode, value)
    elif mode == "receipt":
        require(sys.platform == "linux" and os.geteuid() == 0
                and os.environ.get("SSH_ORIGINAL_COMMAND") == RECEIPT_COMMAND,
                "installed owner receipt ingress required")
        policy = intake_policy()
        result = reader_store().export(value, policy["owner"])
    elif mode == "ingress":
        require(sys.platform == "linux" and os.geteuid() == 0, "existing administrator relay identity required")
        command = os.environ.get("SSH_ORIGINAL_COMMAND")
        if command == FACTS_COMMAND:
            source.exact(value, {"pr"}, "fixed administrator facts query")
            result = relay_facts(value["pr"], binding_source=installed_binding_port())
        else:
            require(command == ADMIN_COMMAND, "independent administrator delivery ingress required")
            cache, target = reader_store(), source.installed_vps()
            require(target.records.uid == os.geteuid() and target.records.review is not None,
                    "existing signed administrator records are unconfigured")
            result = cache.apply(value, records=target.records, administrator=target.administrator)
    else:
        require(mode in ("preview", "attest", "revoke"), "unsupported fixed administrator action")
        result = admin_action(mode, value, *mac_admin())
    bridge.write(stdout, result)


if __name__ == "__main__":
    try:
        require(sys.flags.isolated, "fixed isolated administrator authority required")
        os.umask(0o077)
        serve(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        bridge.write(sys.stdout.buffer, {"status": "administrator_source_denied_or_unconfirmed"})
        raise SystemExit(1) from None
