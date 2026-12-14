"""V13 in-place transitions with real SQLite and the deployed lock protocol."""

import fcntl
import hashlib
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from scripts.blue_green import deploy_state as ds
from scripts.ci.relay_exact import offline
from scripts.prod_agent import relay_v13
from scripts.prod_agent import relay_v13_linux as linux
from scripts.prod_agent.relay_pipeline import database_identity
from scripts.prod_agent.relay_v13 import V13, handover_recipe, no_migration
from scripts.prod_agent.relay_vps import Server

pytestmark = pytest.mark.skipif(os.environ.get("DAILYCHECK_RELAY_SSH_INTEGRATION") != "1",
                                reason="requires isolated Linux/root and real flock")
ROOT = Path(__file__).resolve().parents[1]
ATTEMPT, PREVIOUS = "1" * 32, "2" * 32
BASE, HEAD = "a" * 40, "b" * 40
TARGET = {"attempt": ATTEMPT, "generation": 9, "base": BASE, "head": HEAD,
          "tree": "c" * 40, "pr": 49, "pr_id": 505, "pr_node": "synthetic_pr",
          "source": "e" * 64, "ref": "refs/heads/synthetic"}
TRUST = "d" * 64


@pytest.fixture
def lab(monkeypatch):
    def jobs(unit, *fields):
        assert unit in relay_v13.UNITS["blue"] + relay_v13.UNITS["green"]
        assert fields == ("Job",)
        return {"Job": "0"}

    monkeypatch.setattr(relay_v13, "_systemd", jobs)
    assert sys.platform == "linux" and os.geteuid() == 0 and offline()
    with tempfile.TemporaryDirectory(prefix="relay-v13-", dir="/var/lib") as root:
        instance = Lab(Path(root))
        instance.monkeypatch = monkeypatch
        monkeypatch.setattr(linux, "LIGHTWEIGHT_STATE_PATH", instance.root / "profile.json")
        yield instance


class Lab:
    def __init__(self, root):
        self.root = root
        self.state, self.fence, self.global_dir, self.source, self.releases, seed = (
            root / name for name in ("state", linux.FENCE_DIR, "control", "source", "releases", "seed"))
        for path in (self.state, self.fence, self.global_dir, self.source, self.releases, seed):
            path.mkdir(mode=0o700)
        (self.source / "warehouses").mkdir(mode=0o700)
        self.master = self.source / "master.db"
        with closing(sqlite3.connect(self.master)) as db, db:
            db.executescript("""
                PRAGMA user_version=13;
                CREATE TABLE item_routing_stockout_state(pause_id, tenant_id, canonical_id);
                CREATE TABLE item_routing_stockout_events(id, operation, pause_id, tenant_id,
                                                         canonical_id, warehouse_code);
                CREATE TABLE business_rows(note TEXT NOT NULL);
                INSERT INTO business_rows VALUES ('before');
            """)
        self.lock_paths = {"attempt": self.state / ds.ATTEMPT_LOCK_FILENAME,
                           "global": self.global_dir / linux.GLOBAL_LOCK,
                           "writers": self.fence / linux.WRITER_LOCK}
        for path in self.lock_paths.values():
            path.touch(mode=0o600)
        self.pins = {name: linux.inode(path) for name, path in self.lock_paths.items()}
        self.nginx = root / "nginx.conf"
        self.nginx.write_bytes((ROOT / "scripts/blue_green/nginx-site.conf").read_bytes())
        assert linux.nginx_identity(self.nginx.read_bytes())[0] == "blue"
        self.layout = linux.nginx_identity(self.nginx.read_bytes())[1]
        self.profile = {
            "state": str(self.state), "seed": str(seed), "authority": str(root),
            "release_root": str(self.releases), "baseline_blue": str(self.releases / BASE),
            "fixture_observation_seconds": 1, "routing_mode_proof": True, "hosted_verify": True,
            "source_db_identity": database_identity(self.source),
            "pipeline": {"source_db": str(self.source), "nginx_conf": str(self.nginx),
                         "backup_directory": str(root / "backups"), "blue_access_log": str(root / "blue.log"),
                         "green_access_log": str(root / "green.log")},
            "v13_transition": {
                "baseline": BASE, "baseline_color": "blue", "nginx_layout": self.layout,
                "locks": self.pins, "control_lock_dir": str(self.global_dir),
                "baseline_mcp_order_changes": False,
                "blue_recipes": {unit: TRUST for unit in ("dailycheck.service", "dailycheck-mcp.service")},
            },
        }
        profile_path = root / "profile.json"
        profile_path.write_bytes(linux.canonical(self.profile))
        profile_path.chmod(0o600)
        self.server = Server(profile_path, root, local=True, release_data={
            "target": TARGET, "runtime_base": BASE, "ci": TRUST,
            "profile_sha256": hashlib.sha256(profile_path.read_bytes()).hexdigest(),
            "permit_sha256": TRUST, "verified_receipt_sha256": TRUST,
        })
        self.adapter = V13(self.server)
        self.events = []
        self.process_color = "blue"
        self.green_sha = HEAD
        self.process_epoch = 1
        self.adapter._units = self.units
        self.adapter._start = self.start
        self.adapter._drain = self.drain
        self.adapter._switch = self.switch
        self.server.runtime = self.runtime
        self.server.stage = lambda name: self.adapter.transition("blue", ds.process_lock_fd())
        self.writer = None
        self.take_writer()
        linux.save_writer(self.fence, {
            "attempt": PREVIOUS, "phase": "serving", "color": "blue",
            "master": linux.inode(self.master), "database": self.profile["source_db_identity"],
        })
        state = ds._empty_state()
        state.update(generation=8, deployed={"sha": BASE, "generation": 8, "outcome_id": PREVIOUS})
        ds.save_state(self.state, state)

    def take_writer(self):
        self.writer = linux.existing_lock(self.lock_paths["writers"], fcntl.LOCK_SH, self.pins["writers"])
        self.writer.__enter__()

    def units(self, color, pins, *, running=False):
        assert len(pins) == 2
        if running:
            assert self.process_color == color and self.writer is not None

    def start(self, color, pins, fd, global_fd):
        assert ds.process_lock_fd() == fd
        linux.check_lock(self.lock_paths["global"], global_fd, self.pins["global"])
        assert linux.writer_record(self.fence, anchor=self.root)["phase"] == "boot"
        self.events.append(("start", color))
        self.take_writer()
        self.process_color = color
        self.process_epoch += 1

    def drain(self, colors, fd, global_fd):
        assert ds.process_lock_fd() == fd
        linux.check_lock(self.lock_paths["global"], global_fd, self.pins["global"])
        self.events.append(("drain", colors))
        if self.process_color in colors:
            self.writer.__exit__(None, None, None)
            self.writer = self.process_color = None

    def switch(self, color, fd, global_fd):
        assert ds.process_lock_fd() == fd
        linux.check_lock(self.lock_paths["global"], global_fd, self.pins["global"])
        with self.monkeypatch.context() as env:
            env.setenv(linux.V13_ENV, str(global_fd))
            linux.switch_gate(color, 100, *self.route_args)
        self.events.append(("route", color))
        self.set_route(color)

    @property
    def route_args(self):
        return tuple(self.profile["pipeline"][key] for key in (
            "nginx_conf", "backup_directory", "blue_access_log", "green_access_log",
        ))

    def set_route(self, color):
        active = set(linux.PORTS[color])

        def replace(match):
            port = int(match[2])
            return match[1] + ("weight=100" if port in active else "down") + ";"

        text = re.sub(r"(server 127\.0\.0\.1:(8090|8091|5100|5101) )(down|weight=100);",
                      replace, self.nginx.read_text())
        self.nginx.write_text(text)

    def runtime(self, role):
        color = linux.nginx_identity(self.nginx.read_bytes())[0]
        assert role in {"previous", color}
        if self.process_color != color:
            raise ValueError("runtime has no matching writer")
        return {"route": color, "sha": BASE if color == "blue" else self.green_sha,
                "identity": hashlib.sha256(str(self.process_epoch).encode()).hexdigest()}

    @contextmanager
    def lock(self):
        with linux.existing_lock(self.lock_paths["attempt"], fcntl.LOCK_EX) as fd:
            yield fd
        os.environ.pop(ds.ATTEMPT_ENV, None)
        os.environ.pop(ds.ATTEMPT_FD_ENV, None)
        os.environ.pop("DAILYCHECK_DEPLOY_STATE_DIR", None)

    def admission(self, fd):
        state = self.server.state()
        v13, baseline = self.adapter.admit(state, fd)
        self.server.work.mkdir(mode=0o700)
        (self.server.work / "release-data.json").write_bytes(linux.canonical(self.server.release_data))
        (self.server.work / "release-data.json").chmod(0o600)
        ds.native_guard(self.state, self.server.marker)
        state["generation"] = TARGET["generation"]
        state["lock"] = {"attempt_id": ATTEMPT, "generation": TARGET["generation"], "token": "9" * 32,
                         "pr": TARGET["pr"], "sha": HEAD, "session": "local-worker-relay",
                         "deployment": self.server.deployment()}
        state["worker_relay"] = {"target": TARGET, "phase": "staging", "v13": v13, "journal": [],
                                 "release_data": linux.digest(self.server.release_data),
                                 "ci": TRUST, "fixture": True, "rollback_runtime": baseline, "previous_runtime": baseline,
                                 "previous_deployed": state["deployed"], "previous_last_attempt": None}
        ds.save_state(self.state, state)

    def forward(self, fd):
        self.admission(fd)
        self.server._bind_owner(fd)
        self.adapter.initial(fd)
        self.server._set(journal=[{"stage": "switch", "started_at": 1}],
                         v13_green_recipes={"dailycheck-green.service": TRUST, "dailycheck-green-mcp.service": TRUST})
        self.adapter.transition("green", fd)
        with closing(sqlite3.connect(self.master)) as db, db:
            db.execute("INSERT INTO business_rows VALUES ('after cutover')")


def test_v13_switch_then_failed_observation_keeps_accepted_writes_and_inode(lab):
    master = linux.inode(lab.master)
    with lab.lock() as fd:
        lab.forward(fd)
        assert lab.runtime("green")["sha"] == HEAD
        lab.server.rollback("observe", fd)
    assert lab.runtime("blue")["sha"] == BASE
    row = lab.server.state()["worker_relay"]
    assert row["phase"] == "rolled_back" and row["failed_stage"] == "observe"
    assert row["rollback_runtime"]["identity"] == lab.runtime("blue")["identity"]
    assert lab.events.count(("route", "green")) == lab.events.count(("route", "blue")) == 1
    assert linux.inode(lab.master) == master
    with closing(sqlite3.connect(lab.master)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (13,)
        assert db.execute("SELECT note FROM business_rows ORDER BY rowid").fetchall() == [
            ("before",), ("after cutover",)]


def test_recover_v13_at_durable_boot_blue_does_not_repeat_cutover(lab, monkeypatch):
    with lab.lock() as fd:
        lab.forward(fd)
        switch = lab.switch

        def interrupted(color, fd, gfd):
            switch(color, fd, gfd)
            raise KeyboardInterrupt("fixture interrupted after changing Nginx")

        monkeypatch.setattr(lab.adapter, "_switch", interrupted)
        with pytest.raises(KeyboardInterrupt):
            lab.server.rollback("observe", fd)
        assert lab.server.state()["worker_relay"]["phase"] == "rollback_started"
    monkeypatch.setattr(lab.adapter, "_switch", switch)
    lab.server.recover_v13(lambda: pytest.fail("rollback must use its existing decision"))
    assert lab.server.state()["worker_relay"]["phase"] == "rolled_back"
    assert lab.events.count(("route", "blue")) == lab.events.count(("start", "blue")) == 1
    with closing(sqlite3.connect(lab.master)) as db:
        assert db.execute("SELECT COUNT(*) FROM business_rows").fetchone() == (2,)


def test_v13_recovery_resumes_only_while_original_attempt_lock_is_free(lab, monkeypatch):
    with lab.lock() as fd:
        lab.admission(fd)
    carried = []

    def spawn(fd, sealed):
        assert linux.inode(lab.lock_paths["attempt"]) == [os.fstat(fd).st_dev, os.fstat(fd).st_ino]
        assert sealed >= 3
        carried.append(os.dup(fd))

    monkeypatch.setattr(lab.server, "_spawn_stage", spawn)
    try:
        lab.server.recover_v13(lambda: True)
        with pytest.raises(BlockingIOError):
            lab.server.recover_v13(lambda: pytest.fail("cannot recheck while active child holds the lock"))
        assert len(carried) == 1
        assert lab.server.state()["generation"] == TARGET["generation"]
    finally:
        for fd in carried:
            os.close(fd)


def test_v13_rechecks_blue_and_pinned_lock_before_admission(lab):
    with lab.lock() as fd:
        lab.nginx.write_text(lab.nginx.read_text() + "\n# unapproved edit\n")
        with pytest.raises(ValueError, match="nginx layout"):
            lab.admission(fd)
    target = lab.lock_paths["global"]
    replacement = target.with_name("different-inode")
    replacement.touch(mode=0o600)
    os.replace(replacement, target)
    with pytest.raises(ValueError, match="lock lineage"):
        V13(lab.server)


def test_v13_rejects_migration_diff(monkeypatch):
    from scripts.prod_agent import relay_git

    monkeypatch.setattr(relay_git, "git", lambda *args: b"migrations/step.py\0")
    with pytest.raises(ValueError, match="modifies schema"):
        no_migration(None, TARGET)


def test_v13_gate_denies_wrong_color_or_detached_lock(lab):
    with lab.lock() as fd:
        lab.admission(fd)
        lab.server._bind_owner(fd)
        lab.adapter.initial(fd)
        lab.server._set(journal=[{"stage": "switch", "started_at": 1}])
        with linux.existing_lock(lab.lock_paths["global"], fcntl.LOCK_EX) as global_fd:
            with lab.monkeypatch.context() as env:
                env.setenv(linux.V13_ENV, str(global_fd))
                with pytest.raises(ValueError, match="direction"):
                    linux.switch_gate("blue", 100, *lab.route_args)
                env.setenv(linux.V13_ENV, str(fd))
                with pytest.raises(ValueError, match="lock inode differs"):
                    linux.switch_gate("green", 100, *lab.route_args)


def test_v13_gate_checks_writer_file_and_frozen_profile_with_both_locks(lab):
    with lab.lock() as fd:
        lab.admission(fd)
        lab.server._bind_owner(fd)
        lab.adapter.initial(fd)
        lab.server._set(journal=[{"stage": "switch", "started_at": 1}])
        profile = lab.server.profile_path
        writer = lab.fence / linux.WRITER_FILE
        config = profile.read_bytes()
        with linux.existing_lock(lab.lock_paths["global"], fcntl.LOCK_EX) as global_fd:
            with lab.monkeypatch.context() as env:
                env.setenv(linux.V13_ENV, str(global_fd))
                profile.write_bytes(config + b"\n")
                try:
                    with pytest.raises(ValueError, match="admission or profile changed"):
                        linux.switch_gate("green", 100, *lab.route_args)
                finally:
                    profile.write_bytes(config)
                held = writer.with_name("writer-fixture")
                writer.rename(held)
                try:
                    with pytest.raises(FileNotFoundError):
                        linux.switch_gate("green", 100, *lab.route_args)
                finally:
                    held.rename(writer)


def test_linked_green_baseline_handover_reuses_blue_boot_and_preserves_v13(lab, monkeypatch):
    with lab.lock() as fd:
        lab.green_sha, lab.process_color = BASE, "green"
        lab.set_route("green")
        lab.adapter.config["baseline_color"] = "green"
        lab.adapter.config["green_baseline_recipes"] = {
            "dailycheck-green.service": TRUST, "dailycheck-green-mcp.service": TRUST}
        before = linux.writer_record(lab.fence, anchor=lab.root)
        linux.save_writer(lab.fence, {**before, "color": "green"})
        predecessor = lab.server.state()
        predecessor["worker_relay"] = {"phase": "settled", "fixture": False, "target": {
            **TARGET, "head": BASE, "attempt": PREVIOUS, "generation": 8}}
        predecessor["publications"][PREVIOUS] = {"state": "linked", "comment_id": 90}
        ds.save_state(lab.state, predecessor)
        lab.admission(fd)
        lab.server._bind_owner(fd)
        assert lab.server.state()["worker_relay"]["previous_runtime"]["route"] == "green"
        monkeypatch.setattr(lab.adapter, "_prepare_blue", lambda: lab.events.append(("recipes", "blue")))
        switch = lab.switch

        def interrupted(color, fd, gfd):
            switch(color, fd, gfd)
            raise KeyboardInterrupt("fixture terminated after the B route moved")

        monkeypatch.setattr(lab.adapter, "_switch", interrupted)
        with pytest.raises(KeyboardInterrupt):
            lab.adapter.initial(fd)
        monkeypatch.setattr(lab.adapter, "_switch", switch)
        # The next process can complete the same in-progress baseline handover
        # while leaving a revoked candidate unstarted.
        proof = lab.adapter.initial(fd, adopt=False)
    assert proof["sha"] == BASE and proof["route"] == "blue"
    assert lab.events.count(("recipes", "blue")) == lab.events.count(("route", "blue")) == 1
    assert lab.events.count(("start", "blue")) == 1
    state = lab.server.state()
    assert state["worker_relay"]["v13_handover"] == "complete"
    assert state["worker_relay"]["rollback_runtime"] == proof
    assert state["publications"][PREVIOUS]["comment_id"] == 90
    assert linux.inode(lab.master) == before["master"]


def test_blue_baseline_recipe_derives_only_the_pinned_color_ports_and_log(lab):
    lab.server.profile["baseline_green"] = str(lab.releases / BASE)
    lab.server.profile["pipeline"].update(blue_access_log="/var/log/test-blue",
                                          green_access_log="/var/log/test-green")
    base = lab.releases / BASE
    raw = (f"WorkingDirectory={base}\nEnvironment=DAILYCHECK_DB_DIR={lab.source}\n"
           f"Environment=DRY_RUN=false\nReadWritePaths=/var/log/test-green\n"
           f'ExecStart=/usr/bin/python3 -c "launch_v13_writer" {lab.fence} {lab.master} green '
           "/usr/bin/gunicorn --bind 127.0.0.1:8091 --access-logfile /var/log/test-green app\n").encode()
    blue = handover_recipe(lab.server, raw, "dailycheck-green.service")
    assert b"/var/log/test-green" not in blue and blue.count(b"/var/log/test-blue") == 2
    assert f"WorkingDirectory={base}".encode() in blue and f" {lab.master} blue ".encode() in blue
    assert b"--bind 127.0.0.1:8090 " in blue
    with pytest.raises(ValueError, match="projection changed"):
        handover_recipe(lab.server, raw.replace(b":8091 ", b":80 "), "dailycheck-green.service")
