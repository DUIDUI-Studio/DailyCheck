import json
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.backup import coverage_status as monitor
from deploy.backup import snapshots as backup
from deploy.backup.governance import MANIFEST, Difference, Site, sha

NOW = 1795546800
DAY = 86400
SQLITE_CLI = Path("/usr/bin/sqlite3")
HAS_SQLITE_CLI = SQLITE_CLI.is_file()
BACKUP_COMMAND = re.compile(r'\.backup "(?P<path>(?:\\.|[^"\\])*)"\Z')


class _BackupSubprocessProxy:
    """Test-local proxy: only rewrite fixed sqlite3 .backup calls when CLI is absent."""

    def __init__(self, *, adapt):
        self.adapt = adapt

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, command, **kwargs):
        if (not self.adapt or not isinstance(command, (list, tuple))
                or len(command) < 7 or command[0] != "/usr/bin/sqlite3"
                or "-readonly" not in command):
            return subprocess.run(command, **kwargs)
        try:
            source = Path(command[command.index("-readonly") + 1])
            match = BACKUP_COMMAND.fullmatch(command[-1])
        except (ValueError, TypeError, IndexError):
            return subprocess.run(command, **kwargs)
        if match is None:
            return subprocess.run(command, **kwargs)
        target = Path(match["path"].replace('\\"', '"').replace("\\\\", "\\"))
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)) as src:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
        return subprocess.CompletedProcess(command, 0)


def private(path, raw):
    path.write_bytes(raw)
    path.chmod(0o600)


def database(path, value, registrations=()):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE fixture (value TEXT NOT NULL)")
        connection.execute("INSERT INTO fixture VALUES (?)", (value,))
        if registrations:
            connection.execute("CREATE TABLE warehouses (db_path TEXT NOT NULL)")
            connection.executemany("INSERT INTO warehouses VALUES (?)",
                                   [(name,) for name in registrations])


def record(path):
    return {"path": str(path), "identity": backup.identity(path.stat())}


def install(fixture):
    raw = json.dumps(fixture.policy).encode()
    private(fixture.site.locate(backup.POLICY), raw)
    return sha(raw)


@pytest.fixture
def realm(tmp_path, monkeypatch):
    # Hosted CI image sha256:2ab572f1… has Python sqlite3 but no fixed CLI.
    # Keep production copy_database on /usr/bin/sqlite3; adapt only this fixture.
    if not HAS_SQLITE_CLI:
        monkeypatch.setattr(backup, "subprocess", _BackupSubprocessProxy(adapt=True))
    root = tmp_path.resolve()
    root.chmod(0o700)
    lock = root / MANIFEST["lock"].lstrip("/")
    lock.parent.mkdir(parents=True)
    private(lock, b"")
    authority = root / MANIFEST["site"].lstrip("/")
    authority.parent.mkdir(parents=True)
    site_record = {"release": "a" * 40, "preimage_sha256": "b" * 64,
                   "cron_executable_sha256": "c" * 64,
                   "payload_sha256": "d" * 64,
                   "lock_identity": backup.identity(lock.stat())}
    raw = json.dumps(site_record).encode()
    private(authority, raw)
    site = Site(sha(raw), fixture=root)
    base, data, old, output, correction = (root / role for role in (
        "app", "live", "old", "legacy-output", "correction-output"
    ))
    for directory in (base, data, old, output, correction):
        directory.mkdir(mode=0o700)
    warehouses = data / "warehouses"
    warehouses.mkdir()
    master = data / "master.db"
    names = [f"registered-{number}.db" for number in range(7)]
    stores = {name: warehouses / name for name in names}
    # The sole overlap in this fixture is registered. Site evidence does not classify it.
    external = root / "cold" / "archive.db"
    external.parent.mkdir()
    stores[names[-1]].symlink_to(external)
    stores[names[-1]] = external
    for name, path in stores.items():
        database(path, name)
    excluded = warehouses / "unregistered.db"
    database(excluded, "unregistered")
    database(master, "master", [*(f"db/warehouses/{name}" for name in names[:-1]),
                                 str(warehouses / names[-1])])
    (old / "shared.db").symlink_to(stores[names[0]])
    for number in range(2):
        database(old / f"old-{number}.db", f"old-{number}")
    policy = {"schema": 1, "release": site_record["release"],
              "lock_identity": site_record["lock_identity"], "base": record(base),
              "data": record(data), "master": record(master), "output": record(correction),
              "warehouse_root": record(warehouses), "legacy_output": record(output),
              "warehouses": {name: record(path) for name, path in stores.items()},
              "excluded": {excluded.name: record(excluded)}}
    fixture = SimpleNamespace(site=site, lock=lock, policy=policy, master=master, old=old,
                              stores=stores, data=data, output=output, correction=correction,
                              excluded=excluded)
    fixture.pin = install(fixture)
    return fixture


def values(path):
    with closing(backup.read_only(path)) as connection:
        return connection.execute("SELECT value FROM fixture").fetchall()


def legacy(realm, fd, now=NOW):
    return backup.compatibility(realm.site, realm.master, realm.old, realm.output, fd=fd, now=now)


def corrected(realm, fd, now=NOW):
    return backup.corrected(realm.site, realm.pin, fd=fd, now=now)


def test_four_legacy_files_vs_eight_corrected_and_restore_readback(realm):
    live = {tuple(row["identity"]) for row in (
        *realm.policy["warehouses"].values(), *realm.policy["excluded"].values()
    )}
    old = {tuple(backup.identity(path.stat())) for path in realm.old.glob("*.db")}
    assert (len(old), len(live), len(old & live)) == (3, 8, 1)
    with realm.site.lock(acquire=True) as fd:
        legacy_out = legacy(realm, fd)
        result = corrected(realm, fd)
    assert len(list(legacy_out.glob("warehouses/*.db"))) == 3
    assert values(legacy_out / "master.db") == [("master",)]
    assert result == {"schema": 1, "check": "dailycheck_backup_coverage", "observed_at": NOW,
                      "producer": "synthetic_fixture",
                      "code": "ok", "snapshot_started": True, "master_copied": True,
                      "expected_warehouses": 7, "copied_warehouses": 7, "excluded_warehouses": 1}
    target = realm.correction / "latest"
    assert (realm.output / "latest").resolve() == legacy_out
    assert values(target / "master.db") == [("master",)]
    for name in realm.stores:
        assert values(target / "warehouses" / name) == [(name,)]
    assert not (target / "warehouses" / realm.excluded.name).exists()
    assert sorted(p.name for p in (target / "warehouses").iterdir()) == sorted(realm.stores)


def test_legacy_missing_skips_and_same_directory_reuse(realm, capsys):
    realm.master.unlink()
    (realm.old / "not-a-file.db").mkdir()
    (realm.old / "dangling.db").symlink_to(realm.old / "absent.db")
    (realm.old / ".hidden.db").touch()
    existing = realm.output / backup.stamp(NOW)
    existing.mkdir(mode=0o700)
    (existing / "untouched").touch()
    with realm.site.lock(acquire=True) as fd:
        assert legacy(realm, fd) == existing
        with pytest.raises(Difference, match="output"):
            legacy(realm, fd)
    assert (existing / "untouched").exists()
    assert not (existing / "master.db").exists()
    assert len(list(existing.glob("warehouses/*.db"))) == 3
    assert (realm.output / "backup.log").read_text().splitlines() == [
        "master_missing", "warehouse_copied", "warehouse_copied", "warehouse_copied", "done",
    ]
    assert capsys.readouterr().out.endswith("done\n")


def test_committed_wal_content_restores_without_checkpointing_source(realm):
    source = next(iter(realm.stores.values()))
    with closing(sqlite3.connect(source)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE fixture SET value = 'committed in WAL'")
        writer.commit()
        main_before = source.read_bytes()
        wal = source.with_name(source.name + "-wal")
        wal_before = wal.read_bytes()
        with realm.site.lock(acquire=True) as fd:
            assert corrected(realm, fd)["code"] == "ok"
        assert source.read_bytes() == main_before and wal.read_bytes() == wal_before
        assert values(realm.correction / "latest" / "warehouses" / source.name) == [
            ("committed in WAL",),
        ]


def test_legacy_retention_whole_days_and_narrow_targets(realm, capsys):
    def directory(seconds, age):
        path = realm.output / backup.stamp(NOW + seconds)
        path.mkdir(mode=0o700)
        database(path / "master.db", "expired fixture")
        os.utime(path, (NOW - age, NOW - age))
        return path

    threshold = directory(-1, 8 * DAY - 1)
    expired = directory(-2, 8 * DAY)
    previous = directory(-3, 9 * DAY)
    unsafe = directory(-4, 9 * DAY)
    os.link(realm.master, unsafe / "foreign.db")
    os.utime(unsafe, (NOW - 9 * DAY, NOW - 9 * DAY))
    linked = realm.output / backup.stamp(NOW - 5)
    linked.symlink_to(realm.old)
    unrelated = realm.output / "not-a-snapshot"
    unrelated.mkdir()
    os.utime(unrelated, (NOW - 9 * DAY, NOW - 9 * DAY))
    (realm.output / "latest").symlink_to(previous)
    with realm.site.lock(acquire=True) as fd:
        published = legacy(realm, fd)
    assert not expired.exists()
    assert all(path.exists() for path in (threshold, previous, unsafe, linked, unrelated))
    assert values(realm.master) == [("master",)]
    assert (realm.output / "latest").resolve() == published
    assert capsys.readouterr().out.endswith("retention_failed\ndone\n")


def test_legacy_sqlite_failure_keeps_latest_and_rerun_repairs(realm):
    with realm.site.lock(acquire=True) as fd:
        previous = legacy(realm, fd)
        bad = realm.old / "z-bad.db"
        bad.write_text("malformed database")
        with pytest.raises(Difference, match="copy_failed"):
            legacy(realm, fd, NOW + 1)
        assert (realm.output / "latest").resolve() == previous
        failed = realm.output / backup.stamp(NOW + 1)
        assert len(list(failed.glob("warehouses/*.db"))) == 3
        assert (realm.output / "backup.log").read_text().count("done\n") == 1
        bad.unlink()
        database(bad, "repaired")
        assert legacy(realm, fd, NOW + 1) == failed
        assert values(failed / "warehouses/z-bad.db") == [("repaired",)]


@pytest.mark.parametrize(("fault", "code"), [
    ("missing_master", "master_missing"), ("missing_registered", "registered_missing"),
    ("missing_registration", "registered_missing"), ("identity", "inventory"),
    ("extra", "inventory"), ("alias", "inventory"), ("hardlink", "inventory"),
    ("untrusted_sidecar", "inventory"), ("wrong_pin", "authority"), ("overlap_output", "inventory"),
    ("legacy_output", "inventory"),
])
def test_correction_rejects_unapproved_inventory_before_writes(realm, fault, code):
    first, second, *_, external = realm.stores.values()
    if fault == "missing_master":
        realm.master.unlink()
    if fault == "missing_registered":
        external.unlink()
    if fault == "missing_registration":
        with closing(sqlite3.connect(realm.master)) as connection, connection:
            connection.execute("DELETE FROM warehouses WHERE db_path LIKE '%registered-0.db'")
    if fault == "identity":
        first.rename(first.with_suffix(".old"))
        database(first, "replacement")
    if fault == "extra":
        database(realm.data / "warehouses/surprise.db", "surprise")
    if fault == "alias":
        with closing(sqlite3.connect(realm.master)) as connection, connection:
            connection.execute("UPDATE warehouses SET db_path = './' || db_path "
                               "WHERE db_path LIKE 'db/%'")
    if fault == "hardlink":
        second.unlink()
        os.link(first, second)
        realm.policy["warehouses"][second.name] = record(second)
        realm.pin = install(realm)
    if fault == "untrusted_sidecar":
        first.with_name(first.name + "-wal").symlink_to(second)
    if fault == "wrong_pin":
        realm.pin = "0" * 64
    if fault == "overlap_output":
        realm.data.chmod(0o700)
        realm.policy["output"] = record(realm.data)
        realm.pin = install(realm)
    if fault == "legacy_output":
        realm.policy["output"] = record(realm.output)
        realm.pin = install(realm)
    with realm.site.lock(acquire=True) as fd:
        result = corrected(realm, fd)
    assert result["code"] == code
    assert result["snapshot_started"] is False
    assert not list(realm.correction.iterdir())


def test_partial_unsealed_readable_set_cannot_be_published_or_used_for_undo(realm, monkeypatch):
    real_inventory = backup.inventory
    with realm.site.lock(acquire=True) as fd:
        assert corrected(realm, fd)["code"] == "ok"
        previous = (realm.correction / "latest").resolve()
        calls = 0

        def fail_end_check(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise Difference("inventory")
            return real_inventory(*args)

        with monkeypatch.context() as patch:
            patch.setattr(backup, "inventory", fail_end_check)
            failed = corrected(realm, fd, NOW + 1)
        assert failed["code"] == "inventory"
        assert failed["master_copied"] and failed["copied_warehouses"] == 7
        partial = realm.correction / backup.stamp(NOW + 1)
        assert values(partial / "master.db") == [("master",)]
        assert len(list(partial.glob("warehouses/*.db"))) == 7
        assert not (partial / backup.SEAL).exists()
        assert (realm.correction / "latest").resolve() == previous
        assert corrected(realm, fd, NOW + 1)["code"] == "output"
        assert corrected(realm, fd, NOW + 2)["code"] == "ok"
        current = (realm.correction / "latest").resolve()
        with pytest.raises(FileNotFoundError):
            backup.undo(realm.site, realm.pin, current=record(current), prior=record(partial),
                        prior_seal="0" * 64, fd=fd)
        assert (realm.correction / "latest").resolve() == current
        good = sha((previous / backup.SEAL).read_bytes())
        with pytest.raises(Difference, match="output"):
            backup.undo(realm.site, realm.pin, current=record(current), prior=record(previous),
                        prior_seal="0" * 64, fd=fd)
        prior_master = previous / "master.db"
        original = prior_master.read_bytes()
        prior_master.write_bytes(original + b"changed")
        with pytest.raises(Difference, match="output"):
            backup.undo(realm.site, realm.pin, current=record(current), prior=record(previous),
                        prior_seal=good, fd=fd)
        assert (realm.correction / "latest").resolve() == current
        prior_master.write_bytes(original)
        backup.undo(realm.site, realm.pin, current=record(current), prior=record(previous),
                    prior_seal=good, fd=fd)
    assert (realm.correction / "latest").resolve() == previous
    assert current.is_dir() and partial.is_dir()


def test_copy_and_integrity_errors_keep_previous_set(realm, monkeypatch):
    second = list(realm.stores.values())[1]
    with realm.site.lock(acquire=True) as fd:
        assert corrected(realm, fd)["code"] == "ok"
        previous = (realm.correction / "latest").resolve()
        second.write_text("corrupt")
        result = corrected(realm, fd, NOW + 1)
        assert result["code"] == "copy_failed" and result["copied_warehouses"] == 1
        assert result["master_copied"] and result["snapshot_started"]
        assert (realm.correction / "latest").resolve() == previous
        second.unlink()
        database(second, "replacement")
        realm.policy["warehouses"][second.name] = record(second)
        realm.pin = install(realm)
        def fail_integrity(path):
            raise Difference("restore_check")

        monkeypatch.setattr(backup, "verify_snapshot", fail_integrity)
        assert corrected(realm, fd, NOW + 2)["code"] == "restore_check"
        assert (realm.correction / "latest").resolve() == previous


@pytest.mark.skipif(
    not HAS_SQLITE_CLI,
    reason="requires fixed production sqlite3 CLI at /usr/bin/sqlite3",
)
def test_sqlite_child_keeps_guard_lock_after_launcher_exits(realm, monkeypatch):
    run = subprocess.run
    children = []
    marker = realm.site.root / "child-alive"
    seen = []

    def interrupted(command, **kwargs):
        passed, = kwargs["pass_fds"]
        script = (
            "import fcntl,os,sys,time; "
            "fd = int(sys.argv[1]); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB); "
            "open(sys.argv[2], 'w').close(); time.sleep(30)"
        )
        child = subprocess.Popen([sys.executable, "-B", "-c", script, str(passed), str(marker)],
                                 pass_fds=(passed,))
        children.append(child)
        ready = "import pathlib,sys,time\nfor _ in range(500):\n if pathlib.Path(sys.argv[1]).exists(): sys.exit(0)\n time.sleep(.01)\nsys.exit(1)"
        run([sys.executable, "-B", "-c", ready, str(marker)], check=True, timeout=6)
        seen.extend(command)
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(backup.subprocess, "run", interrupted)
    try:
        with realm.site.lock(acquire=True) as fd:
            assert corrected(realm, fd)["code"] == "copy_failed"
        # The parent has closed its copy of the FD. The managed backup child
        # can still veto an independent attempt, until the child terminates.
        assert seen[0] == "/usr/bin/sqlite3" and seen[-1].startswith(".backup ")
        with pytest.raises(Difference, match="lock_busy"), realm.site.lock(acquire=True):
            pytest.fail("guard lock released while its backup child was alive")
    finally:
        for child in children:
            child.terminate()
            child.wait(timeout=6)
    with realm.site.lock(acquire=True):
        pass
    with realm.lock.open("rb") as wrong, realm.site.lock(acquire=True):
        assert corrected(realm, wrong.fileno())["code"] == "authority"


def test_fixture_stdlib_backup_proxy_when_cli_absent(realm, monkeypatch, tmp_path):
    monkeypatch.setattr(backup, "subprocess", _BackupSubprocessProxy(adapt=True))
    source = tmp_path / "source.db"
    database(source, "adapter")
    destination = tmp_path / "dest.db"
    with realm.site.lock(acquire=True) as fd:
        backup.copy_database(source, destination, fd)
    with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT value FROM fixture").fetchone() == ("adapter",)


def test_publication_sync_failure_has_distinct_uncertain_state(realm, monkeypatch):
    sync = backup.sync_dir

    def fail_after_replace(path):
        if path == realm.correction and (path / "latest").is_symlink():
            raise OSError("test: root sync failed after rename")
        sync(path)

    with realm.site.lock(acquire=True) as fd:
        monkeypatch.setattr(backup, "sync_dir", fail_after_replace)
        result = corrected(realm, fd)
    assert result["code"] == "publication_uncertain"
    assert result["copied_warehouses"] == 7
    assert (realm.correction / "latest").is_symlink()


def test_read_only_consumer_validates_and_delivers_once_then_silent(realm):
    path = realm.site.root / "coverage.json"

    def inspect(now=NOW):
        return monitor.inspect(path, publisher=os.geteuid(), anchor=realm.site.root, now=now,
                               max_age=1800, expected=7)

    assert inspect().code == "missing"
    realm.pin = "0" * 64
    with realm.site.lock(acquire=True) as fd:
        failed = corrected(realm, fd)
        realm.pin = install(realm)
        success = corrected(realm, fd, NOW + 1)
    private(path, json.dumps(failed).encode())
    assert inspect(NOW + 1801).code == "stale"
    anomaly = inspect()
    assert anomaly == monitor.Status("authority", (0, 0, 0))
    delivered = []

    def sink(status):
        delivered.append(status)
        return True

    assert monitor.deliver_once(anomaly, None, lambda _: False) is None
    acknowledged = monitor.deliver_once(anomaly, None, sink)
    assert monitor.deliver_once(anomaly, acknowledged, sink) == acknowledged
    assert delivered == [anomaly]
    temp = path.with_suffix(".pending")
    private(temp, json.dumps(success).encode())
    temp.replace(path)
    assert inspect().code == "untrusted"  # future clock
    assert monitor.deliver_once(inspect(NOW + 1), acknowledged, sink) is None
    assert delivered == [anomaly]
    private(path, json.dumps({**success, "private_path": str(realm.master)}).encode())
    assert inspect(NOW + 1) == monitor.Status("untrusted")
    private(path, json.dumps({**success, "producer": "production"}).encode())
    assert inspect(NOW + 1).code == "untrusted"
    private(path, json.dumps({**success, "expected_warehouses": 3, "copied_warehouses": 3}).encode())
    assert inspect(NOW + 1).code == "untrusted"
    private(path, json.dumps(success).encode())
    path.chmod(0o666)
    assert inspect(NOW + 1).code == "untrusted"
    path.rename(temp)
    path.symlink_to(temp)
    assert inspect(NOW + 1).code == "untrusted"
    path.unlink()
    os.mkfifo(path, 0o600)
    assert inspect(NOW + 1).code == "untrusted"
