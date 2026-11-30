"""Real subprocess FD inheritance for RelayPipeline._run_stage.

Proves attempt / optional routing / opted-in backup descriptors cross the child
boundary as physical inodes, and that an independent contender fails while the
child alone still holds them. Synthetic locks only; no production paths.

Independent abort/reject lock re-acquisition stays in
tests/test_backup_governance.py::test_independent_rollback_reacquires_same_lock.
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from scripts.blue_green import deploy_state as ds
from scripts.prod_agent import relay_pipeline
from scripts.prod_agent.relay_pipeline import RelayPipeline
from scripts.prod_agent.relay_protocol import StageFailure

SCRIPT = """#!/bin/bash
exec {python} -I -S -B - "$READY" "$GO" <<'PY'
import json, os, stat, time
ready, go = __import__('sys').argv[1], __import__('sys').argv[2]
rows = []
for fd in range(3, 64):
    try:
        info = os.fstat(fd)
    except OSError:
        continue
    if not stat.S_ISREG(info.st_mode):
        continue
    rows.append({{"fd": fd, "dev": info.st_dev, "ino": info.st_ino}})
tmp = ready + ".tmp"
with open(tmp, "w", encoding="utf-8") as stream:
    stream.write(json.dumps(rows, sort_keys=True))
    stream.flush()
    os.fsync(stream.fileno())
os.replace(tmp, ready)
deadline = time.time() + 8
while not os.path.exists(go):
    if time.time() > deadline:
        raise SystemExit("gate timeout")
    time.sleep(0.05)
PY
"""


def _identity(path):
    info = path.stat()
    return (info.st_dev, info.st_ino)


def _lock(path, *, start=3):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if start > 3:
            moved = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, start)
            os.close(fd)
            fd = moved
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.set_inheritable(fd, True)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _contender_blocked(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def _contender_acquired(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


@pytest.fixture
def stage_harness(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    attempt = state / ds.ATTEMPT_LOCK_FILENAME
    attempt.write_bytes(b"")
    attempt.chmod(0o600)
    routing = tmp_path / "routing-writes.lock"
    routing.write_bytes(b"disabled\n")
    routing.chmod(0o644)
    backup = tmp_path / "backup.lock"
    backup.write_bytes(b"")
    backup.chmod(0o600)

    authority = tmp_path / "authority"
    scripts = authority / "scripts" / "blue_green"
    scripts.mkdir(parents=True)
    body = SCRIPT.format(python=sys.executable)
    for name in ("up.sh", "verify.sh", "promote.sh", "switch.sh"):
        path = scripts / name
        path.write_text(body)
        path.chmod(0o755)

    ready = tmp_path / "ready.json"
    go = tmp_path / "go"

    monkeypatch.setenv("DAILYCHECK_DEPLOY_STATE_DIR", str(state))
    attempt_fd = _lock(attempt)
    monkeypatch.setenv(ds.ATTEMPT_FD_ENV, str(attempt_fd))
    assert ds.process_lock_fd() == attempt_fd
    expected = {"pr": 55, "head": "a" * 40, "tree": "b" * 40, "base": "c" * 40}
    monkeypatch.setattr(
        relay_pipeline.relay_git,
        "git",
        lambda *args, **kwargs: (expected["head"] + "\n").encode(),
    )

    port = object.__new__(RelayPipeline)
    port.server = SimpleNamespace(
        expected=expected,
        work=tmp_path / "work",
        profile={},
        backup_lock_fd=None,
        _set=lambda **fields: None,
    )
    port.server.work.mkdir(mode=0o700)
    port.policy = SimpleNamespace(authority=authority, location=lambda _: tmp_path / "repo")
    port._control_env = lambda candidate: {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "READY": str(ready),
        "GO": str(go),
        "HOME": str(tmp_path),
    }
    port._stop_green_on_blue = lambda: None

    def run(name, *, routing_fd=None, backup_fd=None):
        ready.unlink(missing_ok=True)
        go.unlink(missing_ok=True)
        port.server.backup_lock_fd = backup_fd
        error = []

        def invoke():
            try:
                port._run_stage(name, {"manifest": {}}, routing_fd)
            except Exception as exc:  # noqa: BLE001 - surface in parent
                error.append(exc)

        worker = threading.Thread(target=invoke)
        worker.start()
        deadline = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), error
        rows = json.loads(ready.read_text())

        def release():
            go.write_bytes(b"1")
            worker.join(timeout=8)
            assert not worker.is_alive()
            assert not error

        return rows, release

    try:
        yield SimpleNamespace(
            port=port,
            attempt=attempt,
            routing=routing,
            backup=backup,
            attempt_fd=attempt_fd,
            run=run,
            identity=_identity,
            scripts=scripts,
        )
    finally:
        try:
            os.close(attempt_fd)
        except OSError:
            pass


def test_run_stage_default_inherits_only_attempt_fd(stage_harness):
    rows, release = stage_harness.run("verify", routing_fd=None, backup_fd=None)
    assert {(row["dev"], row["ino"]) for row in rows} == {stage_harness.identity(stage_harness.attempt)}
    _contender_blocked(stage_harness.attempt)
    release()


def test_run_stage_enabled_child_keeps_routing_and_backup_after_parent_close(stage_harness):
    """Child inode report, then parent closes its FDs; contender stays blocked until exit."""
    routing_fd = _lock(stage_harness.routing, start=20)
    backup_fd = _lock(stage_harness.backup, start=30)
    try:
        rows, release = stage_harness.run("switch", routing_fd=routing_fd, backup_fd=backup_fd)
        expected = {
            stage_harness.identity(stage_harness.attempt),
            stage_harness.identity(stage_harness.routing),
            stage_harness.identity(stage_harness.backup),
        }
        assert {(row["dev"], row["ino"]) for row in rows} == expected
        os.close(routing_fd)
        os.close(backup_fd)
        routing_fd = backup_fd = None
        # Parent descriptors are gone; only the stage child still holds the flocks.
        _contender_blocked(stage_harness.routing)
        _contender_blocked(stage_harness.backup)
        _contender_blocked(stage_harness.attempt)
        release()
        _contender_acquired(stage_harness.routing)
        _contender_acquired(stage_harness.backup)
    finally:
        for fd in (routing_fd, backup_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


@pytest.mark.parametrize("name", ["rollback", "switch"])
def test_run_stage_rollback_and_switch_hold_backup_inode(stage_harness, name):
    backup_fd = _lock(stage_harness.backup, start=30)
    try:
        rows, release = stage_harness.run(name, routing_fd=None, backup_fd=backup_fd)
        expected = {
            stage_harness.identity(stage_harness.attempt),
            stage_harness.identity(stage_harness.backup),
        }
        assert {(row["dev"], row["ino"]) for row in rows} == expected
        os.close(backup_fd)
        backup_fd = None
        _contender_blocked(stage_harness.backup)
        release()
        _contender_acquired(stage_harness.backup)
    finally:
        if backup_fd is not None:
            try:
                os.close(backup_fd)
            except OSError:
                pass


def test_run_stage_nonzero_child_raises_without_dropping_parent_locks(stage_harness):
    for path in stage_harness.scripts.glob("*.sh"):
        path.write_text("#!/bin/bash\nexit 7\n")
        path.chmod(0o755)
    backup_fd = _lock(stage_harness.backup)
    try:
        stage_harness.port.server.backup_lock_fd = backup_fd
        with pytest.raises(StageFailure):
            stage_harness.port._run_stage("promote", {"manifest": {}}, None)
        _contender_blocked(stage_harness.backup)
        assert ds.process_lock_fd() == stage_harness.attempt_fd
    finally:
        os.close(backup_fd)
