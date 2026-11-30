"""Protected, manually authorized, single-attempt backup and clone verification."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from deploy.backup import governance as gov
from deploy.backup import linux_fence as fence
from deploy.backup import snapshots as snap
from deploy.backup.entry import APPROVAL, AUTHORITY, file_sha, tool_sha
from scripts.blue_green import deploy_state as ds
from scripts.hosting import strict_json_loads
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_pipeline import database_identity
from scripts.prod_agent.relay_protocol import (
    STATE_PATH,
    SYSTEM_ENV,
    canonical,
    checked_file,
    digest,
    hex_id,
    sync_dir,
)
from warehouse_paths import resolve_warehouse_path

SQLITE = Path("/usr/bin/sqlite3")
SQLITE_VERSION = "3.45.1"
DEV_NULL = Path("/dev/null")
# Stage C's exact native custody marker, including on the pre-#55 source base.
WAREHOUSE_CUSTODY = "warehouse-stage-c.guard"
LIBRARIES = tuple(sorted({p.resolve() for p in map(Path, ("/lib", "/lib64", "/usr/lib"))
                          if p.is_dir()}))
FIELDS = {
    "schema", "attempt", "installed_head", "tool_sha256", "site_sha256", "relay_sha256",
    "sqlite_sha256", "python_sha256", "stage_c_head", "deployed", "attempt_lock", "base", "output",
    "legacy", "source_acl_sha256", "registered", "excluded", "window", "min_free_bytes",
}
ACL_NAMES = ("system.posix_acl_access", "system.posix_acl_default", "security.selinux")
ERRORS = (*snap.ERRORS, KeyError, TypeError, AttributeError, RuntimeError)
FAILURES = {"copy_failed", "restore_check", "source_changed", "fence_changed", "window_expired"}


def read_json(site, path):
    return strict_json_loads(site.read(path, private=True, mode=0o600))


def spec(pin):
    gov.require(sys.platform == "linux" and os.geteuid() == 0 and sys.flags.isolated,
                "authority")
    checked_file(APPROVAL)
    raw = gov.read_protected(APPROVAL, 0)
    value = strict_json_loads(raw)
    gov.require(hex_id(pin, 64) and gov.sha(raw) == pin and stat.S_IMODE(APPROVAL.stat().st_mode) == 0o600
                and isinstance(value, dict) and value.keys() == FIELDS
                and type(value["schema"]) is int and value["schema"] == 1
                and hex_id(value["attempt"], 32) and hex_id(value["installed_head"], 40)
                and hex_id(value["stage_c_head"], 40)
                and all(hex_id(value[key], 64) for key in (
                    "tool_sha256", "site_sha256", "relay_sha256", "sqlite_sha256",
                    "python_sha256", "source_acl_sha256",
                )), "authority")
    return value


def installed_sqlite(policy):
    python = checked_file(Path(sys.executable).resolve(), private=False)
    cli = checked_file(SQLITE, private=False)
    info = cli.stat()
    gov.require((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, 0, 0o755)
                and file_sha(cli) == policy["sqlite_sha256"]
                and file_sha(python) == policy["python_sha256"], "tool_identity")
    raw = subprocess.check_output([str(cli), "--version"], env=SYSTEM_ENV, cwd="/", timeout=5,
                                  stderr=subprocess.DEVNULL)
    gov.require(raw.decode("ascii").split()[0] == SQLITE_VERSION
                and sqlite3.sqlite_version == SQLITE_VERSION, "tool_identity")


def window(policy, *, remaining=1):
    start, end = policy["window"]
    now = time.time()
    gov.require(type(start) is type(end) is int and 0 < end - start <= 1800
                and start <= now and end - now >= remaining, "window_expired")
    gov.outside_backup(start, end)
    return end - now


@contextmanager
def deadline(seconds):
    def expired(signum, frame):
        raise gov.Difference("window_expired")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def release_lock(path, approved):
    checked_file(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        lock_inode(path, fd, approved)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise gov.Difference("release_busy") from None
        yield fd
    finally:
        os.close(fd)


def lock_inode(path, fd, approved):
    info = os.fstat(fd)
    gov.require(snap.identity(info) == snap.identity(path.lstat()) == approved
                and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, 0, 0o600),
                "lock_identity")


def release_ready(site, profile, policy, state_dir):
    gov.require("warehouse_stage_c" not in profile
                and not any(os.path.lexists(path) for path in (
                    site.path("stage_c_armed"), site.path("stage_c_armed").with_name("public-open"),
                    state_dir / WAREHOUSE_CUSTODY,
                )), "stage_c_active")
    checked_file(state_dir / ds.STATE_FILENAME)
    state = ds.load_state(state_dir, strict=True)
    approved = policy["deployed"]
    gov.require(isinstance(approved, dict) and approved.keys() == {"generation", "sha"}
                and type(approved["generation"]) is int and approved["generation"] > 0
                and hex_id(approved["sha"], 40), "release_state")
    row = state.get("worker_relay") or {}
    deployed = state["deployed"] or {}
    gov.require(state["lock"] is None and state.get("native_queue") is None
                and state.get("warehouse_custody") is None
                and not ds.native_blocked(state_dir, state)
                and not os.path.lexists(state_dir / ds.NATIVE_GUARD_FILENAME)
                and row.get("phase") == "settled"
                and state["generation"] == deployed.get("generation") == approved["generation"]
                and deployed.get("sha") == approved["sha"] == row.get("target", {}).get("head")
                and deployed.get("outcome_id") == row["target"].get("attempt"), "release_state")
    history = (state.get("worker_relay_history") or {}).values()
    linked = state.get("publications") or {}
    gov.require(any(
        record.get("phase") == "settled" and record.get("target", {}).get("pr") == 55
        and record["target"].get("head") == policy["stage_c_head"]
        and (record.get("warehouse_handoff") or {}).get("phase") == "done"
        and linked.get(record["target"].get("attempt"), {}).get("state") == "linked"
        for record in (row, *history)
    ), "stage_c_unsettled")
    original = site.preimage()
    site.payload()
    cron = site.read(site.path("cron"), mode=0o644)
    if cron != original:
        gov.require(cron == site.cron(original), "cron_digest")
        site.installed_guard()
    site.exclusive_route()
    site.daemon()
    site.idle()


def acl_value(path, name):
    try:
        return os.getxattr(path, name, follow_symlinks=False).hex()
    except OSError as error:
        if error.errno not in {errno.ENODATA, errno.ENOTSUP}:
            raise
        return None


def access_records(paths):
    observations = {}
    for path in sorted(set(paths)):
        info = path.lstat()
        gov.require(os.access(path, os.R_OK | (os.X_OK if path.is_dir() else 0), effective_ids=True),
                    "source_access")
        observations[str(path)] = [
            *snap.identity(info), info.st_uid, info.st_gid, info.st_mode,
            *[acl_value(path, name) for name in ACL_NAMES],
        ]
    return observations


def access_identity(paths):
    return digest(access_records(paths))


def clean_source(path):
    info = snap.regular(path)
    gov.require(path == path.resolve(strict=True) and info.st_size > 0, "source_identity")
    gov.require(not any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")),
                "source_sidecars")
    return snap.identity(info)


def source_inventory(profile, policy, output, legacy, state_dir, relay_authority):
    source = Path(profile["pipeline"]["source_db"])
    external = snap.named_inventory(profile["external_warehouse_dbs"])
    gov.require(source.is_absolute() and source == source.resolve(strict=True)
                and len(external) == 1 and hex_id(profile["source_db_identity"], 64), "source_identity")
    try:
        observed = database_identity(source, external)
    except (OSError, ValueError):
        raise gov.Difference("source_identity") from None
    gov.require(observed == profile["source_db_identity"], "source_identity")
    warehouse_root, master = source / "warehouses", source / "master.db"
    names, excluded = policy["registered"], policy["excluded"]
    gov.require(isinstance(names, list) and isinstance(excluded, list)
                and all(isinstance(name, str) and snap.DB_NAME.fullmatch(name)
                        for name in (*names, *excluded))
                and len(names) == len(set(names)) == 7 and len(excluded) == 1
                and "master.db" not in names
                and not set(names) & set(excluded) and external.keys() <= set(names)
                and {p.name for p in warehouse_root.glob("*.db")} == set(names) | set(excluded),
                "inventory")
    physical = {name: Path(external.get(name, warehouse_root / name)) for name in names}
    anchors = [source, *(path.parent for path in physical.values()), legacy, state_dir, relay_authority,
               AUTHORITY, APPROVAL.parent, *LIBRARIES, SQLITE.parent, Path("/proc")]
    for path in anchors:
        snap.separate(output, path)
    for path in [master, *physical.values()]:
        for runtime in (*LIBRARIES, SQLITE.parent, output):
            snap.separate(runtime, path)
    paths = [source, warehouse_root, master, *physical.values(),
             *(path.parent for path in physical.values()),
             *(warehouse_root / name for name in (*external, *excluded))]
    records = access_records(paths)
    gov.require(digest(records) == policy["source_acl_sha256"], "source_access")
    ids = {}
    for name, path in {"master.db": master, **physical}.items():
        expected = records[str(path)][:2]
        gov.require(clean_source(path) == expected, "source_identity")
        ids[name] = expected
    return source, physical, ids


@contextmanager
def input_file(path, approved):
    fd = os.open(path, os.O_NOFOLLOW | os.O_PATH)
    try:
        info = os.fstat(fd)
        gov.require(stat.S_ISREG(info.st_mode) and snap.identity(info) == approved
                    and clean_source(path) == approved, "source_identity")
        yield fd
    finally:
        os.close(fd)


def sqlite_input(fd, output=None):
    paths = [(path, fence.READ_FILE) for path in (*LIBRARIES, DEV_NULL, SQLITE)]
    if output is not None:
        paths.append((output, fence.READ_FILE))
    fence.restrict(fence.READ_FILE, paths=paths, files=[(fd, fence.READ_FILE)])


def source_query(path, identity, sql, locks, timeout):
    with input_file(path, identity) as fd:
        return subprocess.check_output(
            [str(SQLITE), "-batch", "-init", "/dev/null", "-readonly", "-json", str(path),
             "PRAGMA trusted_schema=OFF; " + sql],
            cwd="/", env=SYSTEM_ENV, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=locks, timeout=timeout, preexec_fn=lambda: sqlite_input(fd),
        )


def source_registry(source, master_id, base, names, backup_fd, release_fd, timeout):
    raw = source_query(
        source / "master.db", master_id,
        "SELECT CASE WHEN typeof(db_path)='text' AND length(db_path)<=4096 "
        "THEN db_path END AS db_path FROM main.warehouses WHERE "
        "(SELECT type FROM main.sqlite_schema WHERE name='warehouses')='table' "
        f"LIMIT {len(names) + 1};", (backup_fd, release_fd), timeout,
    )
    registrations = [row["db_path"] for row in strict_json_loads(raw)] if raw else []
    registered_names(source, base, names, registrations)
    return sorted(registrations)


def registered_names(source, base, names, registrations):
    observed = []
    for entry in registrations:
        gov.require(isinstance(entry, str), "inventory")
        name = Path(entry).name
        logical = source / "warehouses" / name
        gov.require(entry in (f"db/warehouses/{name}", str(logical))
                    and resolve_warehouse_path(entry, base, db_dir=source) == logical, "inventory")
        observed.append(name)
    gov.require(sorted(observed) == sorted(names), "inventory")


def protected_directory(row, *, mode=None):
    gov.require(isinstance(row, dict) and row.keys() == {"path", "identity"}, "authority")
    path = Path(row["path"])
    gov.require(path.is_absolute() and path == path.resolve(strict=True), "authority")
    info = path.lstat()
    gov.require(stat.S_ISDIR(info.st_mode) and snap.identity(info) == row["identity"], "authority")
    if mode is not None:
        protected_path(path, 0, private=mode == 0o700)
        gov.require(info.st_gid == 0 and stat.S_IMODE(info.st_mode) == mode, "output")
    if mode == 0o700:
        gov.require(all(acl_value(path, attr) is None for attr in ACL_NAMES[:2]), "output")
    return path


def check_capacity(output, reserved, paths=()):
    gov.require(type(reserved) is int and reserved > 0, "capacity")
    volume = os.statvfs(output)
    raw_copies = 2 * sum(path.stat().st_size for path in paths)
    gov.require(volume.f_bavail * volume.f_frsize >= max(reserved, raw_copies), "capacity")


def receipt(status, *, copied=0, cloned=0):
    return {"schema": 1, "check": "dailycheck_backup_once", "sqlite_version": SQLITE_VERSION,
            "status": status, "expected_files": 8, "verified_backup_files": copied,
            "verified_clone_files": cloned, "registered_warehouses": 7, "excluded_warehouses": 1}


def examine(site, attempt, pin):
    if not os.path.lexists(attempt):
        return receipt("not_started")
    try:
        snap.directory(site, attempt, private=True)
        claim = read_json(site, attempt / "claim.json")
        gov.require(claim["approval"] == pin, "claim_mismatch")
        row = read_json(site, attempt / "receipt.json")
        status = row["status"]
        gov.require(row["claim"] == digest(claim), "claim_mismatch")
        if status in FAILURES:
            return receipt(status)
        gov.require(status == "completed", "claim_mismatch")
        for role in ("backup", "clone"):
            root = snap.directory(site, attempt / role, private=True)
            seal = site.read(root / snap.SEAL, private=True, mode=0o600)
            gov.require(gov.sha(seal) == row[role]
                        and seal == snap.verified_manifest(site, root, claim["registered"]),
                        "claim_mismatch")
    except ERRORS:
        return receipt("unconfirmed")
    return receipt("completed", copied=8, cloned=8)


def clone_database(source, destination):
    with source.open("rb") as incoming, destination.open("xb") as outgoing:
        shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    gov.require(destination.stat().st_size > 0 and file_sha(source) == file_sha(destination),
                "restore_check")
    snap.verify_snapshot(destination)


def run_claimed(site, pin, policy, attempt, source, physical, ids, registrations, base, fds, recheck):
    claim = {"approval": pin, "registered": sorted(physical), "installed_head": policy["installed_head"],
             "tool_sha256": policy["tool_sha256"], "output": policy["output"],
             "source_identity": digest(ids), "source_acl": policy["source_acl_sha256"],
             "relay": policy["relay_sha256"], "site": policy["site_sha256"],
             "backup_lock": site.config["lock_identity"], "release_lock": policy["attempt_lock"]}
    output = attempt.parent
    try:
        attempt.mkdir(mode=0o700)
        sync_dir(output)
        gov.atomic_write(attempt / "claim.json", canonical(claim), 0o600)
        gov.require(read_json(site, attempt / "claim.json") == claim, "claim_mismatch")
    except ERRORS:
        return receipt("unconfirmed")
    backup_fd, release_fd = fds
    result = {"claim": digest(claim)}
    code = "copy_failed"
    try:
        with deadline(window(policy)):
            backup, clone = (attempt / role for role in ("backup", "clone"))
            for root in (backup, clone):
                root.mkdir(mode=0o700)
                (root / "warehouses").mkdir(mode=0o700)
            paths = {"master.db": source / "master.db", **physical}
            for name, path in sorted(paths.items()):
                rel = Path(name) if name == "master.db" else Path("warehouses") / name
                with input_file(path, ids[name]) as fd:
                    snap.copy_database(path, backup / rel, backup_fd, standalone=True,
                                       extra_fds=(release_fd,), timeout=min(120, window(policy)),
                                       before_exec=lambda: sqlite_input(fd, backup))
            code = "restore_check"
            for name in sorted(paths):
                rel = Path(name) if name == "master.db" else Path("warehouses") / name
                clone_database(backup / rel, clone / rel)
                snap.verify_snapshot(backup / rel)
            for role, root in (("backup", backup), ("clone", clone)):
                copied = snap.registrations(root / "master.db")
                registered_names(source, base, physical, copied)
                gov.require(copied == registrations, "restore_check")
                sealed = snap.verified_manifest(site, root, physical)
                sync_dir(root / "warehouses")
                gov.atomic_write(root / snap.SEAL, sealed, 0o600)
                result[role] = gov.sha(sealed)
            code = "fence_changed"
            recheck()
            code = "source_changed"
            gov.require(source_registry(source, ids["master.db"], base, physical, *fds,
                                        min(10, window(policy))) == registrations, "source_changed")
            window(policy)
    except ERRORS as error:
        code = "window_expired" if isinstance(error, gov.Difference) and str(error) == "window_expired" else code
        try:
            gov.atomic_write(attempt / "receipt.json", canonical({"claim": digest(claim), "status": code}), 0o600)
        except ERRORS:
            return receipt("unconfirmed")
        return receipt(code)
    try:
        gov.atomic_write(attempt / "receipt.json", canonical({**result, "status": "completed"}), 0o600)
    except ERRORS:
        return receipt("unconfirmed")
    return examine(site, attempt, pin)


def execute(operation, pin):
    policy = spec(pin)
    site = gov.Site(policy["site_sha256"])
    output = protected_directory(policy["output"], mode=0o700)
    attempt = output / ("attempt-" + policy["attempt"])
    if operation == "status":
        return examine(site, attempt, pin)
    if os.path.lexists(attempt):
        return receipt("already_claimed")
    gov.require(tool_sha() == policy["tool_sha256"], "tool_identity")
    installed_sqlite(policy)
    raw = site.read(STATE_PATH, private=True, mode=0o600)
    profile = strict_json_loads(raw)
    gov.require(gov.sha(raw) == policy["relay_sha256"], "authority")
    relay_authority = protected_path(Path(profile["authority"]), 0)
    gov.require(relay_authority.is_dir(), "authority")
    state_dir = protected_path(Path(profile["state"]), 0, private=True)
    lock = state_dir / ds.ATTEMPT_LOCK_FILENAME
    base = protected_directory(policy["base"])
    legacy = protected_directory(policy["legacy"], mode=0o755)
    check_capacity(output, policy["min_free_bytes"])
    # Same order as relay stages, with no new lock file creation.
    with release_lock(lock, policy["attempt_lock"]) as release_fd, site.lock(acquire=True) as backup_fd:
        if os.path.lexists(attempt):
            return receipt("already_claimed")
        lock_inode(site.path("lock"), backup_fd, site.config["lock_identity"])
        window(policy, remaining=10)
        release_ready(site, profile, policy, state_dir)
        source, physical, ids = source_inventory(profile, policy, output, legacy, state_dir, relay_authority)
        check_capacity(output, policy["min_free_bytes"], (source / "master.db", *physical.values()))
        fence.restrict(fence.MUTATE, paths=[(output, fence.MUTATE), (DEV_NULL, fence.WRITE_FILE)])
        fds = backup_fd, release_fd
        registrations = source_registry(source, ids["master.db"], base, physical, *fds,
                                        min(10, window(policy)))

        def recheck():
            lock_inode(lock, release_fd, policy["attempt_lock"])
            lock_inode(site.path("lock"), backup_fd, site.config["lock_identity"])
            gov.require(spec(pin) == policy and gov.Site(policy["site_sha256"]).config == site.config
                        and gov.sha(site.read(STATE_PATH, private=True, mode=0o600)) == policy["relay_sha256"]
                        and protected_directory(policy["output"], mode=0o700) == output
                        and protected_directory(policy["legacy"], mode=0o755) == legacy
                        and protected_directory(policy["base"]) == base, "fence_changed")
            release_ready(site, profile, policy, state_dir)
            gov.require(source_inventory(profile, policy, output, legacy, state_dir, relay_authority)
                        == (source, physical, ids), "source_changed")

        return run_claimed(site, pin, policy, attempt, source, physical, ids, registrations,
                           base, fds, recheck)


def main(operation, pin):
    os.umask(0o077)
    try:
        result = execute(operation, pin)
    except ERRORS as error:
        allowed = {"release_busy", "lock_busy", "stage_c_active", "stage_c_unsettled",
                   "lock_identity", "release_state", "window_expired", "backup_window_overlap",
                   "backup_running", "tool_identity", "capacity", "source_access", "source_identity",
                   "inventory", "source_sidecars", "write_fence", "cron_digest", "cron_daemon",
                   "cron_timezone"}
        code = str(error) if isinstance(error, gov.Difference) and str(error) in allowed else "denied"
        result = receipt(code)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "completed" else 1
