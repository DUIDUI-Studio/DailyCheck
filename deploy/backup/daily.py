"""Registered daily backup under the existing protected site and migration fence."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from deploy.backup import governance as gov
from deploy.backup import linux_fence as fence
from deploy.backup import one_shot as once
from deploy.backup import snapshots as snap
from deploy.backup.coverage_status import (
    DAILY_CHECK,
    DAILY_FAILURES,
    daily_receipt,
    inspect_daily,
)
from deploy.backup.entry import DAILY_APPROVAL as POLICY
from deploy.backup.governance import require

FIELDS = {
    "schema", "installed_head", "site_sha256", "tool_sha256", "python_sha256", "sqlite_sha256",
    "prior", "prior_guard_sha256", "base", "legacy", "once_output", "output", "registered",
    "min_free_bytes", "source_acl_sha256",
}
META = ".daily.json"
ERRORS = (*once.ERRORS, RecursionError)


class DailySite(gov.Site):
    def __init__(self, pin):
        raw = gov.read_protected(POLICY, 0)
        require(gov.sha(raw) == pin, "authority")
        self.policy = policy = once.strict_json_loads(raw)
        require(isinstance(policy, dict) and policy.keys() == FIELDS
                and type(policy["schema"]) is int and policy["schema"] == 1
                and all(once.hex_id(policy[key], 64) for key in (
                    "site_sha256", "tool_sha256", "python_sha256", "sqlite_sha256",
                    "source_acl_sha256",
                )) and once.hex_id(policy["installed_head"], 40), "authority")
        super().__init__(policy["site_sha256"])
        self.pin = pin
        self.release = policy["installed_head"]
        names = policy["registered"]
        require(isinstance(names, list) and 0 < len(names) <= 64
                and all(isinstance(n, str) and snap.DB_NAME.fullmatch(n) for n in names)
                and len(set(names)) == len(names) and "master.db" not in names, "inventory")
        self.names = sorted(names)
        require(policy["prior"] in {"direct", "guarded"}
                and (once.hex_id(policy["prior_guard_sha256"], 64)
                     if policy["prior"] == "guarded" else policy["prior_guard_sha256"] is None),
                "authority")

    @staticmethod
    def guard_location():
        return Path(gov.DAILY_GUARD)

    def daily_cron(self):
        return self.cron(command=gov.DAILY_GUARD)

    def guard(self):
        return gov.render("daily-guard.sh.in", release=self.release, entry=gov.DAILY_ENTRY,
                          pin=self.pin)

    def installed_cron(self):
        raw = self.read(self.path("cron"), mode=0o644)
        self.schedule(raw, gov.DAILY_GUARD)
        require(raw == self.daily_cron(), "cron_digest")

    def installed_guard(self):
        require(self.read(self.guard_location(), mode=0o755) == self.guard(), "guard_version")

    def cron_job(self):
        raw = self.daily_cron()
        start, _ = self.schedule(raw, gov.DAILY_GUARD)
        return raw[start:raw.index(b"\n", start)].rstrip(b" \t")

    def profile(self):
        profile = once.read_json(self, once.STATE_PATH)
        state = once.protected_path(Path(profile["state"]), 0, private=True)
        require("warehouse_stage_c" not in profile and not any(os.path.lexists(path) for path in (
            self.path("stage_c_armed"), self.path("stage_c_armed").with_name("public-open"),
            state / once.WAREHOUSE_CUSTODY,
        )), "stage_c_active")
        return profile

    def prior(self):
        if self.policy["prior"] == "guarded":
            require(gov.sha(self.read(self.path("guard"), mode=0o755))
                    == self.policy["prior_guard_sha256"], "guard_version")
            return self.cron()
        return self.preimage()

    def roots(self):
        output = once.protected_directory(self.policy["output"], mode=0o700)
        legacy = once.protected_directory(self.policy["legacy"], mode=0o755)
        once_output = once.protected_directory(self.policy["once_output"], mode=0o700)
        for path in (legacy, once_output, once.AUTHORITY, POLICY.parent, Path("/proc"), Path("/dev"),
                     *once.LIBRARIES, once.SQLITE.parent):
            separate_directory(output, path)
        require(not any(path.is_relative_to(output) for _, path in mounts().values()), "output")
        return output, legacy, once_output

    def asset_receipt(self):
        return observation(self, [])

    def stage(self):
        require(once.AUTHORITY / "deploy/backup/entry.py" == Path(gov.DAILY_ENTRY), "authority")
        self.payload()
        self.lock_check()
        self.exclusive_route()
        self.profile()
        self.roots()
        prior, target = self.prior(), self.daily_cron()
        require(self.read(self.path("cron"), mode=0o644) in {prior, target}, "cron_preimage")
        directory = snap.directory(self, self.path("staging") / "daily", private=True)
        for name, raw, mode in (("cron", target, 0o600), ("guard", self.guard(), 0o700)):
            path = directory / name
            if not os.path.lexists(path):
                gov.atomic_write(path, raw, mode)
            require(self.read(path, private=True, mode=mode) == raw, "staged_asset")
        return self.asset_receipt()

    def transition(self, *, withdraw=False):
        with self.lock(acquire=True) as fd:
            once.lock_inode(self.path("lock"), fd, self.config["lock_identity"])
            gov.outside_backup(time.time(), time.time() + 120)
            self.daemon(paused=True)
            self.payload()
            self.exclusive_route()
            self.idle()
            if not withdraw:
                self.profile()
                self.roots()
                once.installed_sqlite(self.policy)
                source_set(self, fd)
            prior, target = self.prior(), self.daily_cron()
            before, after = (target, prior) if withdraw else (prior, target)
            current = self.read(self.path("cron"), mode=0o644)
            require(current in {before, after}, "cron_preimage")
            if not withdraw:
                directory = self.path("staging") / "daily"
                require(self.read(directory / "cron", private=True, mode=0o600) == target
                        and self.read(directory / "guard", private=True, mode=0o700) == self.guard(),
                        "staged_asset")
                guard = self.guard_location()
                if not os.path.lexists(guard):
                    once.protected_path(guard.parent, 0)
                    gov.atomic_write(guard, self.guard(), 0o755)
                self.installed_guard()
            if current != after:
                self.replace_cron(before, after)
            return self.asset_receipt()


def mount_id(path):
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
        ids = [line.split()[1] for line in lines if line.startswith("mnt_id:")]
        require(len(ids) == 1, "source_identity")
        return ids[0]
    finally:
        os.close(fd)


def mounts():
    def decode(field):
        return Path(os.fsdecode(re.sub(rb"\\([0-7]{3})",
                                        lambda m: bytes((int(m[1], 8),)), field)))

    return {fields[0].decode("ascii"): (decode(fields[3]), decode(fields[4]))
            for line in Path("/proc/self/mountinfo").read_bytes().splitlines()
            if (fields := line.split())}


def separate_directory(first, second):
    # A same-device bind mount can alias a private tree despite disjoint spellings.
    snap.separate(first, second)
    if first.stat().st_dev == second.stat().st_dev:
        table = mounts()

        def physical(path):
            root, point = table[mount_id(path)]
            return root / path.relative_to(point)

        snap.separate(physical(first), physical(second))


def source_boundaries(site, profile, output):
    source = Path(profile["pipeline"]["source_db"])
    external = snap.named_inventory(profile["external_warehouse_dbs"])
    for path in (source, Path(profile["state"]), Path(profile["authority"]),
                 once.protected_directory(site.policy["base"]),
                 *(Path(target).parent for target in external.values())):
        require(path.is_absolute() and path == path.resolve(strict=True) and path.is_dir(),
                "source_identity")
        separate_directory(output, path)
    return source, external


def source_set(site, fd):
    profile = site.profile()
    output, _, _ = site.roots()
    source, external = source_boundaries(site, profile, output)
    root, master = source / "warehouses", source / "master.db"
    base = once.protected_directory(site.policy["base"])
    expected = set(site.names)
    require(source.is_absolute() and source == source.resolve(strict=True)
            and root == root.resolve(strict=True) and external.keys() <= expected, "source_identity")
    require(all((root / name).exists() for name in site.names) and master.exists(),
            "registered_missing")
    try:
        fingerprint = once.database_identity(source, external)
    except ERRORS:
        raise gov.Difference("source_identity") from None
    require(fingerprint == profile["source_db_identity"], "source_identity")
    selected = {name: Path(external.get(name, root / name)) for name in site.names}
    paths = {"master.db": master, **selected}
    ids = {}
    for name, path in paths.items():
        for boundary in (output, *once.LIBRARIES, once.SQLITE.parent):
            separate_directory(boundary, path.parent)
        require(mount_id(path) == mount_id(path.parent), "source_identity")
        ids[name] = once.clean_source(path)
    require(mount_id(master) == mount_id(root) == mount_id(source), "source_identity")
    require(once.access_identity([
        source, root, *paths.values(), *(path.parent for path in selected.values()),
        *(root / name for name in external),
    ]) == site.policy["source_acl_sha256"], "source_access")
    raw = once.source_query(
        master, ids["master.db"],
        "SELECT CASE WHEN typeof(db_path)='text' AND length(db_path)<=4096 THEN db_path END AS db_path "
        "FROM main.warehouses WHERE (SELECT type FROM main.sqlite_schema "
        "WHERE name='warehouses')='table' "
        f"LIMIT {len(expected) + 1};", (fd,), 10,
    )
    registrations = [row["db_path"] for row in once.strict_json_loads(raw)] if raw else []
    once.registered_names(source, base, paths.keys() - {"master.db"}, registrations)
    return paths, ids, sorted(registrations)


def cron_parent(pid, job):
    """Require descent from the observed cron unit, not an environment marker."""
    current = os.getppid()
    shell = child = False
    for _ in range(16):
        if current == pid:
            return shell and child
        if current <= 1:
            break
        proc = Path("/proc") / str(current)
        if proc.stat().st_uid != 0:
            break
        argv = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        shell |= argv[-2:-1] == [b"-c"] and argv[-1].rstrip(b" \t") == job
        child |= (proc / "exe").resolve() == Path(gov.MANIFEST["cron_executable"])
        current = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
    return False


def slot_for(now):
    return int(datetime.fromtimestamp(now, ZoneInfo(gov.MANIFEST["timezone"]))
               .replace(hour=3, minute=0, second=0, microsecond=0).timestamp())


def verify_published(site, output, name, slot, now):
    try:
        root = snap.directory(site, output / name, private=True)
        device = mount_id(output)
        require(all(mount_id(path) == device for path in (
            root, root / "warehouses", root / META, root / snap.SEAL, root / "master.db",
            *(root / "warehouses" / name for name in site.names),
        )), "receipt_seal")
        require(site.read(root / snap.SEAL, private=True, mode=0o600)
                == snap.verified_manifest(site, root, site.names, metadata=(META,)), "receipt_seal")
    except gov.CHANGED:
        raise gov.Difference("receipt_seal") from None
    try:
        row = once.read_json(site, root / META)
    except gov.CHANGED:
        raise gov.Difference("receipt_format") from None
    row = inspect_daily(row, release=site.release, slot=slot, now=now, expected=len(site.names))
    require(row["status"] == "completed" and name == snap.stamp(row["started_at"]),
            "receipt_seal")
    return row


def failure_file(output, slot):
    return output / (".failure-" + snap.stamp(slot)[:8] + ".json")


def natural_marker(output, slot):
    return output / (".natural-" + snap.stamp(slot)[:8])


def read_failure(site, output, slot, now):
    path = failure_file(output, slot)
    if not os.path.lexists(path):
        return None
    require(mount_id(path) == mount_id(output), "receipt_seal")
    row = inspect_daily(once.read_json(site, path), release=site.release, slot=slot,
                        now=now, expected=len(site.names))
    require(row["status"] != "completed", "receipt_format")
    return row


def observation(site, issues, receipt=None):
    result = {"schema": 1, "check": DAILY_CHECK, "release": site.release,
              "differences": sorted(set(issues))}
    if receipt is not None:
        result["receipt"] = receipt
    return result


def observe(site, operation):
    issues = site.differences()
    if issues:
        return observation(site, issues)
    output, _, _ = site.roots()
    source_boundaries(site, site.profile(), output)
    preflight = operation == "preflight"
    now = int(time.time())
    slot = slot_for(now)
    if now < slot:
        return observation(site, [] if preflight else ["not_due"])
    name = snap.latest(output)
    if name and name > snap.stamp(now):
        return observation(site, ["receipt_time"])
    if name and name[:8] == snap.stamp(slot)[:8]:
        failure = read_failure(site, output, slot, now)
        if failure and failure["status"] == "publication_uncertain":
            return observation(site, ["publication_uncertain"], None if preflight else failure)
        row = verify_published(site, output, name, slot, now)
        if preflight:
            return observation(site, [])
        return observation(site, [] if row["execution"] == "natural" else ["not_natural"], row)
    if preflight:
        return observation(site, [])
    row = read_failure(site, output, slot, now)
    if row is not None:
        return observation(site, [row["status"]], row)
    if os.path.lexists(natural_marker(output, slot)):
        return observation(site, ["unconfirmed"])
    return observation(site, ["not_executed"])


def run(site, operation):
    started = int(time.time())
    slot = slot_for(started)
    natural = operation == "run"
    require(slot <= started < slot + 60 if natural else started >= slot + 60, "outside_slot")
    issues = site.differences()
    if issues:
        return 1, observation(site, issues)
    require(not natural or cron_parent(site.daemon(), site.cron_job()), "cron_origin")
    output, _, _ = site.roots()
    with site.lock(acquire=True) as fd:
        once.lock_inode(site.path("lock"), fd, site.config["lock_identity"])
        source_boundaries(site, site.profile(), output)
        previous = snap.latest(output)
        name = snap.stamp(started)
        require(previous is None or previous <= name, "clock_changed")
        if previous and previous[:8] == name[:8]:
            failure = read_failure(site, output, slot, started)
            if failure and failure["status"] == "publication_uncertain":
                return 1, failure
            return 0, verify_published(site, output, previous, slot, started)
        marker = natural_marker(output, slot)
        if natural and os.path.lexists(marker):
            row = read_failure(site, output, slot, started)
            return 1, row or observation(site, ["unconfirmed"])
        snapshot = output / name
        stop = min(slot + (900 if natural else 21 * 3600), started + 900)
        failure = failure_file(output, slot)
        code = "write_fence"
        registered = None

        def receipt(status):
            return daily_receipt(release=site.release, started=started, finished=int(time.time()),
                                 execution="natural" if natural else "retry", status=status,
                                 expected=len(site.names), registered=registered,
                                 verified=len(site.names) + 1 if status == "completed" else 0)

        try:
            fence.restrict(fence.MUTATE, paths=[(output, fence.MUTATE),
                                              (once.DEV_NULL, fence.WRITE_FILE)])
            code = "output"
            if natural:
                gov.atomic_write(marker, b"", 0o600)
            with once.deadline(max(0.001, stop - time.time())):
                code = "inventory"
                paths, ids, registrations = source_set(site, fd)
                registered = len(registrations)
                once.check_capacity(output, site.policy["min_free_bytes"], paths.values())
                code = "output"
                snapshot.mkdir(mode=0o700)
                (snapshot / "warehouses").mkdir(mode=0o700)
                code = "copy_failed"
                for key, path in sorted(paths.items()):
                    code = "source_integrity"
                    raw = once.source_query(path, ids[key], "PRAGMA integrity_check(1);", (fd,), 120)
                    require(once.strict_json_loads(raw) == [{"integrity_check": "ok"}],
                            "source_integrity")
                    code = "copy_failed"
                    with once.input_file(path, ids[key]) as file_fd:
                        snap.copy_database(path, destination(snapshot, key), fd, standalone=True,
                                           before_exec=lambda: once.sqlite_input(file_fd, snapshot))
                code = "restore_check"
                for key in paths:
                    snap.verify_snapshot(destination(snapshot, key))
                require(snap.registrations(snapshot / "master.db") == registrations, "restore_check")
                code = "source_changed"
                require(source_set(site, fd) == (paths, ids, registrations), "source_changed")
                once.lock_inode(site.path("lock"), fd, site.config["lock_identity"])
                require(DailySite(site.pin).policy == site.policy and site.roots()[0] == output
                        and snap.latest(output) == previous, "authority")
                require(not site.differences(), "cron_drift")
                require(started <= time.time() < stop, "clock_changed")
                code = "output"
                row = receipt("completed")
                gov.atomic_write(snapshot / META, once.canonical(row), 0o600)
                seal = snap.verified_manifest(site, snapshot, site.names, metadata=(META,))
                gov.atomic_write(snapshot / snap.SEAL, seal, 0o600)
                gov.sync_dir(output)
                require(started <= time.time() < stop, "clock_changed")
            # The sealed set is complete. An interrupted pointer update is reconciled by readback.
            snap.publish(output, name)
        except ERRORS as error:
            if isinstance(error, gov.Difference) and str(error) in DAILY_FAILURES:
                code = str(error)
            row = receipt(code)
            try:
                # Preserve evidence if the result window can no longer be attributed to this day.
                inspect_daily(row, release=site.release, slot=slot, now=row["finished_at"],
                              expected=len(site.names))
                before = None
                if os.path.lexists(failure):
                    require(mount_id(failure) == mount_id(output), "output")
                    before = site.read(failure, private=True, mode=0o600)
                gov.atomic_write(failure, once.canonical(row), 0o600, expected=before)
            except ERRORS:
                pass  # The original failure is still returned via stdout and nonzero exit.
            return 1, row
        return 0, row


def destination(root, name):
    return root / name if name == "master.db" else root / "warehouses" / name


def main(operation, pin, site_pin=None):
    os.umask(0o077)
    site = None
    try:
        site = DailySite(pin)
        if operation == "preflight":
            require(site_pin == site.policy["site_sha256"], "release_authority")
        if operation in {"run", "retry"}:
            once.installed_sqlite(site.policy)
            status, row = run(site, operation)
            print(json.dumps(row, sort_keys=True))
            return status
        if operation in {"stage", "adopt", "withdraw"}:
            row = site.stage() if operation == "stage" else site.transition(
                withdraw=operation == "withdraw")
        else:
            row = observe(site, operation)
        if row["differences"] or operation != "check":
            print(json.dumps(row, sort_keys=True))
        return int(bool(row["differences"]))
    except ERRORS as error:
        allowed = DAILY_FAILURES | {
            "clock_changed", "cron_origin", "lock_busy", "lock_file", "outside_slot",
            "registered_missing", "release_authority", "staged_asset", "cron_preimage",
            "guard_version", "receipt_time", "receipt_version", "receipt_coverage",
            "receipt_format", "receipt_seal", "scheduler_not_paused", "backup_running",
            "backup_window_overlap", "duplicate_entry", "duplicate_daemon", "cron_daemon",
            "cron_format", "cron_inventory", "cron_timezone", "cron_schedule", "cron_command",
            "file_metadata", "cron_readback", "cron_restore", "cron_cas", "payload_digest",
            "site_pin",
        }
        code = str(error) if isinstance(error, gov.Difference) and str(error) in allowed else "denied"
        row = observation(site, [code]) if site else {
            "schema": 1, "check": DAILY_CHECK, "differences": [code],
        }
        print(json.dumps(row, sort_keys=True))
        return 75 if code == "lock_busy" else 1
