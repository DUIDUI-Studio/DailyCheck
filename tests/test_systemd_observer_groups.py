"""SystemdObserver.observe must accept only the approved MCP lock group set."""
from __future__ import annotations

import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.prod_agent.native_ports import SystemdObserver
from scripts.prod_agent.relay_pipeline import UNITS, _expected_supplementary_groups

APP_GID, WEB_GID, MCP_GID, UID = 2988, 2989, 2990, 2996
ROOT = Path("/var/tmp/dc-observer-groups")


def _ensure_identity():
    import grp

    for gid, name in ((APP_GID, "dc-obs-app"), (WEB_GID, "dc-obs-web"),
                      (MCP_GID, "dc-obs-mcp")):
        try:
            grp.getgrgid(gid)
        except KeyError:
            subprocess.check_call(["groupadd", "-f", "-g", str(gid), name])
    try:
        account = pwd.getpwuid(UID)
        if account.pw_gid != APP_GID:
            subprocess.check_call(["userdel", "-f", account.pw_name])
            raise KeyError(UID)
    except KeyError:
        subprocess.check_call([
            "useradd", "-u", str(UID), "-g", str(APP_GID), "-M",
            "-s", "/usr/sbin/nologin", "dc-obs-probe",
        ])


def _spawn(regid: int, *group_flags: str, cwd: Path) -> subprocess.Popen:
    command = [
        "/usr/bin/setpriv", f"--reuid={UID}", f"--regid={regid}", *group_flags,
        "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all", "--no-new-privs",
        sys.executable, "-c",
        "import time\nwhile True:\n time.sleep(30)\n",
    ]
    return subprocess.Popen(command, cwd=cwd, start_new_session=True)


def _systemctl_show(unit: str, proc: subprocess.Popen, cwd: Path) -> str:
    cgroup = f"/system.slice/{unit}"
    return (
        f"Id={unit}\nLoadState=loaded\nMainPID={proc.pid}\n"
        f"ActiveState=active\nSubState=running\nWorkingDirectory={cwd}\n"
        f"ControlGroup={cgroup}\nNoNewPrivileges=yes\n"
    )


@pytest.mark.skipif(os.geteuid() != 0 or not Path("/usr/bin/setpriv").is_file()
                    or sys.platform != "linux",
                    reason="requires Linux root setpriv SystemdObserver path")
def test_systemd_observer_accepts_enabled_mcp_lock_group_and_rejects_others(monkeypatch):
    _ensure_identity()
    if ROOT.exists():
        shutil.rmtree(ROOT)
    cwd = ROOT / "release"
    parent = ROOT / "etc" / "dailycheck-application"
    cwd.mkdir(parents=True)
    parent.mkdir(parents=True)
    for path in (ROOT, ROOT / "etc"):
        os.chmod(path, 0o755)
    os.chown(parent, 0, APP_GID)
    os.chmod(parent, 0o710)
    lock = parent / "routing-writes.lock"
    lock.write_text("lock")
    os.chown(lock, 0, 0)
    os.chmod(lock, 0o644)
    web = parent / "shipment_export_profile.json"
    web.write_bytes(b'{"web":true}')
    os.chown(web, 0, WEB_GID)
    os.chmod(web, 0o440)
    children = []
    try:
        web_unit, mcp_unit = UNITS["green"]
        web_proc = _spawn(WEB_GID, "--clear-groups", cwd=cwd)
        mcp_proc = _spawn(MCP_GID, f"--groups={APP_GID}", cwd=cwd)
        children.extend([web_proc, mcp_proc])
        time.sleep(0.2)
        shows = {}
        for proc, unit in ((web_proc, web_unit), (mcp_proc, mcp_unit)):
            cgroup = (Path("/proc") / str(proc.pid) / "cgroup").read_text().splitlines()[-1]
            shows[unit] = (
                f"Id={unit}\nLoadState=loaded\nMainPID={proc.pid}\n"
                f"ActiveState=active\nSubState=running\nWorkingDirectory={cwd}\n"
                f"ControlGroup={cgroup.split(':', 2)[-1]}\nNoNewPrivileges=yes\n"
            )

        def fake_check_output(command, **kwargs):
            unit = command[command.index("show") + 1]
            return shows[unit]

        monkeypatch.setattr(subprocess, "check_output", fake_check_output)
        policy = SimpleNamespace(value={
            "units": [web_unit, mcp_unit],
            "app_uid": UID,
            "pipeline": {"app_gid": APP_GID},
        })
        expected_groups = _expected_supplementary_groups(
            "green", mcp_enabled=True, app_gid=APP_GID)
        observer = SystemdObserver(
            exact_unit=True,
            expected_gids={web_unit: WEB_GID, mcp_unit: MCP_GID},
            expected_groups=expected_groups,
        )
        rows = observer.observe(policy)
        assert {row["unit"] for row in rows} == {web_unit, mcp_unit}

        # Enable-state protected path replay: lock readable, Web profile denied.
        def probe(target: Path) -> int:
            script = (
                "import os,sys\n"
                f"path={str(target)!r}\n"
                "try:\n"
                " os.open(path, os.O_RDONLY|os.O_NOFOLLOW); raise SystemExit(0)\n"
                "except OSError:\n"
                " raise SystemExit(13)\n"
            )
            return subprocess.run(
                ["/usr/bin/setpriv", f"--reuid={UID}", f"--regid={MCP_GID}",
                 f"--groups={APP_GID}", "--bounding-set=-all", "--inh-caps=-all",
                 "--ambient-caps=-all", "--no-new-privs", sys.executable, "-c", script],
                capture_output=True,
            ).returncode

        assert probe(lock) == 0
        assert probe(web) == 13

        # Default / disabled MCP must still require empty Groups.
        empty = SystemdObserver(
            exact_unit=True,
            expected_gids={web_unit: WEB_GID, mcp_unit: MCP_GID},
            expected_groups=_expected_supplementary_groups(
                "green", mcp_enabled=False, app_gid=APP_GID),
        )
        with pytest.raises(ValueError, match="supplementary groups mismatch"):
            empty.observe(policy)

        # Unknown extra supplementary group fails closed.
        bad = SystemdObserver(
            exact_unit=True,
            expected_gids={web_unit: WEB_GID, mcp_unit: MCP_GID},
            expected_groups={web_unit: frozenset(), mcp_unit: frozenset({APP_GID, 1})},
        )
        with pytest.raises(ValueError, match="supplementary groups mismatch"):
            bad.observe(policy)

        # Web unit with a supplementary group is rejected.
        polluted = _spawn(WEB_GID, f"--groups={APP_GID}", cwd=cwd)
        children.append(polluted)
        time.sleep(0.2)
        cgroup = (Path("/proc") / str(polluted.pid) / "cgroup").read_text().splitlines()[-1]
        shows[web_unit] = (
            f"Id={web_unit}\nLoadState=loaded\nMainPID={polluted.pid}\n"
            f"ActiveState=active\nSubState=running\nWorkingDirectory={cwd}\n"
            f"ControlGroup={cgroup.split(':', 2)[-1]}\nNoNewPrivileges=yes\n"
        )
        with pytest.raises(ValueError, match="supplementary groups mismatch"):
            observer.observe(policy)
    finally:
        for child in children:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            child.wait(timeout=5)
        shutil.rmtree(ROOT, ignore_errors=True)
