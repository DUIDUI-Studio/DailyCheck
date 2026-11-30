"""Dormant backup candidates exercised only under an owned fixture Site."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from deploy.backup.governance import CHANGED, MANIFEST, Difference, atomic_write, require, sha
from scripts.hosting import strict_json_loads
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import SYSTEM_ENV, sync_dir
from warehouse_paths import resolve_warehouse_path

POLICY = "/etc/dailycheck-relay/backup-coverage.json"
SEAL = ".verified.json"
STAMP = "%Y%m%d-%H%M%S"
STAMP_NAME = re.compile(r"[0-9]{8}-[0-9]{6}")
DB_NAME = re.compile(r"[^./\\\x00-\x1f\x7f][^/\\\x00-\x1f\x7f]*\.db")
FAILURES = {"authority", "inventory", "master_missing", "registered_missing",
            "copy_failed", "restore_check", "output", "publication_uncertain"}
ERRORS = (*CHANGED, sqlite3.Error)


def identity(info):
    return [info.st_dev, info.st_ino]


def fixture_guard(site, fd):
    require(site.root is not None and site.root != site.root.parent
            and site.root.resolve() == site.root, "authority")
    protected_path(site.root, site.owner, anchor=site.root, private=True)
    require(not os.path.lexists(site.path("stage_c_armed")), "authority")
    try:
        require(identity(os.fstat(fd)) == site.config["lock_identity"], "authority")
        with site.lock(acquire=True):
            raise Difference("authority")
    except Difference as error:
        require(str(error) == "lock_busy", "authority")
    # Only the inherited open description can take this lock while it is held.
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def stamped(name):
    if not STAMP_NAME.fullmatch(name):
        return False
    try:
        datetime.strptime(name, STAMP)
    except ValueError:
        return False
    return True


def stamp(now):
    return datetime.fromtimestamp(now, ZoneInfo(MANIFEST["timezone"])).strftime(STAMP)


def directory(site, path, *, private=False):
    path = protected_path(path, site.owner, anchor=site.root, private=private)
    require(path.is_dir(), "output")
    return path


def source_path(site, path):
    require(path.is_absolute() and path.is_relative_to(site.root) and ".." not in path.parts,
            "inventory")
    target = path.resolve(strict=True)
    require(target.is_relative_to(site.root), "inventory")
    protected_path(target, site.owner, anchor=site.root)
    return target


def optional_source(site, path):
    require(path.is_absolute() and path.is_relative_to(site.root) and ".." not in path.parts,
            "inventory")
    target = path.resolve()
    require(target.is_relative_to(site.root), "inventory")
    return source_path(site, path) if target.exists() else target


def separate(output, source):
    require(not output.is_relative_to(source) and not source.is_relative_to(output), "inventory")


def regular(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "inventory")
    return info


def sidecars(site, source):
    for suffix in ("-wal", "-shm", "-journal"):
        path = source.with_name(source.name + suffix)
        if os.path.lexists(path):
            require(source_path(site, path) == path, "inventory")
            regular(path)


def latest(root):
    pointer = root / "latest"
    if not os.path.lexists(pointer):
        return None
    require(pointer.is_symlink(), "output")
    raw = Path(os.readlink(pointer))
    target = raw if raw.is_absolute() else root / raw
    require(target.parent == root and stamped(target.name)
            and not target.is_symlink() and target.is_dir(), "output")
    return target.name


def publish(root, name):
    temporary = root / f".latest-{uuid4().hex}"
    temporary.symlink_to(name)
    try:
        os.replace(temporary, root / "latest")
    finally:
        temporary.unlink(missing_ok=True)
    try:
        sync_dir(root)
    except OSError:
        raise Difference("publication_uncertain") from None


def copy_database(source, destination, fd, *, standalone=False, extra_fds=(), timeout=120,
                  before_exec=None):
    # A temporary destination prevents an unsuccessful SQLite write replacing
    # an existing file when a compatibility run reuses a timestamp directory.
    with tempfile.TemporaryDirectory(prefix=".sqlite-", dir=destination.parent) as scratch:
        target = Path(scratch) / "snapshot.db"
        escaped = str(target).replace("\\", "\\\\").replace('"', '\\"')
        command = f'.backup "{escaped}"'
        try:
            subprocess.run(
                ["/usr/bin/sqlite3", "-batch", "-init", "/dev/null", "-readonly",
                 str(source), command],
                cwd="/", env=SYSTEM_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, pass_fds=(fd, *extra_fds), check=True, timeout=timeout,
                preexec_fn=before_exec,
            )
            require(regular(target).st_size > 0, "copy_failed")
            if standalone:
                # The restored set must reopen from its declared single file.
                # Fold the destination journal mode in scratch, never on the source.
                with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as copied:
                    require(copied.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                            "copy_failed")
                require(set(target.parent.iterdir()) == {target}, "copy_failed")
        except ERRORS:
            raise Difference("copy_failed") from None
        if os.path.lexists(destination):
            regular(destination)
        with target.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(target, destination)
    sync_dir(destination.parent)


def warehouse_files(directory):
    return sorted(path for path in directory.iterdir()
                  if not path.name.startswith(".") and path.suffix == ".db")


def append_log(root, code):
    path = root / "backup.log"
    if os.path.lexists(path):
        regular(path)
    fd = os.open(path,
                 os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a") as stream:
        info = os.fstat(stream.fileno())
        require(info.st_uid == os.geteuid() and stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1 and not info.st_mode & 0o022, "output")
        print(code, file=stream)
    print(code)


def expire(site, root, now, preserve):
    """Restrict deletion to recognized, flat backup trees on the same filesystem."""
    failed = False
    try:
        candidates = list(root.iterdir())
    except OSError:
        return True
    for path in candidates:
        try:
            info = path.lstat()
            if (path.name in preserve or not stamped(path.name) or not stat.S_ISDIR(info.st_mode)
                    or (now - info.st_mtime) // 86_400 <= 7):
                continue
            entries = list(directory(site, path, private=True).iterdir())
            files = [entry for entry in entries if entry.name == "master.db"]
            warehouses = path / "warehouses"
            if warehouses in entries:
                children = list(directory(site, warehouses, private=True).iterdir())
                require(all(DB_NAME.fullmatch(entry.name) for entry in children), "output")
                files.extend(children)
            require(all(entry.name in {"master.db", "warehouses"} for entry in entries), "output")
            device = root.stat().st_dev
            folders = [path, warehouses] if warehouses in entries else [path]
            require(all(folder.stat().st_dev == device and not folder.is_mount()
                        for folder in folders), "output")
            require(all(regular(entry).st_dev == device for entry in files), "output")
            for entry in files:
                entry.unlink()
            if warehouses in entries:
                warehouses.rmdir()
            path.rmdir()
        except ERRORS:
            failed = True
    return failed


def compatibility(site, master, warehouse_root, output, *, fd=9, now=None):
    """Run locally against the redacted behavior contract while holding the guard FD."""
    fixture_guard(site, fd)
    now = time.time() if now is None else now
    output = directory(site, output, private=True)
    separate(output, optional_source(site, master.parent))
    warehouse_root = optional_source(site, warehouse_root)
    separate(output, warehouse_root)
    master = optional_source(site, master)
    master_src = master if master.is_file() else None
    sources = []
    for path in warehouse_files(warehouse_root) if warehouse_root.is_dir() else ():
        if path.is_file():
            sources.append((path.name, source_path(site, path)))
    for source in [*(path for _, path in sources), *([master_src] if master_src else [])]:
        separate(output, source)
        sidecars(site, source)
    previous = latest(output)
    name = stamp(now)
    require(name != previous, "output")
    snapshot = output / name
    snapshot.mkdir(mode=0o700, exist_ok=True)
    directory(site, snapshot, private=True)
    warehouses = snapshot / "warehouses"
    warehouses.mkdir(mode=0o700, exist_ok=True)
    directory(site, warehouses, private=True)
    if master_src is None:
        append_log(output, "master_missing")
    else:
        copy_database(master_src, snapshot / "master.db", fd)
        append_log(output, "master_copied")
    for basename, source in sources:
        copy_database(source, warehouses / basename, fd)
        append_log(output, "warehouse_copied")
    fixture_guard(site, fd)
    publish(output, name)
    if expire(site, output, now, {name, previous}):
        # Retention was nonfatal in the source. Keep an explicit local result.
        print("retention_failed")
    append_log(output, "done")
    return snapshot


def load_policy(site, pin):
    raw = site.read(site.locate(POLICY), private=True, mode=0o600)
    require(sha(raw) == pin, "authority")
    policy = strict_json_loads(raw)
    require(isinstance(policy, dict) and set(policy) == {
        "schema", "release", "lock_identity", "base", "data", "master", "warehouse_root",
        "output", "legacy_output",
        "warehouses", "excluded",
    } and type(policy["schema"]) is int and policy["schema"] == 1
        and policy["release"] == site.config["release"]
        and policy["lock_identity"] == site.config["lock_identity"], "authority")
    return policy


def approved_path(site, row, *, is_dir=False):
    require(isinstance(row, dict) and set(row) == {"path", "identity"}
            and isinstance(row["path"], str) and isinstance(row["identity"], list)
            and len(row["identity"]) == 2
            and all(type(part) is int and part > 0 for part in row["identity"]), "inventory")
    path = Path(row["path"])
    require(source_path(site, path) == path, "inventory")
    info = path.lstat() if is_dir else regular(path)
    require((not is_dir or stat.S_ISDIR(info.st_mode)) and row["identity"] == identity(info),
            "inventory")
    return path


def read_only(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)


def registrations(master):
    with closing(read_only(master)) as connection:
        connection.execute("PRAGMA trusted_schema=OFF")
        require(connection.execute("SELECT type FROM sqlite_schema WHERE name = 'warehouses'")
                .fetchall() == [("table",)], "inventory")
        return [row[0] for row in connection.execute("SELECT db_path FROM warehouses ORDER BY db_path")]


def named_inventory(value):
    require(isinstance(value, dict) and len(value) <= 64
            and all(DB_NAME.fullmatch(name) for name in value), "inventory")
    return value


def inventory(site, policy, master, data, output):
    base = approved_path(site, policy["base"], is_dir=True)
    warehouse_root = approved_path(site, policy["warehouse_root"], is_dir=True)
    require(warehouse_root == data / "warehouses", "inventory")
    approved = named_inventory(policy["warehouses"])
    excluded = named_inventory(policy["excluded"])
    require(approved and not approved.keys() & excluded.keys(), "inventory")
    selected = {}
    sidecars(site, master)
    observed = registrations(master)
    for entry in observed:
        require(isinstance(entry, str), "inventory")
        name = Path(entry).name
        logical = warehouse_root / name
        require(name in approved and name not in selected
                and entry in (f"db/warehouses/{name}", str(logical))
                and resolve_warehouse_path(entry, base, db_dir=data) == logical, "inventory")
        require(logical.exists(), "registered_missing")
        target = approved_path(site, approved[name])
        require(source_path(site, logical) == target
                and (target == logical or logical.is_symlink() and not target.is_relative_to(data)),
                "inventory")
        separate(output, target)
        sidecars(site, target)
        selected[name] = target
    require(selected.keys() == approved.keys(), "registered_missing")
    names = {path.name for path in warehouse_files(warehouse_root)}
    require(names == approved.keys() | excluded.keys(), "inventory")
    for name, row in excluded.items():
        require(approved_path(site, row) == warehouse_root / name, "inventory")
    identities = [tuple(row["identity"]) for row in (
        policy["master"], *approved.values(), *excluded.values()
    )]
    require(len(set(identities)) == len(identities), "inventory")
    return selected, observed


def verify_snapshot(path):
    try:
        with closing(read_only(path)) as connection:
            connection.execute("PRAGMA trusted_schema=OFF")
            require(connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                    "restore_check")
    except sqlite3.Error:
        raise Difference("restore_check") from None


def verified_manifest(site, snapshot, names, *, metadata=()):
    warehouses = directory(site, snapshot / "warehouses", private=True)
    require({path.name for path in warehouses.iterdir()} == set(names)
            and {path.name for path in snapshot.iterdir()} - {SEAL}
            == {"master.db", "warehouses", *metadata},
            "output")
    files = [snapshot / "master.db", *(warehouses / name for name in names),
             *(snapshot / name for name in metadata)]
    entries = {}
    for path in files:
        info = regular(path)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        entries[str(path.relative_to(snapshot))] = [*identity(info), digest.hexdigest()]
    return json.dumps({"identity": identity(snapshot.stat()), "files": entries},
                      sort_keys=True, separators=(",", ":")).encode()


def outcome(code, now, *, expected, excluded, started, master_copied, copied):
    return {"schema": 1, "check": "dailycheck_backup_coverage", "producer": "synthetic_fixture",
            "observed_at": int(now),
            "code": code, "snapshot_started": started, "master_copied": master_copied,
            "expected_warehouses": expected, "copied_warehouses": copied,
            "excluded_warehouses": excluded}


def correction_root(site, policy):
    output = approved_path(site, policy["output"], is_dir=True)
    separate(output, approved_path(site, policy["legacy_output"], is_dir=True))
    return directory(site, output, private=True)


def corrected(site, pin, *, fd=9, now=None):
    """Publish a complete, verified set in its own root, or return fixed failure data."""
    now = time.time() if now is None else now
    code = "authority"
    counts = dict(expected=0, excluded=0, started=False, master_copied=False, copied=0)
    try:
        fixture_guard(site, fd)
        policy = load_policy(site, pin)
        code = "inventory"
        output = correction_root(site, policy)
        data = approved_path(site, policy["data"], is_dir=True)
        require((data / "master.db").exists(), "master_missing")
        master = approved_path(site, policy["master"])
        require(master == data / "master.db", "inventory")
        separate(output, data)
        selected, observed = inventory(site, policy, master, data, output)
        counts.update(expected=len(selected), excluded=len(policy["excluded"]))
        code = "output"
        previous = latest(output)
        snapshot = output / stamp(now)
        snapshot.mkdir(mode=0o700)  # An existing successful or partial set is never overwritten.
        counts["started"] = True
        warehouses = snapshot / "warehouses"
        warehouses.mkdir(mode=0o700)
        code = "copy_failed"
        require(approved_path(site, policy["master"]) == master, "inventory")
        sidecars(site, master)
        copy_database(master, snapshot / "master.db", fd, standalone=True)
        counts["master_copied"] = True
        for name in sorted(selected):
            source = selected[name]
            require(approved_path(site, policy["warehouses"][name]) == source
                    and source_path(site, data / "warehouses" / name) == source, "inventory")
            sidecars(site, source)
            copy_database(source, warehouses / name, fd, standalone=True)
            counts["copied"] += 1
        code = "restore_check"
        for path in [snapshot / "master.db", *(warehouses / name for name in selected)]:
            verify_snapshot(path)
        require(registrations(snapshot / "master.db") == observed, "inventory")
        code = "output"
        seal = verified_manifest(site, snapshot, selected)
        code = "inventory"
        require(approved_path(site, policy["master"]) == master
                and approved_path(site, policy["data"], is_dir=True) == data
                and inventory(site, policy, master, data, output) == (selected, observed), "inventory")
        code = "output"
        require(correction_root(site, policy) == output and latest(output) == previous, "output")
        atomic_write(snapshot / SEAL, seal, 0o600)
        sync_dir(snapshot)
        sync_dir(output)
        fixture_guard(site, fd)
        publish(output, snapshot.name)
    except ERRORS as error:
        fixed = str(error)
        return outcome(fixed if isinstance(error, Difference) and fixed in FAILURES else code,
                       now, **counts)
    return outcome("ok", now, **counts)


def undo(site, pin, *, current, prior, prior_seal, fd=9):
    """Move only the correction pointer between explicitly pinned retained sets."""
    fixture_guard(site, fd)
    policy = load_policy(site, pin)
    output = correction_root(site, policy)
    data = approved_path(site, policy["data"], is_dir=True)
    separate(output, data)
    before = approved_path(site, current, is_dir=True)
    after = approved_path(site, prior, is_dir=True)
    require(before != after and before.parent == after.parent == output
            and stamped(before.name) and stamped(after.name)
            and latest(output) == before.name, "output")
    directory(site, after, private=True)
    names = named_inventory(policy["warehouses"])
    sealed = site.read(after / SEAL, private=True, mode=0o600)
    require(sha(sealed) == prior_seal and sealed == verified_manifest(site, after, names),
            "output")
    publish(output, after.name)
