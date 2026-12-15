"""Protected same-schema route handoff for a prepared blue baseline."""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from scripts.blue_green import deploy_state as ds
from scripts.blue_green.publication_authority import _validate_outcome
from scripts.check_routing_web_rollback import active_holds
from scripts.prod_agent import relay_git, relay_publication
from scripts.prod_agent import relay_v13_linux as linux
from scripts.prod_agent.native_ports import read_protected
from scripts.prod_agent.relay_pipeline import UNITS, database_identity
from scripts.prod_agent.relay_protocol import (
    SYSTEM_ENV,
    checked_file,
    digest,
    hex_id,
    positive,
    read_file,
    require,
    sync_dir,
    target,
)

SYSTEMCTL = "/usr/bin/systemctl"
TRANSITION = "v13_transition"
ENTRY = (
    "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
    "from scripts.prod_agent.relay_v13_linux import launch_v13_writer; "
    "launch_v13_writer(Path(sys.argv[2]),Path(sys.argv[3]),sys.argv[4],sys.argv[5:])"
)


def installed_settings(server):
    data = server.profile.get(TRANSITION)
    fields = {"baseline", "baseline_color", "blue_recipes", "control_lock_dir", "locks",
              "nginx_layout", "baseline_mcp_order_changes"}
    require(isinstance(data, dict) and set(data) in (fields, fields | {"green_baseline_recipes"})
            and hex_id(data["nginx_layout"], 64) and hex_id(data["baseline"], 40)
            and data["baseline_color"] in linux.PORTS and server.profile.get("routing_mode_proof") is True
            and server.profile.get("hosted_verify") is True
            and type(data["baseline_mcp_order_changes"]) is bool,
            "protected v13 requires an exact serving runtime baseline")
    require(isinstance(data["blue_recipes"], dict) and set(data["blue_recipes"]) == set(UNITS["blue"])
            and all(hex_id(value, 64) for value in data["blue_recipes"].values())
            and isinstance(data["locks"], dict) and set(data["locks"]) == linux.LOCKS
            and all(isinstance(ids, list) and len(ids) == 2
                    and all(type(n) is int and n >= 0 for n in ids) for ids in data["locks"].values()),
            "v13 pins for the serving units or shared lock inodes are missing")
    baseline = Path(server.profile["release_root"]) / data["baseline"]
    require(Path(server.profile["baseline_blue"]) == baseline, "prepared blue release is not B")
    if data["baseline_color"] == "green":
        green = data.get("green_baseline_recipes")
        require(Path(server.profile["baseline_green"]) == baseline and isinstance(green, dict)
                and set(green) == set(UNITS["green"]) and all(hex_id(pin, 64) for pin in green.values()),
                "serving green does not have pinned B recipes")
    return data


def settings(server):
    config = installed_settings(server)
    require(config["baseline"] == server.runtime_base, "protected v13 requires an exact serving runtime baseline")
    return config


def retain_source(repo, expected):
    """Keep a self-contained Git store for an admitted attempt, without its seed alternate."""
    require(relay_git.git(repo, "rev-parse", "--is-bare-repository").strip() == b"true",
            "protected v13 source must be bare")
    for ref, key in (("refs/relay/retained/base", "base"), ("refs/relay/retained/head", "head")):
        relay_git.git(repo, "update-ref", ref, expected[key])
    alternate = repo / "objects/info/alternates"
    if os.path.lexists(alternate):
        relay_git.git(repo, "repack", "-a", "-d")
        sync_dir(repo / "objects/pack")
        alternate.unlink()
        sync_dir(alternate.parent)
    relay_git.check_objects(repo, expected)
    relay_git.git(repo, "rev-list", "--objects", "--missing=error", expected["head"],
                  output=subprocess.DEVNULL)


def _linked_report(state, expected, row):
    # Archived outcomes keep their own generation. The deployed anchor must
    # select that exact archive entry before using its immutable publication.
    report = relay_publication.projection({**state, "generation": expected["generation"]}, expected, row)
    require(report["state"] == "linked" and positive(report["comment_id"]),
            "v13 predecessor report is not linked")
    return report


def _failure_snapshot(row):
    failed = target(row.get("target"))
    return {"sha": failed["head"], "pr": failed["pr"], "result": "failed", "note": row["phase"],
            "at": row["finished_at"], "generation": failed["generation"], "outcome_id": failed["attempt"]}


def _serving_predecessor(state, settled, baseline, writer, schema, *, initial_writer=None):
    """Follow only demonstrably empty rejected attempts back to the serving writer."""
    row = state["worker_relay"]
    generation = state["generation"]
    snapshot = state["last_attempt"]
    while row is not settled:
        failed = target(row.get("target"))
        evidence = row.get("v13") or {}
        recorded = evidence.get("baseline") or {}
        require(row["phase"] in {"rolled_back", "rejected"} and row.get("fixture") is False
                and failed["generation"] == generation and snapshot == _failure_snapshot(row)
                and row.get("previous_deployed") == state["deployed"]
                and evidence.get("schema") == schema and evidence.get("master") == writer["master"]
                and (not recorded if baseline is None else
                     all(recorded.get(key) == baseline[key] for key in
                         ("sha", "tree", "settled_attempt", "receipt", "publication", "comment_id"))),
                "v13 predecessor failure chain changed")
        if row["phase"] == "rolled_back":
            _linked_report(state, failed, row)
            require(writer["color"] == "blue" and writer["attempt"] == failed["attempt"],
                    "v13 writer differs from the linked rollback")
            return row
        outcome = _validate_outcome(failed["attempt"], state["outcomes"].get(failed["attempt"]), generation)
        require(row.get("failed_stage") == "candidate" and row.get("journal") == []
                and outcome["result"] == "failed" and outcome["stage"] == "candidate"
                and outcome.get("relay_publication") is True and outcome.get("verification") == "relay"
                and outcome["sha"] == failed["head"] and outcome["pr"] == failed["pr"]
                and outcome["public_receipt"] == row["receipt"], "v13 empty rejection receipt changed")
        if writer["attempt"] == failed["attempt"]:
            handed_over = row.get("v13_handover") == "complete"
            require(writer["color"] == "blue" and
                    (recorded.get("color") == "blue"
                     or baseline is None and evidence.get("installed_resume_color") == "blue"
                     or handed_over)
                    and (initial_writer is None or not handed_over or evidence.get("predecessor") == initial_writer),
                    "v13 rejected attempt did not establish the serving blue writer")
            return row
        require(row.get("v13_handover") is None and evidence.get("predecessor") == writer,
                "v13 empty rejection does not preserve the original writer")
        snapshot = row.get("previous_last_attempt")
        generation -= 1
        if snapshot is None:
            row = settled
        else:
            require(generation > settled["target"]["generation"] and snapshot.get("generation") == generation,
                    "v13 rejected predecessor generation changed")
            row = state.get("worker_relay_history", {}).get(snapshot.get("outcome_id"))
            require(isinstance(row, dict), "v13 rejected predecessor is absent from history")
    require(generation == settled["target"]["generation"] and snapshot is None
            and writer["color"] == "green" and writer["attempt"] == settled["target"]["attempt"],
            "v13 writer is not the settled green predecessor")
    return row


def settled_source(state, runtime_base, directory, *, profile_sha256, anchor=None):
    """Resolve the exact deployed settlement and its own protected Git store."""
    from scripts.prod_agent.native_ports import protected_path
    from scripts.prod_agent.relay_vps import exact_remote

    deployed = state.get("deployed") or {}
    attempt = deployed.get("outcome_id")
    require(deployed.get("sha") == runtime_base and hex_id(attempt, 32),
            "v13 deployed predecessor does not match the permit")
    latest = state.get("worker_relay") or {}
    row = (latest if (latest.get("target") or {}).get("attempt") == attempt
           else state.get("worker_relay_history", {}).get(attempt) or {})
    expected = target(row.get("target"))
    observed = row.get("observed") or {}
    require(row.get("phase") == "settled" and row.get("fixture") is False
            and expected["attempt"] == attempt and expected["head"] == runtime_base
            and expected["generation"] == deployed.get("generation") and expected["pr"] == deployed.get("pr")
            and row.get("source_method") == "anonymous_https" and row.get("v13")
            and exact_remote(expected, row.get("remote"))
            and set(observed) == {"sha", "route", "identity"}
            and observed["sha"] == runtime_base and observed["route"] == "green"
            and hex_id(observed["identity"], 64), "v13 predecessor is not a settled fixed release")
    report = _linked_report(state, expected, row)
    work = directory / f"relay-{attempt}"
    record = read_file(checked_file(work / "release-data.json", anchor=anchor))
    require(record.get("target") == expected and record.get("ci") == row.get("ci")
            and record.get("profile_sha256") == profile_sha256 and digest(record) == row.get("release_data"), "v13 predecessor admission evidence changed")
    repo = protected_path(work / "direct.git", 0, anchor=anchor, private=True)
    objects = protected_path(repo / "objects", 0, anchor=anchor)
    require(not os.path.lexists(objects / "info/alternates"), "v13 predecessor Git store is not independent")
    relay_git.check_objects(repo, expected)
    return row, expected, report, repo


def no_migration(repo, expected):
    paths = relay_git.git(repo, "diff", "--no-renames", "--name-only", "-z",
                          expected["base"], expected["head"]).split(b"\0")
    require(len(paths) >= 2 and paths[-1] == b"", "v13 change inventory unavailable")
    for item in paths[:-1]:
        path = PurePosixPath(os.fsdecode(item).lower())
        require(not any(part.startswith("migrat") for part in path.parts)
                and path.name not in {"schema.sql", "schema.py", "alembic.ini"}
                and path.as_posix() not in {"db/master.py", "db/warehouse_db.py"},
                "v13 candidate modifies schema or migration entry points")


def writer_recipe(server, content, color):
    before, marker, command = content.partition("\nExecStart=")
    require(marker and "\nExecStart=" not in command and command.startswith("/")
            and "\nKillMode=" not in before and "\nSendSIGKILL=" not in before,
            "invalid protected v13 unit recipe")
    args = [Path(server.profile["control_python"]).resolve(), server.authority,
            server.directory.parent / linux.FENCE_DIR,
            Path(server.profile["pipeline"]["source_db"]) / "master.db"]
    require(all(re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(path)) for path in args),
            "unsafe v13 unit path")
    python, authority, fence, master = args
    return (f'{before}\nKillMode=control-group\nSendSIGKILL=no{marker}{python} -I -B -c "{ENTRY}" '
            f"{authority} {fence} {master} {color} {command}")


def handover_recipe(server, raw, unit, *, baseline=None):
    """Project a pinned green B recipe onto the existing blue role."""
    before = server.profile["pipeline"]["green_access_log"]
    after = server.profile["pipeline"]["blue_access_log"]
    fence = server.directory.parent / linux.FENCE_DIR
    master = Path(server.profile["pipeline"]["source_db"]) / "master.db"
    text = raw.decode("ascii")
    baseline = server.profile["baseline_green"] if baseline is None else baseline
    require(f"WorkingDirectory={baseline}\n" in text
            and f"Environment=DAILYCHECK_DB_DIR={master.parent}\n" in text
            and "Environment=DRY_RUN=false\n" in text and "launch_v13_writer" in text
            and before != after and after not in text, "green B recipe cannot be projected safely")
    replacements = {f" {fence} {master} green ": f" {fence} {master} blue "}
    if unit == UNITS["green"][0]:
        replacements[" --bind 127.0.0.1:8091 "] = " --bind 127.0.0.1:8090 "
        require(text.count(before) == 2, "green B Web log mapping changed")
    else:
        replacements[" --host 127.0.0.1 --port 5101\n"] = " --host 127.0.0.1 --port 5100\n"
        replacements["DAILYCHECK_ROUTING_WEB_PORT=8091 "] = "DAILYCHECK_ROUTING_WEB_PORT=8090 "
        require(text.count(before) == 1, "green B MCP log mapping changed")
    for old, new in replacements.items():
        require(text.count(old) == 1 and new not in text, "green B role projection changed")
        text = text.replace(old, new, 1)
    return text.replace(before, after).encode("ascii")


def _atomic_recipe(path, raw):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".v13-unit-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _systemd(unit, *fields):
    raw = subprocess.check_output(
        [SYSTEMCTL, "show", "--no-pager", "--property=" + ",".join(fields), unit],
        text=True, timeout=10, env=SYSTEM_ENV)
    value = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    require(set(fields) <= set(value), "systemd v13 evidence is incomplete")
    return value


def writer_lease(pid, lock):
    want = lock.stat()
    require(type(pid) is int and pid > 1, "v13 writer PID unavailable")
    root = Path("/proc") / str(pid)
    for path in (root / "fd").iterdir():
        try:
            if not os.path.samestat(path.stat(), want):
                continue
            info = (root / "fdinfo" / path.name).read_text()
        except FileNotFoundError:
            continue
        if re.search(r"^lock:\s+\d+: FLOCK\s+ADVISORY\s+READ\b", info, re.M):
            return
    raise ValueError("running service lacks its original v13 writer lease")


class V13:
    def __init__(self, server, pipeline=None):
        self.server, self.pipeline = server, pipeline
        self.config = installed_settings(server)
        self.dynamic = server.runtime_base != self.config["baseline"]
        self.baseline = None
        self.installed_resume_color = None
        expected = getattr(server, "expected", None)
        row = server.state().get("worker_relay") if expected is not None else None
        if row and row.get("target") == expected:
            evidence = row.get("v13") or {}
            if self.dynamic:
                self.baseline = evidence.get("baseline")
                require(isinstance(self.baseline, dict) and self.baseline.get("sha") == server.runtime_base,
                        "v13 admitted predecessor baseline is missing")
            elif "installed_resume_color" in evidence:
                require(self.config["baseline_color"] == "green" and evidence["installed_resume_color"] == "blue",
                        "invalid installed v13 resume color")
                self.installed_resume_color = "blue"
        self.paths = linux.paths(server.directory, self.config, anchor=server.fixture)
        self.master = Path(server.profile["pipeline"]["source_db"]) / "master.db"
        self.nginx = Path(server.profile["pipeline"]["nginx_conf"])
        self.root = self.paths["writers"].parent
        for name, path in self.paths.items():
            require(linux.inode(path) == self.config["locks"][name], "v13 lock lineage changed")

    def database(self):
        require(database_identity(self.master.parent, self.server.profile.get("external_warehouse_dbs"))
                == self.server.profile["source_db_identity"], "v13 physical database identity changed")
        return linux.db_shape(self.master)

    def prove_database(self):
        """Verify the physical schema and the readable, consistent hold projection."""
        schema = self.database()
        try:
            count = active_holds(self.master)
        except sqlite3.Error as exc:
            raise ValueError("v13 hold projection unavailable") from exc
        require(count is not None and self.database() == schema, "v13 hold projection or schema changed")
        return schema

    def route(self):
        color, layout = linux.nginx_identity(checked_file(
            self.nginx, anchor=self.server.fixture, private=False).read_bytes())
        require(layout == self.config["nginx_layout"], "v13 protected nginx layout changed")
        return color

    def _record(self, row, phase, color):
        require(self.database() == row["schema"], "v13 schema changed during release")
        return {"attempt": self.server.expected["attempt"], "phase": phase, "color": color,
                "master": row["master"], "database": self.server.profile["source_db_identity"]}

    def _units(self, color, pins, *, running=False):
        require(set(pins) == set(UNITS[color]), "v13 unit pin set differs")
        for unit in UNITS[color]:
            path = Path(self.server.profile["pipeline"]["unit_directory"]) / unit
            raw = read_protected(path, 0, anchor=self.server.fixture, private=False)
            require(hashlib.sha256(raw).hexdigest() == pins[unit], "protected v13 unit recipe changed")
            if running:
                spec = _systemd(unit, "Id", "FragmentPath", "DropInPaths", "NeedDaemonReload",
                                "MainPID", "ControlGroup", "ActiveState", "KillMode", "SendSIGKILL")
                require(spec["Id"] == unit and spec["FragmentPath"] == str(path) and not spec["DropInPaths"]
                        and spec["NeedDaemonReload"] == "no" and spec["ActiveState"] == "active"
                        and spec["ControlGroup"] == "/system.slice/" + unit
                        and spec["KillMode"] == "control-group" and spec["SendSIGKILL"] == "no",
                        "loaded v13 unit recipe or drain policy changed")
                writer_lease(int(spec["MainPID"]), self.paths["writers"])

    @property
    def baseline_color(self):
        if self.dynamic:
            return self.baseline["color"]
        return self.installed_resume_color or self.config["baseline_color"]

    def baseline_pins(self, color):
        plan = self.baseline if self.dynamic else self.config
        return plan["blue_recipes" if color == "blue" else "green_baseline_recipes"]

    def baseline_location(self, color):
        if not self.dynamic:
            return self.server.seed, self.server.path("baseline_" + color), None
        state = self.server.state()
        row, expected, report, repo = settled_source(
            state, self.server.runtime_base, self.server.directory,
            profile_sha256=self.server.profile_sha256, anchor=self.server.fixture)
        require(self.baseline["settled_attempt"] == expected["attempt"]
                and self.baseline["tree"] == expected["tree"]
                and self.baseline["receipt"] == row["receipt"]
                and self.baseline["publication"] == report["outcome"]
                and self.baseline["comment_id"] == report["comment_id"]
                and self.baseline["green_baseline_recipes"] == row.get("v13_green_recipes"),
                "v13 frozen settlement evidence changed")
        return repo, Path(self.server.profile["release_root"]) / self.server.runtime_base, expected["tree"]

    def _successor(self, state, writer, schema):
        row, expected, report, _ = settled_source(
            state, self.server.runtime_base, self.server.directory,
            profile_sha256=self.server.profile_sha256, anchor=self.server.fixture)
        require(row["v13"]["schema"] == schema and row["v13"]["master"] == writer["master"],
                "v13 settled database evidence changed")
        green = row.get("v13_green_recipes") or {}
        require(set(green) == set(UNITS["green"]) and all(hex_id(pin, 64) for pin in green.values()),
                "v13 settled green recipes are missing")
        previous_blue = (row["v13"].get("baseline") or self.config)["blue_recipes"]
        color = writer["color"]
        plan = {"sha": expected["head"], "tree": expected["tree"], "settled_attempt": expected["attempt"],
                "receipt": row["receipt"], "publication": report["outcome"], "comment_id": report["comment_id"],
                "green_baseline_recipes": green, "color": color}
        predecessor = _serving_predecessor(state, row, plan, writer, schema)
        if color == "green":
            require(writer["attempt"] == expected["attempt"], "v13 green writer is not the settled predecessor")
            self._units("green", green, running=True)
            self._units("blue", previous_blue)
            units = Path(self.server.profile["pipeline"]["unit_directory"])
            baseline = Path(self.server.profile["release_root"]) / expected["head"]
            blue = {}
            for blue_unit, green_unit in zip(UNITS["blue"], UNITS["green"], strict=True):
                raw = read_protected(units / green_unit, 0, anchor=self.server.fixture, private=False)
                require(hashlib.sha256(raw).hexdigest() == green[green_unit],
                        "v13 green recipe changed while projecting blue")
                projected = handover_recipe(self.server, raw, green_unit, baseline=baseline)
                blue[blue_unit] = hashlib.sha256(projected).hexdigest()
            plan.update(blue_recipes=blue, retired_blue_recipes=previous_blue)
            return plan, row["observed"], row.get("v13_stable_observed")
        evidence = predecessor["v13"]
        plan["blue_recipes"] = evidence["baseline"]["blue_recipes"]
        stable = predecessor.get("v13_stable_rollback")
        if predecessor["phase"] == "rejected" and evidence["baseline"]["color"] == "blue":
            stable = evidence.get("stable_baseline")
        return plan, predecessor["rollback_runtime"], stable

    def _installed_predecessor(self, state, writer, schema):
        from scripts.prod_agent.relay_vps import exact_remote

        # The original settled release is anchored by the unchanged installed profile.
        expected = target(self.server.profile.get("target"))
        row = state["worker_relay"]
        settled = row if row.get("target") == expected else state.get("worker_relay_history", {}).get(expected["attempt"], {})
        deployed = state["deployed"]
        observed = settled.get("observed") or {}
        require(settled.get("target") == expected and settled.get("phase") == "settled"
                and settled.get("fixture") is False and exact_remote(expected, settled.get("remote"))
                and expected["head"] == self.server.runtime_base == deployed.get("sha")
                and (expected["attempt"], expected["generation"], expected["pr"])
                == (deployed.get("outcome_id"), deployed.get("generation"), deployed.get("pr"))
                and set(observed) == {"sha", "route", "identity"}
                and (observed["sha"], observed["route"]) == (expected["head"], "green")
                and hex_id(observed["identity"], 64)
                and settled.get("pr105_green_recipes") == self.config["green_baseline_recipes"]
                and relay_git.git(self.server.seed, "rev-parse", expected["head"] + "^{tree}").strip().decode()
                == expected["tree"],
                "installed v13 settlement or pinned green recipes changed")
        _linked_report(state, expected, settled)
        initial_writer = {**writer, "attempt": expected["attempt"], "color": "green"}
        previous = _serving_predecessor(state, settled, None, writer, schema, initial_writer=initial_writer)
        proof = observed if previous is settled else previous.get("rollback_runtime") or {}
        require(set(proof) == {"sha", "route", "identity"}
                and (proof["sha"], proof["route"]) == (self.server.runtime_base, writer["color"])
                and hex_id(proof["identity"], 64), "installed v13 predecessor lacks an exact route receipt")
        return previous.get("v13_stable_rollback") or (
            (previous.get("v13") or {}).get("stable_baseline") if previous is not settled else None)

    def admit(self, state, fd):
        linux.check_lock(self.paths["attempt"], fd, self.config["locks"]["attempt"])
        with linux.existing_lock(self.paths["global"], fcntl.LOCK_EX, self.config["locks"]["global"]):
            old = state.get("worker_relay") or {}
            allowed = {(state.get("deployed") or {}).get("outcome_id"),
                       (old.get("target") or {}).get("attempt")}
            writer = linux.writer_record(self.root, anchor=self.server.fixture)
            schema = self.prove_database()
            require(writer["phase"] == "serving" and writer["color"] == self.route()
                    and writer["master"] == linux.inode(self.master)
                    and writer["database"] == self.server.profile["source_db_identity"],
                    "v13 predecessor does not prove serving B on its configured color")
            frozen = {"predecessor": writer, "schema": schema, "master": writer["master"]}
            if self.dynamic:
                self.baseline, observed, previous_stable = self._successor(state, writer, schema)
                frozen["baseline"] = self.baseline
                live, stable = self.server.runtime("previous", v13_adapter=self, stable=True)
                require(live == observed if previous_stable is None else stable == previous_stable,
                        "v13 predecessor live evidence drifted after settlement")
                frozen["stable_baseline"] = stable
            elif self.config["baseline_color"] == "green" and old.get("phase") in {"rejected", "rolled_back"}:
                previous_stable = self._installed_predecessor(state, writer, schema)
                if writer["color"] == "blue":
                    self.installed_resume_color = frozen["installed_resume_color"] = "blue"
                live, stable = self.server.runtime("previous", v13_adapter=self, stable=True)
                if previous_stable is not None:
                    require(stable == previous_stable, "installed v13 predecessor live evidence drifted")
                if self.installed_resume_color:
                    frozen["stable_baseline"] = stable
            else:
                color = self.baseline_color
                if color == "green":
                    previous = old.get("target") or {}
                    publication = state.get("publications", {}).get(previous.get("attempt")) or {}
                    require(old.get("phase") == "settled" and old.get("fixture") is False
                            and previous.get("head") == self.server.runtime_base
                            and publication.get("state") == "linked" and positive(publication.get("comment_id")),
                            "green handover requires the exact settled and linked predecessor")
                require(writer["attempt"] in allowed and writer["color"] == color,
                        "v13 writer differs from the installed baseline")
                self._units(color, self.baseline_pins(color), running=True)
                live = self.server.runtime("previous")
            require(live["sha"] == self.server.runtime_base and live["route"] == self.baseline_color,
                    "routed Web and MCP do not prove B on the configured color")
            return frozen, live

    @contextmanager
    def control(self, fd):
        linux.check_lock(self.paths["attempt"], fd, self.config["locks"]["attempt"])
        require(ds.process_lock_fd() == fd, "v13 process lost attempt ownership")
        row, _ = self.server.owned(self.server.state())
        data = row["v13"]
        with linux.existing_lock(self.paths["global"], fcntl.LOCK_EX, self.config["locks"]["global"]) as gfd:
            require(data["master"] == linux.inode(self.master) and data["schema"] == self.database(),
                    "v13 changed database or schema")
            yield row, data, gfd

    def _prepare_blue(self):
        unit_dir = Path(self.server.profile["pipeline"]["unit_directory"])
        for blue, green in zip(UNITS["blue"], UNITS["green"], strict=True):
            raw = read_protected(unit_dir / green, 0, anchor=self.server.fixture, private=False)
            require(hashlib.sha256(raw).hexdigest() == self.baseline_pins("green")[green],
                    "green baseline recipe no longer matches its pin")
            baseline = Path(self.server.profile["release_root"]) / self.server.runtime_base if self.dynamic else None
            projected = handover_recipe(self.server, raw, green, baseline=baseline)
            require(hashlib.sha256(projected).hexdigest() == self.baseline_pins("blue")[blue],
                    "derived blue baseline differs from its protected recipe pin")
            installed = unit_dir / blue
            original = read_protected(installed, 0, anchor=self.server.fixture, private=False)
            if original == projected:
                continue
            if self.dynamic:
                require(hashlib.sha256(original).hexdigest() == self.baseline["retired_blue_recipes"][blue],
                        "offline blue unit changed before handover")
            backup = self.server.work / (blue + ".before-handover")
            if backup.exists():
                require(read_protected(backup, 0, anchor=self.server.fixture, private=False) == original,
                        "offline blue unit changed after its preservation")
            else:
                _atomic_recipe(backup, original)
            _atomic_recipe(installed, projected)

    def _handover(self, row, data, fd, global_fd, *, start):
        writer = linux.writer_record(self.root, anchor=self.server.fixture)
        current = self._record(data, "serving", "blue")
        progress = row.get("v13_handover")
        require(progress in {None, "started", "complete"} and row["journal"] == [],
                "baseline handover cannot run after candidate stages")
        if progress == "complete":
            require(writer == current and self.route() == "blue", "completed B handover changed")
            self._units("blue", self.baseline_pins("blue"), running=True)
            return self.server.runtime("blue")
        if progress is None and not start:
            require(writer == data["predecessor"] and self.route() == "green",
                    "unstarted handover no longer proves original B")
            return self.server.runtime("previous")
        if progress is None:
            require(writer == data["predecessor"] and self.server.runtime("previous") == row["previous_runtime"],
                    "green B changed before handover")
            self.server._set(v13_handover="started")
        if writer == data["predecessor"]:
            require(self.route() == "green", "original B route changed before handover")
            self._units("green", self.baseline_pins("green"), running=True)
            self._drain(("blue",), fd, global_fd)
            self._prepare_blue()
            linux.save_writer(self.root, self._record(data, "closed", "blue"))
            writer = self._record(data, "closed", "blue")
        require(writer == self._record(data, writer["phase"], "blue"),
                "handover writer state belongs to another attempt")
        pins = self.baseline_pins("blue")
        self._units("blue", pins)
        if writer["phase"] == "closed":
            self._drain(("blue", "green"), fd, global_fd)
            self._open_blue(data)
        if self.route() == "blue":
            try:
                self._units("blue", pins, running=True)
                proof = self.server.runtime("blue")
            except (OSError, ValueError):
                proof = None
        else:
            proof = None
        if proof is None:
            require(writer["phase"] != "serving", "completed handover live proof changed")
            self._start("blue", pins, fd, global_fd)
            self._switch("blue", fd, global_fd)
            proof = self.server.runtime("blue")
        require(proof["sha"] == self.server.runtime_base and proof["route"] == "blue",
                "handover did not restore the same B on blue")
        linux.save_writer(self.root, current)
        evidence = {}
        if not self.server.fixture:
            checked, evidence["v13_stable_rollback"] = self.server.runtime("blue", stable=True)
            require(checked == proof, "v13 baseline process changed during handover")
        self.server._set(v13_handover="complete", rollback_runtime=proof, **evidence)
        return proof

    def _open_blue(self, data):
        with linux.existing_lock(self.paths["writers"], fcntl.LOCK_EX, self.config["locks"]["writers"]):
            require(self.prove_database() == data["schema"],
                    "drained v13 database is not compatible")
            linux.save_writer(self.root, self._record(data, "boot", "blue"))

    def initial(self, fd, *, adopt=True):
        with self.control(fd) as (row, data, gfd):
            if self.baseline_color == "green":
                return self._handover(row, data, fd, gfd, start=adopt)
            writer = linux.writer_record(self.root, anchor=self.server.fixture)
            current = self._record(data, "serving", "blue")
            require(writer in (data["predecessor"], current) and self.route() == "blue",
                    "v13 B writer cannot be adopted")
            self._units("blue", self.baseline_pins("blue"), running=True)
            observed = self.server.runtime("previous")
            require(observed == row["rollback_runtime"], "prepared B changed since admission")
            if adopt and writer != current:
                linux.save_writer(self.root, current)
            return observed

    def _command(self, args, fd, global_fd, *, env=SYSTEM_ENV, output=None, timeout=60):
        return subprocess.run(args, cwd="/", env=env, stdin=subprocess.DEVNULL,
                              stdout=output if output is not None else subprocess.DEVNULL,
                              stderr=subprocess.STDOUT, timeout=timeout, check=True,
                              pass_fds=(fd, global_fd))

    def _drain(self, colors, fd, global_fd):
        units = [unit for color in colors for unit in UNITS[color]]
        cgroups = {unit: _systemd(unit, "ControlGroup")["ControlGroup"] for unit in units}
        self._command([SYSTEMCTL, "stop", *units], fd, global_fd)
        for unit in units:
            spec = _systemd(unit, "MainPID", "ActiveState", "ControlGroup", "Job")
            require(spec["MainPID"] == "0" and spec["ActiveState"] in {"inactive", "failed"}
                    and spec["Job"] in {"", "0"}, "writer did not drain")
            for cgroup in {cgroups[unit], spec["ControlGroup"]} - {""}:
                require(cgroup == f"/system.slice/{unit}", "unexpected v13 writer cgroup")
                events = Path("/sys/fs/cgroup") / cgroup.lstrip("/") / "cgroup.events"
                if events.exists():
                    require("populated 0" in events.read_text().splitlines(), "v13 writer cgroup not empty")

    def _start(self, color, pins, fd, global_fd):
        self._units(color, pins)
        self._command([SYSTEMCTL, "daemon-reload"], fd, global_fd)
        for unit in UNITS[color]:
            spec = _systemd(unit, "ActiveState", "MainPID", "Result", "Job")
            require(spec["Job"] in {"", "0"}, "v13 writer job still active")
            if spec["ActiveState"] == "failed":
                require(spec["MainPID"] == "0" and spec["Result"] in {"exit-code", "start-limit-hit"},
                        "writer failure requires reconciliation")
                self._command([SYSTEMCTL, "reset-failed", unit], fd, global_fd)
        self._command([SYSTEMCTL, "start", *UNITS[color]], fd, global_fd)
        deadline = time.monotonic() + 10
        from scripts.prod_agent.relay_pipeline import _http

        while True:
            web, mcp = linux.PORTS[color]
            try:
                if _http(web, "/health")[0] == 200 and _http(mcp, "/health")[0] == 401:
                    break
            except (OSError, TimeoutError):
                pass
            require(time.monotonic() < deadline, "protected writer startup health unavailable")
            time.sleep(0.2)
        self._units(color, pins, running=True)

    @contextmanager
    def candidate_baseline(self, fd):
        with self.control(fd) as (row, data, _):
            require(not row["journal"] and self.route() == "blue"
                    and linux.writer_record(self.root, anchor=self.server.fixture) == self._record(data, "serving", "blue")
                    and self.server.runtime("blue") == row["rollback_runtime"],
                    "v13 candidate lost the compatible serving B")
            yield
            require(self.prove_database() == data["schema"], "v13 candidate changed the database")

    def prepare_stage(self, name, callback):
        fd = ds.process_lock_fd()
        if name == "promote":
            with self.control(fd) as (row, data, _):
                require(self.route() == "blue" and linux.writer_record(self.root, anchor=self.server.fixture)
                        == self._record(data, "serving", "blue")
                        and self.server.runtime("previous") == row["rollback_runtime"],
                        "v13 promotion lost serving B")
                self.pipeline.promote_services()
                candidate = self.pipeline._owned()
                pins = {unit: hashlib.sha256(content.encode()).hexdigest()
                        for unit, content in self.pipeline._candidate_units(candidate, promoted=True)}
                self._units("green", pins)
                self.server._set(v13_green_recipes=pins)
            return
        with self.control(fd) as (row, data, global_fd):
            require(self.route() == "blue" and linux.writer_record(self.root, anchor=self.server.fixture)
                    == self._record(data, "serving", "blue") and self.prove_database() == data["schema"],
                    "v13 preview must keep serving compatible blue")
            callback(global_fd)

    def _switch(self, color, fd, global_fd):
        pipeline = self.server.profile["pipeline"]
        key = "scripts/blue_green/switch.sh"
        helper = checked_file(self.server.authority / key, private=False, pin=pipeline["helpers"][key])
        env = {**SYSTEM_ENV, ds.ATTEMPT_FD_ENV: str(fd), ds.ATTEMPT_ENV: os.environ[ds.ATTEMPT_ENV],
               "DAILYCHECK_DEPLOY_STATE_DIR": str(self.server.directory), linux.V13_ENV: str(global_fd),
               "DAILYCHECK_BG_LOCK_HELD": "1", "DAILYCHECK_BG_LOCK_FILE": str(self.paths["global"]),
               "DC_CONTROL_PYTHON": self.server.profile["control_python"],
               "DC_NATIVE_AUTHORITY": str(self.server.authority), "NGINX_DAILYCHECK_CONF": str(self.nginx),
               "BACKUP_DIR": pipeline["backup_directory"], "BLUE_ACCESS_LOG": pipeline["blue_access_log"],
               "GREEN_ACCESS_LOG": pipeline["green_access_log"]}
        with (self.server.work / f"v13-route-{time.monotonic_ns()}.log").open("xb") as log:
            self._command(["/bin/bash", str(helper), color, "100"], fd, global_fd,
                          output=log, env=env, timeout=120)

    def transition(self, color, fd):
        with self.control(fd) as (row, data, global_fd):
            current = linux.writer_record(self.root, anchor=self.server.fixture)
            require(current["database"] == self.server.profile["source_db_identity"]
                    and current["master"] == data["master"]
                    and current["attempt"] == self.server.expected["attempt"], "writer attempt changed")
            require(all(_systemd(unit, "Job")["Job"] in {"", "0"}
                        for unit in UNITS["blue"] + UNITS["green"]), "writer operation still in flight")
            if color == "green":
                require(row["phase"] == "staging" and row["journal"][-1]["stage"] == "switch"
                        and current == self._record(data, "serving", "blue") and self.route() == "blue",
                        "v13 forward route is not authorized")
                self._units("blue", self.baseline_pins("blue"), running=True)
                require(self.server.runtime("previous") == row["rollback_runtime"], "serving B changed")
                pins = row["v13_green_recipes"]
            else:
                require(row["phase"] == "rollback_started"
                        and (current["phase"] != "serving" or self.route() == current["color"]),
                        "v13 rollback lacks a durable decision or the serving route changed")
                pins = self.baseline_pins("blue")
                if (current["phase"] in {"boot", "serving"} and current["color"] == "blue"
                        and self.route() == "blue"):
                    try:
                        self._units("blue", pins, running=True)
                        proof = self.server.runtime("blue")
                        require(proof["sha"] == self.server.runtime_base and proof["route"] == "blue",
                                "existing rollback route did not prove B")
                    except (OSError, ValueError):
                        pass
                    else:
                        self._drain(("green",), fd, global_fd)
                        if current["phase"] != "serving":
                            linux.save_writer(self.root, self._record(data, "serving", "blue"))
                        return
            self._units(color, pins)
            linux.save_writer(self.root, self._record(data, "closed", color))
            self._drain(("blue", "green"), fd, global_fd)
            with linux.existing_lock(self.paths["writers"], fcntl.LOCK_EX, self.config["locks"]["writers"]):
                require(self.prove_database() == data["schema"],
                        "drained v13 database is not compatible")
                linux.save_writer(self.root, self._record(data, "boot", color))
            self._start(color, pins, fd, global_fd)
            self._switch(color, fd, global_fd)
            proof = self.server.runtime(color)
            expected = self.server.expected["head"] if color == "green" else self.server.runtime_base
            require(self.route() == color and proof["sha"] == expected and proof["route"] == color,
                    "v13 routed writer identity changed")
            linux.save_writer(self.root, self._record(data, "serving", color))
