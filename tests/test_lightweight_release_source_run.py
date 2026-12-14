import hashlib
import os
import socket
import subprocess
import sys
import time
from copy import deepcopy
from dataclasses import asdict
from io import BytesIO
from types import SimpleNamespace

import pytest

from scripts.prod_agent import lightweight_release_engine as engine_module
from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_source as source
from scripts.prod_agent import lightweight_release_source_admin as admin
from scripts.prod_agent import lightweight_release_source_run as orchestration
from scripts.prod_agent.lightweight_release_source_prepare import (
    ManagedPublisher,
    Producer,
    expected_delivery,
)
from scripts.prod_agent.lightweight_release_source_run import (
    Pipeline,
)
from scripts.prod_agent.relay_protocol import canonical, digest
from tests.test_lightweight_release_cutover import ssh_keygen as ssh_keygen
from tests.test_lightweight_release_lucy import OWNER, TICKET
from tests.test_lightweight_release_lucy import fixture as fixture
from tests.test_lightweight_release_lucy import human_instruction as human_instruction

REAL_RUN = subprocess.run
REAL_CONNECT = socket.socket.connect
ADMIN = "synthetic-manager"
RUN_ID = 941


def endow(f, *, original):
    f.ticket.update(objective="Synthetic workflow maintenance")
    f.criteria = [{"ticket_id": TICKET, "criterion_id": "release", "text": "Verify the exact candidate",
                   "check_kind": "manual", "label": None}]
    f.decisions = []
    if not original:
        reply = next(event for event in f.events if event["command"] == "ticket record-reply")
        evidence = {"kind": "reply", "event_sha256": lucy.instruction_event_digest(reply),
                    "artifact_sha256": f.artifact["sha256"]}
    else:
        for event in f.events[1:]:
            event["event_seq"] += 1
        resolution = {
            "event_seq": 2, "ticket_id": TICKET, "actor": "human", "command": "human resolve", "revision_after": 1,
            "at_utc": f.events[0]["at_utc"], "payload_json": canonical({
                "ticket_id": TICKET, "escalation_id": "E-" + "6" * 32, "resolution": canonical({
                    "kind": "existing_authorization_source", "verified_by": "JARVIS",
                    "ticket_id": TICKET, "goal_version": f.binding.goal_version, "create_event": 1,
                    "source": {
                        "thread_id": "synthetic-thread", "turn_id": "turn", "timestamp_utc": f.events[0]["at_utc"],
                        "role": "user", "line": 1, "text_sha256": hashlib.sha256(b"synthetic user instruction").hexdigest(),
                        "record_sha256": "1" * 64, "text": "synthetic user instruction",
                    },
                }).decode(),
            }).decode(),
        }
        f.events.insert(1, resolution)
        evidence = {"kind": source.INSTRUCTION, "resolution_kind": "existing_authorization_source",
                    "resolution_event_sha256": lucy.instruction_event_digest(resolution),
                    "artifact_sha256": f.artifact["sha256"], "source_ref": "codex:synthetic-thread:turn",
                    "source_sha256": hashlib.sha256(b"synthetic user instruction").hexdigest(), "verified_by": OWNER, "verified_at": f.proof.verified_at}
    return {"version": 1, "approval_ref": TICKET + ":2", "status": "approved", "scope": source.SCOPE,
            "owner": OWNER, "goal_version": f.binding.goal_version,
            "goal_sha256": lucy.instruction_goal_digest(f.ticket, f.criteria), "decisions_sha256": digest(f.decisions),
            "permit": deepcopy(f.permit), "evidence": evidence}


class Clock:
    def __init__(self):
        self.value = int(time.time())

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class Forge:
    workflow_id = 13
    workflow_blob = "f" * 40

    def __init__(self, f, clock):
        self.f, self.clock = f, clock
        self.posts = 0
        self.discovered_at = None
        self.dispatch_error = False
        self.verifications = 0

    def check(self, permit):
        assert permit == self.f.permit
        self.verifications += 1

    def dispatch(self, attempt):
        assert attempt == self.f.target["attempt"]
        self.posts += 1
        self.discovered_at = self.clock() + 10
        if self.dispatch_error:
            raise OSError("synthetic response lost after post")
        return {"status_code": 204}

    def find(self, permit, now):
        assert permit == self.f.permit
        if self.discovered_at is not None and now >= self.discovered_at:
            return {"status": "dispatch_observed", "run_id": RUN_ID}
        return {"status": "dispatch_unknown"}


class Driver:
    def __init__(self, f):
        self.f = f
        self.calls = []
        self.reads = []
        self.statuses = ["waiting", "delivered"]
        self.started = False

    def bridge(self):
        return self.f.bridge

    def read_original_terminal(self, permit, *, run_id):
        assert permit == self.f.permit and run_id == RUN_ID
        self.reads.append(permit["target"]["attempt"])
        if self.started and getattr(self, "terminal_readable", False):
            return {"status": "terminal_read_only", "phase": "settled", "outcome": "success"}
        return None

    def run(self, attempt, *, receipt_only=False, started_only=False):
        assert attempt == self.f.target["attempt"]
        self.calls.append((receipt_only, started_only))
        if started_only and not self.started:
            return {"status": "unknown"}
        if receipt_only:
            assert self.bridge().read_recorded_result(attempt) is not None
            return {"status": "delivered"}
        state = self.statuses.pop(0)
        self.started = True
        if state == "delivered":
            self.bridge().receive_result(self.f.notice)
        return {"status": state}


@pytest.fixture(params=["reply", "original_instruction"])
def flow(request):
    original = request.param == "original_instruction"
    f = request.getfixturevalue("human_instruction" if original else "fixture")
    owner_grant = endow(f, original=original)
    admin_grant = deepcopy(owner_grant)
    key = {"approval_ref": owner_grant["approval_ref"], "head": f.target["head"]}

    def authority(grant, mode, body):
        assert mode == "review" and body == key
        return deepcopy(grant)

    def review_owner(mode, body):
        return authority(owner_grant, mode, body)

    def review_manager(mode, body):
        return authority(admin_grant, mode, body)

    for name in ("records", "admin", "receipts", "permits", "bindings", "issuer", "plans"):
        (f.root / name).mkdir(mode=0o700)
    clock = Clock()
    f.bridge.clock = clock
    forge = Forge(f, clock)
    owner_records = source.Records(f.root / "records", os.geteuid(), source.OWNER_RECORD, anchor=f.root, review=review_owner)
    admin_records = source.Records(f.root / "admin", os.geteuid(), source.VPS_RECORD, anchor=f.root, review=review_manager)
    owner_source = source.OwnerSource(owner_records, OWNER, f.work, clock=clock)
    f.bridge.instruction_proof_reader = owner_source.proof
    admin_source = source.VpsSource(admin_records, ADMIN, clock=clock)
    cache = admin.ReviewedStore(f.root / "receipts", SyntheticSigner(), clock=clock, anchor=f.root)
    administrator = Producer(review_manager, f.work, clock=clock)
    owner = Producer(review_owner, f.work, forge.check, owner=OWNER, clock=clock)
    owner_publisher = ManagedPublisher(owner_records)
    managed = []

    def preauthorise():
        record, wait = administrator.build(key)
        expected = expected_delivery(record)
        payload = {"version": 1, "administrator": "synthetic-root", "kind": "publish", "key": key,
                   "observed_at": clock(), "material": {"grant": admin_grant, "record": record, "wait": wait}}
        signed = cache.signatures.sign(payload)
        managed.append(signed)
        assert cache.apply(signed, records=admin_records, administrator=ADMIN) == expected
        return signed

    def source_port(mode, body):
        attempt = body["request_id"]
        if mode == "approval":
            return owner_source.approval(attempt)
        return {"proof": _proof_dict(owner_source.proof(attempt))}

    def _proof_dict(proof):
        return None if proof is None else asdict(proof)

    def vps(mode, body):
        assert mode in ("stage", "verify")
        admission = admin_source.admission(body["request_id"])
        value = issuer.protected_approval(admission["approval"], body["request_id"], int(clock()))
        return issuer.projection(value, lucy.ResultWaitBinding(**admission["binding"]))

    operation = issuer.Issuer(
        owner=OWNER, directories=(f.root / "permits", f.root / "bindings", f.root / "issuer"),
        source=source_port, work_v2=f.work, vps=vps, github=forge, clock=clock, anchor=f.root,
    )
    driver = Driver(f)

    def workflow(permit, run_id):
        assert permit == f.permit and run_id == RUN_ID
        return "ready" if clock() >= forge.discovered_at + 10 else "waiting"

    pipeline = Pipeline(owner, owner_publisher, vps, operation, driver, workflow, f.root / "plans",
                        clock=clock, sleep=clock.sleep, anchor=f.root)
    return SimpleNamespace(f=f, key=key, owner=owner, owner_grant=owner_grant, admin_grant=admin_grant,
                           cache=cache, managed=managed, preauthorise=preauthorise, admin=admin_source, driver=driver, original=original,
                           pipeline=pipeline, forge=forge, operation=operation, clock=clock)


def test_single_review_input_builds_both_records_posts_once_and_records_result(flow):
    f = flow
    f.preauthorise()
    f.forge.dispatch_error = True
    assert f.pipeline.run(f.key) == {"status": "delivered"}
    assert f.forge.posts == 1 and f.forge.verifications >= 3
    assert len(f.driver.calls) == 2 and f.f.record_calls == 1 and len(f.managed) == 1
    assert f.pipeline.run(f.key) == {"status": "delivered"}
    assert f.forge.posts == 1 and len(f.driver.calls) == 2


def test_manager_cannot_publish_owner_proof_or_accept_differing_authority(flow):
    f = flow
    record, wait = f.owner.build(f.key)
    bogus = {"payload": {"grant": f.owner_grant, "record": record, "wait": wait}, "signature": "not-authority"}
    with pytest.raises(ValueError, match="signature"):
        f.cache.apply(bogus)
    f.admin_grant["status"] = "revoked"
    with pytest.raises(ValueError, match="review is inactive"):
        f.preauthorise()
    assert not list((f.f.root / "admin").glob("*.json"))
    assert f.forge.posts == 0


def test_revocation_and_stale_wait_fail_before_issue(flow):
    f = flow
    f.owner_grant["status"] = "revoked"
    with pytest.raises(ValueError, match="review is inactive"):
        f.pipeline.run(f.key)
    f.owner_grant["status"] = "approved"
    f.f.ticket["revision"] += 1
    with pytest.raises(ValueError, match="revision"):
        f.pipeline.run(f.key)
    assert f.forge.posts == 0 and f.driver.calls == []


def test_manager_review_revocation_invalidates_previously_published_record(flow):
    f = flow
    record, _ = f.owner.build(f.key)
    f.preauthorise()
    attempt = f.f.target["attempt"]
    assert f.admin.admission(attempt)["binding"] == record["binding"]
    f.admin_grant["status"] = "revoked"
    with pytest.raises(ValueError, match="review is inactive"):
        f.admin.admission(attempt)


def test_unknown_driver_recovers_only_existing_start_without_a_second_post(flow):
    f = flow
    f.preauthorise()
    f.driver.statuses = ["unknown", "delivered"]
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    assert f.driver.calls == [(False, False)] and f.f.record_calls == 0
    assert f.pipeline.run(f.key) == {"status": "delivered"}
    assert f.driver.calls == [(False, False), (False, True)] and f.forge.posts == 1 and f.f.record_calls == 1


def test_an_ambiguous_native_result_submission_never_restarts(flow):
    f = flow
    f.preauthorise()
    f.driver.statuses = ["delivered"]
    f.f.record_without_commit = True
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    assert f.driver.calls == [(False, False)] and f.f.record_calls == 1 and f.forge.posts == 1


@pytest.mark.parametrize("stop", ["expired", "paused", "revoked"])
def test_terminal_can_be_read_after_authority_closes_without_restart_or_write(flow, stop):
    f = flow
    f.preauthorise()
    f.driver.statuses = ["unknown"]
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    f.driver.terminal_readable = True
    if stop == "expired":
        f.clock.value = f.f.permit["expires_at"] + 1
    elif stop == "paused":
        f.f.paused = True
    else:
        f.owner_grant["status"] = "revoked"
        (f.f.root / "permits" / (f.f.target["attempt"] + ".json")).unlink()
    assert f.pipeline.run(f.key) == {"status": "terminal_read_only", "phase": "settled", "outcome": "success"}
    assert f.driver.calls == [(False, False)] and f.f.record_calls == 0 and f.forge.posts == 1
    assert f.driver.reads == [f.f.target["attempt"]]



def test_fixed_readback_bypasses_unavailable_signing_and_has_no_write_ports(flow, monkeypatch):
    f = flow
    f.preauthorise()
    f.driver.statuses = ["unknown"]
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    plan = f.pipeline.plans / f"{digest(f.key)}.json"
    original = plan.read_bytes()
    f.driver.terminal_readable = True
    f.clock.value = f.f.permit["expires_at"] + 1
    f.f.paused = True
    f.owner_grant["status"] = "revoked"
    (f.f.root / "permits" / (f.f.target["attempt"] + ".json")).unlink()
    monkeypatch.setattr(f.driver, "bridge", lambda: pytest.fail("readback must not open a Lucy bridge"))
    monkeypatch.setattr(orchestration, "installed_pipeline", lambda: pytest.fail("readback must not open issuance"))
    monkeypatch.setattr(orchestration, "installed_readback", lambda key: orchestration.readback(
        key, f.pipeline.plans, f.driver, anchor=f.f.root))
    stdout = BytesIO()
    assert orchestration.serve(["readback"], BytesIO(canonical(f.key)), stdout) is False
    assert stdout.getvalue().strip() == canonical({"status": "terminal_read_only", "phase": "settled", "outcome": "success"})
    assert f.driver.calls == [(False, False)] and f.f.record_calls == 0 and f.forge.posts == 1
    assert plan.read_bytes() == original


def test_readback_without_plan_or_matching_candidate_does_not_open_ssh(flow):
    f = flow
    assert orchestration.readback(f.key, f.pipeline.plans, f.driver, anchor=f.f.root) == {"status": "run_unconfirmed"}
    f.preauthorise()
    f.driver.statuses = ["unknown"]
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    plan = f.pipeline.plans / f"{digest(f.key)}.json"
    replacement = {"approval_ref": f.key["approval_ref"], "head": "9" * 40}
    data = source.private_document(plan, os.geteuid(), anchor=f.f.root)
    different_plan = f.pipeline.plans / f"{digest(replacement)}.json"
    different_plan.write_bytes(canonical({**data, "key": replacement}))
    different_plan.chmod(0o600)
    assert orchestration.readback(replacement, f.pipeline.plans, f.driver, anchor=f.f.root) == {
        "status": "run_unconfirmed"
    }
    assert not f.driver.reads and f.f.record_calls == 0 and f.forge.posts == 1


def test_fixed_run_fails_closed_and_reports_missing_signing_trust(monkeypatch, tmp_path):
    monkeypatch.setattr(admin.sys, "platform", "darwin")
    monkeypatch.setattr(admin.os, "geteuid", lambda: 501)
    monkeypatch.setattr(admin, "MAC_TRUST", tmp_path / "missing-signing-trust.json")
    monkeypatch.setattr(admin, "profile", lambda *args: pytest.fail("owner profile cannot establish signing trust"))
    monkeypatch.setattr(orchestration, "installed_pipeline", admin.reader_store)
    monkeypatch.setattr(orchestration, "installed_readback", lambda key: pytest.fail("run may not reroute issuance"))
    stdout = BytesIO()
    key = {"approval_ref": TICKET + ":2", "head": "a" * 40}
    assert orchestration.serve(["run"], BytesIO(canonical(key)), stdout) is True
    assert stdout.getvalue().strip() == canonical({"status": "independent_authority_unavailable"})


@pytest.mark.parametrize("flow", ["original_instruction"], indirect=True)
def test_progress_alone_or_resolution_by_requester_cannot_satisfy_original_instruction(flow):
    f = flow
    resolution = f.f.events.pop(1)
    with pytest.raises(ValueError, match="absent or ambiguous"):
        f.owner.build(f.key)
    resolution["actor"] = OWNER
    f.f.events.insert(1, resolution)
    f.owner_grant["evidence"]["resolution_event_sha256"] = lucy.instruction_event_digest(resolution)
    with pytest.raises(ValueError, match="original human resolution"):
        f.owner.build(f.key)
    assert f.forge.posts == 0


def test_owner_cannot_create_admin_authority_from_a_valid_local_review(flow):
    f = flow
    with pytest.raises(FileNotFoundError):
        f.pipeline.run(f.key)
    assert f.forge.posts == 0 and not f.managed


@pytest.mark.parametrize("change", ["unrelated", "text", "goal", "source-ref", "create-event"])
def test_native_resolve_content_is_part_of_the_human_proof(human_instruction, change):
    f = human_instruction
    grant = endow(f, original=True)
    event = f.events[1]
    event_data = admin.event_payload(event)
    resolved = admin.source.strict_json_loads(event_data["resolution"])
    if change == "unrelated":
        resolved["kind"] = "incident-resolved"
    elif change == "text":
        resolved["source"]["text"] += " tampered"
    elif change == "goal":
        resolved["goal_version"] += 1
    elif change == "source-ref":
        resolved["source_ref"] = "codex:other:turn"
    else:
        resolved["create_event"] = 2
    event_data["resolution"] = canonical(resolved).decode()
    event["payload_json"] = canonical(event_data).decode()
    grant["evidence"]["resolution_event_sha256"] = lucy.instruction_event_digest(event)
    producer = Producer(lambda *_: grant, f.work)
    with pytest.raises(ValueError, match="resolution|create event|digest or locator"):
        producer.build({"approval_ref": grant["approval_ref"], "head": f.target["head"]})


def test_exact_run_failed_never_enters_owner_session(flow):
    f = flow
    f.preauthorise()
    f.pipeline.github_run = lambda permit, run: "failed"
    assert f.pipeline.run(f.key) == {"status": "workflow_failed"}
    assert f.forge.posts == 1 and f.driver.calls == []


class SyntheticSigner:
    policy = {"administrator": "synthetic-root"}

    def sign(self, payload):
        return {"payload": deepcopy(payload), "signature": digest({"synthetic_key": 123, "payload": payload})}

    def verify(self, envelope):
        expected = self.sign(envelope["payload"])
        if envelope != expected:
            raise ValueError("synthetic administrator signature differs")
        return deepcopy(envelope["payload"])


def test_mac_admin_builds_permit_and_delivers_signed_snapshot_without_native_reverse_call(human_instruction):
    f = human_instruction
    grant = endow(f, original=True)
    permit, target = f.permit, f.target
    clock = Clock()
    calls = []

    def github(head):
        assert head == target["head"]
        return target["pr"], target["base"], target["tree"], {
            "head": head, "base": target["base"], "pr_id": target["pr_id"], "pr_node": target["pr_node"],
            "head_ref": target["ref"], "body_sha256": permit["approved_body_sha256"],
            "ci": {"run_id": permit["ci_run"], "run_attempt": permit["ci_attempt"]},
        }

    def relay(pr):
        assert pr == target["pr"]
        calls.append("facts")
        return {"runtime_base": permit["runtime_base"], "source": target["source"], "generation": target["generation"]}

    administrator = admin.Administrator(f.work, github, relay, permit["actor_id"], clock=clock)
    for name in ("admin-cache", "root-cache", "admin-records"):
        (f.root / name).mkdir(mode=0o700)
    signer = SyntheticSigner()
    local = admin.ReviewedStore(f.root / "admin-cache", signer, clock=clock, anchor=f.root)
    server = admin.ReviewedStore(f.root / "root-cache", signer, clock=clock, anchor=f.root)
    records = source.Records(f.root / "admin-records", os.geteuid(), source.VPS_RECORD,
                             anchor=f.root, review=server.review)
    req = {"approval_ref": grant["approval_ref"], "head": target["head"], "expires_at": permit["expires_at"],
           "original": None}
    transfers = []

    def publish(mode, packet):
        assert mode == "publish" and "synthetic user instruction" not in canonical(packet).decode()
        transfers.append(packet)
        return server.apply(packet, records=records, administrator=ADMIN)

    remote = SimpleNamespace(call=publish)
    preview = admin.admin_action("preview", req, administrator, local, remote, clock=clock)
    assert preview["status"] == "review_required" and preview["ci_run"] == permit["ci_run"] and transfers == []
    with pytest.raises(ValueError, match="confirm"):
        admin.admin_action("attest", {**req, "review_sha256": "0" * 64}, administrator, local, remote, clock=clock)
    assert transfers == []
    assert admin.admin_action("attest", {**req, "review_sha256": preview["review_sha256"]},
                              administrator, local, remote, clock=clock) == {"status": "authority_published"}
    assert len(transfers) == 1
    attempt = target["attempt"]
    assert source.VpsSource(records, ADMIN, clock=clock).admission(attempt)["binding"] == asdict(f.binding)
    key = {name: req[name] for name in ("approval_ref", "head")}
    assert local.review("review", key)["permit"] == permit
    with pytest.raises(ValueError, match="different registered owner"):
        server.export(key, "other")
    unsigned = deepcopy(transfers[0])
    unsigned["payload"]["material"]["grant"]["permit"]["expires_at"] += 100
    with pytest.raises(ValueError, match="signature differs"):
        publish("publish", unsigned)
    old = transfers[0]
    assert admin.admin_action("revoke", key, administrator, local, remote, clock=clock) == {"status": "revoked"}
    with pytest.raises(ValueError, match="revoked"):
        source.VpsSource(records, ADMIN, clock=clock).admission(attempt)
    with pytest.raises(ValueError, match="revoked"):
        publish("publish", old)


def test_vps_preferred_binding_port_requires_exact_pr_and_repository(fixture, monkeypatch):
    f = fixture
    monkeypatch.setattr(engine_module, "LightweightReleaseEngine", lambda: SimpleNamespace(state_dir=f.root, profile={}))
    monkeypatch.setattr(admin.deploy_state, "load_state", lambda *a, **k: {
        "lock": None, "deployed": {"sha": f.permit["runtime_base"]}, "generation": f.target["generation"] - 1,
    })
    monkeypatch.setattr(admin.deploy_state, "native_blocked", lambda *a: False)
    recorded = []

    def fixed(mode, payload):
        recorded.append((mode, payload))
        return {**payload, "provider": "github", "source_sha256": f.target["source"]}

    assert admin.relay_facts(99, binding_source=fixed) == {
        "source": f.target["source"], "runtime_base": f.permit["runtime_base"], "generation": f.target["generation"],
    }
    assert recorded == [("candidate-binding", {"pr": 99, "repository_id": 1448986421})]
    with pytest.raises(ValueError, match="does not match the candidate"):
        admin.relay_facts(99, binding_source=lambda m, p: {**fixed(m, p), "pr": 100})


def test_detached_signature_uses_only_local_synthetic_key_and_rejects_tamper(tmp_path, request, ssh_keygen):
    if sys.platform == "linux" and os.geteuid() == 0:
        # The relay container starts as root. Exercise the real signer under a
        # distinct non-root identity so the production's UID gate stays active.
        subprocess.run(
            ["/usr/bin/setpriv", "--reuid=65534", "--regid=65534", "--clear-groups",
             "--no-new-privs", sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
             request.node.nodeid],
            timeout=30, check=True,
        )
        return
    ssh_keygen()
    root = tmp_path.resolve()
    key = root / "synthetic-key"
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                   capture_output=True, timeout=5, check=True)
    signers = root / "allowed"
    signers.write_bytes(b"synthetic-root " + b" ".join(key.with_suffix(".pub").read_bytes().split()[:2]) + b"\n")
    owner_key = root / "request-owner-key"
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(owner_key)],
                   capture_output=True, timeout=5, check=True)
    policy = {"version": 1, "administrator": "synthetic-root", "allowed_signers": str(signers),
              "signers_sha256": hashlib.sha256(signers.read_bytes()).hexdigest(),
              "administrator_uid": os.geteuid(), "owner_uid": os.geteuid() + 1, "owner": OWNER,
              "administrator_key_sha256": admin.SignedReview.key_digest(key.with_suffix(".pub").read_bytes()),
              "owner_key_sha256": admin.SignedReview.key_digest(owner_key.with_suffix(".pub").read_bytes())}
    signer = admin.SignedReview(policy, root, signer=key, anchor=root)
    check = admin.SignedReview(policy, root, anchor=root)
    original = {"version": 1, "administrator": "synthetic-root", "kind": "revoke",
                "key": {"approval_ref": TICKET + ":1", "head": "a" * 40},
                "observed_at": int(time.time()), "material": None}
    sealed = signer.sign(original)
    assert check.verify(sealed) == original
    tampered = {**sealed, "payload": {**original, "observed_at": original["observed_at"] + 1}}
    with pytest.raises(subprocess.CalledProcessError):
        check.verify(tampered)
    with pytest.raises(ValueError, match="does not match independent enrollment"):
        admin.SignedReview(policy, root, signer=owner_key, anchor=root).sign(original)
    signature = subprocess.run(["/usr/bin/ssh-keygen", "-Y", "sign", "-f", str(owner_key), "-n", admin.NAMESPACE],
                               input=canonical(original), capture_output=True, timeout=5, check=True)
    with pytest.raises(subprocess.CalledProcessError):
        check.verify({"payload": original, "signature": signature.stdout.decode()})
    for change in ({"owner_uid": policy["administrator_uid"]}, {"owner": policy["administrator"]},
                   {"owner_key_sha256": policy["administrator_key_sha256"]}):
        with pytest.raises(ValueError, match="not independent"):
            admin.SignedReview({**policy, **change}, root, anchor=root)
    signers.chmod(0o666)
    with pytest.raises(ValueError, match="unprotected"):
        check.verify(sealed)


def operator_registry(flow):
    from scripts.prod_agent import lightweight_release_source_operator as operator

    f = flow
    permit = f.f.permit
    facts = {"runtime_base": permit["runtime_base"], "generation": permit["target"]["generation"],
             "source": permit["target"]["source"]}
    registry = operator.OperatorRegistry(f.f.root / "receipts", f.admin, OWNER, lambda _: facts,
                                         anchor=f.f.root, clock=f.clock)
    f.admin.records.review = lambda mode, key: registry.read(key)
    record, wait = f.owner.build(f.key)
    material = {"grant": deepcopy(f.admin_grant), "record": record, "wait": wait}
    return registry, {"kind": "publish", "key": f.key, "material": material}, facts


def test_operator_registry_is_immutable_and_revocation_cannot_be_replayed(flow):
    registry, body, facts = operator_registry(flow)
    with pytest.raises(FileNotFoundError):
        registry.read(flow.key)
    altered = deepcopy(body)
    altered["material"]["wait"]["dispatch_paused"] = True
    with pytest.raises(ValueError, match="wait snapshot differs"):
        registry.update(altered)
    facts["generation"] += 1
    with pytest.raises(ValueError, match="current protected VPS release facts"):
        registry.update(body)
    facts["generation"] -= 1
    expected = expected_delivery(body["material"]["record"])
    assert registry.update(body) == expected
    path = registry.directory / (digest(flow.key) + ".json")
    saved = path.read_bytes()
    flow.clock.value += 1
    assert registry.update(body) == expected and path.read_bytes() == saved
    attempt = flow.f.target["attempt"]
    assert flow.admin.admission(attempt)["binding"] == body["material"]["record"]["binding"]
    with pytest.raises(ValueError, match="different material"):
        registry.update(altered)
    revocation = {"kind": "revoke", "key": flow.key, "material": None}
    assert registry.update(revocation) == registry.update(revocation) == {"status": "revoked"}
    for check in (lambda: registry.update(body), lambda: flow.admin.admission(attempt)):
        with pytest.raises(ValueError, match="revoked"):
            check()
    assert path.read_bytes() == saved and not flow.forge.posts


def test_management_ssh_reuses_separately_pinned_host_identity(tmp_path, monkeypatch):
    from scripts.prod_agent import lightweight_release_source_operator as operator

    config, known = tmp_path / "ssh-config", tmp_path / "known-hosts"
    config.write_text("# synthetic\n")
    known.write_text("# synthetic\n")
    protect = operator.checked_file
    monkeypatch.setattr(operator, "checked_file", lambda path, **kwargs: protect(path, anchor=tmp_path, **kwargs))
    ssh = operator.OperatorSSH({"config": str(config), "host": "operator-alias", "known_hosts": str(known),
                                "host_key_alias": "pinned-relay"})
    args = ssh.command("watch")
    assert args[1:3] == ["-F", str(config)] and "-i" not in args
    assert f'UserKnownHostsFile="{known}"' in args and "HostKeyAlias=pinned-relay" in args
    assert "StrictHostKeyChecking=yes" in args and args[-3:] == ["operator-alias", operator.MANAGEMENT_ENTRY, "watch"]
    with pytest.raises(ValueError, match="fixed management command"):
        ssh.command("shell")


def test_worker_signers_match_the_protected_legacy_relay_enrollment(monkeypatch):
    from scripts.prod_agent import lightweight_release_source_operator as operator

    original = "/example/relay/worker-signers"
    seen = []
    monkeypatch.setattr(operator, "secure_profile", lambda path, anchor: ({"worker_signers": original}, None))
    monkeypatch.setattr(operator, "checked_file", lambda path: seen.append(path) or path)
    assert operator.registered_signers({"worker_signers": original}) == original
    for config in ({}, {"worker_signers": "/example/relay/stage-signers"}):
        with pytest.raises(ValueError, match="must match the registered relay signer"):
            operator.registered_signers(config)
    assert seen == [original]


def test_worker_uses_existing_signer_for_read_only_registry_query(flow, monkeypatch, ssh_keygen):
    from scripts.prod_agent import lightweight_release_source_operator as operator
    from scripts.prod_agent.relay_protocol import sign, verify

    registry, body, _ = operator_registry(flow)
    assert registry.update(body) == expected_delivery(body["material"]["record"])
    monkeypatch.setattr(subprocess, "run", REAL_RUN)
    ssh_keygen()
    trusted = flow.f.root / "writer"
    other = flow.f.root / "stage"
    for key in (trusted, other):
        subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = flow.f.root / "worker-signers"
    signers.write_text("dailycheck-local-release-worker " + trusted.with_suffix(".pub").read_text())
    request = {"op": operator.WORKER_COMMAND, "key": flow.key, "nonce": "1" * 32}

    def check(body):
        verify(dict(body), signers, flow.f.root)

    with pytest.raises(subprocess.CalledProcessError):
        operator.worker_lookup({**request, "signature": sign(request, other)}, registry, check)
    assert operator.worker_lookup({**request, "signature": sign(request, trusted)}, registry, check) == {
        "nonce": request["nonce"], "grant": flow.admin_grant
    }
    for bad in (body, {**request, "signature": "fake", "material": body["material"]}):
        with pytest.raises(ValueError, match="fixed Worker permit query"):
            operator.worker_lookup(bad, registry, check)


def test_live_operator_rechecks_native_pause_and_new_decisions_over_local_pipes(flow, monkeypatch):
    import tempfile
    import threading
    from pathlib import Path

    from scripts.prod_agent import lightweight_release_bridge as bridge
    from scripts.prod_agent import lightweight_release_source_operator as operator

    registry, body, _ = operator_registry(flow)
    registry.update(body)
    permit = flow.f.permit
    reqs = os.pipe()
    replies = os.pipe()
    problems = []
    ready = threading.Event()

    class Output(BytesIO):
        def flush(self):
            ready.set()

    def manager():
        with os.fdopen(reqs[0], "rb") as inbound, os.fdopen(replies[1], "wb") as outbound:
            try:
                operator.local_watch(bridge.Frames(inbound, outbound), flow.key, flow.f.work, Output())
            except ValueError as error:
                if "ended" not in str(error):
                    problems.append(error)

    def root(profile, anchor):
        with os.fdopen(replies[0], "rb") as inbound, os.fdopen(reqs[1], "wb") as outbound:
            try:
                channel = bridge.Frames(inbound, outbound)
                assert channel.recv(2) == flow.key
                operator.serve_watch(channel, profile, registry, flow.key, anchor=anchor, clock=flow.clock)
            except Exception as error:
                problems.append(error)

    with tempfile.TemporaryDirectory(prefix="dc-op-", dir="/tmp") as raw_path:
        anchor = Path(raw_path).resolve()
        profile = {"callback_dir": str(anchor)}

        def connect(client, path):
            assert client.family == socket.AF_UNIX and Path(path).parent == anchor
            return REAL_CONNECT(client, path)

        monkeypatch.setattr(socket.socket, "connect", connect)
        # No private production listener is opened. This is a disposable Unix socket.
        with pytest.raises(FileNotFoundError):
            operator.check_live(profile, bridge.approval_query(permit), anchor=anchor)
        manager_thread = threading.Thread(target=manager, daemon=True)
        root_thread = threading.Thread(target=root, args=(profile, anchor), daemon=True)
        manager_thread.start()
        root_thread.start()
        try:
            assert ready.wait(3) and not problems
            operator.check_live(profile, bridge.approval_query(permit), anchor=anchor)
            flow.f.paused = True
            with pytest.raises(ValueError, match="independent live operator approval"):
                operator.check_live(profile, bridge.approval_query(permit), anchor=anchor)
            flow.f.paused = False
            flow.f.decisions.append({"ticket_id": TICKET, "at_utc": "2026-12-14T16:00:00Z"})
            with pytest.raises(ValueError, match="independent live operator approval"):
                operator.check_live(profile, bridge.approval_query(permit), anchor=anchor)
        finally:
            flow.clock.value = permit["expires_at"] + 1
            manager_thread.join(3)
            root_thread.join(3)
            assert not manager_thread.is_alive() and not root_thread.is_alive()
    assert not problems and flow.f.record_calls == 0 and flow.forge.posts == 0


def test_operator_registry_rejects_expired_grant_and_attempt_rebinding(flow):
    registry, body, _ = operator_registry(flow)
    registry.update(body)
    replacement = deepcopy(body)
    new_ref = TICKET + ":800"
    replacement["key"]["approval_ref"] = new_ref
    replacement["material"]["grant"]["approval_ref"] = new_ref
    replacement["material"]["record"]["authority"].update(
        approval_ref=new_ref, sha256=digest(replacement["material"]["grant"]))
    with pytest.raises(ValueError, match="attempt is already registered"):
        registry.update(replacement)
    flow.clock.value = flow.f.permit["expires_at"]
    with pytest.raises(ValueError, match="outside its window"):
        registry.read(flow.key)
    with pytest.raises(ValueError, match="outside its window"):
        registry.update(body)
