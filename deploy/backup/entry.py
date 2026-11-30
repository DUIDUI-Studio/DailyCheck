"""Bootstrap the installed one-shot command before importing repository code."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from importlib.machinery import BYTECODE_SUFFIXES, EXTENSION_SUFFIXES, SOURCE_SUFFIXES
from pathlib import Path

AUTHORITY = Path(__file__).resolve().parents[2]
APPROVAL = Path("/etc/dailycheck-relay/backup-once.json")
DAILY_APPROVAL = Path("/etc/dailycheck-relay/backup-daily.json")
DAILY_HOME = Path("/opt/dailycheck-backup-daily")
TOOL_FILES = (
    "deploy/backup/entry.py", "deploy/backup/one_shot.py", "deploy/backup/linux_fence.py",
    "deploy/backup/snapshots.py", "deploy/backup/governance.py", "deploy/backup/manifest.json",
    "deploy/backup/guard.sh.in", "deploy/backup/cron.in", "scripts/hosting.py", "warehouse_paths.py",
    "scripts/blue_green/deploy_state.py", "scripts/blue_green/publication_authority.py",
    "scripts/ci/merge_group.py", "scripts/prod_agent/github_readiness.py",
    "scripts/prod_agent/native_pipeline.py", "scripts/prod_agent/native_ports.py",
    "scripts/prod_agent/native_queue.py", "scripts/prod_agent/relay_git.py",
    "scripts/prod_agent/relay_pipeline.py", "scripts/prod_agent/relay_protocol.py",
    # Transitive top-level imports required to load relay_pipeline.database_identity
    # inside the installed thin authority (not covered by a full-tree archive).
    "routing_writer_fence.py", "scripts/check_routing_web_rollback.py",
)
PACKAGES = ("deploy", "deploy/backup", "scripts", "scripts/blue_green", "scripts/ci",
            "scripts/prod_agent")
IMPORT_SUFFIXES = (*SOURCE_SUFFIXES, *BYTECODE_SUFFIXES, *EXTENSION_SUFFIXES)


def protected(path, *, file=False, mode=None):
    for item in (path, *path.parents):
        info = item.lstat()
        expect = stat.S_ISREG if file and item == path else stat.S_ISDIR
        if (not expect(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or file and item == path and info.st_nlink != 1):
            raise ValueError("unprotected installed input")
        if mode is not None and item == path and stat.S_IMODE(info.st_mode) != mode:
            raise ValueError("unprotected installed mode")
    return path


def file_sha(path):
    with path.open("rb") as stream:
        value = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
        return value.hexdigest()


def tool_sha(*, daily=False):
    files = TOOL_FILES + (("deploy/backup/daily.py", "deploy/backup/daily-guard.sh.in",
                          "deploy/backup/coverage_status.py") if daily else ())
    protected(AUTHORITY)
    for folder in ("", *PACKAGES):
        directory = protected(AUTHORITY / folder)
        initializer = ("__pycache__", *("__init__" + suffix for suffix in IMPORT_SUFFIXES))
        if any(os.path.lexists(directory / entry) for entry in initializer):
            raise ValueError("unexpected installed package initializer or cache")
    if any(os.path.lexists((AUTHORITY / name).with_suffix(suffix))
           for name in PACKAGES for suffix in IMPORT_SUFFIXES):
        raise ValueError("unexpected installed package alias")
    for name in (name for name in files if name.endswith(".py")):
        path = AUTHORITY / name
        if path.with_suffix("").is_dir() or any(os.path.lexists(path.with_suffix(suffix))
                                                for suffix in (*BYTECODE_SUFFIXES, *EXTENSION_SUFFIXES)):
            raise ValueError("unexpected installed module alias")
    assets = {name: file_sha(protected(AUTHORITY / name, file=True)) for name in files}
    return hashlib.sha256(json.dumps(assets, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def bootstrap(pin, *, daily=False):
    if sys.platform != "linux" or os.geteuid() != 0 or not (
        sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
    ):
        raise ValueError("isolated Linux authority required")
    if daily and (AUTHORITY != DAILY_HOME or "PYTHONTZPATH" in os.environ):
        raise ValueError("unexpected daily authority or timezone override")
    with protected(DAILY_APPROVAL if daily else APPROVAL, file=True, mode=0o600).open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("approval pin")
    policy = json.loads(raw)
    if tool_sha(daily=daily) != policy["tool_sha256"]:
        raise ValueError("installed tool pin")
    if file_sha(protected(Path(sys.executable).resolve(), file=True)) != policy["python_sha256"]:
        raise ValueError("interpreter pin")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("run", "status", "daily-run", "daily-retry",
                                             "daily-check", "daily-readback", "daily-stage",
                                             "daily-adopt", "daily-withdraw", "daily-preflight"))
    parser.add_argument("--approval-sha256", required=True)
    parser.add_argument("--site-sha256")
    args = parser.parse_args()
    daily = args.operation.startswith("daily-")
    try:
        bootstrap(args.approval_sha256, daily=daily)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print(json.dumps({"schema": 1, "check": "dailycheck_backup_daily" if daily
                          else "dailycheck_backup_once", "status": "bootstrap_denied"}))
        return 1
    sys.path.insert(0, str(AUTHORITY))
    if daily:
        from deploy.backup.daily import main as run_daily

        return run_daily(args.operation.removeprefix("daily-"), args.approval_sha256,
                         args.site_sha256)
    from deploy.backup.one_shot import main as run

    return run(args.operation, args.approval_sha256)


if __name__ == "__main__":
    sys.exit(main())
