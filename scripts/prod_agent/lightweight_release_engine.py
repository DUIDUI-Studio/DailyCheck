"""Fixed VPS-local DailyCheck release entry over the existing relay authority."""
from __future__ import annotations

import fcntl
import hashlib
import os
import secrets
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from scripts.blue_green import deploy_state as ds
from scripts.hosting import AccessRole, HostingError, strict_json_loads
from scripts.prod_agent import lightweight_release_request as release_request
from scripts.prod_agent import relay_git
from scripts.prod_agent.lightweight_release_handover_baseline import (
    verify_first_maintenance_baseline,
)
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import (
    LIGHTWEIGHT_STATE_PATH,
    REPO,
    SYSTEM_ENV,
    canonical,
    checked_file,
    digest,
    hex_id,
    lock_file,
    positive,
    read_file,
    require,
    save_file,
    secure_profile,
    target,
)
from scripts.prod_agent.relay_publication import UNSENT
from scripts.prod_agent.relay_vps import Server
from scripts.prod_agent.relay_worker import Worker

ACTIVE = {"staging", "rollback_started"}
REPORTABLE = {"settled", "rolled_back"}
TERMINAL = REPORTABLE | {"rejected"}
TERMINAL_EVIDENCE = {"target", "phase", "live", "fixture", "receipt", "finished_at", "publication",
                     "failed_stage", "journal", "observed", "observation_seconds", "samples",
                     "remote", "rollback_runtime"}
MAX_REQUEST = 1024


class LocalWorker(Worker):
    """Reuse the installed Worker GitHub/settlement/report code without SSH."""

    prepared_reports = True

    def __init__(self, engine, permit, run_id, server):
        self.engine, self.permit, self.run_id = engine, permit, run_id
        profile, fixture = engine.profile, engine.fixture
        expected = permit["target"]
        self.profile = profile
        self.fixture = fixture
        self.expected = target(expected)
        self.server = server
        self.rollback_first_report = False
        self.directory = protected_path(Path(profile["worker_state"]), os.geteuid(),
                                        anchor=fixture, private=True)
        self.binding_dir = protected_path(Path(profile["worker_binding"]), os.geteuid(),
                                          anchor=fixture, private=True)
        self.file = self.directory / (self.expected["attempt"] + ".json")
        self.root = "/repos/" + REPO
        self.pr = self.root + "/pulls/" + str(self.expected["pr"])
        self.main = self.root + "/git/ref/heads/main"
        self.grants = self.directory / (self.expected["attempt"] + ".grants.json")

    def pinned(self, key):
        if key == "auth":
            return self.engine.authority_program(key)
        return super().pinned(key)

    def source(self):
        if self.fixture:
            return super().source()
        from scripts.prod_agent.lightweight_release_forge import verify_release_source

        if self.rollback_first_report:
            verify_release_source(self.expected, profile_sha256=self.engine.profile_sha256, frozen=True)
        else:
            verify_release_source(self.expected, profile_sha256=self.engine.profile_sha256)

    def client(self, phase, role=AccessRole.READ):
        if not self.fixture and role == AccessRole.READ and phase in {"abort-read", "reject-read", "reconcile"}:
            from scripts.prod_agent.lightweight_release_bridge import PublicGitHubRead

            return PublicGitHubRead(), None
        return super().client(phase, role)

    def preflight(self, client):
        self.source()
        return digest(self.engine.verify_request(client, self.permit, self.run_id))

    def before_finalize_write(self):
        require(self.engine.current_approval(self.permit), "release approval or pause changed")

    def before_report_write(self):
        if self.rollback_first_report:
            require(self.engine.started_claim(self.permit)[1] == self.run_id,
                    "rollback report does not match the original started run")
            require(self.engine.terminal_closeout(self.permit), "original rollback result wait inactive or paused")
        elif not self.fixture:
            require(self.engine.current_approval(self.permit), "release approval or pause changed")

    def link_report(self, terminal, plan, comment_id, actor):
        if self.fixture or plan["state"] != "uncertain":
            return super().link_report(terminal, plan, comment_id, actor)
        require(self.engine.started_claim(self.permit)[1] == self.run_id,
                "report does not match the original started run")
        require(self.engine.terminal_closeout(self.permit), "original terminal result wait inactive or paused")
        expected = {**terminal, "publication": {"state": "uncertain", "comment_id": 0}}
        return self.server.publication(
            {"op": "report_link", "outcome": plan["outcome"], "intent": plan["intent"],
             "comment_id": comment_id, "author": actor}, reconcile=True, status_sha256=digest(expected))

    def ssh(self, operation, raw=b"", **fields):
        require(not raw, "VPS-local control does not accept relay wire bytes")
        envelope = {"op": operation, **fields}
        if operation == "status":
            return self.server.status()
        if operation == "report_status":
            return self.server.publication(envelope, reconcile=not self.fixture)
        if operation.startswith("report_"):
            self.before_report_write()
            return self.server.publication(envelope, rollback_first=self.rollback_first_report)
        try:
            return self.server.action(envelope)
        finally:
            # Server.action binds its deployment lease in the process environment
            # for stage helpers. Hosting and approval subprocesses never inherit it.
            os.environ.pop(ds.ATTEMPT_FD_ENV, None)
            os.environ.pop(ds.ATTEMPT_ENV, None)


class LightweightReleaseEngine:
    """Consume one protected permit, call Server.admit once, then resume by status."""

    def __init__(self, profile_path=LIGHTWEIGHT_STATE_PATH, *, fixture_root=None,
                 poll_interval=0.25, stage_timeout=1200,
                 clock=time.monotonic, sleep=time.sleep):
        self.profile_path = Path(profile_path)
        self.profile, self.fixture = secure_profile(self.profile_path, fixture_root)
        raw = checked_file(self.profile_path, anchor=self.fixture).read_bytes()
        require(strict_json_loads(raw) == self.profile, "protected VPS profile changed during load")
        self.profile_sha256 = hashlib.sha256(raw).hexdigest()
        self.state_dir = protected_path(Path(self.profile["state"]), os.geteuid(),
                                         anchor=self.fixture, private=True)
        self.seed = protected_path(Path(self.profile["seed"]), os.geteuid(), anchor=self.fixture,
                                   private=True)
        self.permit_dir = protected_path(Path(self.profile["release_permit_directory"]), os.geteuid(),
                                         anchor=self.fixture, private=True)
        require(self.fixture or "v13_transition" in self.profile,
                "fixed production release requires a protected v13 profile")
        self.workflow_id = self.profile["release_workflow_id"]
        self.workflow_blob = self.profile["release_workflow_blob"]
        self.release_actor_id = self.profile.get("release_actor_id")
        require(positive(self.workflow_id) and positive(self.release_actor_id) and hex_id(self.workflow_blob, 40),
                "configured release workflow identity")
        require(type(poll_interval) in {int, float} and 0 < poll_interval <= 30,
                "invalid stage polling interval")
        require(type(stage_timeout) is int and 1 <= stage_timeout <= 3600,
                "invalid stage timeout")
        self.poll_interval = poll_interval
        self.stage_timeout = stage_timeout
        self.clock = clock
        self.sleep = sleep

    def authority_program(self, key):
        path = Path(self.profile[key])
        if not self.fixture:
            require(path.is_relative_to(LIGHTWEIGHT_STATE_PATH.parent),
                    "release authority executable must be in the protected relay directory")
        return checked_file(path, anchor=self.fixture, pin=self.profile[key + "_sha256"])

    def check_dispatch_actor(self, permit):
        require(permit["actor_id"] == self.release_actor_id, "release dispatch actor differs from protected VPS identity")

    def _read_permit(self, request_id):
        permit = release_request.read_permit(self.permit_dir, request_id, fixture_root=self.fixture)
        self.check_dispatch_actor(permit)
        return permit

    def verify_request(self, client, permit, run_id):
        return release_request.verify_request(
            client, permit, run_id=run_id, workflow_id=self.workflow_id,
            workflow_blob=self.workflow_blob, actor_id=self.release_actor_id, now=int(time.time()))

    def current_approval(self, permit):
        """Ask the pinned, external authority for a fresh decision for this permit."""
        return (self._read_permit_if_present(permit) and self._authority_verdict(permit)
                and permit["issued_at"] <= int(time.time()) < permit["expires_at"]
                and self._read_permit_if_present(permit))

    def start_approval(self, permit):
        """Return the fresh normal verdict for atomic persistence at admission."""
        if self._read_permit_if_present(permit):
            verdict = self._authority_verdict(permit, capture=True)
            if self._read_permit_if_present(permit):
                return verdict
        return None

    def _read_permit_if_present(self, permit):
        try:
            return self._read_permit(permit["target"]["attempt"]) == permit
        except FileNotFoundError:
            return False

    def terminal_closeout(self, permit):
        """Check the unchanged original result wait. This cannot authorize a stage."""
        return self._authority_verdict(permit, closeout=True)

    def _authority_verdict(self, permit, *, closeout=False, capture=False):
        bridge = self.authority_program("release_approval_checker")
        query = {"version": 1, "nonce": secrets.token_hex(16), "attempt": permit["target"]["attempt"],
                 "ticket": permit["ticket"], "approval": permit["approval"],
                 "permit_sha256": digest(permit)}
        if closeout:
            query["purpose"] = "terminal-closeout"
        sent_at = int(time.time())
        child = subprocess.run([str(bridge)], input=canonical(query), env=SYSTEM_ENV, cwd="/",
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
                               check=True)
        verdict = strict_json_loads(child.stdout, max_bytes=MAX_REQUEST)
        now = int(time.time())
        require(isinstance(verdict, dict)
                and set(verdict) == set(query) | {"active", "paused", "checked_at"}
                and all(verdict[key] == value for key, value in query.items())
                and type(verdict["version"]) is int
                and type(verdict["active"]) is bool and type(verdict["paused"]) is bool
                and type(verdict["checked_at"]) is int
                and sent_at <= verdict["checked_at"] <= now <= sent_at + 10,
                "current approval readback is unconfirmed")
        return verdict if capture else verdict["active"] and not verdict["paused"]

    def _claims(self, *, read_only=False):
        path = self.state_dir / "lightweight-release-claims.sqlite3"
        if read_only:
            path = checked_file(path, anchor=self.fixture)
            return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) & 0o077 == 0,
                    "release claim database protection changed")
        finally:
            os.close(fd)
        return sqlite3.connect(path, timeout=10)

    @staticmethod
    def _claim_table(connection):
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lightweight_release_claim'"
        ).fetchone()

    def _prior_claim(self, connection, attempt):
        if self._claim_table(connection):
            row = connection.execute(
                "SELECT permit, request_run, start_intent_at, confirmed_failure "
                "FROM lightweight_release_claim WHERE attempt=?", (attempt,),
            ).fetchone()
            if row:
                return (release_request.validate_permit(strict_json_loads(row[0])), *row[1:])
        return None

    @contextmanager
    def _fetch(self, candidate, runtime_base):
        """Obtain the approved objects directly on the VPS without preparing a bundle."""
        transition = self.profile.get("v13_transition") or {}
        subsequent = bool(transition and runtime_base != transition.get("baseline"))
        seed = self.seed
        if subsequent:
            from scripts.prod_agent.relay_v13 import settled_source
            state = ds.load_state(self.state_dir, strict=True)
            _, previous, _, seed = settled_source(
                state, runtime_base, self.state_dir, profile_sha256=self.profile_sha256, anchor=self.fixture)
        with tempfile.TemporaryDirectory(prefix=".release-fetch-", dir=self.state_dir) as name:
            repo = relay_git.make_store(Path(name) / "direct.git", seed)
            settings = {}
            if self.fixture:
                settings = {"fixture_root": self.fixture, "url": self.profile["fixture_fetch_url"],
                            "ca": checked_file(self.profile["fixture_ca"], anchor=self.fixture,
                                               private=False)}
            elif self.profile.get("anonymous_proxy") is not None:
                settings["proxy"] = self.profile["anonymous_proxy"]
            require(relay_git.fetch(repo, candidate, **settings),
                    "exact candidate objects unavailable from protected VPS Git port")
            require(relay_git.git(seed, "cat-file", "-t", runtime_base).strip() == b"commit",
                    "protected Git source lacks the installed runtime base")
            if subsequent:
                require(relay_git.git(repo, "rev-parse", runtime_base + "^{tree}").strip().decode() == previous["tree"],
                        "fetched runtime base differs from the settled predecessor")
            if runtime_base != candidate["base"]:
                relay_git.git(repo, "merge-base", "--is-ancestor", runtime_base, candidate["base"])
                names = relay_git.git(repo, "diff", "--no-renames", "--name-only", "-z",
                                      runtime_base, candidate["base"]).split(b"\0")
                require(names[-1:] == [b""], "runtime base change inventory unavailable")
                docs_only = all(name in {b"docs/DEV_ENV.md", b"README.md", b"CHANGELOG.md"}
                                for name in names[:-1])
                if not docs_only:
                    require(not subsequent and "first_maintenance_baseline" in self.profile,
                            "runtime base to approved Git base contains non-document changes")
                    verify_first_maintenance_baseline(repo, self.profile, runtime_base, candidate["base"])
            yield repo

    def _load_local_record(self, worker, permit):
        record = worker.record()
        data = record["release_data"]
        require(data["target"] == permit["target"] and data["runtime_base"] == permit["runtime_base"]
                and data["profile_sha256"] == self.profile_sha256
                and data["permit_sha256"] == digest(permit)
                and digest(record["verified_facts"]) == data["ci"] == record["ci"],
                "local verified release receipt mismatch")
        return record

    def _make_release_data(self, connection, permit, facts):
        data = {
            "target": permit["target"],
            "runtime_base": permit["runtime_base"],
            "ci": digest(facts),
            "profile_sha256": self.profile_sha256,
            "permit_sha256": digest(permit),
            "verified_receipt_sha256": digest(facts),
        }
        if "retry_of" in permit:
            prior = self._prior_claim(connection, permit["retry_of"])
            require(prior is not None and prior[3] is not None, "confirmed retry record missing")
            failure = strict_json_loads(prior[3])
            if failure.get("mode") != "expired_unstarted":
                data["retry"] = {"attempt": permit["retry_of"], "evidence": failure["evidence"]}
        return data

    def _server(self, worker, record):
        worker.server = Server(self.profile_path, self.fixture,
                               release_data=record["release_data"], local=True)
        return worker.server

    def _retire_unstarted(self, connection, permit):
        candidate = permit["target"]
        attempt = candidate["attempt"]
        with lock_file(self.state_dir, ds.ATTEMPT_LOCK_FILENAME) as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with ds.state_transaction(self.state_dir):
                state = ds.load_state(self.state_dir, strict=True)
                current = (state.get("worker_relay") or {}).get("target") or {}
                require(current.get("attempt") != attempt
                        and attempt not in state.get("worker_relay_history", {})
                        and not (self.state_dir / ("relay-" + attempt)).exists(),
                        "unstarted release absence is unconfirmed")
                release_request.retire_unstarted(connection, permit,
                                                {"phase": "absent", "target": candidate})
        return {"outcome": "expired_unstarted", "phase": "absent", "target": candidate}

    def _status_until_ready(self, server):
        deadline = self.clock() + self.stage_timeout
        while True:
            try:
                row = server.status()
            except (HostingError, OSError, ValueError, subprocess.SubprocessError):
                if self.clock() >= deadline:
                    return {"phase": "unknown"}
            else:
                if (row["phase"] not in ACTIVE or row.get("process_fence") == "unheld_reconcile"
                        or self.clock() >= deadline):
                    return row
            self.sleep(self.poll_interval)

    @contextmanager
    def _worker_locks(self, worker):
        with (lock_file(worker.directory, ".guard.lock") as guard,
              lock_file(worker.directory, ".worker.lock") as attempt):
            fcntl.flock(attempt.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield guard.fileno(), attempt.fileno()

    def _publish_terminal(self, worker, permit, server, row):
        phase = row["phase"]
        client, _ = worker.client("reconcile", AccessRole.READ)
        remote = worker.remote(client, merged=phase == "settled")
        remote_pr = client.get(worker.pr)
        main_ref = client.get(worker.main)
        actual_main = main_ref.get("object", {}).get("sha")
        require(actual_main == remote["main"], "release terminal main readback changed")
        role = {"settled": "green", "rolled_back": "blue", "rejected": "previous"}[phase]
        live = server.runtime(role)
        live_runtime = {"web_sha": live["sha"], "mcp_sha": live["sha"],
                        "healthy": True, "identity": live["identity"]}
        if phase == "rejected":
            comment = {}
            report_status = {"phase": phase, "target": worker.expected}
        else:
            report_status = server.publication({"op": "report_status"}, frozen=True)
            comment_id = row["publication"]["comment_id"]
            comment = client.get(worker.root + "/issues/comments/" + str(comment_id))
        readbacks = {"actual_main": actual_main, "live_runtime": live_runtime,
                     "remote_pr": remote_pr, "comment": comment,
                     "report_actor_id": self.profile["report_actor_id"],
                     "report_status": report_status}
        require(server.status() == row, "release terminal relay readback changed")
        result = release_request.terminal_result(permit, row, **readbacks)
        if result["outcome"] == "failure":
            with closing(self._claims()) as connection:
                release_request.record_retryable_failure(connection, permit, row, **readbacks)
        return {"outcome": result["outcome"], "phase": phase, "target": worker.expected,
                "receipt": row.get("receipt"), "publication": row.get("publication"),
                "actual_main": actual_main, "result": result}

    def _resume_lifecycle(self, worker, permit, server, *, terminal_only=False):
        row = server.status()
        phase = row["phase"]
        if terminal_only and (phase not in REPORTABLE or row.get("live") is not True or row.get("fixture") is not False):
            return {"outcome": "unknown", "phase": phase, "target": worker.expected}
        if phase in {"verified", "armed", "settlement_pending"} and not row.get("routing_block"):
            with self._worker_locks(worker) as (guard, attempt):
                latest = worker.record()
                if phase in {"armed", "settlement_pending"} or "post_at" in latest:
                    row = worker.reconcile()
                elif "pre_arm_at" in latest or not self.current_approval(permit):
                    row = worker.abort()
                else:
                    row = worker.finalize(guard, attempt)
            phase = row["phase"]
        if phase in TERMINAL:
            if phase in REPORTABLE:
                publication = row["publication"]["state"]
                if publication == "uncertain" and not self.fixture:
                    with self._worker_locks(worker) as (guard, _):
                        reader, _ = worker.client("reconcile", AccessRole.READ)
                        row = worker.report(guard, reader=reader)
                elif publication != "linked":
                    # Terminal recovery can exercise only the original failure-report permission.
                    rollback_first = phase == "rolled_back" and publication in UNSENT and not self.fixture
                    if rollback_first or not terminal_only:
                        worker.rollback_first_report = rollback_first
                        with self._worker_locks(worker) as (guard, _):
                            row = worker.report(guard)
            if self.fixture:
                require(row.get("fixture") is True, "fixture terminal identity changed")
                return {"outcome": "fixture", "phase": phase, "target": worker.expected,
                        "publication": row.get("publication"), "failed_stage": row.get("failed_stage")}
            if phase in REPORTABLE and row["publication"]["state"] != "linked":
                return {"outcome": "unknown", "phase": phase, "target": worker.expected,
                        "publication": row["publication"]}
            return self._publish_terminal(worker, permit, server, row)
        return {"outcome": "unknown", "phase": phase, "target": worker.expected,
                "routing_block": row.get("routing_block"), "process_fence": row.get("process_fence")}

    @contextmanager
    def _engine_lock(self):
        with lock_file(self.state_dir, ".lightweight-release-engine.lock") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def execute(self, request_id):
        require(hex_id(request_id, 32), "release request ID")
        with self._engine_lock():
            return self._execute_locked(request_id)

    def _driver_record(self, attempt, suffix):
        return self.state_dir / f"release-delivery-{attempt}.{suffix}.json"

    def _read_delivery_file(self, path):
        return read_file(checked_file(path, anchor=self.fixture))

    def _pending_delivery(self, connection):
        if not self._claim_table(connection):
            return None
        rows = connection.execute(
            "SELECT attempt FROM lightweight_release_claim WHERE start_intent_at IS NOT NULL "
            "ORDER BY start_intent_at, attempt"
        ).fetchall()
        for (attempt,) in rows:
            permit = self._prior_claim(connection, attempt)[0]
            ack_file = self._driver_record(attempt, "ack")
            if not ack_file.exists():
                return permit
            notice = self._read_delivery_file(self._driver_record(attempt, "notice"))
            self._validate_delivery(permit, notice, self._read_delivery_file(ack_file))
        return None

    @staticmethod
    def _validate_delivery(permit, notice, ack):
        result = notice["result"]
        require(isinstance(ack, dict) and set(ack) ==
                set(result) | {"ticket_id", "checkpoint_id", "duplicate", "made_due"}
                and all(ack[k] == v for k, v in result.items())
                and ack["ticket_id"] == permit["ticket"]
                and isinstance(ack["checkpoint_id"], str) and bool(ack["checkpoint_id"])
                and type(ack["duplicate"]) is bool and type(ack["made_due"]) is bool
                and (not ack["duplicate"] or not ack["made_due"]), "Lucy result delivery is unconfirmed")

    def _delivery(self, permit, notice):
        attempt = permit["target"]["attempt"]
        ack_file = self._driver_record(attempt, "ack")
        if ack_file.exists():
            ack = self._read_delivery_file(ack_file)
            self._validate_delivery(permit, notice, ack)
            return ack
        receiver = self.authority_program("release_result_receiver")
        child = subprocess.run([str(receiver)], input=canonical(notice) + b"\n", env=SYSTEM_ENV,
                               cwd="/", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=120, check=True)
        ack = strict_json_loads(child.stdout, max_bytes=8192)
        self._validate_delivery(permit, notice, ack)
        save_file(ack_file, ack)
        return ack

    def _drive(self, permit, *, terminal_only=False):
        attempt = permit["target"]["attempt"]
        path = self._driver_record(attempt, "notice")
        if path.exists():
            notice = self._read_delivery_file(path)
        else:
            notice = (self._completed_terminal(permit) if terminal_only
                      else self._execute_locked(attempt, discover=True))
            if notice["outcome"] not in {"success", "failure"}:
                return notice
            save_file(path, notice)
        require((not terminal_only or notice["phase"] in REPORTABLE)
                and notice["target"] == permit["target"]
                and notice["result"]["run_id"] == "dailycheck-release:" + attempt
                and notice["result"]["candidate"] == permit["target"]["head"]
                and notice["result"]["outcome"] == notice["outcome"],
                "terminal delivery does not match the claimed release")
        return {"outcome": "delivered", "notice": notice, "lucy": self._delivery(permit, notice)}

    def started_claim(self, permit):
        """Read the original immutable permit and intent committed during admission."""
        attempt = permit["target"]["attempt"]
        with closing(self._claims(read_only=True)) as connection:
            prior = self._prior_claim(connection, attempt)
        require(prior is not None and prior[0] == permit and positive(prior[1]) and positive(prior[2])
                and permit["issued_at"] <= prior[2] < permit["expires_at"],
                "original protected start is unconfirmed")
        return prior

    def _completed_terminal(self, permit):
        _, run, _, _ = self.started_claim(permit)
        worker = LocalWorker(self, permit, run, None)
        server = self._server(worker, self._load_local_record(worker, permit))
        return self._resume_lifecycle(worker, permit, server, terminal_only=True)

    def drain(self):
        """Process one eligible request or resume one started attempt, then exit."""
        with self._engine_lock(), closing(self._claims()) as connection:
            # Fail before any new cutover if the installed receiver port is unavailable.
            self.authority_program("release_result_receiver")
            state = ds.load_state(self.state_dir, strict=True)
            pending = self._pending_delivery(connection)
            if pending is not None:
                return self._drive(pending)
            if ds.native_blocked(self.state_dir, state) or state["lock"] is not None:
                return {"outcome": "waiting", "phase": "deployment_fenced"}
            if self._claim_table(connection):
                unstarted = connection.execute(
                    "SELECT attempt FROM lightweight_release_claim WHERE start_intent_at IS NULL "
                    "AND confirmed_failure IS NULL"
                ).fetchall()
                for (attempt,) in unstarted:
                    permit = self._prior_claim(connection, attempt)[0]
                    if int(time.time()) >= permit["expires_at"]:
                        self._retire_unstarted(connection, permit)
            for path in sorted(self.permit_dir.iterdir()):
                attempt = path.stem
                if path.name != f"{attempt}.json" or not hex_id(attempt, 32):
                    continue
                try:
                    permit = self._read_permit(attempt)
                except FileNotFoundError:
                    continue
                if (permit["target"]["generation"] != state["generation"] + 1
                        or permit["runtime_base"] != (state.get("deployed") or {}).get("sha")):
                    continue
                if int(time.time()) >= permit["expires_at"] and not self._prior_claim(connection, attempt):
                    continue
                result = self._drive(permit)
                if result.get("phase") not in {"awaiting_workflow", "expired_unstarted", "approval_inactive"}:
                    return result
            return {"outcome": "idle", "phase": "no_eligible_request"}

    def terminal_evidence(self, attempt):
        """Project fresh protected readbacks for the independently bound result bridge."""
        require(hex_id(attempt, 32), "release evidence request ID")
        with closing(self._claims(read_only=True)) as connection:
            prior = self._prior_claim(connection, attempt)
            approval = release_request.read_start_approval(connection, attempt)
        require(prior is not None and prior[2] is not None, "protected release start is unconfirmed")
        permit, run, started, _ = prior
        worker = LocalWorker(self, permit, run, None)
        server = self._server(worker, self._load_local_record(worker, permit))
        row = server.status()
        require(row["phase"] in TERMINAL and row.get("fixture") is False, "protected terminal required")
        report = (server.publication({"op": "report_status"}, frozen=True)
                  if row["phase"] in REPORTABLE else {})
        role = {"settled": "green", "rolled_back": "blue", "rejected": "previous"}[row["phase"]]
        live = server.runtime(role)
        require(server.status() == row, "protected terminal changed during readback")
        if report:
            report["publication"] = {k: v for k, v in report["publication"].items()
                                     if k in {"state", "comment_id", "outcome", "facts"}}
        start = {"permit_sha256": digest(permit), "request_run": run, "start_intent_at": started}
        if approval is not None:
            require(release_request.start_approval_matches(approval, permit, started),
                    "protected start approval is unconfirmed")
            start["approval_verdict"] = approval
        return {"start": start,
                "relay": {k: v for k, v in row.items() if k in TERMINAL_EVIDENCE},
                "report": report,
                "runtime": {"web_sha": live["sha"], "mcp_sha": live["sha"],
                            "healthy": True, "identity": live["identity"]}}

    def _execute_locked(self, request_id, *, discover=False):
        with closing(self._claims()) as connection:
            prior = self._prior_claim(connection, request_id)
            permit = prior[0] if prior else self._read_permit(request_id)
            candidate = permit["target"]
            require(candidate["attempt"] == request_id, "release claim attempt changed")
            run_id = prior[1] if prior else None
            worker = LocalWorker(self, permit, run_id, None)
            if prior and prior[2] is not None:
                # Start already intended. Recover using the immutable permit and
                # the existing relay, even after revocation. Never submit again.
                record = self._load_local_record(worker, permit)
                server = self._server(worker, record)
            else:
                require(self._pending_delivery(connection) is None,
                        "an earlier release still requires reconciliation or delivery")
                if int(time.time()) >= permit["expires_at"] and prior:
                    return self._retire_unstarted(connection, permit)

                if not self.current_approval(permit):
                    if discover:
                        return {"outcome": "waiting", "phase": "approval_inactive", "target": candidate}
                    raise ValueError("release approval or pause changed")
                client, _ = worker.client("preflight", AccessRole.READ)
                if run_id is None:
                    ids = release_request.request_run_ids(client, permit, workflow_id=self.workflow_id)
                    if not ids and discover:
                        return {"outcome": "waiting", "phase": "awaiting_workflow", "target": candidate}
                    require(len(ids) == 1, "release workflow run is absent or ambiguous")
                    run_id = ids[0]
                decision, evidence = release_request.admit(
                    client, connection, permit, run_id=run_id, workflow_id=self.workflow_id,
                    workflow_blob=self.workflow_blob, actor_id=self.release_actor_id, now=int(time.time()))
                if decision == "resume":
                    run_id = evidence["request_run"]
                    require(evidence["start_intent_at"] is None, "release start requires reconciliation")
                    evidence = self.verify_request(client, permit, run_id)
                worker.run_id = run_id
                data = self._make_release_data(connection, permit, evidence)
                record = {"target": candidate, "ci": data["ci"], "ci_evidence": evidence["ci"],
                          "verified_facts": evidence, "release_data": data}
                server = self._server(worker, record)

                with self._fetch(candidate, permit["runtime_base"]) as repo:
                    # The signer takes the same state lock shared. Obtain a
                    # fresh scoped reader before entering native admission.
                    verify_client, expires = worker.client("preflight", AccessRole.READ)

                    def still_authorized(current):
                        approval = self.start_approval(current)
                        require(time.time() + 2 < expires, "preflight grant expired during admission recheck")
                        return approval

                    def authorize():
                        require(time.time() + 2 < expires, "preflight grant expired before admission recheck")
                        save_file(worker.file, record)
                        release_request.authorize_start(
                            verify_client, connection, permit, workflow_id=self.workflow_id,
                            workflow_blob=self.workflow_blob, actor_id=self.release_actor_id, recheck_approval=still_authorized,
                            expected_evidence=evidence)

                    try:
                        server.admit_local(repo, authorize=authorize)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        if self._prior_claim(connection, request_id)[2] is None:
                            raise
                        # Durable intent without a response is reconciled below.

        row = self._status_until_ready(server)
        if (server.v13 and row.get("phase") in ACTIVE
                and row.get("process_fence") == "unheld_reconcile"):
            server.recover_v13(lambda: self.current_approval(permit))
            row = self._status_until_ready(server)
        if row.get("phase") == "unknown":
            return {"outcome": "unknown", "phase": "unknown", "target": candidate}
        return self._resume_lifecycle(worker, permit, server)


def serve(argv, stdin, stdout, *, factory=LightweightReleaseEngine):
    """One-shot fixed commands. Stream parameters are only injectable in process."""
    require(argv in ([], ["run"], ["drain"], ["evidence"]), "fixed release command required")
    if argv == ["drain"]:
        result = factory().drain()
    else:
        request = strict_json_loads(stdin.read(MAX_REQUEST + 1), max_bytes=MAX_REQUEST)
        require(isinstance(request, dict) and set(request) == {"request_id"}
                and hex_id(request["request_id"], 32), "fixed request-ID input required")
        engine = factory()
        result = (engine.terminal_evidence(request["request_id"]) if argv == ["evidence"]
                  else engine.execute(request["request_id"]))
    stdout.write(canonical(result) + b"\n")
    stdout.flush()


def main():
    require(sys.platform == "linux" and os.geteuid() == 0 and sys.flags.isolated,
            "fixed isolated Linux VPS entry required")
    os.environ.clear()
    os.environ.update(SYSTEM_ENV, DAILYCHECK_GITHUB_LANE="ordinary",
                      DAILYCHECK_HOSTING_PROVIDER="github")
    serve(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stdout.write('{"outcome":"unknown","error":"release_unconfirmed"}\n')
        raise SystemExit(1) from None
