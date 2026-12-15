"""Replace an idle VPS authority with an independently approved exact Git package."""
from __future__ import annotations

import argparse
import ctypes
import fcntl
import os
import sys
from contextlib import ExitStack, closing
from pathlib import Path

from scripts.blue_green import deploy_state as ds
from scripts.check_routing_web_rollback import active_holds
from scripts.hosting import strict_json_loads
from scripts.prod_agent import lightweight_release_bridge as bridge
from scripts.prod_agent import relay_v13_linux as linux
from scripts.prod_agent.lightweight_release_cutover import ENGINE_LOCK, prove_quiescent
from scripts.prod_agent.lightweight_release_cutover_ingress import (
    ENTRY,
    RECEIPT,
    entry_file,
    receipt,
)
from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine
from scripts.prod_agent.lightweight_release_handover import (
    FIXED_AUTHORITY,
    FIXED_LAUNCHER,
    FIXED_PROFILE,
    Installation,
    _approved_file,
    _verify_fixed_ports,
    authority_payload,
    load_install_manifest,
    payload_pins,
)
from scripts.prod_agent.lightweight_release_handover_baseline import sha256
from scripts.prod_agent.lightweight_release_handover_dependencies import (
    OWNER_LAUNCHERS,
    VPS_LAUNCHERS,
    authority_closure,
    runtime_evidence,
)
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_pipeline import database_identity
from scripts.prod_agent.relay_protocol import canonical, digest, hex_id, positive, require, sync_dir

AT_FDCWD = -100
RENAME_EXCHANGE = 2


def exchange(first, second):
    require(first.parent == second.parent, "authority exchange needs one protected parent")
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(AT_FDCWD, os.fsencode(first), AT_FDCWD, os.fsencode(second), RENAME_EXCHANGE) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), first)


def verify_packages(old, new):
    for name in {*VPS_LAUNCHERS, *OWNER_LAUNCHERS}:
        require(old[name] == new[name], "upgrade changes an installed or owner launcher: " + name)
    require(old != new, "upgrade has no different authority package")


def install_upgrade(current, escrow, retained, installed, verify_boundary, verify_runtime):
    """Commit one atomic exchange, or leave the verified original package in place."""
    current.readback()
    if not os.path.lexists(escrow.authority):
        escrow._publish_tree()
    escrow.readback()
    verify_runtime(escrow.authority)
    current.readback()
    escrow.readback()
    before = verify_boundary()
    exchange(current.authority, escrow.authority)
    try:
        sync_dir(current.authority.parent)
        installed.readback()
        retained.readback()
        verify_runtime(installed.authority)
        require(verify_boundary() == before, "release boundary changed during authority upgrade")
    except Exception:
        retained.readback()
        exchange(current.authority, escrow.authority)
        sync_dir(current.authority.parent)
        current.readback()
        escrow.readback()
        raise


def run_operation(operation, current, escrow, retained, installed, boundary, verify_runtime,
                  *, inspection_sha256=None):
    evidence = boundary()
    if operation == "apply":
        require(digest(evidence) == inspection_sha256, "approved upgrade inspection differs")

        def approved_boundary():
            observed = boundary()
            require(observed == evidence, "release boundary changed during authority upgrade")
            return observed

        install_upgrade(current, escrow, retained, installed, approved_boundary, verify_runtime)
        return evidence

    if operation == "readback":
        installed.readback()
        retained.readback()
        verify_runtime(installed.authority)
    else:
        current.readback()
        if os.path.lexists(escrow.authority):
            escrow.readback()
    require(boundary() == evidence, "release boundary changed during authority readback")
    return evidence


def _require_idle_workers():
    root = os.fsencode(FIXED_AUTHORITY)
    entry = os.fsencode(ENTRY)
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            argv = (proc / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        # An invocation can be waiting for the first frame before taking the
        # engine lock. A v13 writer bootstrap can run on a service restart.
        require(entry not in argv and not any(root in arg and b"scripts.prod_agent." in arg for arg in argv)
                and not (root in argv and any(b"launch_v13_writer" in arg for arg in argv)),
                "a fixed Worker, authority program or writer bootstrap is still active")


def _idle_state(directory):
    state = ds.load_state(directory, strict=True)
    row = state.get("worker_relay") or {}
    require(state["lock"] is None and state.get("native_queue") is None
            and not ds.native_blocked(directory, state)
            and not os.path.lexists(directory / ds.NATIVE_GUARD_FILENAME)
            and row.get("phase") in {"settled", "rejected", "rolled_back"} and row.get("fixture") is False,
            "release state is not at an idle terminal boundary")
    if row.get("release_data") is not None:
        engine = LightweightReleaseEngine()
        with closing(engine._claims(read_only=True)) as con:
            attempt = row["target"]["attempt"]
            prior = engine._prior_claim(con, attempt)
            require(prior is not None and prior[0]["target"] == row["target"] and positive(prior[2]),
                    "terminal attempt lacks its durable claim")
            notice = engine._read_delivery_file(engine._driver_record(attempt, "notice"))
            ack = engine._read_delivery_file(engine._driver_record(attempt, "ack"))
            engine._validate_delivery(prior[0], notice, ack)
            deployed = state["deployed"]["sha"]
            require(ack["candidate"] == row["target"]["head"]
                    and ack["evidence"].startswith(f"{row['phase']} {deployed} {row['receipt']} "),
                    "terminal ACK does not identify the current release evidence")
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("draft", "inspect", "apply", "readback"))
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--old-manifest", required=True, type=Path)
    parser.add_argument("--old-sha256", required=True)
    parser.add_argument("--new-manifest", type=Path)
    parser.add_argument("--new-sha256")
    parser.add_argument("--new-commit")
    parser.add_argument("--new-tree")
    parser.add_argument("--ingress-receipt-sha256")
    parser.add_argument("--inspection-sha256")
    args = parser.parse_args()
    require(sys.platform == "linux" and os.geteuid() == os.getegid() == 0
            and sys.flags.isolated and sys.dont_write_bytecode
            and not Path(__file__).resolve().is_relative_to(FIXED_AUTHORITY),
            "run the reviewed upgrade from a separate protected Linux tool tree")
    protected_path(Path(__file__).resolve(), 0)
    repo = protected_path(args.repo, 0, private=True)
    old = load_install_manifest(args.old_manifest, args.old_sha256)
    raw = _approved_file(FIXED_PROFILE, old["profile_sha256"])
    profile = strict_json_loads(raw)
    old_payload = authority_payload(repo, old, profile)
    if args.operation == "draft":
        require(hex_id(args.new_commit, 40) and hex_id(args.new_tree, 40),
                "draft needs an exact proposed Git commit and tree")
        candidate = authority_closure(repo, args.new_commit, args.new_tree)
        verify_packages(old_payload, candidate)
        manifest = {**old, "authority_commit": args.new_commit, "authority_tree": args.new_tree,
                    "files": payload_pins(candidate)}
        authority_payload(repo, manifest, profile)
        print(canonical({"manifest": manifest, "manifest_sha256": digest(manifest)}).decode())
        return

    require(args.new_manifest and hex_id(args.ingress_receipt_sha256, 64),
            "approved new manifest and worker ingress receipt digest required")
    new = load_install_manifest(args.new_manifest, args.new_sha256)
    require({k: v for k, v in old.items() if k not in {"authority_commit", "authority_tree", "files"}}
            == {k: v for k, v in new.items() if k not in {"authority_commit", "authority_tree", "files"}},
            "fixed profile or runtime pins change across authority upgrade")
    new_payload = authority_payload(repo, new, profile)
    verify_packages(old_payload, new_payload)

    require(profile["authority"] == str(FIXED_AUTHORITY), "fixed authority path differs")
    require(profile.get("v13_transition"), "fixed v13 profile required")
    directory = protected_path(Path(profile["state"]), 0, private=True)
    settings = profile["v13_transition"]
    paths = linux.paths(directory, settings)

    def verify_site():
        _require_idle_workers()
        evidence_raw = _approved_file(RECEIPT, args.ingress_receipt_sha256)
        evidence = receipt()
        require(evidence == strict_json_loads(evidence_raw) and evidence["phase"] == "committed",
                "worker ingress did not commit at the reviewed boundary")
        entry_file(ENTRY, pin=evidence["new_sha256"])
        require(sha256(old_payload["deploy/scripts/lightweight-release-worker-ingress"][1]) == evidence["new_sha256"],
                "approved package has a different Worker ingress")
        transport = strict_json_loads(_approved_file(bridge.PROXY_PROFILE, evidence["bridge_sha256"]))
        require(transport == bridge.relay_profile(), "protected Worker transport differs")
        _verify_fixed_ports(profile, payload_pins(new_payload))
        prove_quiescent(directory, Path(transport["callback_dir"]), old["profile_sha256"])
        return _idle_state(directory)

    def verify_runtime(path):
        require(runtime_evidence(profile, path) == new["runtime"], "approved runtime evidence differs")

    sibling = FIXED_AUTHORITY.with_name(".fixed-authority-" + args.new_sha256)
    old_current = Installation(old_payload, raw, FIXED_AUTHORITY, FIXED_PROFILE, FIXED_LAUNCHER)
    new_current = Installation(new_payload, raw, FIXED_AUTHORITY, FIXED_PROFILE, FIXED_LAUNCHER)
    old_sibling = Installation(old_payload, raw, sibling, FIXED_PROFILE, FIXED_LAUNCHER)
    new_sibling = Installation(new_payload, raw, sibling, FIXED_PROFILE, FIXED_LAUNCHER)

    with ExitStack() as stack:
        engine_fd = stack.enter_context(linux.existing_lock(directory / ENGINE_LOCK, fcntl.LOCK_EX))
        descriptors = {
            name: stack.enter_context(linux.existing_lock(paths[name], mode, settings["locks"][name]))
            for name, mode in (("attempt", fcntl.LOCK_EX), ("global", fcntl.LOCK_EX), ("writers", fcntl.LOCK_SH))
        }

        def boundary():
            linux.check_lock(directory / ENGINE_LOCK, engine_fd, None)
            for name, fd in descriptors.items():
                linux.check_lock(paths[name], fd, settings["locks"][name])
            require(_approved_file(FIXED_PROFILE, old["profile_sha256"]) == raw, "fixed profile changed")
            state = verify_site()
            writer = linux.writer_record(paths["writers"].parent)
            pipeline = profile["pipeline"]
            source = Path(pipeline["source_db"])
            master = source / "master.db"
            route, layout = linux.nginx_identity(protected_path(Path(pipeline["nginx_conf"]), 0).read_bytes())
            physical = database_identity(source, profile.get("external_warehouse_dbs"))
            require(writer["phase"] == "serving" and writer["color"] == route and layout == settings["nginx_layout"]
                    and writer["master"] == linux.inode(master)
                    and writer["database"] == physical == profile["source_db_identity"]
                    and active_holds(master) is not None, "v13 serving writer, route or database evidence differs")
            schema = linux.db_shape(master)
            admitted = state["worker_relay"].get("v13")
            require(admitted is None or admitted.get("schema") == schema and admitted.get("master") == writer["master"],
                    "v13 database differs from the durable attempt")
            return {
                "state_sha256": digest(state), "writer": writer, "locks": settings["locks"], "schema": schema,
                "old_manifest": args.old_sha256, "new_manifest": args.new_sha256,
                "ingress_receipt_sha256": args.ingress_receipt_sha256,
            }

        evidence = run_operation(
            args.operation, old_current, new_sibling, old_sibling, new_current, boundary, verify_runtime,
            inspection_sha256=args.inspection_sha256,
        )
        print(canonical({"operation": args.operation, "boundary": evidence,
                         "inspection_sha256": digest(evidence)}).decode())


if __name__ == "__main__":
    main()
