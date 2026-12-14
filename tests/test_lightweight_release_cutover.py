"""Isolated checks for the fixed Worker route and its durable cutover."""
from __future__ import annotations

import base64
import fcntl
import os
import sqlite3
import subprocess
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.blue_green import deploy_state as ds
from scripts.prod_agent import lightweight_release_cutover as cutover
from scripts.prod_agent import lightweight_release_cutover_ingress as ingress
from scripts.prod_agent import lightweight_release_handover as handover
from scripts.prod_agent import lightweight_release_source_operator as operator
from scripts.prod_agent import relay_git
from scripts.prod_agent.lightweight_release_handover_baseline import commit_tree, sha256
from scripts.prod_agent.lightweight_release_handover_dependencies import authority_closure
from scripts.prod_agent.relay_protocol import COMMAND, SIGNER, canonical, sign, verify
from tests.test_lightweight_release_handover import commit, dependency_files

ROOT = Path(__file__).resolve().parents[1]
OLD = b"synthetic protected legacy entry"
NEW = (ROOT / ingress.INGRESS_SOURCE).read_bytes()


@pytest.fixture
def ssh_keygen(monkeypatch):
    """Exercise the subprocess contract, including real Ed25519 with a test-only envelope."""
    executable = "/usr/bin/ssh-keygen"

    def use():
        if Path(executable).is_file():
            return
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        run = subprocess.run
        header = b"-----BEGIN SSH SIGNATURE-----"
        footer = b"-----END SSH SIGNATURE-----"

        def private(path):
            return serialization.load_ssh_private_key(Path(path).read_bytes(), password=None)

        def public(key):
            return key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)

        def signable(namespace, data):
            return b"synthetic SSH test\0" + namespace.encode("ascii") + b"\0" + data

        def simulate(argv, **kwargs):
            if not isinstance(argv, list) or argv[0] != executable:
                return run(argv, **kwargs)
            response = b""
            match argv[1:]:
                case ["-q", "-t", "ed25519", "-N", "", "-f", filename]:
                    key = Ed25519PrivateKey.generate()
                    path = Path(filename)
                    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                                       serialization.NoEncryption()))
                    path.chmod(0o600)
                    path.with_suffix(".pub").write_bytes(public(key) + b"\n")
                case ["-y", "-f", filename]:
                    response = public(private(filename)) + b"\n"
                case ["-Y", "sign", "-f", filename, "-n", namespace]:
                    raw = private(filename).sign(signable(namespace, kwargs["input"]))
                    response = b"\n".join((header, base64.b64encode(raw), footer, b""))
                case ["-Y", "verify", "-f", signers, "-I", identity, "-n", namespace, "-s", signature]:
                    enrolled, *identity_key = Path(signers).read_bytes().split()
                    if identity_key[0].startswith(b'namespaces='):
                        permitted = identity_key.pop(0)
                    else:
                        permitted = None
                    if enrolled != identity.encode() or (permitted is not None
                            and permitted != f'namespaces="{namespace}"'.encode()):
                        raise subprocess.CalledProcessError(1, argv)
                    public_key = serialization.load_ssh_public_key(b" ".join(identity_key[:2]))
                    start, raw, end = Path(signature).read_bytes().splitlines()
                    assert start == header and end == footer
                    try:
                        public_key.verify(base64.b64decode(raw, validate=True), signable(namespace, kwargs["input"]))
                    except InvalidSignature as error:
                        raise subprocess.CalledProcessError(1, argv) from error
                case _:
                    pytest.fail(f"unexpected ssh-keygen call: {argv[1:3]}")
            return subprocess.CompletedProcess(argv, 0, response, b"")

        monkeypatch.setattr(subprocess, "run", simulate)

    return use


def port(tokens):
    def serve(args, read, write):
        tokens.append((args, read.read()))
        write.write(b"fixture reply")
    return SimpleNamespace(serve=serve)


@pytest.mark.parametrize(("command", "module", "mode"), [
    (ingress.STAGE, ingress.ISSUER_MODULE, "ingress"),
    (ingress.VERIFY, ingress.ISSUER_MODULE, "ingress"),
    (ingress.OWNER, ingress.ISSUER_MODULE, "owner-session-ingress"),
    (ingress.WORKER, ingress.OPERATOR_MODULE, "worker-ingress"),
])
def test_exact_routes_reuse_existing_handlers(command, module, mode):
    calls = []
    output = BytesIO()

    def load(name):
        assert calls == ["authorized"] and name == module
        return port(calls)

    ingress.serve(command, BytesIO(b"request"), output, authorize_route=lambda: calls.append("authorized"),
                  load_module=load)
    assert calls == ["authorized", ([mode], b"request")]
    assert output.getvalue() == b"fixture reply"


@pytest.mark.parametrize("command", [
    "", COMMAND, "facts", "update", "watch",
    "dailycheck-reviewed-source-publish-v1", "dailycheck-reviewed-source-facts-v1",
    "dailycheck-reviewed-source-receipt-v1", ingress.STAGE + " ", ingress.WORKER + "\n",
    ingress.OWNER + "; watch", "sudo -n /usr/local/sbin/lightweight_release_source-operator facts",
])
def test_shell_and_dispatch_decline_every_other_command(command):
    result = subprocess.run(
        ["/bin/sh", str(ROOT / ingress.INGRESS_SOURCE)], env={"SSH_ORIGINAL_COMMAND": command},
        capture_output=True, timeout=4,
    )
    assert (result.returncode, result.stdout) == (77, b"")
    with pytest.raises(ValueError, match="unrecognized Worker"):
        ingress.serve(command, BytesIO(), BytesIO(), authorize_route=lambda: pytest.fail("must not authorize"))


def test_force_command_accepts_no_arguments():
    result = subprocess.run(
        ["/bin/sh", str(ROOT / ingress.INGRESS_SOURCE), "stage"], env={"SSH_ORIGINAL_COMMAND": ingress.STAGE},
        capture_output=True, timeout=4,
    )
    assert result.returncode == 64 and not result.stdout


def test_signed_route_blocks_before_any_handler_if_not_committed_or_signing_disabled(monkeypatch):
    from scripts.prod_agent import lightweight_release_bridge as bridge

    evidence = {"phase": "prepared", "new_sha256": "a" * 64, "bridge_sha256": "b" * 64}
    monkeypatch.setattr(ingress, "receipt", lambda: evidence)
    with pytest.raises(ValueError, match="has not committed"):
        ingress.serve(ingress.STAGE, BytesIO(), BytesIO(), load_module=lambda _: pytest.fail("handler reached"))
    evidence["phase"] = "committed"
    monkeypatch.setattr(ingress, "entry_file", lambda **_: None)
    monkeypatch.setattr(ingress, "checked_file", lambda *args, **kwargs: None)
    monkeypatch.setattr(bridge, "relay_profile", lambda: {"require_worker_signature": False})
    with pytest.raises(ValueError, match="Worker proof must be enabled"):
        ingress.serve(ingress.OWNER, BytesIO(), BytesIO(), load_module=lambda _: pytest.fail("handler reached"))


def test_installed_signers_cannot_change_or_be_optional(monkeypatch):
    monkeypatch.setattr(cutover, "checked_file", lambda *args, **kwargs: SimpleNamespace(
        stat=lambda: SimpleNamespace(st_mode=0o600),
    ))
    original = {"worker_signers": "/fixture/original.pub"}
    enabled = {"require_worker_signature": True}
    cutover.validate_signing(original, enabled, original, "a" * 64)
    with pytest.raises(ValueError, match="entire Worker signature"):
        cutover.validate_signing(original, {}, original, "a" * 64)
    with pytest.raises(ValueError, match="entire Worker signature"):
        cutover.validate_signing(original, enabled, {"worker_signers": "/fixture/other.pub"}, "a" * 64)


@pytest.fixture
def transaction(tmp_path):
    root = tmp_path.resolve()
    entry, journal, escrow = (root / name for name in ("force-command", "phase.json", "original"))
    entry.write_bytes(OLD)
    entry.chmod(0o555)
    plan = {"old_entry_sha256": sha256(OLD), "new_entry_sha256": sha256(NEW),
            "profiles": {"bridge": "a" * 64, "worker_signers": "b" * 64}}
    return cutover.Cutover(plan, "f" * 64, NEW, entry=entry, journal=journal, escrow=escrow, anchor=root)


@pytest.mark.parametrize(("when", "which"), [("before", "old"), ("after", "new")])
def test_atomic_cutover_recovers_both_interruption_boundaries(transaction, monkeypatch, when, which):
    def observe():
        return transaction.inspection({"generation": 17, "state_sha256": "a" * 64})

    original = transaction.entry.stat()
    initial = observe()
    assert initial["entry"]["entry"] == "old" and not transaction.journal.exists()
    approved = initial["inspection_sha256"]
    operation = cutover._atomic_blob

    def interrupted(path, *args, **kwargs):
        if path == transaction.entry and when == "before":
            raise InterruptedError("before replace")
        operation(path, *args, **kwargs)
        if path == transaction.entry and when == "after":
            raise InterruptedError("after replace")

    monkeypatch.setattr(cutover, "_atomic_blob", interrupted)
    with pytest.raises(InterruptedError):
        transaction.apply(approved, observe)
    current = transaction.facts()
    assert current["entry"] == which and current["phase"] == "prepared"
    assert transaction.escrow.read_bytes() == OLD
    assert ingress.receipt(transaction.journal, anchor=transaction.anchor)["phase"] == "prepared"
    if when == "after":
        inode = transaction.entry.stat().st_ino
    monkeypatch.setattr(cutover, "_atomic_blob", operation)
    ready = transaction.apply(approved, observe, resume=True)
    assert transaction.entry.read_bytes() == NEW and ready["entry"] == "new" and ready["phase"] == "committed"
    assert ready["owner"] == [original.st_uid, original.st_gid] and ready["mode"] == "0555"
    if when == "after":
        assert transaction.entry.stat().st_ino == inode
    assert transaction.apply(approved, observe, resume=True) == ready


def test_stale_approval_wrong_pin_foreign_new_and_mode_deny(transaction):
    before = transaction.inspection({"generation": 17})
    with pytest.raises(ValueError, match="boundary changed"):
        transaction.apply(before["inspection_sha256"], lambda: transaction.inspection({"generation": 18}))
    assert transaction.entry.read_bytes() == OLD and not transaction.escrow.exists()
    transaction.entry.chmod(0o755)
    with pytest.raises(ValueError, match="metadata differs"):
        transaction.facts()
    transaction.entry.write_bytes(b"unreviewed")
    transaction.entry.chmod(0o555)
    with pytest.raises(ValueError, match="neither reviewed"):
        transaction.facts()
    transaction.entry.chmod(0o755)
    transaction.entry.write_bytes(NEW)
    transaction.entry.chmod(0o555)
    with pytest.raises(ValueError, match="no durable"):
        transaction.facts()


def test_old_static_target_must_already_be_retired(tmp_path, monkeypatch):
    old = {
        "attempt": "1" * 32, "pr": 2, "generation": 3, "head": "4" * 40, "base": "5" * 40,
        "tree": "6" * 40, "ref": "refs/heads/fixture", "source": "7" * 64, "pr_id": 8, "pr_node": "fixture",
    }
    state = {"lock": None, "native_queue": None, "generation": 3,
             "worker_relay": {"phase": "settled", "target": old, "fixture": False},
             "deployed": {"generation": 3, "sha": old["head"], "outcome_id": old["attempt"], "pr": old["pr"]}}
    monkeypatch.setattr(cutover.relay_publication, "projection", lambda *a: {"state": "linked", "comment_id": 45})
    assert cutover.prove_retired_state(tmp_path, state, old, old["head"])["generation"] == 3
    for variant in (
        {**state, "generation": 2},
        {**state, "lock": {"attempt_id": "foreign"}},
        {**state, "worker_relay": {**state["worker_relay"], "phase": "settlement_pending"}},
    ):
        with pytest.raises(ValueError, match="legacy release is not retired"):
            cutover.prove_retired_state(tmp_path, variant, old, old["head"])
    (tmp_path / ds.NATIVE_GUARD_FILENAME).symlink_to(Path("absent"))
    with pytest.raises(ValueError, match="legacy release is not retired"):
        cutover.prove_retired_state(tmp_path, state, old, old["head"])


def test_pending_claim_or_control_socket_blocks_retirement(tmp_path, monkeypatch):
    from scripts.prod_agent import lightweight_release_engine as engine

    callback = tmp_path / "callbacks"
    callback.mkdir()
    marker = callback / "fixture.admin.sock"
    marker.touch()
    with pytest.raises(ValueError, match="session exists"):
        cutover.prove_quiescent(tmp_path, callback)
    marker.unlink()
    db = tmp_path / cutover.CLAIMS
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE lightweight_release_claim(start_intent_at, confirmed_failure)")
        connection.execute("INSERT INTO lightweight_release_claim VALUES(NULL, NULL)")
    monkeypatch.setattr(engine, "LightweightReleaseEngine", lambda: SimpleNamespace(
        state_dir=tmp_path, _claims=lambda **kwargs: sqlite3.connect(db.as_uri() + "?mode=ro", uri=True),
        _claim_table=lambda connection: True, _pending_delivery=lambda connection: None,
    ))
    with pytest.raises(ValueError, match="claim or delivery"):
        cutover.prove_quiescent(tmp_path, callback)


@pytest.mark.skipif(os.geteuid() != 0, reason="original lock implementation verifies Linux root-owned descriptors")
def test_cutover_holds_original_locks_and_read_only_does_not_create_engine_lock(tmp_path, monkeypatch):
    from scripts.prod_agent import relay_v13_linux as linux

    locks = {name: tmp_path / name for name in ("attempt", "global", "writers")}
    for path in locks.values():
        path.touch(mode=0o600)
    ids = {name: linux.inode(path) for name, path in locks.items()}
    monkeypatch.setattr(linux, "paths", lambda *args: locks)
    legacy = {"pr105_transition": {}}
    fixed = {"v13_transition": {"locks": ids}}
    with cutover.original_locks(tmp_path, fixed, legacy):
        for path in locks.values():
            with path.open("rb") as competitor, pytest.raises(BlockingIOError):
                fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not (tmp_path / cutover.ENGINE_LOCK).exists()
    with cutover.original_locks(tmp_path, fixed, legacy, bootstrap=True):
        eng = tmp_path / cutover.ENGINE_LOCK
        assert eng.exists()
        with eng.open("rb") as competitor, pytest.raises(BlockingIOError):
            fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("missing", [
    "scripts/prod_agent/lightweight_release_cutover_ingress.py",
    "scripts/prod_agent/lightweight_release_source_operator.py",
    ingress.INGRESS_SOURCE,
])
def test_missing_worker_dependency_blocks_the_reviewed_package(tmp_path, missing):
    relay_git.git(tmp_path, "init", "--template=")
    files = dependency_files()
    files.pop(missing)
    head = commit(tmp_path, files)
    with pytest.raises(ValueError, match="reviewed authority dependency missing:") as error:
        cutover.reviewed_package(tmp_path, head, commit_tree(tmp_path, head))
    assert missing in str(error.value)


def test_cutover_accepts_exactly_the_first_install_authority(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    relay_git.git(repo, "init", "--template=")
    head = commit(repo, dependency_files())
    tree = commit_tree(repo, head)
    initial = authority_closure(repo, head, tree)
    installed = handover.Installation(initial, b"synthetic", tmp_path / "authority",
                                      tmp_path / "profile", tmp_path / "release", anchor=tmp_path)
    package, worker, launcher = cutover.reviewed_package(repo, head, tree)
    assert installed.tree == package
    assert worker == installed.tree[ingress.INGRESS_SOURCE][1] == NEW
    assert installed.launcher_data == (0o555, launcher)


def test_existing_worker_lookup_uses_ed25519_and_only_reads_reviewed_registry(tmp_path, ssh_keygen):
    ssh_keygen()
    key = tmp_path / "fixture"
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    signers = tmp_path / "fixture-signers"
    signers.write_text(f'{SIGNER} namespaces="{COMMAND}" ' + Path(str(key) + ".pub").read_text())
    body = {"op": ingress.WORKER, "nonce": "a" * 32,
            "key": {"approval_ref": "fixture", "head": "b" * 40}}
    calls = []
    registry = SimpleNamespace(read=lambda reference: calls.append(reference) or {"fixture": True})

    def check(packet):
        verify(dict(packet), signers, tmp_path)

    value = operator.worker_lookup({**body, "signature": sign(body, key)}, registry, check)
    assert value == {"nonce": body["nonce"], "grant": {"fixture": True}} and calls == [body["key"]]
    with pytest.raises(subprocess.CalledProcessError):
        operator.worker_lookup({**body, "nonce": "c" * 32, "signature": sign(body, key)}, registry, check)
    signers.write_text(f'{SIGNER} namespaces="different-test-scope" ' + key.with_suffix(".pub").read_text())
    with pytest.raises(subprocess.CalledProcessError):
        operator.worker_lookup({**body, "signature": sign(body, key)}, registry, check)
    assert calls == [body["key"]]


def test_cutover_policy_pin_is_for_canonical_reviewed_input(tmp_path, monkeypatch):
    plan = {
        "version": 1, "authority_commit": "a" * 40, "authority_tree": "b" * 40,
        "old_entry_sha256": sha256(OLD), "new_entry_sha256": sha256(NEW),
        "legacy_relay_sha256": "c" * 64, "authority_files": {"scripts/fixture.py": "d" * 64},
        "profiles": dict.fromkeys(cutover.PROFILE_PINS, "e" * 64),
        "executables": dict.fromkeys(cutover.EXECUTABLES, "f" * 64),
    }
    file = tmp_path / "review.json"
    file.write_bytes(canonical(plan))
    monkeypatch.setattr(cutover, "read_protected", lambda path, owner: path.read_bytes())
    approved = sha256(file.read_bytes())
    assert cutover.load_plan(file, approved) == plan
    file.write_bytes(file.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="independently approved"):
        cutover.load_plan(file, approved)
