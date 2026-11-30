"""Protected backup configuration checks and exact cron adoption."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from string import Template
from zoneinfo import ZoneInfo

from scripts.hosting import HostingError, strict_json_loads
from scripts.prod_agent.native_ports import MAX_INPUT, protected_path, read_protected
from scripts.prod_agent.relay_protocol import SYSTEM_ENV, checked_file, digest, hex_id, sync_dir

ASSETS = Path(__file__).resolve().parent
MANIFEST = json.loads((ASSETS / "manifest.json").read_bytes())
DAILY_GUARD = "/usr/local/sbin/dailycheck-backup-daily"
DAILY_ENTRY = "/opt/dailycheck-backup-daily/deploy/backup/entry.py"
DAILY_PREFLIGHT_CODES = {
    "denied", "payload_digest", "payload_file", "cron_command", "cron_schedule", "cron_digest",
    "cron_file", "guard_version", "guard_file", "lock_file", "lock_identity", "cron_inventory",
    "duplicate_entry", "stage_c_active", "cron_daemon", "duplicate_daemon", "cron_timezone",
    "cron_format", "site_pin", "release_authority", "file_metadata", "cron_preimage", "output",
    "authority", "inventory", "source_identity",
    "receipt_time", "receipt_version", "receipt_coverage", "receipt_format", "receipt_seal",
    "publication_uncertain",
}
CHANGED = (OSError, ValueError, HostingError, subprocess.SubprocessError)
ABSOLUTE = rb"/[A-Za-z0-9_./-]+"
ASSIGNMENT = re.compile(rb"(?P<name>SHELL|PATH)[ \t]*=[ \t]*(?P<value>.*)")
CRON_JOB = re.compile(
    rb"(?P<fields>(?:[^ \t]+[ \t]+){6})(?P<command>" + ABSOLUTE
    + rb")(?:[ \t]+>>[ \t]+" + ABSOLUTE + rb"[ \t]+2>&1)?[ \t]*"
)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class Difference(ValueError):
    """Only fixed difference codes cross the protected boundary."""


def require(condition, code):
    if not condition:
        raise Difference(code)


def parse_cron(raw):
    # Keep the Stage C parser's LF/ASCII field separators and sole entry semantics.
    require(raw.endswith(b"\n"), "cron_format")
    text = raw.decode("utf-8")
    require(all(c in "\n\t " or (not c.isspace() and unicodedata.category(c) != "Cc")
                for c in text), "cron_format")
    result = None
    seen = set()
    offset = 0
    for line in raw.splitlines(keepends=True):
        body = line[:-1].lstrip(b" \t")
        if body and not body.startswith(b"#"):
            assignment = ASSIGNMENT.fullmatch(body)
            if assignment:
                name, value = assignment.groups()
                require(result is None and name not in seen, "cron_format")
                seen.add(name)
                value = value.rstrip(b" \t")
                if value[:1] in {b"'", b'"'} and value.endswith(value[:1]):
                    value = value[1:-1]
                paths = value.split(b":") if name == b"PATH" else [value]
                require(all(re.fullmatch(ABSOLUTE, path) for path in paths), "cron_format")
            else:
                job = CRON_JOB.fullmatch(body)
                require(job is not None and result is None, "cron_format")
                start = offset + len(line) - 1 - len(body) + job.start("command")
                command = job["command"]
                result = (job["fields"].split(), command, (start, start + len(command)))
        offset += len(line)
    require(result is not None, "cron_format")
    return result


def render(template, **values):
    return Template((ASSETS / template).read_text()).substitute(values).encode()


def outside_backup(start, end):
    zone = ZoneInfo(MANIFEST["timezone"])
    local = datetime.fromtimestamp(start, zone)
    minute, hour = map(int, MANIFEST["schedule"][:2])
    for day in (local - timedelta(days=1), local, local + timedelta(days=1)):
        scheduled = day.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
        require(end < scheduled - 900 or start > scheduled + 900, "backup_window_overlap")


def release_window(pin, *, rollback=False):
    # Reuse Stage C's bounded window and minimum initial budget. A later signed
    # rollback may take place after that window, with its own exclusion margin.
    window = pin["window"]
    require(isinstance(window, list) and len(window) == 2, "release_window")
    start, end = window
    require(type(start) is type(end) is int and 0 < end - start <= 1800, "release_window")
    now = time.time()
    if rollback:
        outside_backup(now, now + 120)
    else:
        require(start <= now and now + 1320 < end, "release_window")
        outside_backup(start, end)


class Site:
    def __init__(self, pin, *, fixture=None):
        self.root = fixture
        self.owner = os.geteuid()
        require(fixture is not None or sys.platform == "linux" and self.owner == 0, "site_authority")
        try:
            raw = self.read(self.path("site"), private=True)
            require(hex_id(pin, 64) and sha(raw) == pin, "site_pin")
            self.config = strict_json_loads(raw)
            require(isinstance(self.config, dict) and set(self.config) == {
                "release", "preimage_sha256", "lock_identity", "cron_executable_sha256",
                "payload_sha256",
            }, "site_pin")
            lock = self.config["lock_identity"]
            require(hex_id(self.config["release"], 40)
                    and hex_id(self.config["preimage_sha256"], 64)
                    and hex_id(self.config["cron_executable_sha256"], 64)
                    and hex_id(self.config["payload_sha256"], 64)
                    and isinstance(lock, list) and len(lock) == 2
                    and all(type(number) is int and number > 0 for number in lock), "site_pin")
        except CHANGED:
            raise Difference("site_pin") from None

    def locate(self, absolute):
        return Path(absolute) if self.root is None else self.root / absolute.lstrip("/")

    def path(self, role):
        return self.locate(MANIFEST[role])

    def read(self, path, *, private=False, mode=None):
        checked_file(path, anchor=self.root, private=private)
        if mode is not None:
            info = path.stat()
            require(info.st_gid == (0 if self.root is None else os.getegid())
                    and stat.S_IMODE(info.st_mode) == mode, "file_metadata")
        return read_protected(path, self.owner, anchor=self.root, private=private)

    def cron(self, original=None, *, command=None):
        # The template declares the sole job. Project its guarded command onto
        # the pinned production preimage without normalizing other bytes.
        command = command or MANIFEST["guard"]
        template = render("cron.in", schedule=" ".join(MANIFEST["schedule"]),
                           principal=MANIFEST["principal"], guard=command)
        first, last = self.schedule(template, command)
        if original is None:
            original = self.preimage()
        start, end = self.schedule(original, MANIFEST["payload"])
        return original[:start] + template[first:last] + original[end:]

    def guard(self):
        return render("guard.sh.in", release=self.config["release"], lock=MANIFEST["lock"],
                      lock_identity=":".join(map(str, self.config["lock_identity"])),
                      payload=MANIFEST["payload"], payload_sha256=self.config["payload_sha256"],
                      armed=MANIFEST["stage_c_armed"])

    def schedule(self, raw, command):
        fields, actual, span = parse_cron(raw)
        require(fields == [value.encode() for value in (*MANIFEST["schedule"], MANIFEST["principal"])],
                "cron_schedule")
        require(actual == command.encode(), "cron_command")
        return span

    def preimage(self):
        raw = self.read(self.path("preimage"), private=True, mode=0o600)
        require(sha(raw) == self.config["preimage_sha256"], "cron_preimage")
        self.schedule(raw, MANIFEST["payload"])
        return raw

    def payload(self):
        raw = self.read(self.path("payload"), mode=0o755)
        require(sha(raw) == self.config["payload_sha256"], "payload_digest")

    def cron_spool_file(self, path):
        # A user's crontab can be user-owned. Read only a bounded regular FD
        # from the fixed spool, with no alias or blocking special file.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and info.st_size <= MAX_INPUT, "cron_inventory")
            raw = stream.read(MAX_INPUT + 1)
            require(len(raw) <= MAX_INPUT, "cron_inventory")
            return raw

    def exclusive_route(self):
        require(not os.path.lexists(self.path("stage_c_armed")), "stage_c_active")
        require(not os.path.lexists(self.path("stage_c_cron")), "duplicate_entry")
        needles = tuple(Path(MANIFEST[role]).name.encode()
                         for role in ("payload", "guard", "stage_c_guard")) + (
                             Path(DAILY_GUARD).name.encode(), b"backup_all.sh", b"backup-once",
                             b"daily-run", b"daily-retry",
                         )
        hit_count = 0
        for role in MANIFEST["cron_inventory"]:
            root = self.locate(role)
            if not os.path.lexists(root):
                continue
            spool = role.startswith("/var/spool/cron")
            if spool:
                protected_path(root.parent, self.owner, anchor=self.root)
                info = root.lstat()
                require(stat.S_ISDIR(info.st_mode) and info.st_uid == self.owner
                        and not info.st_mode & 0o002
                        and (not info.st_mode & 0o020 or info.st_mode & stat.S_ISVTX),
                        "cron_inventory")
            else:
                protected_path(root, self.owner, anchor=self.root)
            paths = root.iterdir() if root.is_dir() else (root,)
            for path in paths:
                if role == "/etc/cron.d" and not re.fullmatch(r"[A-Za-z0-9_-]+", path.name):
                    continue
                if path.name.startswith("."):
                    continue
                # Debian may leave username subdirectories under /var/spool/cron.
                # The nested crontabs directory is scanned as its own root.
                if path == self.locate("/var/spool/cron/crontabs"):
                    continue
                raw = self.cron_spool_file(path) if spool else self.read(path)
                count = sum(any(needle in line for needle in needles)
                            for line in raw.splitlines()
                            if not line.lstrip(b" \t").startswith(b"#"))
                if count:
                    require(path == self.path("cron"), "duplicate_entry")
                    hit_count += count
        require(hit_count == 1, "cron_inventory")

    def cron_status(self, unit):
        result = subprocess.run(
            ["/usr/bin/systemctl", "show", unit, "--no-pager", "--all",
             "--property=LoadState,ActiveState,SubState,MainPID,ControlGroup"],
            cwd="/", env=SYSTEM_ENV, check=False, timeout=5, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        fields = dict(line.split("=", 1) for line in result.stdout.decode().splitlines())
        require(result.returncode == 0 or result.returncode == 1
                and fields.get("LoadState") == "not-found", "cron_daemon")
        return fields

    def daemon(self, *, paused=False):
        unit = MANIFEST["cron_unit"]
        primary, other = self.cron_status(unit), self.cron_status("crond.service")
        pid = primary.get("MainPID", "")
        require(other.get("ActiveState") in {"inactive", "failed"}
                or not paused and other.get("ActiveState") == "active"
                and other.get("MainPID") == pid, "duplicate_daemon")
        if paused:
            require(primary.get("LoadState") == "loaded" and pid == "0"
                    and primary.get("ActiveState") == "inactive", "scheduler_not_paused")
            return
        group = "/system.slice/" + unit
        require(primary.get("LoadState") == "loaded" and primary.get("ActiveState") == "active"
                and primary.get("SubState") == "running" and pid.isascii() and pid.isdecimal()
                and int(pid) > 1 and primary.get("ControlGroup") == group, "cron_daemon")
        proc = self.locate("/proc") / pid
        exe = self.path("cron_executable")
        # The executable is platform code, not a private site parameter.
        require(proc.stat().st_uid == self.owner and (proc / "exe").resolve() == exe
                and sha(self.read(exe)) == self.config["cron_executable_sha256"]
                and (proc / "cgroup").read_text().splitlines() == ["0::" + group], "cron_daemon")
        env = (proc / "environ").read_bytes().split(b"\0")
        require(not any(e.startswith((b"TZ=", b"CRON_TZ=")) for e in env), "cron_timezone")
        zone = MANIFEST["timezone"]
        expected = self.locate("/usr/share/zoneinfo/" + zone).read_bytes()
        require(self.locate("/etc/timezone").read_text().strip() == zone
                and self.locate("/etc/localtime").read_bytes() == expected
                 and (proc / "root/etc/localtime").read_bytes() == expected, "cron_timezone")
        return int(pid)

    def idle(self):
        commands = {os.fsencode(MANIFEST[r]) for r in ("guard", "payload", "stage_c_guard")}
        commands.update({os.fsencode(DAILY_GUARD), b"daily-run", b"daily-retry"})
        for proc in self.locate("/proc").iterdir():
            if not proc.name.isdecimal():
                continue
            try:
                argv = (proc / "cmdline").read_bytes().split(b"\0")
            except (FileNotFoundError, ProcessLookupError):
                continue
            require(not commands.intersection(argv), "backup_running")

    @contextmanager
    def lock(self, *, acquire=False):
        try:
            path = checked_file(self.path("lock"), anchor=self.root)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except (OSError, ValueError):
            raise Difference("lock_file") from None
        try:
            info = os.fstat(fd)
            current = path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == self.owner
                    and info.st_gid == (0 if self.root is None else os.getegid())
                    and [info.st_dev, info.st_ino] == self.config["lock_identity"]
                    and (info.st_dev, info.st_ino) == (current.st_dev, current.st_ino),
                    "lock_identity")
            if acquire:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Difference("lock_busy") from None
            yield fd
        finally:
            os.close(fd)

    def lock_check(self):
        with self.lock():
            pass

    def installed_cron(self):
        raw = self.read(self.path("cron"), mode=0o644)
        self.schedule(raw, MANIFEST["guard"])
        require(raw == self.cron(), "cron_digest")

    def installed_guard(self):
        require(self.read(self.path("guard"), mode=0o755) == self.guard(), "guard_version")

    def differences(self):
        checks = (
            ("cron_file", self.installed_cron), ("guard_file", self.installed_guard),
            ("payload_file", self.payload), ("lock_file", self.lock_check),
            ("cron_inventory", self.exclusive_route), ("cron_daemon", self.daemon),
        )
        issues = []
        for code, check in checks:
            try:
                check()
            except Difference as error:
                issues.append(str(error))
            except CHANGED:
                issues.append(code)
        return sorted(set(issues))

    def receipt(self):
        return {"release": self.config["release"], "cron_sha256": sha(self.cron()),
                "guard_sha256": sha(self.guard()), "payload_sha256": self.config["payload_sha256"],
                "preimage_sha256": self.config["preimage_sha256"]}

    def stage(self):
        original = self.preimage()
        self.payload()
        self.lock_check()
        self.exclusive_route()
        cron = self.read(self.path("cron"), mode=0o644)
        guarded = self.cron(original)
        require(cron in {original, guarded}, "cron_preimage")
        directory = protected_path(self.path("staging"), self.owner, anchor=self.root, private=True)
        for role, raw, mode in (("cron", guarded, 0o600), ("guard", self.guard(), 0o700)):
            path = directory / role
            if not os.path.lexists(path):
                atomic_write(path, raw, mode)
            require(self.read(path, private=True, mode=mode) == raw, "staged_asset")
        return self.receipt()

    def transition(self, *, withdraw=False):
        """Replace the single active cron file after checking both exact states."""
        now = time.time()
        outside_backup(now, now + 120)
        with self.lock(acquire=True):
            original = self.preimage()
            guarded = self.cron(original)
            before, after = (guarded, original) if withdraw else (original, guarded)
            path = self.path("cron")
            self.daemon(paused=True)
            self.payload()
            self.exclusive_route()
            self.idle()
            current = self.read(path, mode=0o644)
            require(current in {before, after}, "cron_preimage")
            if not withdraw:
                directory = protected_path(self.path("staging"), self.owner, anchor=self.root,
                                           private=True)
                require(self.read(directory / "cron", private=True, mode=0o600) == guarded
                        and self.read(directory / "guard", private=True, mode=0o700) == self.guard(),
                        "staged_asset")
                if not os.path.lexists(self.path("guard")):
                    protected_path(self.path("guard").parent, self.owner, anchor=self.root)
                    atomic_write(self.path("guard"), self.guard(), 0o755)
            self.installed_guard()
            if current != after:
                self.replace_cron(before, after)
            return {**self.receipt(), "cron_readback_sha256": sha(after)}

    def replace_cron(self, before, after):
        path = self.path("cron")
        try:
            atomic_write(path, after, 0o644, expected=before)
            require(self.read(path, mode=0o644) == after, "cron_readback")
            self.exclusive_route()
            self.idle()
            self.daemon(paused=True)
        except CHANGED:
            if self.read(path, mode=0o644) == after:
                # The old direct route can only be restored while the scheduler is paused.
                self.daemon(paused=True)
                atomic_write(path, before, 0o644, expected=after)
                require(self.read(path, mode=0o644) == before, "cron_restore")
            raise


def atomic_write(path, raw, mode, *, expected=None):
    fd, name = tempfile.mkstemp(prefix=".dailycheck-backup.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is None:
            os.link(temporary, path)  # Never replace a concurrent staging/guard publication.
            temporary.unlink()
        else:
            require(path.read_bytes() == expected, "cron_cas")
            os.replace(temporary, path)
        sync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def result(issues):
    return {"schema": 1, "check": "dailycheck_backup", "differences": issues}


@contextmanager
def release_guard(profile, target, report, *, rollback=False):
    """Called with the relay's existing attempt lock held."""
    if "backup_governance" not in profile:
        yield None
        return
    pin = profile["backup_governance"]
    with ExitStack() as stack:
        try:
            fields = {"target", "scope", "site_sha256", "window"}
            require(isinstance(pin, dict) and set(pin) in (fields, fields | {"daily_approval_sha256"})
                    and pin["target"] == digest(target)
                    and pin["scope"] in ("backup", "migration"), "release_authority")
            release_window(pin, rollback=rollback)
            site = Site(pin["site_sha256"])
            fd = stack.enter_context(site.lock(acquire=True))
            if "daily_approval_sha256" in pin:
                require(hex_id(pin["daily_approval_sha256"], 64), "release_authority")
                checked_file(Path(DAILY_ENTRY), private=False)
                rc = subprocess.run(
                    ["/usr/bin/python3", "-I", "-S", "-B", DAILY_ENTRY, "daily-preflight",
                     "--approval-sha256", pin["daily_approval_sha256"],
                     "--site-sha256", pin["site_sha256"]],
                    env=SYSTEM_ENV, cwd="/", capture_output=True, timeout=30, check=False,
                )
                issues = daily_preflight_result(rc)
            else:
                issues = site.differences()
            if issues:
                report(backup_check=result(issues))
                raise Difference("backup_drift")
            site.idle()
            release_window(pin, rollback=rollback)
        except CHANGED as error:
            if not isinstance(error, Difference):
                report(backup_check=result(["backup_preflight_unavailable"]))
            elif str(error) != "backup_drift":
                report(backup_check=result([str(error)]))
            raise
        yield fd


def daily_preflight_result(process):
    code = "backup_preflight_unavailable"
    require(process.returncode in {0, 1} and not process.stderr, code)
    row = strict_json_loads(process.stdout, max_bytes=2048)
    require(isinstance(row, dict) and type(row.get("schema")) is int and row["schema"] == 1
            and row.get("check") == "dailycheck_backup_daily", code)
    if process.returncode == 1 and row.get("status") == "bootstrap_denied":
        return ["bootstrap_denied"]
    issues = row.get("differences")
    require(isinstance(issues, list) and bool(issues) == bool(process.returncode)
            and all(isinstance(issue, str) and issue in DAILY_PREFLIGHT_CODES for issue in issues)
            and (issues or hex_id(row.get("release"), 40)), code)
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["check", "readback", "stage", "adopt", "withdraw"])
    parser.add_argument("--site-sha256", required=True)
    args = parser.parse_args()
    try:
        site = Site(args.site_sha256)
        if args.operation in {"check", "readback"}:
            issues = site.differences()
            if issues:
                print(json.dumps(result(issues), sort_keys=True))
                return 1
            if args.operation == "readback":
                print(json.dumps(site.receipt(), sort_keys=True))
        else:
            receipt = (site.stage() if args.operation == "stage"
                       else site.transition(withdraw=args.operation == "withdraw"))
            print(json.dumps(receipt, sort_keys=True))
    except CHANGED as error:
        code = str(error) if isinstance(error, Difference) else "protected_input_unavailable"
        print(json.dumps(result([code]), sort_keys=True))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
