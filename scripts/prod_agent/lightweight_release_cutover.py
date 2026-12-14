"""Inspect and atomically adopt the existing zero-argument Worker ForceCommand."""
from __future__ import annotations

import argparse
import fcntl
import os
import pwd
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from scripts.blue_green import deploy_state as ds
from scripts.hosting import strict_json_loads
from scripts.prod_agent import relay_publication
from scripts.prod_agent.lightweight_release_cutover_ingress import (
    ENTRY,
    INGRESS_SOURCE,
    OLD_COPY,
    RECEIPT,
    entry_file,
    receipt,
)
from scripts.prod_agent.lightweight_release_handover import (
    _publish_new,
    _verify_fixed_ports,
    payload_pins,
)
from scripts.prod_agent.lightweight_release_handover_baseline import sha256
from scripts.prod_agent.lightweight_release_handover_dependencies import (
    LAUNCHER_AUTHORITY,
    LAUNCHER_PYTHON,
    LAUNCHER_SOURCE,
    authority_closure,
    executable_evidence,
)
from scripts.prod_agent.native_ports import protected_path, read_protected
from scripts.prod_agent.relay_protocol import (
    LIGHTWEIGHT_STATE_PATH,
    STATE_PATH,
    SYSTEM_ENV,
    canonical,
    checked_file,
    digest,
    hex_id,
    lock_file,
    require,
    save_file,
    sync_dir,
    target,
)

EXECUTABLES = {"/bin/sh", "/usr/bin/env", "/usr/bin/python3", "/usr/bin/ssh-keygen"}
PROFILE_PINS = {"legacy", "fixed", "bridge", "issuer", "source", "operator", "worker_signers"}
SOURCE_LAUNCHER = "deploy/scripts/lightweight_release_source-vps"
REVIEW_LAUNCHER = "deploy/scripts/lightweight_release_source-reviewed-vps"
ENGINE_LOCK = ".lightweight-release-engine.lock"
CLAIMS = "lightweight-release-claims.sqlite3"


def load_plan(path, approved):
    raw = read_protected(path, 0)
    require(hex_id(approved, 64) and sha256(raw) == approved, "independently approved cutover plan required")
    value = strict_json_loads(raw)
    require(type(value) is dict and set(value) == {
        "version", "authority_commit", "authority_tree", "old_entry_sha256", "new_entry_sha256",
        "authority_files", "profiles", "executables", "legacy_relay_sha256",
    } and type(value["version"]) is int and value["version"] == 1
        and all(hex_id(value[key], 40) for key in ("authority_commit", "authority_tree"))
        and all(hex_id(value[key], 64) for key in ("old_entry_sha256", "new_entry_sha256", "legacy_relay_sha256"))
        and value["old_entry_sha256"] != value["new_entry_sha256"]
        and type(value["authority_files"]) is dict
        and all(type(value[key]) is dict and set(value[key]) == fields
                for key, fields in (("profiles", PROFILE_PINS), ("executables", EXECUTABLES)))
        and all(hex_id(pin, 64) for key in ("authority_files", "profiles", "executables")
                for pin in value[key].values()), "invalid cutover plan")
    return value


def reviewed_package(repo, commit, tree):
    """Use exactly the installed first-release authority tree and the two entry blobs."""
    payload = authority_closure(repo, commit, tree)
    _, launcher = payload.pop(LAUNCHER_SOURCE)
    return payload, payload[INGRESS_SOURCE][1], launcher


def prove_installed_package(authority, package, expected):
    require({name: sha256(raw) for name, (_, raw) in package.items()} == expected,
            "approved Worker dependency manifest differs from Git")
    root = protected_path(authority, 0)
    directories = {parent for name in package for parent in Path(name).parents if parent != Path(".")}
    require({file.relative_to(root) for file in root.rglob("*")} == directories | {Path(name) for name in package},
            "installed Worker authority has a missing or extra dependency")
    for name in directories:
        require(protected_path(root / name, 0).is_dir(), "Worker authority directory differs")
    for name, (mode, raw) in package.items():
        file = checked_file(root / name, private=False, pin=sha256(raw))
        require(stat.S_IMODE(file.stat().st_mode) == mode, "Worker dependency mode differs: " + name)


def _profile(path, pin):
    value = strict_json_loads(read_protected(checked_file(path, pin=pin), 0))
    require(type(value) is dict, "protected VPS configuration is not an object")
    return value


def _reviewed_port(spec, expected):
    require(type(spec) is dict and set(spec) == {"path", "sha256"} and spec["sha256"] == expected,
            "issuer or read-only registry port pin differs from Git")
    require(checked_file(spec["path"], private=False, pin=expected).stat().st_mode & 0o111,
            "reviewed registry port is not executable")


def validate_signing(legacy, bridge_profile, operator, pin):
    path = Path(operator["worker_signers"])
    require(bridge_profile.get("require_worker_signature") is True
            and path == Path(legacy["worker_signers"]), "entire Worker signature path must be enabled")
    file = checked_file(path, pin=pin)
    require(stat.S_IMODE(file.stat().st_mode) == 0o600, "existing Worker signers mode differs")


def protected_site(pins, payload, launcher, legacy_relay_pin):
    from scripts.prod_agent import lightweight_release_bridge as bridge
    from scripts.prod_agent import lightweight_release_issuer as issuer
    from scripts.prod_agent import lightweight_release_source as source
    from scripts.prod_agent import lightweight_release_source_admin as admin
    from scripts.prod_agent import lightweight_release_source_operator as operator_source

    old = _profile(STATE_PATH, pins["legacy"])
    fixed = _profile(LIGHTWEIGHT_STATE_PATH, pins["fixed"])
    checked_file(Path(old["authority"]) / "scripts/prod_agent/relay_vps.py", private=False, pin=legacy_relay_pin)
    transport = _profile(bridge.PROXY_PROFILE, pins["bridge"])
    operator = _profile(admin.INTAKE, pins["operator"])
    admission = _profile(issuer.VPS_PROFILE, pins["issuer"])
    records = _profile(source.VPS_PROFILE, pins["source"])
    require(fixed["authority"] == str(LAUNCHER_AUTHORITY) and old["state"] == fixed["state"]
            and old["source_db_identity"] == fixed["source_db_identity"]
            and transport == bridge.relay_profile() and operator == admin.intake_policy()
            and transport["admission_dir"] == admission["admission_dir"]
            and pwd.getpwnam(records["administrator"]).pw_uid == 0, "legacy and signed fixed control domains differ")
    validate_signing(old, transport, operator, pins["worker_signers"])
    files = payload_pins(payload)
    _verify_fixed_ports(fixed, files)
    binding_port = admin.installed_binding_port()
    _reviewed_port(operator["binding_source"], binding_port.pin)
    _reviewed_port(admission["source"], files[SOURCE_LAUNCHER])
    require(Path(records["review"]["path"]) == operator_source.REVIEW_PROGRAM,
            "fixed operator registry review path differs")
    _reviewed_port(records["review"], files[REVIEW_LAUNCHER])
    require(transport["evidence_program_sha256"] == sha256(launcher)
            and checked_file(bridge.FIXED_RELEASE, private=False, pin=sha256(launcher)).stat().st_mode & 0o111,
            "fixed release evidence launcher differs")
    for directory in (transport["callback_dir"], admission["admission_dir"], records["records"], operator["receipts"]):
        require(protected_path(Path(directory), 0, private=True).is_dir(), "protected Worker path is not a directory")
    return old, fixed, Path(transport["callback_dir"])


def verify_runtime(pins):
    require(all(executable_evidence(path)["sha256"] == pin for path, pin in pins.items()),
            "Worker system executable differs from the approved pin")
    code = """
import importlib.util
import sys
root = sys.argv[1]
name = 'scripts.prod_agent.lightweight_release_cutover_ingress'
sys.path.insert(0, root)
spec = importlib.util.find_spec(name)
if spec is None or spec.origin != root + '/' + name.replace('.', '/') + '.py':
    raise ValueError('cutover ingress is outside the reviewed authority')
from scripts.prod_agent.lightweight_release_cutover_ingress import verify_contracts
verify_contracts()
"""
    subprocess.run(
        [str(LAUNCHER_PYTHON), "-I", "-B", "-c", code, str(LAUNCHER_AUTHORITY)], env=SYSTEM_ENV,
        cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=30, check=True,
    )


@contextmanager
def original_locks(directory, fixed, original, *, bootstrap=False):
    from scripts.prod_agent import relay_v13_linux as linux

    settings = fixed["v13_transition"]
    path = linux.paths(directory, settings)
    require(path == linux.paths(directory, original["pr105_transition"]),
            "legacy and fixed deployment locks differ")
    engine_path = directory / ENGINE_LOCK
    with ExitStack() as locks:
        engine_fd = None
        if os.path.lexists(engine_path):
            engine_fd = locks.enter_context(linux.existing_lock(engine_path, fcntl.LOCK_EX))
        elif bootstrap:
            engine = locks.enter_context(lock_file(directory, ENGINE_LOCK))
            engine_fd = engine.fileno()
            fcntl.flock(engine_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            linux.check_lock(engine_path, engine_fd, None)
            sync_dir(directory)
        descriptors = {
            name: locks.enter_context(linux.existing_lock(path[name], mode, settings["locks"][name]))
            for name, mode in (("attempt", fcntl.LOCK_EX), ("global", fcntl.LOCK_EX),
                               ("writers", fcntl.LOCK_SH))
        }

        def verify_locks():
            if engine_fd is None:
                require(not os.path.lexists(engine_path), "fixed release engine appeared during inspection")
            else:
                linux.check_lock(engine_path, engine_fd, None)
            for name, fd in descriptors.items():
                linux.check_lock(path[name], fd, settings["locks"][name])
            return settings["locks"]

        yield verify_locks


def prove_retired_state(directory, state, legacy_target, baseline):
    previous = target(legacy_target)
    row = state.get("worker_relay") or {}
    deployed = state.get("deployed") or {}
    require(state["lock"] is None and state.get("native_queue") is None
            and not ds.native_blocked(directory, state)
            and not os.path.lexists(directory / ds.NATIVE_GUARD_FILENAME)
            and row.get("target") == previous and row.get("phase") == "settled" and row.get("fixture") is False
            and state["generation"] == previous["generation"] == deployed.get("generation")
            and previous["head"] == deployed.get("sha") == baseline
            and previous["attempt"] == deployed.get("outcome_id")
            and previous["pr"] == deployed.get("pr"), "legacy release is not retired at its exact settled generation")
    linked = relay_publication.projection(state, previous, row)
    require(linked["state"] == "linked" and type(linked["comment_id"]) is int and linked["comment_id"] > 0,
            "original release publication is not linked")
    return {"state_sha256": digest(state), "generation": state["generation"], "baseline": baseline}


def prove_quiescent(directory, callback):
    from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine

    require(not any(path.name.endswith(".sock") for path in callback.iterdir()),
            "Worker callback or live operator session exists")
    if os.path.lexists(directory / CLAIMS):
        engine = LightweightReleaseEngine()
        require(engine.state_dir == directory, "fixed release claim directory differs")
        with closing(engine._claims(read_only=True)) as connection:
            if engine._claim_table(connection):
                require(connection.execute(
                    "SELECT 1 FROM lightweight_release_claim WHERE start_intent_at IS NULL "
                    "AND confirmed_failure IS NULL LIMIT 1"
                ).fetchone() is None and engine._pending_delivery(connection) is None,
                    "fixed release claim or delivery remains in flight")


def _attributes(path):
    if not hasattr(os, "listxattr"):
        return {}
    return {name: os.getxattr(path, name) for name in os.listxattr(path)}


def _atomic_blob(path, raw, *, mode, attributes=None, expected=None):
    """Publish a private escrow or atomically replace an already pinned entry."""
    with tempfile.TemporaryDirectory(prefix=".worker-ingress-", dir=path.parent) as tmp:
        source = Path(tmp) / "file"
        with source.open("xb") as file:
            file.write(raw)
            file.flush()
            os.fchmod(file.fileno(), mode)
            if attributes is not None:
                for attr in _attributes(source).keys() - attributes.keys():
                    os.removexattr(source, attr)
                for attr, value in attributes.items():
                    os.setxattr(source, attr, value)
                require(_attributes(source) == attributes, "Worker ForceCommand attributes differ after staging")
            metadata = os.fstat(file.fileno())
            require((metadata.st_uid, metadata.st_gid, stat.S_IMODE(metadata.st_mode))
                    == (os.geteuid(), os.getegid(), mode), "staged Worker ownership or mode differs")
            os.fsync(file.fileno())
        if expected is None:
            _publish_new(source, path)
        else:
            expected()
            os.replace(source, path)
            sync_dir(path.parent)


class Cutover:
    def __init__(self, plan, pin, new, *, entry=ENTRY, journal=RECEIPT, escrow=OLD_COPY, anchor=None):
        self.plan, self.pin, self.new = plan, pin, new
        self.entry, self.journal, self.escrow, self.anchor = entry, journal, escrow, anchor
        require(sha256(new) == plan["new_entry_sha256"], "replacement Worker ingress differs from Git")
        for parent in {path.parent for path in (entry, journal, escrow)}:
            protected_path(parent, os.geteuid(), anchor=anchor)

    def _original(self, *, installed=False):
        pin = self.plan["old_entry_sha256"]
        if not installed:
            file = checked_file(self.escrow, anchor=self.anchor, pin=pin)
            require(stat.S_IMODE(file.stat().st_mode) == 0o600, "original Worker escrow mode differs")
            return file.read_bytes()
        return entry_file(self.entry, anchor=self.anchor, pin=pin).read_bytes()

    def facts(self):
        current = entry_file(self.entry, anchor=self.anchor)
        info = current.stat()
        pin = sha256(current.read_bytes())
        old, new = self.plan["old_entry_sha256"], self.plan["new_entry_sha256"]
        require(pin in {old, new}, "Worker ForceCommand is neither reviewed entry")
        observed = None
        if os.path.lexists(self.journal):
            observed = receipt(self.journal, anchor=self.anchor)
            require(all(observed[key] == value for key, value in self._identity().items()),
                    "Worker cutover receipt belongs to another approved plan")
            self._original()
        require(pin != new or observed is not None, "new Worker entry has no durable cutover record")
        require(observed is None or observed["phase"] != "committed" or pin == new,
                "committed Worker ingress was replaced")
        return {
            "entry": "old" if pin == old else "new", "sha256": pin,
            "owner": [info.st_uid, info.st_gid], "mode": "0555",
            "attributes_sha256": digest({name: sha256(value) for name, value in _attributes(current).items()}),
            "phase": "unprepared" if observed is None else observed["phase"],
        }

    def _identity(self):
        return {
            "version": 1, "plan_sha256": self.pin,
            "old_sha256": self.plan["old_entry_sha256"], "new_sha256": self.plan["new_entry_sha256"],
            "bridge_sha256": self.plan["profiles"]["bridge"],
            "signers_sha256": self.plan["profiles"]["worker_signers"],
        }

    def inspection(self, service):
        current = self.facts()
        stable = {key: current[key] for key in ("owner", "mode", "attributes_sha256")}
        return {"inspection_sha256": digest({
            "plan": self.pin, "original_entry": self.plan["old_entry_sha256"],
            "metadata": stable, "service": service,
        }), "entry": current, "service": service}

    def approve(self, inspected, *, resume):
        entry = self.facts()
        if os.path.lexists(self.journal):
            saved = receipt(self.journal, anchor=self.anchor)
            require(resume and saved["inspection_sha256"] == inspected,
                    "use recovery with the original Worker inspection")
        else:
            require(not resume and entry["entry"] == "old", "no staged Worker cutover to recover")
        return entry

    def apply(self, inspected, observe, *, resume=False):
        require(hex_id(inspected, 64), "approved Worker inspection digest required")
        entry = self.approve(inspected, resume=resume)
        require(observe()["inspection_sha256"] == inspected, "inspected Worker boundary changed")
        if entry["phase"] == "committed":
            return entry
        material = {**self._identity(), "inspection_sha256": inspected, "phase": "prepared"}
        if entry["phase"] == "unprepared":
            if os.path.lexists(self.escrow):
                require(self._original() == self._original(installed=True), "original entry escrow differs")
            else:
                _atomic_blob(self.escrow, self._original(installed=True), mode=0o600)
            save_file(self.journal, material)
        if entry["entry"] == "old":
            attrs = _attributes(self.entry)

            def still_original():
                require(observe()["inspection_sha256"] == inspected, "inspected Worker boundary changed")
                entry_file(self.entry, anchor=self.anchor, pin=self.plan["old_entry_sha256"])
                require(_attributes(self.entry) == attrs, "original Worker entry attributes changed")

            _atomic_blob(self.entry, self.new, mode=0o555, attributes=attrs, expected=still_original)
        require(observe()["inspection_sha256"] == inspected and self.facts()["entry"] == "new",
                "new Worker entry readback differs")
        sync_dir(self.entry.parent)
        save_file(self.journal, {**material, "phase": "committed"})
        return self.facts()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("inspect", "apply", "recover", "readback"))
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--inspection-sha256")
    args = parser.parse_args()
    writable = args.operation in {"apply", "recover"}
    require(sys.platform == "linux" and os.geteuid() == 0 and os.getegid() == 0
            and sys.flags.isolated and sys.dont_write_bytecode, "protected Linux cutover entry required")
    require(args.inspection_sha256 is None if not writable else hex_id(args.inspection_sha256, 64),
            "only an approved mutation accepts an inspection digest")
    plan = load_plan(args.plan, args.plan_sha256)
    repo = protected_path(args.repo, 0, private=True)
    payload, new, release = reviewed_package(repo, plan["authority_commit"], plan["authority_tree"])
    prove_installed_package(LAUNCHER_AUTHORITY, payload, plan["authority_files"])
    verify_runtime(plan["executables"])
    subprocess.run(["/bin/sh", "-n"], input=new, env=SYSTEM_ENV, cwd="/", check=True)
    old, fixed, callback = protected_site(
        plan["profiles"], payload, release, plan["legacy_relay_sha256"],
    )
    directory = protected_path(Path(fixed["state"]), 0, private=True)
    cutover = Cutover(plan, args.plan_sha256, new)
    baseline = fixed["v13_transition"]["baseline"]

    def observation(verify_locks):
        locks = verify_locks()
        require(protected_site(plan["profiles"], payload, release, plan["legacy_relay_sha256"])
                == (old, fixed, callback),
                "protected site changed during cutover")
        state = ds.load_state(directory, strict=True)
        settled = prove_retired_state(directory, state, old["target"], baseline)
        prove_quiescent(directory, callback)
        require(verify_locks() == locks, "Worker lock identities changed")
        return cutover.inspection({**settled, "locks": locks})

    with original_locks(directory, fixed, old) as locks:
        result = observation(locks)
        if writable:
            require(result["inspection_sha256"] == args.inspection_sha256, "approved Worker boundary differs")
            cutover.approve(args.inspection_sha256, resume=args.operation == "recover")
    if writable:
        with original_locks(directory, fixed, old, bootstrap=True) as locks:
            cutover.apply(args.inspection_sha256, lambda: observation(locks), resume=args.operation == "recover")
            result = observation(locks)
    if args.operation == "readback":
        require(result["entry"]["entry"] == "new" and result["entry"]["phase"] == "committed"
                and receipt()["inspection_sha256"] == result["inspection_sha256"],
                "Worker cutover does not match the committed inspection")
    print(canonical(result).decode())


if __name__ == "__main__":
    main()
