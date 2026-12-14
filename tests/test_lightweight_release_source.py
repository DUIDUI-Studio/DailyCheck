import os
import socket
import time
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.hosting import strict_json_loads
from scripts.prod_agent import lightweight_release_bridge as bridge
from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_issuer_ports as ports
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent import lightweight_release_source as source
from scripts.prod_agent.relay_protocol import canonical
from tests.test_lightweight_release_lucy import ACTOR, OWNER
from tests.test_lightweight_release_lucy import fixture as fixture
from tests.test_lightweight_release_lucy import human_instruction as human_instruction

ADMIN = "synthetic-admin"


def save(path, value):
    path.write_bytes(canonical(value))
    path.chmod(0o600)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("source tests must remain offline")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


def records(f, *, instruction=False):
    approved = {**f.permit, "repository_id": release.REPOSITORY_ID, "scope": source.SCOPE,
                "status": "approved", "paused": False, "owner": OWNER, "step_id": f.binding.step_id,
                "goal_version": f.binding.goal_version}
    if instruction:
        approved["approval_kind"] = source.INSTRUCTION
    else:
        approved.update(decision_ref="codex:synthetic-thread:turn:item", answer_sha256=f.artifact["sha256"])
    binding = asdict(f.binding)
    owner_record = {"version": 1, "approval": approved, "binding": binding,
                    "proof": asdict(f.proof) if instruction else None}
    wait = {"ticket_id": f.binding.ticket_id, "assignee": f.binding.owner, "step_id": f.binding.step_id,
            "goal_version": f.binding.goal_version, "revision": f.binding.wait_revision,
            "checkpoint_id": f.binding.checkpoint_id, "state": "in_progress", "drive": "at",
            "dispatch_paused": False, "result_wait": f.wait}
    observed_at = int(time.time())
    vps_record = {**owner_record, "administrator": ADMIN, "observed_at": observed_at,
                  "valid_until": observed_at + 60, "wait": wait}
    owner_dir = f.root / "adjudicated"
    admin_dir = f.root / "independent-admin"
    owner_dir.mkdir(mode=0o700)
    admin_dir.mkdir(mode=0o700)
    attempt = f.target["attempt"]
    local, remote = (directory / (attempt + ".json") for directory in (owner_dir, admin_dir))
    save(local, owner_record)
    save(remote, vps_record)
    read_owner = source.Records(owner_dir, os.geteuid(), source.OWNER_RECORD, anchor=f.root)
    read_admin = source.Records(admin_dir, os.geteuid(), source.VPS_RECORD, anchor=f.root)
    return SimpleNamespace(f=f, attempt=attempt, local=local, remote=remote, a=owner_record, b=vps_record,
                           owner=source.OwnerSource(read_owner, OWNER, f.work),
                           vps=source.VpsSource(read_admin, ADMIN))


@pytest.fixture(params=["reply", "instruction"])
def configured(request):
    f = request.getfixturevalue("human_instruction" if request.param == "instruction" else "fixture")
    return records(f, instruction=request.param == "instruction")


def test_exact_installed_port_shapes(configured, monkeypatch):
    c = configured
    monkeypatch.setattr(source, "installed_owner", lambda: c.owner)
    monkeypatch.setattr(source, "installed_vps", lambda: c.vps)
    for side, mode, expected in (
        ("owner", "approval", c.a["approval"]),
        ("owner", "instruction-proof", {"proof": c.a["proof"]}),
        ("vps", "admission", {"approval": c.b["approval"], "binding": c.b["binding"]}),
        ("vps", "instruction-proof", {"proof": c.b["proof"]}),
    ):
        stdout = BytesIO()
        source.serve(side, [mode], BytesIO(canonical({"request_id": c.attempt})), stdout)
        assert strict_json_loads(stdout.getvalue()) == expected


def test_installed_ports_refuse_cross_role_or_payload_authority(configured):
    c = configured
    for side, mode, payload in (
        ("owner", "admission", {"request_id": c.attempt}),
        ("vps", "approval", {"request_id": c.attempt}),
        ("vps", "admission", {"request_id": c.attempt, "approval": c.a["approval"]}),
        ("vps", "admission", {"request_id": "../injected"}),
        ("owner", "approval", {"request_id": c.attempt, "path": "/different"}),
    ):
        sink = BytesIO()
        with pytest.raises(ValueError):
            source.serve(side, [mode], BytesIO(canonical(payload)), sink)
        assert not sink.getvalue()


def test_owner_native_wait_and_revocation_are_checked(configured):
    c = configured
    c.f.paused = True
    with pytest.raises(ValueError, match="formal owner result wait is inactive"):
        c.owner.approval(c.attempt)
    c.f.paused = None
    c.f.ticket["revision"] += 1
    with pytest.raises(ValueError, match="result_wait is no longer current"):
        c.owner.approval(c.attempt)
    c.f.ticket["revision"] -= 1
    c.a["approval"]["status"] = "revoked"
    save(c.local, c.a)
    with pytest.raises(ValueError, match="inactive"):
        c.owner.approval(c.attempt)
    # No owner material, or an attempted owner-side retraction, supplies the
    # independent admin filesystem identity and snapshot on the relay.
    assert c.vps.admission(c.attempt)["approval"]["status"] == "approved"
    c.b["approval"]["status"] = "revoked"
    save(c.remote, c.b)
    with pytest.raises(ValueError, match="inactive"):
        c.vps.admission(c.attempt)


def test_current_owner_approval_cannot_be_derived_from_the_signed_permit_alone(configured):
    c = configured
    save(c.local, c.f.permit)
    with pytest.raises(ValueError, match="source record fields"):
        c.owner.approval(c.attempt)


def test_vps_denies_missing_aliases_inactive_and_stale_snapshots(fixture):
    c = records(fixture)
    c.remote.unlink()
    with pytest.raises(FileNotFoundError):
        c.vps.admission(c.attempt)
    save(c.remote, c.b)
    assert c.vps.admission(c.attempt)["binding"] == c.b["binding"]
    checks = (
        ({"administrator": "different"}, "administrator"),
        ({"observed_at": c.b["observed_at"] + 3600}, "administrator"),
        ({"valid_until": c.b["observed_at"]}, "administrator"),
        ({"valid_until": c.f.permit["expires_at"] + 1}, "exceeds formal authority"),
        ({"wait": {**c.b["wait"], "dispatch_paused": True}}, "formal wait snapshot"),
        ({"wait": {**c.b["wait"], "result_wait": {**c.f.wait, "candidate": "0" * 40}}}, "formal wait snapshot"),
        ({"approval": {**c.b["approval"], "paused": True}}, "inactive"),
    )
    for replacement, message in checks:
        save(c.remote, {**c.b, **replacement})
        with pytest.raises(ValueError, match=message):
            c.vps.admission(c.attempt)


def test_vps_uses_kernel_publisher_ownership_and_rejects_links(fixture):
    c = records(fixture)
    # Merely declaring the expected administrator inside the payload cannot
    # satisfy a different installation-pinned Unix UID.
    wrong_owner = source.Records(c.remote.parent, os.geteuid(), source.VPS_RECORD, anchor=c.f.root)
    wrong_owner.uid = os.geteuid() + 1
    with pytest.raises(ValueError, match="owner"):
        source.VpsSource(wrong_owner, ADMIN).admission(c.attempt)
    c.remote.chmod(0o644)
    with pytest.raises(ValueError):
        c.vps.admission(c.attempt)
    c.remote.chmod(0o600)
    other = c.remote.with_suffix(".alias")
    os.link(c.remote, other)
    with pytest.raises(ValueError, match="publisher or file"):
        c.vps.admission(c.attempt)
    other.unlink()
    c.remote.rename(other)
    c.remote.symlink_to(other)
    with pytest.raises(ValueError, match="unprotected"):
        c.vps.admission(c.attempt)


def test_owner_native_artifact_ref_and_wait_changes_fail(fixture, monkeypatch):
    c = records(fixture)
    assert c.owner.approval(c.attempt) == c.a["approval"]
    for field, wrong, message in (
        ("answer_sha256", "0" * 64, "answer artifact differs"),
        ("decision_ref", "codex:wrong:turn:item", "formal reply differs"),
    ):
        save(c.local, {**c.a, "approval": {**c.a["approval"], field: wrong}})
        with pytest.raises(ValueError, match=message):
            c.owner.approval(c.attempt)
    save(c.local, c.a)
    read_artifact = c.f.work.approval_artifact

    def during_artifact(*args):
        read_artifact(*args)
        save(c.local, {**c.a, "approval": {**c.a["approval"], "status": "revoked"}})

    monkeypatch.setattr(c.f.work, "approval_artifact", during_artifact)
    with pytest.raises(ValueError, match="inactive"):
        c.owner.approval(c.attempt)


def test_instruction_proof_stays_available_for_recognized_started_attempt_only(human_instruction):
    c = records(human_instruction, instruction=True)
    future = c.f.permit["expires_at"] + 1
    c.owner.clock = c.vps.clock = lambda: future
    assert c.owner.proof(c.attempt) == c.f.proof
    with pytest.raises(ValueError, match="window"):
        c.owner.approval(c.attempt)
    with pytest.raises(ValueError, match="inactive"):
        c.vps.admission(c.attempt)
    c.a["proof"]["status"] = "revoked"
    save(c.local, c.a)
    with pytest.raises(ValueError, match="proof is inactive"):
        c.owner.proof(c.attempt)


def test_issuer_and_result_owner_read_the_same_instruction_authority(human_instruction, monkeypatch):
    c = records(human_instruction, instruction=True)
    root = c.f.root
    for directory in ("bridge-permits", "bridge-bindings"):
        (root / directory).mkdir(mode=0o700)
    save(root / "bridge-permits" / f"{c.attempt}.json", c.f.permit)
    save(root / "bridge-bindings" / f"{c.attempt}.json", {"attempt": c.attempt, **c.a["binding"]})
    profile = root / "bridge.json"
    save(profile, {"version": 1, "owner": OWNER, "workspace": str(root), "permit_dir": str(root / "bridge-permits"),
                   "binding_dir": str(root / "bridge-bindings"), "result_dir": str(root / "results"),
                   "operator_ssh": {}, "report_actor_id": ACTOR})
    monkeypatch.setattr(source, "installed_owner", lambda: c.owner)
    owner = bridge.Owner(profile, anchor=root, work_v2=c.f.work)
    def authority(mode, body):
        out = BytesIO()
        source.serve("owner", [mode], BytesIO(canonical(body)), out)
        return strict_json_loads(out.getvalue())

    live = ports.attach_instruction_reader(owner.bridge(), authority)
    assert live.approval_verdict(c.f.query())["active"] is True
    c.local.unlink()
    assert live.approval_verdict(c.f.query())["active"] is False


def test_live_vps_admission_rejects_changes_before_return(fixture, monkeypatch):
    c = records(fixture)
    read = c.vps.records.read

    def replacing(attempt):
        first = read(attempt)
        if first["approval"]["status"] == "approved":
            save(c.remote, {**c.b, "approval": {**c.b["approval"], "status": "revoked"}})
        return first

    monkeypatch.setattr(c.vps.records, "read", replacing)
    with pytest.raises(ValueError, match="source changed"):
        c.vps.admission(c.attempt)


def test_exact_issuer_reads_our_installed_port(configured, monkeypatch):
    c = configured
    monkeypatch.setattr(source, "installed_owner", lambda: c.owner)
    monkeypatch.setattr(source, "installed_vps", lambda: c.vps)
    monkeypatch.setattr(issuer, "checked_file", lambda path, **kwargs: path)

    def run(argv, **kwargs):
        side, mode = argv
        out = BytesIO()
        source.serve(Path(side).name, [mode], BytesIO(kwargs["input"]), out)
        return SimpleNamespace(returncode=0, stdout=out.getvalue())

    monkeypatch.setattr(issuer, "subprocess", SimpleNamespace(run=run))
    executables = [c.f.root / name for name in ("owner", "vps")]
    for path in executables:
        path.touch(mode=0o700)
    owner, vps = (issuer.InstalledPort({"path": str(path), "sha256": "a" * 64}) for path in executables)

    approval = owner("approval", {"request_id": c.attempt})
    assert issuer.protected_approval(approval, c.attempt, int(time.time())) == c.f.permit
    assert issuer.read_binding(c.f.work, approval, c.f.permit, clock=time.time, source=owner) == c.f.binding
    directory = c.f.root / "installed-admissions"
    directory.mkdir(mode=0o700)
    staged = bridge.admission_identity(c.f.permit, c.f.binding)
    save(directory / f"{c.attempt}.json", staged)
    admission = issuer.VpsAdmission(directory, vps, anchor=c.f.root)
    monkeypatch.setattr(issuer, "installed_vps", lambda: admission)
    expected = {key: value for key, value in staged.items() if key != "version"}
    issuer.verify_bridge_admission({"admission_dir": str(directory)}, c.attempt, expected)
    c.b["approval"]["status"] = "revoked"
    save(c.remote, c.b)
    with pytest.raises(ValueError, match="inactive"):
        issuer.verify_bridge_admission({"admission_dir": str(directory)}, c.attempt, expected)
