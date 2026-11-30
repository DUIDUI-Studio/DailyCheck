import json
import select
import shlex
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from deploy.backup import governance as backup
from scripts.prod_agent import relay_vps
from scripts.prod_agent.relay_vps import Server

ORIGINAL = (
    b"# Synthetic custodied preimage.\n# Probe with a multibyte comment \xe5\xa4\x87\xe4\xbb\xbd.\n"
    b"SHELL = /bin/sh\nPATH = \"/usr/bin:/bin\"\n\n"
    b"  0\t3 * * * root /usr/local/bin/dailycheck-db-backup.sh  >> /fixture/backup.log 2>&1\n"
)
PAYLOAD = b"#!/bin/sh\nprintf 'started\\n'\nread -r release\n"
NOW = int(datetime(2026, 11, 25, 14, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
WINDOW = [NOW - 60, NOW + 1400]


def put(path, raw, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    path.chmod(mode)
    return path


@pytest.fixture
def site(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    manifest = backup.MANIFEST
    monkeypatch.setattr(backup.time, "time", lambda: NOW)
    role = lambda name: tmp_path / manifest[name].lstrip("/")  # noqa: E731
    put(role("payload"), PAYLOAD, 0o755)
    put(role("cron"), ORIGINAL)
    put(role("preimage"), ORIGINAL, 0o600)
    lock = put(role("lock"), b"", 0o600).stat()
    role("guard").parent.mkdir()
    role("staging").mkdir(mode=0o700)
    exe = put(role("cron_executable"), b"fixture cron", 0o755)
    proc = tmp_path / "proc/250"
    zone = b"synthetic zoneinfo, identical on host and inside cron"
    put(tmp_path / "etc/timezone", b"Asia/Shanghai\n")
    put(tmp_path / "usr/share/zoneinfo/Asia/Shanghai", zone)
    put(tmp_path / "etc/localtime", zone)
    put(proc / "root/etc/localtime", zone)
    put(proc / "environ", b"PATH=/usr/bin:/bin\0")
    put(proc / "cgroup", b"0::/system.slice/cron.service\n")
    (proc / "exe").symlink_to(exe)
    config = {"release": "a" * 40, "preimage_sha256": backup.sha(ORIGINAL),
              "cron_executable_sha256": backup.sha(exe.read_bytes()),
              "payload_sha256": backup.sha(PAYLOAD),
              "lock_identity": [lock.st_dev, lock.st_ino]}
    raw = json.dumps(config).encode()
    put(role("site"), raw, 0o600)
    pin = backup.sha(raw)
    instance = backup.Site(pin, fixture=tmp_path)
    status = {
        "cron.service": {"ActiveState": "inactive", "MainPID": "0", "LoadState": "loaded"},
        "crond.service": {"ActiveState": "inactive", "MainPID": "0", "LoadState": "not-found"},
    }
    monkeypatch.setattr(instance, "cron_status", status.__getitem__)
    return SimpleNamespace(instance=instance, status=status, proc=proc, pin=pin)


def start_scheduler(site):
    site.status["cron.service"].update(
        ActiveState="active", MainPID="250", SubState="running",
        ControlGroup="/system.slice/cron.service",
    )


@pytest.fixture
def installed(site):
    site.instance.stage()
    site.instance.transition()
    start_scheduler(site)
    return site


def test_staging_adopt_and_withdraw_are_exact_and_retryable(site):
    owner = site.instance
    cron = owner.path("cron")
    assert owner.stage() == owner.stage() == owner.receipt()
    assert cron.read_bytes() == ORIGINAL and not owner.path("guard").exists()
    assert owner.transition()["cron_readback_sha256"] == backup.sha(owner.cron())
    assert owner.transition()["cron_readback_sha256"] == backup.sha(owner.cron())
    assert cron.read_bytes() == ORIGINAL.replace(
        b"/usr/local/bin/dailycheck-db-backup.sh", b"/usr/local/sbin/dailycheck-backup-guard",
    )
    assert cron.read_bytes() == owner.cron()
    assert owner.path("guard").read_bytes() == owner.guard()
    assert owner.path("payload").read_bytes() == PAYLOAD
    assert owner.transition(withdraw=True)["cron_readback_sha256"] == backup.sha(ORIGINAL)
    assert owner.transition(withdraw=True)["cron_readback_sha256"] == backup.sha(ORIGINAL)
    assert cron.read_bytes() == ORIGINAL and owner.path("guard").read_bytes() == owner.guard()
    assert not list(cron.parent.glob(".dailycheck-backup.*"))


@pytest.mark.parametrize(("mutate", "code"), [
    (lambda raw: raw.replace(b"0\t3 ", b"30\t3 "), "cron_schedule"),
    (lambda raw: raw.replace(b"-backup-guard", b"-external"), "cron_command"),
    (lambda raw: raw.rstrip(b"\n"), "cron_format"),
    (lambda raw: b"CRON_TZ=UTC\n" + raw, "cron_format"),
    (lambda raw: b"# private marker\n" + raw, "cron_digest"),
    (lambda raw: raw.replace(b"/bin/sh", b'"/bin/sh -c"'), "cron_format"),
    (lambda raw: raw.replace(b"  >>", b" && /bin/false >>"), "cron_format"),
    (lambda raw: raw.replace(b"/fixture/backup.log", b"/fixture/backup%log"), "cron_format"),
    (lambda raw: raw + raw.splitlines(keepends=True)[-1], "cron_format"),
])
def test_schedule_drift_and_recovery(installed, mutate, code):
    owner = installed.instance
    cron = owner.path("cron")
    assert owner.differences() == []
    cron.write_bytes(mutate(owner.cron()))
    assert code in owner.differences()
    cron.write_bytes(owner.cron())
    assert owner.differences() == []


def test_content_lock_scheduler_and_duplicate_checks(installed):
    owner = installed.instance
    changed_lock = owner.path("lock")
    moved = changed_lock.rename(changed_lock.with_suffix(".original"))
    put(changed_lock, b"", 0o600)
    duplicate = put(owner.locate("/var/spool/cron/root"),
                    b"0 3 * * * /usr/local/bin/dailycheck-db-backup.sh\n")
    nested_spool = owner.locate("/var/spool/cron/crontabs")
    nested_spool.mkdir()
    nested_spool.chmod(0o1730)
    put(nested_spool / "another.user", b"# unrelated schedule\n", 0o600)
    owner.path("guard").write_bytes(owner.guard() + b"# drift\n")
    owner.path("payload").write_bytes(b"synthetic private value")
    (installed.proc / "environ").write_bytes(b"TZ=private timezone\0")
    assert owner.differences() == [
        "cron_timezone", "duplicate_entry", "guard_version", "lock_identity", "payload_digest",
    ]
    moved.replace(changed_lock)
    duplicate.unlink()
    owner.path("payload").write_bytes(PAYLOAD)
    owner.path("guard").write_bytes(owner.guard())
    (installed.proc / "environ").write_bytes(b"PATH=/usr/bin:/bin\0")
    assert owner.differences() == []


def test_site_payload_pin_required_and_bytes_must_match(site, tmp_path):
    owner = site.instance
    original = dict(owner.config)
    assert "payload_sha256" not in backup.MANIFEST
    assert original["payload_sha256"] == backup.sha(PAYLOAD)
    assert owner.guard().decode().count(original["payload_sha256"]) == 1
    owner.path("payload").write_bytes(PAYLOAD + b"# drift\n")
    with pytest.raises(backup.Difference, match="payload_digest"):
        owner.payload()
    owner.path("payload").write_bytes(PAYLOAD)
    owner.payload()
    incomplete = {key: value for key, value in original.items() if key != "payload_sha256"}
    put(owner.path("site"), json.dumps(incomplete).encode(), 0o600)
    with pytest.raises(backup.Difference, match="site_pin"):
        backup.Site(backup.sha(json.dumps(incomplete).encode()), fixture=tmp_path)
    bad = {**original, "payload_sha256": "not-a-digest"}
    put(owner.path("site"), json.dumps(bad).encode(), 0o600)
    with pytest.raises(backup.Difference, match="site_pin"):
        backup.Site(backup.sha(json.dumps(bad).encode()), fixture=tmp_path)
    swapped = {**original, "payload_sha256": "0" * 64}
    raw = json.dumps(swapped).encode()
    put(owner.path("site"), raw, 0o600)
    drifted = backup.Site(backup.sha(raw), fixture=tmp_path)
    with pytest.raises(backup.Difference, match="payload_digest"):
        drifted.payload()


def test_transition_blocks_unknown_inputs_and_live_scheduler(site):
    owner = site.instance
    owner.stage()
    start_scheduler(site)
    with pytest.raises(backup.Difference, match="scheduler_not_paused"):
        owner.transition()
    site.status["cron.service"].update(ActiveState="inactive", MainPID="0")
    cmdline = put(site.proc / "cmdline", backup.MANIFEST["payload"].encode() + b"\0")
    with pytest.raises(backup.Difference, match="backup_running"):
        owner.transition()
    cmdline.unlink()
    owner.path("cron").write_bytes(ORIGINAL.replace(b"Synthetic", b"Different"))
    with pytest.raises(backup.Difference, match="cron_preimage"):
        owner.transition()
    assert owner.path("cron").read_bytes() != ORIGINAL
    assert not owner.path("guard").exists()


def test_failed_adoption_readback_restores_preimage(site, monkeypatch):
    owner = site.instance
    owner.stage()
    original_scan = owner.exclusive_route

    def reject_guarded():
        original_scan()
        if owner.path("cron").read_bytes() == owner.cron():
            raise backup.Difference("synthetic_readback_failure")

    monkeypatch.setattr(owner, "exclusive_route", reject_guarded)
    with pytest.raises(backup.Difference, match="synthetic_readback_failure"):
        owner.transition()
    assert owner.path("cron").read_bytes() == ORIGINAL


def test_release_scope_comes_from_protected_exact_target(installed, monkeypatch):
    owner = installed.instance
    reports = []
    target = {"head": "b" * 40, "base": "c" * 40, "tree": "d" * 40}
    profile = {"backup_governance": {
        "target": backup.digest(target), "scope": "migration", "site_sha256": installed.pin,
        "window": WINDOW,
    }}
    monkeypatch.setattr(backup, "Site", lambda pin: owner)
    report = lambda **data: reports.append(data["backup_check"])  # noqa: E731
    with backup.release_guard(profile, target, report):
        with pytest.raises(backup.Difference, match="lock_busy"), owner.lock(acquire=True):
            pass
    assert reports == []
    owner.path("guard").write_bytes(b"synthetic private data")
    with backup.release_guard({}, target, report) as fd:
        assert fd is None
    with pytest.raises(backup.Difference, match="release_authority"):
        with backup.release_guard(profile, {**target, "head": "e" * 40}, report):
            pytest.fail("incorrectly accepted stale authority")
    with pytest.raises(backup.Difference, match="backup_drift"):
        with backup.release_guard(profile, target, report):
            pytest.fail("incorrectly accepted drift")
    assert reports == [backup.result(["release_authority"]), backup.result(["guard_version"])]


def test_scoped_relay_rejects_before_preview(installed, monkeypatch, tmp_path):
    owner = installed.instance
    owner.path("payload").write_bytes(b"synthetic drift")
    monkeypatch.setattr(backup, "Site", lambda pin: owner)
    target = {"head": "b" * 40}
    binding = {"target": backup.digest(target), "scope": "backup",
               "site_sha256": installed.pin, "window": WINDOW}
    seen = []
    server = SimpleNamespace(
        profile={"backup_governance": binding},
        expected=target,
        state=lambda: {},
        owned=lambda state: ({"bundle": "synthetic", "backup_authority": backup.digest(binding)}, None),
        _select_objects=lambda bundle: None,
        _set=lambda **fields: seen.append(fields),
        finish=lambda *fields: seen.append(fields),
        runtime=lambda role: pytest.fail("drift reached preview"),
        work=tmp_path,
    )
    server.backup_guard = Server.backup_guard.__get__(server)
    with ExitStack() as stack:
        Server._run_stages(server, 20, stack)
    assert seen == [{"backup_check": backup.result(["payload_digest"])}, ("rejected", "candidate", 20)]


@pytest.mark.parametrize("op", ["abort", "reject"])
def test_independent_rollback_reacquires_same_lock(installed, monkeypatch, op):
    owner = installed.instance
    target = {"head": "b" * 40}
    binding = {"target": backup.digest(target), "scope": "migration",
               "site_sha256": installed.pin, "window": WINDOW}
    row = {"phase": "verified" if op == "abort" else "armed", "intent": "synthetic",
           "observed": "green", "backup_authority": backup.digest(binding)}
    rolled_back = []

    def rollback(*args, **kwargs):
        with pytest.raises(backup.Difference, match="lock_busy"), owner.lock(acquire=True):
            pass
        rolled_back.append(args[0])

    server = SimpleNamespace(
        directory=owner.root, expected=target, profile={"backup_governance": binding},
        _bind_owner=lambda fd: None, state=lambda: {}, owned=lambda state: (row, None),
        source=lambda: None, runtime=lambda role: "green", _set=lambda **data: None,
        rollback=rollback, status=lambda: "settled",
    )
    server.backup_guard = Server.backup_guard.__get__(server)
    server.backup_difference = Server.backup_difference.__get__(server)
    monkeypatch.setattr(backup, "Site", lambda pin: owner)
    monkeypatch.setattr(relay_vps, "observation", lambda row: "receipt")
    monkeypatch.setattr(relay_vps, "unchanged_remote", lambda target, remote: True)
    envelope = {"op": op, "observation": "receipt", "remote": {}, "intent": "synthetic",
                "reason": "local_no_post"}
    with owner.lock(acquire=True), pytest.raises(backup.Difference, match="lock_busy"):
        Server.action(server, envelope)
    assert not rolled_back
    assert Server.action(server, envelope) == "settled"
    assert len(rolled_back) == 1 and server.backup_lock_fd is None
    server.profile.clear()
    with pytest.raises(ValueError, match="backup authority changed"):
        Server.action(server, envelope)
    assert len(rolled_back) == 1


def test_migration_and_paused_transition_protect_scheduled_backup(site, monkeypatch):
    owner = site.instance
    owner.stage()
    backup.release_window({"window": WINDOW})
    near_backup = NOW - 11 * 3600
    monkeypatch.setattr(backup.time, "time", lambda: near_backup)
    with pytest.raises(backup.Difference, match="backup_window_overlap"):
        backup.release_window({"window": [near_backup, near_backup + 1400]})
    with pytest.raises(backup.Difference, match="backup_window_overlap"):
        backup.release_window({"window": WINDOW}, rollback=True)
    with pytest.raises(backup.Difference, match="backup_window_overlap"):
        owner.transition()
    assert owner.path("cron").read_bytes() == ORIGINAL
    monkeypatch.setattr(backup.time, "time", lambda: NOW)
    assert owner.transition()["cron_readback_sha256"] == backup.sha(owner.cron())
    with pytest.raises(backup.Difference, match="release_window"):
        backup.release_window({"window": [NOW, NOW + 1320]})


def test_guard_exec_and_migration_exclude_each_other(installed):
    owner = installed.instance
    # Use the rendered shell's fd 9 with the real OS flock on macOS and Linux.
    # The shim substitutes only GNU command formatting and the /proc fd lookup.
    shim = put(owner.root / "tool", ("#!" + sys.executable + "\n" + '''
import fcntl
import hashlib
import os
import pathlib
import sys

match sys.argv[1]:
    case "flock":
        try:
            fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(1)
    case "stat" if sys.argv[2] == "-Lc":
        info = os.fstat(9)
        print(f"{info.st_dev}:{info.st_ino}")
    case "stat":
        print("0:0:755:1:regular file")
    case "sha256sum":
        print(hashlib.sha256(pathlib.Path(sys.argv[-1]).read_bytes()).hexdigest(), "payload")
''').encode(), 0o755)
    code = owner.guard().decode()
    for role in ("payload", "lock", "stage_c_armed"):
        code = code.replace(backup.MANIFEST[role], str(owner.path(role)))
    for tool in ("flock", "stat", "sha256sum"):
        code = code.replace("/usr/bin/" + tool, shlex.quote(str(shim)) + " " + tool)
    path = put(owner.root / "fixture-guard", code.encode(), 0o755)
    with owner.lock(acquire=True):
        blocked = subprocess.run([path], input=b"", capture_output=True, timeout=5, check=False)
        assert blocked.returncode == 75 and not blocked.stdout
        assert blocked.stderr == b"dailycheck_backup: lock_busy\n"
    with subprocess.Popen([path], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            assert select.select([child.stdout], [], [], 5)[0]
            assert child.stdout.readline() == b"started\n"
            with pytest.raises(backup.Difference, match="lock_busy"), owner.lock(acquire=True):
                pass
        finally:
            child.communicate(b"exit\n", timeout=5)
        assert child.returncode == 0
    with owner.lock(acquire=True):
        pass
    put(owner.path("stage_c_armed"), b"", 0o600)
    fenced = subprocess.run([path], input=b"", capture_output=True, timeout=5, check=False)
    assert fenced.returncode == 75 and not fenced.stdout


def test_cli_checks_are_quiet_and_declassified(installed, monkeypatch, capsys):
    owner = installed.instance
    monkeypatch.setattr(backup, "Site", lambda pin: owner)
    monkeypatch.setattr(sys, "argv", ["governance", "check", "--site-sha256", installed.pin])
    assert backup.main() == 0
    assert not capsys.readouterr().out
    owner.path("payload").write_bytes(b"private value")
    assert backup.main() == 1
    out = capsys.readouterr().out
    assert json.loads(out) == backup.result(["payload_digest"])
    assert "private" not in out and str(owner.root) not in out
