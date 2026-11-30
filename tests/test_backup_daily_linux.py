"""Disposable Linux integration; no host paths, daemon or databases are mounted."""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup_one_shot_linux as fixtures  # noqa: E402

database, put = fixtures.database, fixtures.put

DAY = int(datetime(2026, 11, 25, 3, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
LAUNCH = """
import sys
sys.path.insert(0, sys.argv.pop(1))
from deploy.backup import daily
now, fault = sys.argv.pop(1), sys.argv.pop(1)
daily.time.time = lambda: int(now)
# This container has no systemd-managed cron unit. Only its observation is stubbed.
daily.DailySite.daemon = lambda self, paused=False: 2
daily.cron_parent = lambda pid, job: fault != 'manual'
if fault == 'release_preflight':
    site = daily.DailySite(sys.argv[sys.argv.index('--approval-sha256') + 1])
    try:
        with site.lock(acquire=True):
            raise AssertionError('parent release preflight did not hold the backup flock')
    except daily.gov.Difference as error:
        assert str(error) == 'lock_busy', error
if fault == 'verify':
    def reject(path):
        raise daily.gov.Difference('restore_check')
    daily.snap.verify_snapshot = reject
if fault == 'abort':
    import os
    daily.snap.copy_database = lambda *a, **kw: os._exit(42)
from deploy.backup.entry import main
sys.exit(main())
"""


@unittest.skipUnless(fixtures.ENABLED, "disposable container only")
class BackupDailyLinux(unittest.TestCase):
    # Reuse only the protected synthetic topology, not the one-shot assertions.
    set_state = fixtures.BackupOnceLinux.set_state
    approve = fixtures.BackupOnceLinux.approve
    protected_state = fixtures.BackupOnceLinux.protected_state

    @classmethod
    def setUpClass(cls):
        fixtures.BackupOnceLinux.setUpClass.__func__(cls)

    def setUp(self):
        from deploy.backup import daily

        self.daily = daily
        self.cron.write_bytes(self.preimage.read_bytes())
        self.guard = daily.DailySite.guard_location()
        self.guard.unlink(missing_ok=True)
        stage = Path(self.manifest["staging"]) / "daily"
        stage.mkdir(parents=True, mode=0o700, exist_ok=True)
        for path in stage.iterdir():
            path.unlink()
        fixtures.BackupOnceLinux.setUp(self)
        for idx, path in enumerate([self.master, *self.paths]):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE backup_identity(idx INTEGER)")
                db.execute("INSERT INTO backup_identity VALUES (?)", (idx,))
        self.once_artifact = put(self.attempt / "backup/master.db", b"retained once")
        self.result = self.output.parent / "daily"
        self.result.mkdir(mode=0o700)
        policy = {key: self.policy[key] for key in (
            "schema", "installed_head", "site_sha256", "sqlite_sha256", "python_sha256",
            "base", "legacy", "registered", "source_acl_sha256", "min_free_bytes",
        )}
        policy["tool_sha256"] = self.once.tool_sha(daily=True)
        policy["prior"] = "direct"
        policy["prior_guard_sha256"] = None
        policy["once_output"] = self.policy["output"]
        policy["output"] = {"path": str(self.result), "identity": self.once.snap.identity(self.result.stat())}
        # Daily ACL coverage excludes all unregistered files.
        policy["source_acl_sha256"] = self.once.access_identity([
            self.source, self.warehouses, self.master, *self.paths, self.cold, self.link,
        ])
        put(daily.POLICY, self.once.canonical(policy))
        self.daily_pin = self.once.file_sha(daily.POLICY)

    def invoke(self, op, *, now=DAY, fault="", direct=False):
        prefix = [sys.executable, "-I", "-S", "-B"]
        entry = self.once.AUTHORITY / "deploy/backup/entry.py"
        command = prefix + ([str(entry)] if direct else [
            "-c", LAUNCH, str(self.once.AUTHORITY), str(now), fault,
        ])
        proc = subprocess.run(command + ["daily-" + op, "--approval-sha256", self.daily_pin],
                              env={}, text=True, capture_output=True, timeout=30)
        self.assertEqual(proc.stderr, "", proc)
        return proc.returncode, json.loads(proc.stdout) if proc.stdout else {}

    def install(self):
        for op in ("stage", "adopt"):
            rc, proof = self.invoke(op, now=DAY - 3600)
            self.assertEqual(rc, 0, proof)

    def test_complete_sqlite_readback_idempotence_and_withdraw(self):
        self.install()
        before = self.protected_state()
        self.assertIn("not_executed", self.invoke("check")[1]["differences"])
        rc, receipt = self.invoke("run")
        self.assertEqual(rc, 0, receipt)
        self.assertEqual(receipt["verified_files"], 8)
        self.assertEqual(receipt["registered_warehouses"], 7)
        self.assertEqual(receipt["execution"], "natural")
        print("synthetic_daily_stdout=" + json.dumps(receipt, sort_keys=True))
        self.assertEqual(self.invoke("readback")[1]["receipt"], receipt)
        self.assertEqual(self.invoke("run", now=DAY + 1), (0, receipt))
        published = self.result / "latest"
        self.assertEqual({p.name for p in (published / "warehouses").iterdir()}, set(self.names))
        paths = [published / "master.db", *(published / "warehouses" / n for n in self.names)]
        for idx, path in enumerate(paths):
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(db.execute("SELECT length(v) FROM probe").fetchone(), (680000,))
                self.assertEqual(db.execute("SELECT idx FROM backup_identity").fetchone(), (idx,))
        print("synthetic_sqlite_readback=master:ok,registered_warehouses:7/7,"
              "excluded_warehouses_copied:0,distinct_payload_markers:8/8")
        self.assertEqual(self.protected_state(), before)
        self.assertIn("not_due", self.invoke("check", now=DAY - 1)[1]["differences"])
        self.assertIn("not_executed", self.invoke("check", now=DAY + 86400)[1]["differences"])
        self.assertIn("receipt_time", self.invoke("check", now=DAY - 86400)[1]["differences"])
        self.assertEqual(self.invoke("withdraw", now=DAY + 3600)[0], 0)
        self.assertEqual(self.cron.read_bytes(), self.preimage.read_bytes())
        self.assertEqual(self.once_artifact.read_bytes(), b"retained once")
        self.assertEqual((self.legacy / "latest/master.db").read_bytes(), b"legacy private fixture")
        self.assertTrue(published.is_symlink())

    def test_old_duplicate_and_non_daemon_route_rejected(self):
        self.assertIn("cron_command", self.invoke("check")[1]["differences"])
        self.install()
        rc, receipt = self.invoke("run", fault="manual")
        self.assertNotEqual(rc, 0, receipt)
        self.assertIn("cron_origin", receipt["differences"])
        self.assertNotEqual(self.invoke("run", direct=True)[0], 0)
        guard = subprocess.run([str(self.guard)], env={"DAILYCHECK_DB_DIR": "/not-authority"},
                               text=True, capture_output=True, timeout=30)
        self.assertEqual(guard.stderr, "")
        self.assertNotEqual(guard.returncode, 0)
        self.assertEqual(json.loads(guard.stdout)["release"], self.policy["installed_head"])
        duplicate = put(self.cron.with_name("duplicate-backup"),
                        self.preimage.read_bytes(), 0o644)
        try:
            self.assertIn("duplicate_entry", self.invoke("run")[1]["differences"])
        finally:
            duplicate.unlink()
        self.assertFalse((self.result / "latest").exists())

    def test_real_migration_flock_and_bad_verify_keep_prior_latest(self):
        self.install()
        self.assertEqual(self.invoke("run")[0], 0)
        previous = os.readlink(self.result / "latest")
        site = self.daily.gov.Site(self.site_hash)
        with site.lock(acquire=True) as fd:
            self.assertEqual(self.once.snap.identity(os.fstat(fd)), site.config["lock_identity"])
            self.assertEqual(self.invoke("run", now=DAY + 86400)[0], 75)
            with self.backup_lock.open("rb") as stream, self.assertRaises(BlockingIOError):
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.invoke("run", now=DAY + 86400, fault="verify")[1]["status"],
                         "restore_check")
        self.assertEqual(os.readlink(self.result / "latest"), previous)
        self.assertEqual(self.invoke("run", now=DAY + 86401)[1]["status"], "restore_check")
        self.assertIn("restore_check", self.invoke("check", now=DAY + 86430)[1]["differences"])
        rc, result = self.invoke("retry", now=DAY + 86460)
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["execution"], "retry")
        self.assertIn("not_natural", self.invoke("check", now=DAY + 86500)[1]["differences"])

    def test_missing_registration_missing_file_and_unapproved_external(self):
        self.install()
        with closing(sqlite3.connect(self.master)) as db, db:
            db.execute("DELETE FROM warehouses WHERE db_path=?", (str(self.link),))
        failure = self.invoke("run")[1]
        self.assertEqual(failure["status"], "inventory")
        self.assertIsNone(failure["registered_warehouses"])
        self.assertEqual(failure["verified_files"], 0)
        with closing(sqlite3.connect(self.master)) as db, db:
            db.execute("INSERT INTO warehouses VALUES(?)", (str(self.link),))
        missing = self.paths[0].with_suffix(".hidden")
        self.paths[0].rename(missing)
        self.assertEqual(self.invoke("retry", now=DAY + 60)[1]["status"], "registered_missing")
        missing.rename(self.paths[0])
        alternate = self.cold / "alternate.db"
        database(alternate)
        self.link.unlink()
        self.link.symlink_to(alternate)
        self.assertEqual(self.invoke("retry", now=DAY + 120)[1]["status"], "source_identity")
        self.assertFalse((self.result / "latest").exists())

    def test_corrupt_source_integrity_fails_before_publication(self):
        self.install()
        self.paths[1].write_bytes(b"synthetic non-database retaining physical identity")
        rc, failure = self.invoke("run")
        self.assertNotEqual(rc, 0)
        self.assertEqual(failure["status"], "source_integrity")
        self.assertEqual(failure["registered_warehouses"], 7)
        self.assertEqual(failure["verified_files"], 0)
        self.assertFalse((self.result / "latest").exists())

    def test_interruption_and_tampered_snapshot_never_read_healthy(self):
        self.install()
        self.assertEqual(self.invoke("run", fault="abort"), (42, {}))
        self.assertIn("unconfirmed", self.invoke("check")[1]["differences"])
        self.assertIn("unconfirmed", self.invoke("run", now=DAY + 1)[1]["differences"])
        self.assertEqual(self.invoke("retry", now=DAY + 60)[0], 0)
        (self.result / "latest/master.db").write_bytes(b"damaged")
        self.assertIn("receipt_seal", self.invoke("check", now=DAY + 61)[1]["differences"])

    def test_guarded_preimage_and_real_migration_entry(self):
        gov = self.daily.gov
        site = gov.Site(self.site_hash)
        guarded = site.cron()
        self.cron.write_bytes(guarded)
        old_guard = put(site.path("guard"), site.guard(), 0o755)
        try:
            policy = json.loads(self.daily.POLICY.read_bytes())
            policy.update(prior="guarded", prior_guard_sha256=self.once.file_sha(old_guard))
            put(self.daily.POLICY, self.once.canonical(policy))
            self.daily_pin = self.once.file_sha(self.daily.POLICY)
            self.install()
            target = {"head": "b" * 40}
            profile = {"backup_governance": {
                "target": gov.digest(target), "scope": "migration", "site_sha256": self.site_hash,
                "daily_approval_sha256": self.daily_pin, "window": [],
            }}
            command = subprocess.run

            def preflight(argv, **options):
                self.assertEqual(argv[4:6], [gov.DAILY_ENTRY, "daily-preflight"])
                return command([*argv[:4], "-c", LAUNCH, str(self.once.AUTHORITY),
                                str(DAY - 3600), "", *argv[5:]], **options)

            with (patch.object(gov, "release_window"), patch.object(gov.subprocess, "run", preflight),
                  gov.release_guard(profile, target, self.fail) as fd):
                self.assertEqual(self.once.snap.identity(os.fstat(fd)), site.config["lock_identity"])
                with self.assertRaisesRegex(gov.Difference, "lock_busy"), site.lock(acquire=True):
                    self.fail("unexpected competing lock")
            self.assertEqual(self.invoke("withdraw", now=DAY + 3600)[0], 0)
            self.assertEqual(self.cron.read_bytes(), guarded)
            self.assertEqual(old_guard.read_bytes(), site.guard())
        finally:
            old_guard.unlink()

    def test_release_preflight_verifies_today_published_receipt_under_real_flock(self):
        self.install()
        gov, daily = self.daily.gov, self.daily
        target = {"head": "b" * 40}  # App release H is not the installed daily authority H.
        command = subprocess.run

        def probe(now, difference=None):
            profile = {"backup_governance": {
                "target": gov.digest(target), "scope": "migration", "site_sha256": self.site_hash,
                "daily_approval_sha256": self.daily_pin, "window": [now - 1, now + 1500],
            }}
            reported = []

            def preflight(argv, **options):
                self.assertEqual(argv[4:6], [gov.DAILY_ENTRY, "daily-preflight"])
                result = command([*argv[:4], "-c", LAUNCH, str(self.once.AUTHORITY), str(now),
                                  "release_preflight", *argv[5:]], **options)
                if difference == "source_identity":
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(json.loads(result.stdout)["differences"], ["source_identity"])
                return result

            def guarded():
                with gov.release_guard(profile, target, lambda **row: reported.append(row)) as fd:
                    self.assertEqual(self.once.snap.identity(os.fstat(fd)),
                                     gov.Site(self.site_hash).config["lock_identity"])

            with (patch.object(gov.time, "time", return_value=now),
                  patch.object(gov.subprocess, "run", preflight),
                  self.once.release_lock(self.release_lock, self.policy["attempt_lock"])):
                if difference:
                    with self.assertRaisesRegex(gov.Difference, "^backup_drift$"):
                        guarded()
                else:
                    guarded()
            self.assertEqual(reported, [{"backup_check": gov.result([difference])}]
                             if difference else [])

        probe(DAY - 3600)  # Before 03:00, no same-day success.
        probe(DAY + 3600)  # First deployment after 03:00, no success claim.
        self.assertEqual(self.invoke("run", fault="verify")[1]["status"], "restore_check")
        probe(DAY + 3600)  # Failed attempt alone is not a publish claim.
        self.assertEqual(self.invoke("retry", now=DAY + 60)[0], 0)
        probe(DAY + 3600)  # Valid covered snapshot, even if not a naturally scheduled success.
        self.assertIn("not_natural", self.invoke("check", now=DAY + 3600)[1]["differences"])
        next_day = DAY + 86400
        probe(next_day + 3600)  # Yesterday's success is not a claim for today.
        self.assertEqual(self.invoke("run", now=next_day)[0], 0)
        probe(next_day + 3600)
        latest = (self.result / "latest").resolve()
        meta = latest / daily.META
        seal = latest / self.once.snap.SEAL
        master = latest / "master.db"
        original_meta, original_seal, original_master = (
            path.read_bytes() for path in (meta, seal, master)
        )
        row = json.loads(original_meta)
        row["verified_files"] = 7
        meta.write_bytes(self.once.canonical(row))
        # Internally consistent seal: this targets semantic receipt validation.
        site = daily.DailySite(self.daily_pin)
        seal.write_bytes(self.once.snap.verified_manifest(
            site, latest, site.names, metadata=(daily.META,),
        ))
        probe(next_day + 3600, "receipt_coverage")
        meta.write_bytes(original_meta)
        seal.write_bytes(original_seal)

        original_policy = daily.POLICY.read_bytes()
        new_policy = dict(site.policy, installed_head="c" * 40)
        put(daily.POLICY, self.once.canonical(new_policy))
        self.daily_pin = self.once.file_sha(daily.POLICY)
        put(self.guard, daily.DailySite(self.daily_pin).guard(), 0o755)
        probe(next_day + 3600, "receipt_version")
        put(daily.POLICY, original_policy)
        self.daily_pin = self.once.file_sha(daily.POLICY)
        put(self.guard, site.guard(), 0o755)

        master.write_bytes(b"tampered synthetic snapshot")
        probe(next_day + 3600, "receipt_seal")
        master.write_bytes(original_master)
        seal.unlink()
        probe(next_day + 3600, "receipt_seal")
        put(seal, original_seal)
        probe(next_day + 3600)

        # Change the approved physical root into a symlink without changing protected policy.
        moved = self.source.with_name("moved-source")
        self.source.rename(moved)
        self.source.symlink_to(moved, target_is_directory=True)
        try:
            probe(next_day + 3600, "source_identity")
        finally:
            self.source.unlink()
            moved.rename(self.source)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    unittest.main(verbosity=2)
