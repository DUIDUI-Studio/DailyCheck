"""Same-schema writer admission on the installed legacy lock inodes."""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from scripts.blue_green import deploy_state as ds
from scripts.hosting import strict_json_loads
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import (
    LIGHTWEIGHT_STATE_PATH,
    canonical,
    checked_file,
    digest,
    hex_id,
    read_file,
    require,
    sync_dir,
)

# These basenames are existing on-host interfaces used by installed writer units.
FENCE_DIR = "dc102-writer-fence"
WRITER_LOCK = "writers.lock"
GLOBAL_LOCK = "dailycheck-bluegreen.lock"
WRITER_FILE = "state.json"
SCHEMA = 13
PORTS = {"blue": (8090, 5100), "green": (8091, 5101)}
LOCKS = {"attempt", "global", "writers"}
V13_ENV = "DAILYCHECK_V13_GLOBAL_FD"


def inode(path):
    info = path.stat(follow_symlinks=False)
    return [info.st_dev, info.st_ino]


def db_shape(master):
    info = master.stat(follow_symlinks=False)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe v13 master inode")
    with closing(sqlite3.connect(master.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        connection.execute("BEGIN")
        require(connection.execute("PRAGMA user_version").fetchone() == (SCHEMA,),
                "protected writer requires schema v13")
        schema = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
        ).fetchall()
    require(inode(master) == [info.st_dev, info.st_ino], "v13 master inode changed during readback")
    return digest(schema)


def writer_record(root, *, anchor=None):
    protected_path(root, 0, anchor=anchor)
    path = checked_file(root / WRITER_FILE, anchor=anchor, private=False)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as content:
        info = os.fstat(content.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and not info.st_mode & 0o022 and os.path.samestat(info, path.lstat()), "unsafe writer state")
        row = strict_json_loads(content.read(4097), max_bytes=4096)
    require(isinstance(row, dict) and set(row) == {"attempt", "phase", "color", "master", "database"}
            and hex_id(row["attempt"], 32) and row["phase"] in {"closed", "boot", "serving"}
            and row["color"] in PORTS and hex_id(row["database"], 64)
            and isinstance(row["master"], list) and len(row["master"]) == 2
            and all(type(value) is int and value >= 0 for value in row["master"]), "invalid v13 writer state")
    return row


def save_writer(root, row):
    # Preserve the existing published file mode. Lowered writer units read it.
    fd, name = tempfile.mkstemp(prefix=".writer-state-", dir=root)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(row))
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(path, root / WRITER_FILE)
        sync_dir(root)
    finally:
        path.unlink(missing_ok=True)


def check_lock(path, fd, expected):
    opened = os.fstat(fd)
    require(stat.S_ISREG(opened.st_mode) and opened.st_uid == 0 and opened.st_nlink == 1
            and not opened.st_mode & 0o022 and os.path.samestat(path.lstat(), opened)
            and (expected is None or [opened.st_dev, opened.st_ino] == expected),
            "installed v13 lock inode differs")


@contextmanager
def existing_lock(path, mode, expected=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        check_lock(path, fd, expected)
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        check_lock(path, fd, expected)
        yield fd
    finally:
        os.close(fd)


def global_directory(name, *, anchor=None):
    path = Path(name)
    if anchor is None and path == Path("/var/lock"):
        info = path.lstat()
        require(stat.S_ISLNK(info.st_mode) and (info.st_uid, info.st_gid) == (0, 0)
                and os.readlink(path) in {"/run/lock", "../run/lock"}, "legacy global lock alias changed")
        path = Path("/run/lock")
    if anchor is None and path == Path("/run/lock"):
        protected_path(path.parent, 0)
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and (info.st_uid, info.st_gid) == (0, 0)
                and stat.S_IMODE(info.st_mode) == 0o1777, "legacy global lock directory changed")
        return path
    return protected_path(path, 0, anchor=anchor)


def paths(directory, settings, *, anchor=None):
    root = protected_path(directory.parent / FENCE_DIR, 0, anchor=anchor)
    return {
        "attempt": directory / ds.ATTEMPT_LOCK_FILENAME,
        "global": global_directory(settings["control_lock_dir"], anchor=anchor) / GLOBAL_LOCK,
        "writers": root / WRITER_LOCK,
    }


def launch_v13_writer(root, master, color, argv):
    """Entry point shared with the installed v13 unit recipe."""
    require(color in PORTS and argv and argv[0].startswith("/"), "invalid protected writer invocation")
    with existing_lock(root / WRITER_LOCK, fcntl.LOCK_SH) as fd:
        row = writer_record(root)
        require(row["phase"] in {"boot", "serving"} and row["color"] == color
                and row["master"] == inode(master), "protected v13 writer admission closed")
        db_shape(master)
        os.set_inheritable(fd, True)
        os.execv(argv[0], argv)


def nginx_identity(raw):
    """Bind all Nginx bytes except the four canonical upstream weight tokens."""
    config = raw.decode("utf-8")
    rows = list(re.finditer(
        r"(?m)^[ \t]*(?P<directive>server 127\.0\.0\.1:(?P<port>8090|8091|5100|5101) "
        r"(?P<state>down|weight=100);)[ \t]*(?:#[^\r\n]*)?\r?$", config))
    require(len(rows) == 4 and len({row["port"] for row in rows}) == 4,
            "protected nginx requires four distinct writer endpoints")
    uncommented = re.sub(r"(?m)#[^\n]*", lambda hit: " " * len(hit[0]), config)
    for upstream, ports in (("dailycheck", {"8090", "8091"}), ("dailycheck-mcp", {"5100", "5101"})):
        matches = list(re.finditer(r"(?m)^\s*upstream " + upstream + r"\s*\{([^{}]+)\}", uncommented))
        require(len(matches) == 1, "protected nginx upstream membership changed")
        block = matches[0]
        require({row["port"] for row in rows if block.start(1) <= row.start("directive")
                 and row.end("directive") <= block.end(1)} == ports, "protected nginx endpoint moved")
    # Match the actual sed target breadth too, including stray commented directives.
    hits = re.finditer(r"server 127.0.0.1:(?:8090|8091|5100|5101) (?:weight=[0-9]*|down);", config)
    require([hit.span() for hit in hits] == [row.span("directive") for row in rows],
            "nginx helper could alter another directive")
    serving = {int(row["port"]) for row in rows if row["state"] == "weight=100"}
    color = next((key for key, ports in PORTS.items() if set(ports) == serving), None)
    require(color is not None, "Web and MCP routing colors differ")
    pieces = []
    offset = 0
    for row in rows:
        pieces.append(config[offset:row.start("state")])
        offset = row.end("state")
    pieces.append(config[offset:])
    return color, hashlib.sha256("".join(pieces).encode()).hexdigest()


def switch_gate(color, percent, nginx, backup, blue_log, green_log):
    """Revalidate all three durable lock and state relationships inside switch.sh."""
    from scripts.prod_agent.relay_pipeline import database_identity

    profile_raw = checked_file(LIGHTWEIGHT_STATE_PATH).read_bytes()
    profile = strict_json_loads(profile_raw, max_bytes=1024 * 1024)
    settings = profile["v13_transition"]
    pipeline = profile["pipeline"]
    directory = Path(profile["state"])
    require(Path(os.environ["DAILYCHECK_DEPLOY_STATE_DIR"]) == directory and percent == 100
            and (nginx, backup, blue_log, green_log) == tuple(pipeline[key] for key in (
                "nginx_conf", "backup_directory", "blue_access_log", "green_access_log",
            )), "v13 route command changed")
    lock_paths = paths(directory, settings)
    fd = ds.process_lock_fd()
    require(fd is not None, "v13 switch needs inherited deployment lease")
    gfd = int(os.environ[V13_ENV])
    for name, descriptor in (("attempt", fd), ("global", gfd)):
        check_lock(lock_paths[name], descriptor, settings["locks"][name])
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require(inode(lock_paths["writers"]) == settings["locks"]["writers"], "v13 writer lock changed")
    state = ds.load_state(directory, strict=True)
    row = state["worker_relay"]
    attempt = row["target"]["attempt"]
    identity = ds.AttemptIdentity.from_env()
    journal = row["journal"]
    require(identity is not None and identity.owns(state["lock"])
            and state["generation"] == row["target"]["generation"] == state["lock"]["generation"]
            and state["lock"]["attempt_id"] == attempt
            and state["lock"]["sha"] == row["target"]["head"] and row.get("v13")
            and read_file(directory / ds.NATIVE_GUARD_FILENAME) ==
            {"version": 1, "relay": digest(row["target"])},
            "v13 switch is outside the owned attempt")
    require((row["phase"] == "rollback_started" and color == "blue")
            or (row["phase"] == "staging" and color == "blue" and not journal
                and row.get("v13_handover") == "started" and row["v13"]["predecessor"]["color"] == "green")
            or (row["phase"] == "staging" and color == "green" and journal
                and journal[-1]["stage"] == "switch" and "completed_at" not in journal[-1]),
            "v13 switch direction is not in the journal")
    release = read_file(checked_file(directory / f"relay-{attempt}" / "release-data.json"))
    require(release["target"] == row["target"] and release["ci"] == row["ci"]
            and release["profile_sha256"] == hashlib.sha256(profile_raw).hexdigest()
            and digest(release) == row.get("release_data"), "v13 switch admission or profile changed")
    master = Path(pipeline["source_db"]) / "master.db"
    writers = writer_record(directory.parent / FENCE_DIR)
    require(writers["phase"] == "boot" and writers["color"] == color
            and writers["attempt"] == attempt and writers["master"] == inode(master)
            and db_shape(master) == row["v13"]["schema"]
            and writers["database"] == profile["source_db_identity"]
            == database_identity(master.parent, profile.get("external_warehouse_dbs"))
            and nginx_identity(checked_file(nginx, private=False).read_bytes())[1] == settings["nginx_layout"],
            "v13 switch lost physical database or route evidence")
