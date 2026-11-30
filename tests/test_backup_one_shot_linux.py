"""Run this stdlib suite in the task's disposable, network-disabled Linux container."""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

ENABLED = os.environ.get("DC_BACKUP_ONCE_CONTAINER") == "synthetic" and Path("/.dockerenv").exists()
LAUNCH = r"""
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
fault = sys.argv.pop(1)
from deploy.backup import entry
entry.bootstrap(sys.argv[-1])
from deploy.backup import governance as gov, one_shot as once
def daemon(site):
    if fault == 'daemon':
        raise gov.Difference('cron_timezone')
gov.Site.daemon = daemon
if fault == 'abort':
    once.snap.copy_database = lambda *a, **kw: os._exit(42)
if fault == 'child_survives':
    original_run = once.snap.subprocess.run
    def leave_child(command, **options):
        if command[0] != '/usr/bin/sqlite3' or not command[-1].startswith('.backup '):
            return original_run(command, **options)
        # The simulated backup child inherits the real copy invocation's descriptors.
        child = once.subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c',
             'import fcntl,sys,time; '
             '[fcntl.flock(int(fd),fcntl.LOCK_EX|fcntl.LOCK_NB) for fd in sys.argv[1:]]; '
             'print("ready",flush=True); time.sleep(2)',
             *map(str, options['pass_fds'])], pass_fds=options['pass_fds'],
             stdin=once.subprocess.DEVNULL, stdout=once.subprocess.PIPE,
             stderr=once.subprocess.DEVNULL)
        assert child.stdout.readline() == b'ready\n'
        os._exit(42)
    once.snap.subprocess.run = leave_child
if fault == 'ack_lost':
    orig = gov.atomic_write
    def write(path, *a, **kw):
        orig(path, *a, **kw)
        if path.name == 'receipt.json':
            raise OSError('simulated loss after durable publication')
    gov.atomic_write = write
if fault == 'clone':
    def bad_copy(incoming, outgoing, **kw):
        outgoing.write(b'corrupt synthetic clone')
    once.shutil.copyfileobj = bad_copy
if fault == 'write_fence':
    original = once.source_registry
    def checked(source, *args):
        try:
            (source / 'probe-write-forbidden').touch()
        except PermissionError:
            return original(source, *args)
        raise AssertionError('unexpected source write capability')
    once.source_registry = checked
sys.exit(entry.main())
"""


def put(path, raw, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    path.chmod(mode)
    return path


def database(path, registrations=None):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE probe(v BLOB)")
        db.execute("INSERT INTO probe VALUES(zeroblob(680000))")
        if registrations is not None:
            db.execute("CREATE TABLE warehouses(db_path TEXT)")
            db.executemany("INSERT INTO warehouses VALUES(?)", [(name,) for name in registrations])


@unittest.skipUnless(ENABLED, "deliberate disposable Linux filesystem only")
class BackupOnceLinux(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from deploy.backup import one_shot as once

        cls.once = once
        cls.gov = once.gov
        cls.manifest = once.gov.MANIFEST
        payload = b"#!/bin/sh\nexit 0\n"
        cls.old = put(Path(cls.manifest["payload"]), payload, 0o755)
        assert "payload_sha256" not in cls.manifest
        raw = (
            f"0 3 * * * root {cls.old} >> /var/log/synthetic-backup.log 2>&1\n".encode()
        )
        cls.cron = put(Path(cls.manifest["cron"]), raw, 0o644)
        cls.preimage = put(Path(cls.manifest["preimage"]), raw)
        cls.backup_lock = put(Path(cls.manifest["lock"]), b"")
        cfg = {"release": "a" * 40, "preimage_sha256": once.gov.sha(raw),
               "lock_identity": once.snap.identity(cls.backup_lock.stat()),
               "cron_executable_sha256": "b" * 64,
               "payload_sha256": once.file_sha(cls.old)}
        cls.site = put(Path(cls.manifest["site"]), once.canonical(cfg))
        cls.site_hash = once.file_sha(cls.site)
        assert once.file_sha(cls.old) == cfg["payload_sha256"]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="backup-once-", dir="/var/lib")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.once = type(self).once
        self.base, self.source, self.cold, self.legacy, self.output, self.state = (
            root / role for role in ("app", "db", "cold", "legacy", "output", "state")
        )
        for folder in (self.base, self.source, self.cold, self.legacy, self.output, self.state):
            folder.mkdir(mode=0o755 if folder == self.legacy else 0o700)
        self.warehouses = self.source / "warehouses"
        self.warehouses.mkdir(mode=0o1775)
        self.names = [f"warehouse-{number}.db" for number in range(7)]
        self.master = self.source / "master.db"
        self.link = self.warehouses / self.names[-1]
        self.target = self.cold / "external.db"
        self.extra = self.warehouses / "excluded.db"
        self.link.symlink_to(self.target)
        self.paths = [self.warehouses / name for name in self.names[:-1]] + [self.target]
        self.release_lock = put(self.state / self.once.ds.ATTEMPT_LOCK_FILENAME, b"")
        self.deployed = {"sha": "d" * 40, "generation": 30, "outcome_id": "f" * 32}
        self.set_state()
        old_set = self.legacy / "20261125-030000"
        old_set.mkdir()
        put(old_set / "master.db", b"legacy private fixture")
        (self.legacy / "latest").symlink_to(old_set.name)
        database(self.master, [*(f"db/warehouses/{name}" for name in self.names[:-1]),
                               str(self.link)])
        for path in (*self.paths, self.extra):
            database(path)
        for path in (self.source, self.master, *self.paths[:-1], self.extra):
            os.chown(path, 65534, 65534)
        if Path("/usr/bin/setfacl").exists():
            subprocess.run(["/usr/bin/setfacl", "-m", "u:65534:r--", str(self.target)], check=True)
        external = {self.link.name: str(self.target)}
        relay_authority = root / "existing-relay-authority"
        relay_authority.mkdir(mode=0o755)
        profile = {"authority": str(relay_authority), "state": str(self.state),
                   "pipeline": {"source_db": str(self.source)}, "external_warehouse_dbs": external,
                   "source_db_identity": self.once.database_identity(self.source, external)}
        put(self.once.STATE_PATH, self.once.canonical(profile))
        now = int(time.time())
        self.policy = {
            "schema": 1, "attempt": "1" * 32, "installed_head": "a" * 40,
            "tool_sha256": self.once.tool_sha(), "site_sha256": self.site_hash,
            "relay_sha256": self.once.file_sha(self.once.STATE_PATH),
            "sqlite_sha256": self.once.file_sha(self.once.SQLITE),
            "python_sha256": self.once.file_sha(Path(sys.executable).resolve()),
            "stage_c_head": self.deployed["sha"],
            "deployed": {k: self.deployed[k] for k in ("sha", "generation")},
            "attempt_lock": self.once.snap.identity(self.release_lock.stat()),
            "window": [now - 1, now + 180], "min_free_bytes": 64 * 1024**2,
            "registered": self.names, "excluded": [self.extra.name],
            "source_acl_sha256": self.once.access_identity([
                self.source, self.warehouses, self.master, *self.paths, self.cold,
                self.link, self.extra,
            ]),
        }
        for name in ("base", "output", "legacy"):
            path = getattr(self, name)
            self.policy[name] = {"path": str(path), "identity": self.once.snap.identity(path.stat())}
        self.attempt = self.output / ("attempt-" + self.policy["attempt"])
        self.approve()

    def set_state(self, *, retired="done", custody=False):
        value = {"generation": self.deployed["generation"], "deployed": self.deployed,
                 "worker_relay": {"phase": "settled",
                     "target": {"pr": 55, "head": self.deployed["sha"], "attempt": self.deployed["outcome_id"]},
                     "warehouse_handoff": {"phase": retired}},
                 "publications": {self.deployed["outcome_id"]: {"state": "linked"}}}
        if custody:
            value["warehouse_custody"] = {}
        put(self.state / self.once.ds.STATE_FILENAME, self.once.canonical(value))

    def approve(self):
        raw = self.once.canonical(self.policy)
        put(self.once.APPROVAL, raw)
        self.pin = self.gov.sha(raw)

    def invoke(self, op="run", *, fault="", pin=None, direct=False):
        prefix = [sys.executable, "-I", "-S", "-B"]
        command = (prefix + [str(self.once.AUTHORITY / "deploy/backup/entry.py")] if direct else
                   prefix + ["-c", LAUNCH, str(self.once.AUTHORITY), fault])
        result = subprocess.run(command + [op, "--approval-sha256", pin or self.pin],
                                text=True, capture_output=True, timeout=25)
        if result.returncode == 42:
            return None
        self.assertEqual(result.stderr, "", result)
        return json.loads(result.stdout)

    def state_of(self, *args, **kwargs):
        return self.invoke(*args, **kwargs)["status"]

    def protected_state(self):
        names = [self.master, self.extra, *self.paths, self.cron, self.preimage, self.old,
                 self.site, self.legacy / "latest/master.db", self.state / self.once.ds.STATE_FILENAME]
        return [(self.once.file_sha(p), p.stat().st_ino, p.stat().st_mtime_ns) for p in names]

    def test_positive_actual_backup_and_clone_receipt_once(self):
        before = self.protected_state()
        self.assertEqual(self.state_of("status", direct=True), "not_started")
        started = time.monotonic()
        result = self.invoke(fault="write_fence")
        elapsed = time.monotonic() - started
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["verified_clone_files"], 8)
        self.assertEqual(result["verified_backup_files"], 8)
        self.assertEqual(self.protected_state(), before)
        self.assertFalse((self.source / "probe-write-forbidden").exists())
        self.assertEqual(sorted(p.name for p in self.output.iterdir()), [self.attempt.name])
        receipt = self.attempt / "receipt.json"
        content = (receipt.read_bytes(), receipt.stat().st_mtime_ns)
        self.assertEqual(self.state_of(), "already_claimed")
        self.assertEqual(self.state_of("status", direct=True), "completed")
        self.assertEqual(content, (receipt.read_bytes(), receipt.stat().st_mtime_ns))
        raw_bytes = total = 0
        for role in ("backup", "clone"):
            for path in (self.attempt / role).rglob("*.db"):
                raw_bytes += path.stat().st_size
                total += path.stat().st_blocks * 512
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    self.assertEqual(db.execute("SELECT length(v) FROM probe").fetchone(), (680000,))
        print(json.dumps({"elapsed_seconds": round(elapsed, 4), "backup_and_clone_bytes": raw_bytes,
                          "allocated_database_bytes": total, "external_acl_fixture": Path("/usr/bin/setfacl").exists(),
                          "synthetic_source_bytes": sum(p.stat().st_size for p in
                                                        [self.master, self.extra, *self.paths])}))

    def test_release_and_backup_lock_busy_and_denied_before_claim(self):
        for lock, code in ((self.backup_lock, "lock_busy"), (self.release_lock, "release_busy")):
            with self.subTest(lock=code), lock.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.state_of(), code)
        self.assertEqual(self.state_of(pin="0" * 64, direct=True), "bootstrap_denied")
        self.assertEqual(self.state_of(direct=True), "cron_daemon")
        self.assertEqual(self.state_of(fault="daemon"), "cron_timezone")
        self.set_state(retired="profile")
        self.assertEqual(self.state_of(), "stage_c_unsettled")
        self.set_state(custody=True)
        self.assertEqual(self.state_of(), "release_state")
        self.set_state()
        put(self.state / self.once.WAREHOUSE_CUSTODY, b"guard")
        self.assertEqual(self.state_of(), "stage_c_active")
        self.assertEqual(self.state_of("status", direct=True), "not_started")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_source_conflicts_and_access_denials(self):
        link = os.readlink(self.link)
        moved = self.cold / "different.db"
        database(moved)
        self.link.unlink()
        self.link.symlink_to(moved)
        self.assertEqual(self.state_of(), "source_identity")
        self.link.unlink()
        self.link.symlink_to(link)
        # A renewed relay inventory alone still cannot authorize drift in the approved ACL pin.
        profile = json.loads(self.once.STATE_PATH.read_bytes())
        self.cold.chmod(0o755)
        profile["source_db_identity"] = self.once.database_identity(
            self.source, profile["external_warehouse_dbs"])
        self.policy["relay_sha256"] = self.gov.sha(self.once.canonical(profile))
        put(self.once.STATE_PATH, self.once.canonical(profile))
        self.approve()
        self.assertEqual(self.state_of(), "source_access")
        self.policy["source_acl_sha256"] = self.once.access_identity([
            self.source, self.warehouses, self.master, *self.paths, self.cold, self.link, self.extra,
        ])
        self.approve()
        self.assertEqual(self.state_of(), "completed")

    def test_destination_and_registry_reject_without_claim(self):
        self.output.chmod(0o775)
        self.assertNotEqual(self.state_of(), "completed")
        self.output.chmod(0o700)
        old_policy = self.policy["output"]
        self.policy["output"] = {"path": str(self.cold),
                                 "identity": self.once.snap.identity(self.cold.stat())}
        self.approve()
        self.assertNotEqual(self.state_of(), "completed")
        self.policy["output"] = old_policy
        self.approve()
        sidecar = put(self.master.with_name("master.db-wal"), b"synthetic unexpected sidecar")
        self.assertEqual(self.state_of(), "source_sidecars")
        sidecar.unlink()
        with closing(sqlite3.connect(self.master)) as db, db:
            db.execute("UPDATE warehouses SET db_path='./' || db_path WHERE db_path LIKE 'db/%'")
        self.assertEqual(self.state_of(), "inventory")
        self.assertEqual(self.state_of("status", direct=True), "not_started")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_clone_failure_and_unconfirmed_dont_retry(self):
        before = self.protected_state()
        self.assertEqual(self.state_of(fault="clone"), "restore_check")
        self.assertEqual(self.state_of("status", direct=True), "restore_check")
        self.assertEqual(self.state_of(), "already_claimed")
        self.policy["attempt"] = "2" * 32
        self.approve()
        self.assertIsNone(self.invoke(fault="abort"))
        self.assertEqual(self.state_of("status", direct=True), "unconfirmed")
        self.assertEqual(self.state_of(), "already_claimed")
        self.assertEqual(self.protected_state(), before)

    def test_lost_ack_and_transitive_closure_tamper(self):
        module = self.once.AUTHORITY / "scripts/prod_agent/native_pipeline.py"
        original = module.read_bytes()
        marker = self.output / "module-should-not-execute"
        try:
            module.write_bytes(original + f"\nopen({str(marker)!r}, 'w').close()\n".encode())
            self.assertEqual(self.state_of(direct=True), "bootstrap_denied")
            self.assertFalse(marker.exists())
        finally:
            module.write_bytes(original)
        self.assertEqual(self.state_of(fault="ack_lost"), "unconfirmed")
        self.assertEqual(self.state_of(), "already_claimed")
        self.assertEqual(self.state_of("status", direct=True), "completed")
        (self.attempt / "clone/master.db").write_bytes(b"forged clone")
        self.assertEqual(self.state_of("status", direct=True), "unconfirmed")

    def test_both_locks_survive_owner_exit_with_backup_child(self):
        self.assertIsNone(self.invoke(fault="child_survives"))
        for lock in (self.release_lock, self.backup_lock):
            with lock.open("rb") as stream:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wait = time.monotonic() + 5
        for lock in (self.release_lock, self.backup_lock):
            with lock.open("rb") as stream:
                while True:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= wait:
                            raise
                        time.sleep(0.02)
        self.assertEqual(self.state_of("status", direct=True), "unconfirmed")
        self.assertEqual(self.state_of(), "already_claimed")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    unittest.main(verbosity=2)
