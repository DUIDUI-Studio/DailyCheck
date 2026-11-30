"""Read only a fixed, locally trusted redacted backup coverage receipt."""
from __future__ import annotations

import stat
from dataclasses import dataclass

from deploy.backup.governance import CHANGED, require
from deploy.backup.snapshots import FAILURES, regular
from scripts.hosting import strict_json_loads
from scripts.prod_agent.native_ports import protected_path, read_protected

FIELDS = {"schema", "check", "producer", "observed_at", "code", "snapshot_started", "master_copied",
           "expected_warehouses", "copied_warehouses", "excluded_warehouses"}
DAILY_CHECK = "dailycheck_backup_daily"
DAILY_FAILURES = {
    "authority", "capacity", "copy_failed", "inventory", "output", "publication_uncertain",
    "registered_missing", "restore_check", "source_access", "source_changed", "source_identity",
    "source_sidecars", "source_integrity", "window_expired", "write_fence", "unconfirmed",
    "clock_changed",
    "lock_identity", "stage_c_active", "cron_drift", "tool_identity",
}


def daily_receipt(*, release, started, finished, execution, status, expected, registered, verified):
    return {"schema": 1, "check": DAILY_CHECK, "release": release, "started_at": started,
            "finished_at": finished, "execution": execution, "status": status,
            "expected_warehouses": expected, "registered_warehouses": registered,
            "verified_files": verified}


def inspect_daily(row, *, release, slot, now, expected):
    """Validate the exact Shanghai day and installed release, never a freshness window."""
    require(isinstance(row, dict) and row.keys() == daily_receipt(
        release=None, started=None, finished=None, execution=None, status=None, expected=0,
        registered=None, verified=0).keys(), "receipt_format")
    start, end = row["started_at"], row["finished_at"]
    wanted, verified = row["registered_warehouses"], row["verified_files"]
    role, status = row["execution"], row["status"]
    require(row["check"] == DAILY_CHECK and type(row["schema"]) is int and row["schema"] == 1
            and type(start) is type(end) is int
            and slot <= start <= end <= now and end < slot + 21 * 3600
            and isinstance(role, str) and role in {"natural", "retry"}
            and (role != "natural" or start < slot + 60)
            and (role != "retry" or start >= slot + 60), "receipt_time")
    require(row["release"] == release, "receipt_version")
    require(type(row["expected_warehouses"]) is int and row["expected_warehouses"] == expected
            and (wanted is None or type(wanted) is int and wanted == expected)
            and type(verified) is int
            and isinstance(status, str) and status in DAILY_FAILURES | {"completed"}
            and ((wanted == expected and verified == expected + 1) if status == "completed"
                 else verified == 0), "receipt_coverage")
    require(role != "natural" or status != "completed" or end < slot + 900, "receipt_time")
    return row


@dataclass(frozen=True)
class Status:
    code: str
    counts: tuple[int, int, int] | None = None


def inspect(path, *, publisher, anchor, now, max_age, expected):
    """The consumer's own configuration pins the path, UID, age and coverage count."""
    try:
        protected_path(path.parent, publisher, anchor=anchor)
        try:
            info = regular(path)
        except FileNotFoundError:
            return Status("missing")
        require(stat.S_IMODE(info.st_mode) in {0o600, 0o640}, "untrusted")
        raw = read_protected(path, publisher, anchor=anchor, private=False)
        receipt = strict_json_loads(raw, max_bytes=2048)
        require(isinstance(receipt, dict) and set(receipt) == FIELDS
                and type(receipt["schema"]) is int and receipt["schema"] == 1
                and receipt["check"] == "dailycheck_backup_coverage"
                and receipt["producer"] == "synthetic_fixture", "untrusted")
        code = receipt["code"]
        observed = receipt["observed_at"]
        started, master = receipt["snapshot_started"], receipt["master_copied"]
        wanted, copied, excluded = (receipt[field] for field in (
            "expected_warehouses", "copied_warehouses", "excluded_warehouses"
        ))
        require(isinstance(code, str) and code in FAILURES | {"ok"}
                and type(observed) is int and 0 < observed <= now
                and type(started) is type(master) is bool
                and all(type(count) is int for count in (wanted, copied, excluded))
                and 1 <= expected <= 64 and max_age > 0
                and wanted in {0, expected} and 0 <= copied <= wanted and 0 <= excluded <= 64
                and (started or not master) and (master or copied == 0)
                and (code != "ok" or started and master and wanted == copied == expected),
                "untrusted")
    except CHANGED:
        return Status("untrusted")
    if now - observed > max_age:
        return Status("stale")
    return Status(code, (wanted, copied, excluded))


def deliver_once(status, acknowledged, deliver):
    """Return the next acknowledged anomaly. The caller owns transport and state."""
    if status.code == "ok":
        return None
    if acknowledged == status.code:
        return acknowledged
    return status.code if deliver(status) is True else acknowledged
