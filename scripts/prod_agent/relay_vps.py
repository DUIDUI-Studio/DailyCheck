"""Fixed SSH ingress and durable stage/observation authority on the VPS."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import os
import secrets
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from scripts.blue_green import deploy_state as ds
from scripts.blue_green.publication_authority import resolve_source_binding
from scripts.hosting import HostingError, strict_json_loads
from scripts.prod_agent import relay_git as objects
from scripts.prod_agent import relay_publication
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import (
    COMMAND,
    LIGHTWEIGHT_STATE_PATH,
    MAX_BUNDLE,
    MAX_CONTROL,
    REPO,
    STATE_PATH,
    SYSTEM_ENV,
    RoutingSwitchBlocked,
    StageFailure,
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
    sync_dir,
    target,
    verify,
)

ENTRY = "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module(sys.argv.pop(1),run_name='__main__')"
MARKER = ds.NATIVE_GUARD_FILENAME
STAGES = ("up", "verify", "promote", "switch")
MINIMUM = 600
TERMINAL = {"settled", "rolled_back", "rejected"}


class Server:
    v13 = False

    def __init__(self, profile_path, fixture_root=None, *, release_data=None, local=False):
        self.profile_path = Path(profile_path)
        self.profile, self.fixture = secure_profile(self.profile_path, fixture_root)
        profile_file = checked_file(self.profile_path, anchor=self.fixture)
        profile_raw = profile_file.read_bytes()
        require(strict_json_loads(profile_raw) == self.profile, "protected profile changed during load")
        self.profile_sha256 = hashlib.sha256(profile_raw).hexdigest()
        if release_data is None:
            self.release_data = None
            self.expected = target(self.profile["target"])
            self.runtime_base = self.expected["base"]
        else:
            self.release_data = self._validate_release_data(release_data)
            self.expected = self.release_data["target"]
            self.runtime_base = self.release_data["runtime_base"]
        self.directory = self.path("state", private=True)
        self.seed = self.path("seed", private=True)
        self.authority = self.path("authority")
        self.work = self.directory / ("relay-" + self.expected["attempt"])
        self.minimum = MINIMUM
        self.v13 = self.release_data is not None and "v13_transition" in self.profile
        if self.release_data is not None and not self.fixture:
            from scripts.prod_agent.relay_v13_linux import FENCE_DIR
            require(self.v13 or not os.path.lexists(self.directory.parent / FENCE_DIR),
                    "installed writer fence requires the dedicated v13 adapter")
        if self.fixture:
            self.minimum = self.profile["fixture_observation_seconds"]
            require(type(self.minimum) is int and 1 <= self.minimum <= 15, "fixture duration")
        else:
            require(sys.platform == "linux" and os.geteuid() == 0, "protected Linux VPS required")
            require(self.authority == Path(__file__).resolve().parents[2], "authority path changed")
            require(hex_id(self.profile.get("source_db_identity"), 64),
                    "protected live DB identity required")
            require(isinstance(self.profile.get("admin_audit_log"), str),
                    "protected Web admin audit path required")
            from scripts.prod_agent.relay_pipeline import verification_uid

            verification_uid(self.profile)
        self.local = local
        if not local:
            os.environ.clear()
            os.environ.update(SYSTEM_ENV, DAILYCHECK_DEPLOY_STATE_DIR=str(self.directory))

    def _validate_release_data(self, value):
        fields = {"target", "runtime_base", "ci", "profile_sha256", "permit_sha256",
                  "verified_receipt_sha256"}
        require(isinstance(value, dict) and set(value) in (fields, fields | {"retry"}), "release data shape")
        if "retry" in value:
            retry = value["retry"]
            require(isinstance(retry, dict) and set(retry) == {"attempt", "evidence"}
                    and hex_id(retry["attempt"], 32) and isinstance(retry["evidence"], str),
                    "release retry evidence shape")
        expected = target(value["target"])
        require(hex_id(value["runtime_base"], 40)
                and all(hex_id(value[key], 64) for key in
                    ("ci", "profile_sha256", "permit_sha256", "verified_receipt_sha256")),
                "release data digest")
        require(value["ci"] == value["verified_receipt_sha256"], "release CI evidence mismatch")
        require(value["profile_sha256"] == self.profile_sha256,
                "protected profile changed since permit verification")
        return {**value, "target": expected}

    def _release_data_fd(self):
        """Create an immutable inherited descriptor; never pass request paths to stage."""
        require(self.release_data is not None and sys.platform == "linux"
                and hasattr(os, "memfd_create"), "sealed release data descriptor unavailable")
        fd = os.memfd_create("dailycheck-release-data", os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
        try:
            raw = canonical(self.release_data)
            require(len(raw) <= MAX_CONTROL, "release data size")
            with os.fdopen(os.dup(fd), "wb") as stream:
                stream.write(raw)
                stream.flush()
            os.lseek(fd, 0, os.SEEK_SET)
            seals = (fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW
                     | fcntl.F_SEAL_WRITE)
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS, seals)
            return fd
        except Exception:
            os.close(fd)
            raise

    @staticmethod
    def _read_release_data_fd(fd):
        require(type(fd) is int and fd >= 3 and sys.platform == "linux"
                and hasattr(fcntl, "F_GET_SEALS"), "release data descriptor required")
        required = (fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW
                    | fcntl.F_SEAL_WRITE)
        require(fcntl.fcntl(fd, fcntl.F_GET_SEALS) & required == required,
                "release data descriptor is not sealed")
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, MAX_CONTROL + 1)
        require(0 < len(raw) <= MAX_CONTROL, "release data descriptor size")
        return strict_json_loads(raw, max_bytes=MAX_CONTROL)

    def path(self, key, private=False):
        return protected_path(Path(self.profile[key]), os.geteuid(),
                              anchor=self.fixture, private=private)

    def state(self):
        return ds.load_state(self.directory, strict=True)

    def source(self):
        if getattr(self, "release_data", None) is not None and not self.fixture:
            from scripts.prod_agent.lightweight_release_forge import verify_release_source

            verify_release_source(self.expected, profile_sha256=self.profile_sha256)
            return
        checked_file(self.directory / "bindings.json", anchor=self.fixture)
        binding = resolve_source_binding(self.directory, self.expected["pr"])
        require(binding.source[0] == "github" and binding.issue_identities is not None
                and binding.binding_sha256 == self.expected["source"], "source binding changed")

    @property
    def marker(self):
        return {"version": 1, "relay": digest(self.expected)}

    def owned(self, state):
        row, lock = state.get("worker_relay"), state.get("lock")
        require(isinstance(row, dict) and row["target"] == self.expected
                and row.get("release_data") == (digest(self.release_data) if self.release_data else None)
                and state["generation"] == self.expected["generation"]
                and state["deployed"] == row["previous_deployed"]
                and isinstance(lock, dict) and lock["attempt_id"] == self.expected["attempt"]
                and lock["generation"] == state["generation"] and lock["pr"] == self.expected["pr"]
                and lock["sha"] == self.expected["head"]
                and read_file(self.directory / MARKER) == self.marker, "relay fence mismatch")
        return row, lock

    def _bind_owner(self, fd):
        with ds.state_transaction(self.directory):
            _, lock = self.owned(self.state())
        os.environ["DAILYCHECK_DEPLOY_STATE_DIR"] = str(self.directory)
        os.environ[ds.ATTEMPT_FD_ENV] = str(fd)
        os.environ[ds.ATTEMPT_ENV] = canonical({
            key: lock[key] for key in ("token", "pr", "sha", "session")
        }).decode()

    def _set(self, **facts):
        with ds.state_transaction(self.directory):
            state = self.state()
            row, lock = self.owned(state)
            require(ds.process_lock_fd() is not None, "relay process fence lost")
            row.update(facts)
            lock["heartbeat_at"] = ds.now_epoch()
            ds.save_state(self.directory, state)

    def runtime(self, role, *, v13_adapter=None, stable=False):
        require(not stable or (self.v13 and not self.fixture), "stable identity requires installed v13 runtime")
        if self.fixture:
            result = self._fixture_stage(role)
            value = strict_json_loads(result, max_bytes=MAX_CONTROL)
            if role == "green" and "fixture_observation_port" in self.profile:
                from scripts.prod_agent.relay_pipeline import _http

                port = self.profile["fixture_observation_port"]
                require(type(port) is int and 1024 <= port <= 65535, "fixture probe port")
                code, _ = _http(port, "/health")
                require(code == 200, "fixture HTTP probe failed")
        else:
            from scripts.prod_agent.relay_pipeline import live_route
            if stable:
                value, stable_identity = live_route(self, role, v13_adapter=v13_adapter, stable=True)
                require(hex_id(stable_identity, 64), "stable runtime identity is unproven")
            else:
                value = live_route(self, role, v13_adapter=v13_adapter) if v13_adapter else live_route(self, role)
        require(isinstance(value, dict) and set(value) == {"sha", "route", "identity"}
                and value["sha"] == (self.expected["head"] if role in {"green", "candidate-standby"}
                                      else self.runtime_base)
                and value["route"] in ({"blue", "green"} if role == "previous" else
                                    {"blue"} if role == "standby" else
                                    {"green"} if role == "candidate-standby" else {role})
                and hex_id(value["identity"], 64), "runtime route/version unproven")
        return (value, stable_identity) if stable else value

    def observe_green(self, role="green", *, stable=False):
        # This boundary runs after the positively waited switch. Read-only probe
        # failure is evidence of unhealthy observation, unlike an interrupted write.
        try:
            return self.runtime(role, stable=True) if stable else self.runtime(role)
        except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
            raise StageFailure("observation read failed") from exc

    def _fixture_stage(self, operation):
        path = checked_file(self.profile["fixture_executor"], anchor=self.fixture,
                            private=False, pin=self.profile["fixture_executor_sha256"])
        data = self.expected if self.release_data is None else {
            **self.expected, "runtime_base": self.runtime_base}
        child = subprocess.run([str(path), operation], env=SYSTEM_ENV,
                               input=canonical(data),
                               stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, cwd=self.work if self.work.is_dir() else self.directory,
                               timeout=25, check=False)
        if child.returncode > 0:
            raise StageFailure(operation)
        require(child.returncode == 0, "fixture child exit uncertain")
        return child.stdout

    def stage(self, name):
        if self.fixture:
            self._fixture_stage(name)
        else:
            from scripts.prod_agent.relay_pipeline import RelayPipeline
            RelayPipeline(self).stage(name)

    def admit(self, envelope, raw):
        require(self.release_data is None and set(envelope) ==
                {"op", "target", "ci", "bundle_size", "bundle_sha256"}
                and envelope["op"] == "start" and target(envelope["target"]) == self.expected
                and hex_id(envelope["ci"], 64), "admission shape")
        require(len(raw) == envelope["bundle_size"] and 0 < len(raw) <= MAX_BUNDLE
                and hex_id(envelope["bundle_sha256"], 64)
                and hashlib.sha256(raw).hexdigest() == envelope["bundle_sha256"], "bundle framing")
        objects.bundle_header(raw, self.expected)
        return self._admit(envelope["ci"], raw=raw, bundle_digest=envelope["bundle_sha256"])

    def admit_local(self, repo, *, authorize):
        require(self.release_data is not None and callable(authorize), "fixed release start authority required")
        repo = protected_path(repo, os.geteuid(), anchor=self.directory, private=True)
        require(repo.name == "direct.git" and repo.parent.parent == self.directory,
                "private fixed fetch location required")
        objects.check_objects(repo, self.expected)
        if self.v13:
            from scripts.prod_agent.relay_v13 import retain_source
            retain_source(repo, self.expected)
        return self._admit(self.release_data["ci"], repo=repo, authorize=authorize)

    def _admit(self, ci, *, raw=None, bundle_digest=None, repo=None, authorize=None):
        with ExitStack() as scope:
            owner = scope.enter_context(lock_file(self.directory, ds.ATTEMPT_LOCK_FILENAME))
            fd = owner.fileno()
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release_fd = self._release_data_fd() if self.release_data is not None else None
            if release_fd is not None:
                scope.callback(os.close, release_fd)
            with ds.state_transaction(self.directory):
                state = self.state()
                previous = state.get("deployed") or {}
                require(not ds.native_blocked(self.directory, state) and state.get("native_queue") is None
                        and state["lock"] is None
                        and self.expected["generation"] == state["generation"] + 1
                        and previous.get("sha") == self.runtime_base
                        and positive(previous.get("generation"))
                        and previous["generation"] <= state["generation"]
                        and (state.get("last_evicted") is None
                             or (0 < state["last_evicted"]["generation"] < previous["generation"]))
                        and self._admissible_head(state, ci), "baseline/fence not ready")
                self.source()
                prior = state.get("worker_relay")
                if prior is not None:
                    require(prior["phase"] in TERMINAL, "previous relay unresolved")
                    state.setdefault("worker_relay_history", {})[prior["target"]["attempt"]] = prior
                require(not self.work.exists() and self.expected["attempt"] not in
                        state.get("worker_relay_history", {}), "release attempt already used")
                v13_data = None
                if authorize is not None:
                    if self.v13:
                        from scripts.prod_agent.relay_v13 import V13
                        adapter = V13(self)
                        v13_data, baseline = adapter.admit(state, fd)
                    else:
                        require(self.runtime("previous")["sha"] == self.runtime_base,
                                "on-service release baseline differs")
                    authorize()
                self.work.mkdir(mode=0o700)
                if repo is not None:
                    os.rename(repo, self.work / "direct.git")
                    sync_dir(repo.parent)
                    save_file(self.work / "release-data.json", self.release_data)
                else:
                    with (self.work / "incoming.bundle").open("xb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                sync_dir(self.work)
                ds.native_guard(self.directory, self.marker)
                state["generation"] = self.expected["generation"]
                now = ds.now_epoch()
                state["lock"] = {
                    "attempt_id": self.expected["attempt"], "generation": state["generation"],
                    "token": secrets.token_hex(16), "pr": self.expected["pr"],
                    "sha": self.expected["head"], "session": "local-worker-relay",
                    "phase": "relay-stage", "acquired_at": now, "heartbeat_at": now,
                    "deployment": self.deployment(),
                }
                state["worker_relay"] = {
                    "target": self.expected, "ci": ci,
                    "bundle": bundle_digest, "previous_deployed": previous,
                    "previous_last_attempt": state["last_attempt"],
                    "phase": "staging", "journal": [], "admitted_at": now,
                }
                if self.release_data is not None:
                    state["worker_relay"].update(release_data=digest(self.release_data),
                                                 fixture=self.fixture is not None)
                if v13_data is not None:
                    state["worker_relay"].update(v13=v13_data, previous_runtime=baseline, rollback_runtime=baseline)
                ds.save_state(self.directory, state)
            self._spawn_stage(fd, release_fd)
        return {"phase": "accepted", "target": self.expected}

    def _spawn_stage(self, fd, release_fd):
        args = [sys.executable, "-I", "-B", "-c", ENTRY, str(self.authority),
                "scripts.prod_agent.relay_vps", "stage", "--fd", str(fd)]
        if self.fixture:
            args += ["--fixture-root", str(self.fixture), "--fixture-profile", str(self.profile_path)]
        inherited = (fd,)
        if release_fd is not None:
            args += ["--release-data-fd", str(release_fd)]
            inherited = (fd, release_fd)
        subprocess.Popen(args, cwd="/", env=SYSTEM_ENV, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, pass_fds=inherited)

    def recover_v13(self, recheck):
        """Continue admitted work or finish its durable rollback. Never recreate an admission."""
        require(self.v13, "v13 recovery requires a protected v13 admission")
        with lock_file(self.directory, ds.ATTEMPT_LOCK_FILENAME) as lock:
            fd = lock.fileno()
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            row, _ = self.owned(self.state())
            require(row["phase"] in {"staging", "rollback_started"} and row.get("v13")
                    and ("intent" not in row or (row["phase"] == "rollback_started"
                         and (row.get("rejection") or {}).get("reason") in {"local_no_post", "http_401"}
                         and unchanged_remote(self.expected, row["rejection"]["remote"]))),
                    "v13 cannot recover a possible remote write as rollback")
            if row["phase"] == "staging" and not row["journal"] and recheck():
                sealed = self._release_data_fd()
                try:
                    self._spawn_stage(fd, sealed)
                finally:
                    os.close(sealed)
                return
            try:
                self._bind_owner(fd)
                if row["phase"] == "staging" and not row["journal"]:
                    from scripts.prod_agent.relay_v13 import V13
                    V13(self).initial(fd, adopt=False)
                    self.finish("rejected", "candidate", fd)
                elif row["phase"] == "staging":
                    self.rollback(row["journal"][-1]["stage"], fd)
                else:
                    self._complete_rollback(row, fd)
            finally:
                os.environ.pop(ds.ATTEMPT_ENV, None)
                os.environ.pop(ds.ATTEMPT_FD_ENV, None)

    def _admissible_head(self, state, ci):
        expected = self.expected
        failed = ds.failed_head_status(state, expected["pr"], expected["head"], self.deployment())
        if self.release_data is not None:
            retry = self.release_data.get("retry")
            if retry is None:
                return failed is None
            prior = state.get("worker_relay") or {}
            old = prior.get("target") or {}
            old_attempt = retry["attempt"]
            phase = prior.get("phase")
            receipt = prior.get("receipt")
            last = state.get("last_attempt") or {}
            return (failed == "failed-head" and old == {
                        **expected, "attempt": old_attempt, "generation": state["generation"]}
                    and phase in {"rejected", "rolled_back"} and last.get("outcome_id") == old_attempt
                    and (state["outcomes"].get(old_attempt) or {}).get("public_receipt") == receipt
                    and retry["evidence"].startswith(f"{phase} {self.runtime_base} {receipt} ")
                    and (phase == "rejected" and prior.get("failed_stage") == "candidate"
                         or (state["publications"].get(old_attempt) or {}).get("state") == "linked"))
        retry = self.profile.get("verified_retry")
        if retry is None:
            return failed is None
        if self.fixture or failed != "failed-head" or self.profile.get("hosted_verify") is not True:
            return False
        prior = state.get("worker_relay") or {}
        old = prior.get("target") or {}
        number = old.get("generation")
        previous = old.get("attempt")
        publication = state["publications"].get(previous) or {}
        last = state["last_attempt"] or {}
        journal = prior.get("journal") or []
        stage = retry.get("failed_stage")
        decision = retry.get("recovery_decision")
        allowed = {"verify": ["up", "verify"], "promote": ["up", "verify", "promote"]}
        return (
            isinstance(decision, str) and decision.startswith("A-") and hex_id(decision[2:], 32)
            and stage in allowed
            and retry == {"previous_attempt": previous, "previous_receipt": prior.get("receipt"),
                          "failed_stage": stage, "ci_sha256": ci, "recovery_decision": decision}
            and type(number) is int and number == state["generation"] == expected["generation"] - 1
            and hex_id(previous, 32) and previous != expected["attempt"]
            and old == {**expected, "generation": number, "attempt": previous}
            and prior.get("ci") == ci and prior.get("phase") == "rolled_back"
            and prior.get("failed_stage") == stage and "intent" not in prior
            and [entry["stage"] for entry in journal] == allowed[stage]
            and all(type(entry.get("completed_at")) is int
                    and entry["completed_at"] >= entry["started_at"] for entry in journal[:-1])
            and "completed_at" not in journal[-1]
            and previous == last.get("outcome_id") and last.get("result") == "failed"
            and state["outcomes"][previous]["public_receipt"] == prior.get("receipt")
            and publication.get("state") == "linked" and positive(publication.get("comment_id"))
        )

    def is_retry(self):
        if self.release_data is not None:
            return "retry" in self.release_data
        return self.profile.get("verified_retry") is not None

    def deployment(self):
        return {"provider": "github", "host": "github.com", "repository": REPO,
                "pr": self.expected["pr"]}

    def _select_objects(self, bundle_digest):
        if self.release_data is not None:
            repo = self.work / "direct.git"
            objects.check_objects(repo, self.expected)
            self._set(source_method="anonymous_https", source_verified_at=ds.now_epoch())
            return repo
        repo = objects.make_store(self.work / "direct.git", self.seed)
        settings = ({"fixture_root": self.fixture, "url": self.profile["fixture_fetch_url"],
                     "ca": checked_file(self.profile["fixture_ca"], anchor=self.fixture, private=False)}
                    if self.fixture else {})
        egress = self.profile.get("anonymous_proxy")
        if (self.fixture or egress is not None) and objects.fetch(
                repo, self.expected, proxy=egress, **settings):
            method = "anonymous_https"
        else:
            direct = "anonymous_https_failed" if self.fixture or egress else "bundle_only"
            self._set(source_method=direct, fallback_started_at=ds.now_epoch(), direct_result=direct)
            repo = objects.make_store(self.work / "bundle.git", self.seed)
            objects.import_bundle(repo, self.work / "verified-input.bundle",
                                  (self.work / "incoming.bundle").read_bytes(),
                                  self.expected, bundle_digest)
            method = "incremental_bundle"
        (self.work / "incoming.bundle").unlink()
        self._set(source_method=method, source_verified_at=ds.now_epoch())
        return repo

    def check_stage_approval(self):
        """Recheck the original approval before switching or continuing live observation."""
        if self.release_data is None or self.fixture:
            return
        from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine

        try:
            engine = LightweightReleaseEngine(self.profile_path)
            permit = engine._read_permit(self.expected["attempt"])
            active = (engine.profile_sha256 == self.profile_sha256 and permit["target"] == self.expected
                      and permit["runtime_base"] == self.runtime_base
                      and digest(permit) == self.release_data["permit_sha256"] and engine.current_approval(permit))
        except (OSError, ValueError, subprocess.SubprocessError):
            active = False
        if not active:
            raise StageFailure("original Lucy release approval is inactive")

    def run_stages(self, fd):
        self._bind_owner(fd)
        row, _ = self.owned(self.state())
        require(row["phase"] == "staging" and row["journal"] == [], "stage replay")
        self._set(stage_pid=os.getpid(), stage_started_at=ds.now_epoch())
        try:
            repo = self._select_objects(row["bundle"])
            self.check_stage_approval()
            if self.v13:
                from scripts.prod_agent.relay_v13 import V13
                previous = row["previous_runtime"]
                rollback_route = V13(self).initial(fd)
            else:
                previous = self.runtime("previous")
                rollback_route = self.runtime("standby")
            self.stage_preflight(repo)
        except RoutingSwitchBlocked as exc:
            if self.v13 and self.state()["worker_relay"].get("v13_handover") == "started":
                raise
            (self.work / "incoming.bundle").unlink(missing_ok=True)
            self._set(routing_block={"stage": "candidate", "reason": str(exc), "at": ds.now_epoch()})
            self.finish("rejected", "candidate", fd)
            return
        except (ValueError, HostingError, OSError, subprocess.SubprocessError, StageFailure):
            if self.v13 and self.state()["worker_relay"].get("v13_handover") == "started":
                raise
            (self.work / "incoming.bundle").unlink(missing_ok=True)
            self.finish("rejected", "candidate", fd)
            return
        self._set(previous_runtime=previous, rollback_runtime=rollback_route)
        journal = []
        stage = "up"
        try:
            for stage in STAGES:
                if stage == "switch":
                    self.check_stage_approval()
                journal.append({"stage": stage, "started_at": ds.now_epoch()})
                self._set(journal=journal)
                if stage == "switch" and not self.fixture and not self.v13:
                    self.observe_green("candidate-standby")
                self.stage(stage)
                journal[-1]["completed_at"] = ds.now_epoch()
                self._set(journal=journal)
            stage = "observe"
            started = time.monotonic()
            since = ds.now_epoch()
            journal.append({"stage": stage, "started_at": since})
            self._set(journal=journal)
            stable = self.v13 and not self.fixture
            read_green = (lambda: self.observe_green(stable=True)) if stable else self.observe_green
            route = read_green()
            self.check_stage_approval()
            samples = 1
            while True:
                remaining = self.minimum - (time.monotonic() - started)
                if remaining > 0:
                    time.sleep(min(30 if not self.fixture else 0.2, remaining))
                self.check_stage_approval()
                if read_green() != route:
                    raise StageFailure("runtime continuity changed")
                self._set()
                samples += 1
                if time.monotonic() - started >= self.minimum:
                    break
            journal[-1]["completed_at"] = ds.now_epoch()
            evidence = {}
            if stable:
                route, evidence["v13_stable_observed"] = route
            self._set(phase="verified", journal=journal, observed=route,
                      observation_seconds=int(time.monotonic() - started), samples=samples,
                      fixture=self.fixture is not None, **evidence)
        except RoutingSwitchBlocked as exc:
            self._set(failed_stage=stage,
                      routing_block={"stage": stage, "reason": str(exc), "at": ds.now_epoch()})
        except StageFailure:
            self.rollback(stage, fd)

    def stage_preflight(self, repo):
        if not self.fixture:
            from scripts.prod_agent.relay_pipeline import RelayPipeline
            RelayPipeline(self).prepare(repo)

    def rollback(self, stage, fd, rejection=None):
        with ds.state_transaction(self.directory):
            row, _ = self.owned(self.state())
            require(row["phase"] in {"staging", "verified"}
                    or row["phase"] == "armed" and rejection is not None,
                    "rollback after write intent denied")
        self._set(phase="rollback_started", failed_stage=stage, rejection=rejection)
        if self.v13:
            self._complete_rollback({**row, "failed_stage": stage}, fd)
            return
        try:
            self.stage("rollback")
        except RoutingSwitchBlocked as exc:
            # No switch helper was spawned. Preserve the same signed abort/reject
            # path for a retry and keep the original attempt and its evidence.
            self._set(phase=row["phase"], routing_block={
                "stage": "rollback", "reason": str(exc), "at": ds.now_epoch(),
            })
            raise
        require(self.runtime("blue") == row["rollback_runtime"], "blue rollback not confirmed")
        self.finish("rolled_back", stage, fd)

    def _complete_rollback(self, row, fd):
        self.stage("rollback")
        evidence = {}
        if self.fixture:
            restored = self.runtime("blue")
        else:
            restored, evidence["v13_stable_rollback"] = self.runtime("blue", stable=True)
        require(restored["sha"] == self.runtime_base and restored["route"] == "blue",
                "restored v13 Web and MCP do not prove B on blue")
        self._set(rollback_runtime=restored, routing_block=None, **evidence)
        self.finish("rolled_back", row["failed_stage"], fd)

    def finish(self, phase, stage, fd, remote=None):
        require(ds.process_lock_fd() == fd, "settlement fence")
        with ds.state_transaction(self.directory):
            state = self.state()
            row, lock = self.owned(state)
            result = "success" if phase == "settled" else "failed"
            outcome = ds._mint_outcome(state, lock, self.expected["head"], self.expected["pr"],
                                       ds.now_epoch(), result, 0 if result == "success" else 1,
                                       stage, "relay-fixture" if self.fixture else "relay")
            require(outcome is not None, "native outcome unavailable")
            relay_publication.freeze(outcome)
            row.update(phase=phase, finished_at=ds.now_epoch(), receipt=outcome["public_receipt"],
                       remote=remote, failed_stage=None if result == "success" else stage)
            if result == "success":
                state["deployed"] = {"sha": self.expected["head"], "pr": self.expected["pr"],
                    "at": row["finished_at"], "generation": self.expected["generation"],
                    "outcome_id": self.expected["attempt"]}
                state["last_attempt"] = None
            else:
                state["last_attempt"] = {"sha": self.expected["head"], "pr": self.expected["pr"],
                    "result": "failed", "note": phase, "at": row["finished_at"],
                    "generation": self.expected["generation"], "outcome_id": self.expected["attempt"]}
            state["lock"] = None
            ds.save_state(self.directory, state)
            if phase == "rejected":
                (self.directory / MARKER).unlink()
                sync_dir(self.directory)

    def status(self):
        with ds.state_transaction(self.directory):
            state = self.state()
            row = state.get("worker_relay")
            if not row or row["target"] != self.expected:
                return {"phase": "absent", "target": self.expected}
            require(row.get("release_data") == (digest(self.release_data) if self.release_data else None),
                    "release admission changed")
            if row["phase"] not in TERMINAL:
                self.owned(state)
                self.source()
            else:
                saved = state["publications"].get(self.expected["attempt"])
                marker = self.directory / MARKER
                if row["phase"] == "rejected" or saved is not None and saved["state"] == "linked":
                    require(not marker.exists(), "terminal fence cleanup unconfirmed")
                else:
                    require(read_file(marker) == self.marker, "pending report fence unconfirmed")
            public = dict(row)
            public.pop("previous_deployed")
            public.pop("previous_last_attempt")
            public.pop("release_data", None)
        phase = row["phase"]
        if phase in {"settled", "rolled_back"}:
            report = relay_publication.projection(state, self.expected, row)
            public["publication"] = {k: report[k] for k in ("state", "comment_id")}
        if phase in {"verified", "armed", "settlement_pending", "settled"}:
            public["live"] = self.runtime("green") == row["observed"]
            require(public["live"], "green readback could not corroborate observation")
        elif phase == "rolled_back":
            public["live"] = self.runtime("blue") == row["rollback_runtime"]
            require(public["live"], "blue route changed")
        elif phase in {"staging", "rollback_started"}:
            try:
                with lock_file(self.directory, ds.ATTEMPT_LOCK_FILENAME) as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                public["process_fence"] = "held"
            else:
                public["process_fence"] = "unheld_reconcile"
        return public

    def publication(self, envelope, *, frozen=False, reconcile=False, rollback_first=False, status_sha256=None):
        operation = envelope["op"]
        require(not frozen or (operation == "report_status" and self.release_data is not None and not reconcile),
                "frozen publication evidence requires the fixed release read path")
        fixed = self.release_data is not None and self.local
        require(operation in {"report_status", "report_intent", "report_send", "report_link"}
                and (operation != "report_send" or fixed), "unsupported publication operation")
        require(not reconcile or (fixed and not self.fixture and operation in {"report_status", "report_link"}),
                "report reconciliation requires the fixed local path")
        require(not rollback_first or (fixed and not self.fixture and not reconcile and not frozen and
                                       operation in {"report_intent", "report_send", "report_link"}),
                "first rollback report requires the fixed local path")
        require((hex_id(status_sha256, 64) if reconcile and operation == "report_link" else status_sha256 is None),
                "report reconciliation requires exact terminal evidence")
        with lock_file(self.directory, ds.ATTEMPT_LOCK_FILENAME) as owner:
            fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            status = self.status()
            require(status["phase"] in {"settled", "rolled_back"}
                    and status.get("live") is True, "terminal route evidence required")
            require(status_sha256 is None or digest(status) == status_sha256,
                    "terminal evidence changed before report linkage")
            with ds.state_transaction(self.directory):
                state = self.state()
                row = state["worker_relay"]
                require(row["target"] == self.expected
                        and row.get("release_data") == (digest(self.release_data) if self.release_data else None),
                        "terminal publication changed during readback")
                report = relay_publication.projection(state, self.expected, row)
                if frozen:
                    require(report["state"] == "linked", "protected terminal comment must be linked")
                elif reconcile or rollback_first:
                    from scripts.prod_agent.lightweight_release_forge import verify_release_source

                    if rollback_first:
                        runtime = row.get("rollback_runtime") or {}
                        require(row["phase"] == "rolled_back" and report["state"] in relay_publication.UNSENT
                                and runtime.get("sha") == self.runtime_base and runtime.get("route") == "blue",
                                "first rollback report requires the restored base and an unsent report")
                    verify_release_source(self.expected, profile_sha256=self.profile_sha256, frozen=True)
                else:
                    self.source()
                marker = self.directory / MARKER
                if operation == "report_status":
                    return {"phase": row["phase"], "target": self.expected, "publication": report}
                require(envelope["outcome"] == report["outcome"] and state["lock"] is None
                        and read_file(marker) == self.marker, "stale or unfenced report outcome")
                publications, attempt = state["publications"], self.expected["attempt"]
                if operation == "report_intent":
                    require(report["state"] == "ready", "report already prepared or sent")
                    time_field = "prepared_at" if fixed else "intent_at"
                    publications[attempt] = {
                        "generation": self.expected["generation"],
                        "payload_sha256": state["outcomes"][attempt]["payload_sha256"],
                        "binding_sha256": self.expected["source"],
                        "relay_outcome": report["outcome"], "relay_intent": secrets.token_hex(16),
                        "state": "prepared" if fixed else "uncertain", "comment_id": 0,
                        time_field: ds.now_epoch(),
                    }
                elif operation == "report_send":
                    require(report["state"] == "prepared" and envelope["intent"] == report["intent"],
                            "report send permission is absent or consumed")
                    publications[attempt].update(state="uncertain", intent_at=ds.now_epoch())
                else:
                    require((report["state"] == "uncertain" or fixed and not reconcile and report["state"] == "prepared")
                            and envelope["intent"] == report["intent"]
                            and positive(envelope["comment_id"])
                            and positive(envelope["author"])
                            and envelope["author"] == self.profile["report_actor_id"],
                            "report readback mismatch")
                    publications[attempt].update(
                        state="linked", comment_id=envelope["comment_id"], linked_at=ds.now_epoch())
                ds.save_state(self.directory, state)
                if operation == "report_link":
                    marker.unlink()
                    sync_dir(self.directory)
                report = relay_publication.projection(state, self.expected, row)
                return {"phase": row["phase"], "target": self.expected, "publication": report}

    def action(self, envelope):
        op = envelope["op"]
        with lock_file(self.directory, ds.ATTEMPT_LOCK_FILENAME) as owner:
            fd = owner.fileno()
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._bind_owner(fd)
            row, _ = self.owned(self.state())
            self.source()
            require(envelope.get("observation") == observation(row) and
                    envelope.get("observation") is not None, "stale observation receipt")
            require(self.runtime("green") == row["observed"], "green readback changed")
            if op == "arm":
                require(row["phase"] == "verified" and envelope["ci"] == row["ci"], "already armed or stale CI")
                require(not row.get("routing_block"), "rollback is blocked")
                self._set(phase="armed", intent=secrets.token_hex(16), armed_at=ds.now_epoch())
            elif op == "abort":
                require(row["phase"] == "verified" and unchanged_remote(self.expected, envelope["remote"]),
                        "rollback after write intent denied or remote changed")
                self.rollback("preflight", fd)
            elif op == "reject":
                require(row["phase"] == "armed" and envelope["intent"] == row["intent"]
                        and envelope["reason"] in {"local_no_post", "http_401"}
                        and unchanged_remote(self.expected, envelope["remote"]),
                        "definitive no-write proof missing")
                self.rollback("finalize-denied", fd, rejection={
                    "reason": envelope["reason"], "remote": envelope["remote"]})
            elif op == "settle":
                facts = envelope["remote"]
                require(row["phase"] == "armed" and envelope["intent"] == row["intent"]
                        and exact_remote(self.expected, facts), "remote settlement proof mismatch")
                self._set(phase="settlement_pending", remote=facts, settlement_read_at=ds.now_epoch())
            else:
                facts = envelope["remote"]
                require(row["phase"] == "settlement_pending" and envelope["intent"] == row["intent"]
                        and row["remote"] == facts and exact_remote(self.expected, facts),
                        "settlement readback mismatch")
                self.finish("settled", "complete", fd, remote=facts)
        return self.status()

    def dispatch(self, envelope, raw):
        require(target(envelope["target"]) == self.expected, "unapproved target")
        op = envelope["op"]
        if op not in {"status", "report_status"}:
            signers = checked_file(self.profile["worker_signers"], anchor=self.fixture)
            verify(envelope, signers, self.directory)
        if op == "start":
            return self.admit(envelope, raw)
        fields = {"status": set(), "arm": {"observation", "ci"},
                  "abort": {"observation", "remote"},
                  "reject": {"observation", "intent", "reason", "remote"},
                  "settle": {"observation", "intent", "remote"},
                  "confirm": {"observation", "intent", "remote"}, "report_status": set(),
                  "report_intent": {"outcome"}, "report_link": {"outcome", "intent", "comment_id", "author"}}
        require(op in fields and not raw and set(envelope) == {"op", "target"} | fields[op],
                "unsupported relay operation")
        if op == "status":
            return self.status()
        if op.startswith("report_"):
            return self.publication(envelope)
        return self.action(envelope)


def unchanged_remote(expected, row):
    return (isinstance(row, dict) and set(row) == {"pr_id", "pr_node", "head", "main", "merged"}
            and row["pr_id"] == expected["pr_id"] and row["pr_node"] == expected["pr_node"]
            and row["head"] == expected["head"] and row["main"] == expected["base"]
            and row["merged"] is False)


def observation(row):
    if row["phase"] not in {"verified", "armed", "settlement_pending", "settled"}:
        return None
    return digest({k: row[k] for k in ("target", "ci", "journal", "observation_seconds",
                                       "samples", "observed", "source_method", "fixture")})


def exact_remote(expected, row):
    return (isinstance(row, dict) and set(row) == {"pr_id", "pr_node", "head", "main", "merged_at"}
            and row["pr_id"] == expected["pr_id"] and row["pr_node"] == expected["pr_node"]
            and row["head"] == row["main"] == expected["head"] and isinstance(row["merged_at"], str)
            and len(row["merged_at"]) == 20 and row["merged_at"].endswith("Z"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("ssh", "stage"))
    parser.add_argument("--fd", type=int)
    parser.add_argument("--release-data-fd", type=int)
    parser.add_argument("--fixture-root")
    parser.add_argument("--fixture-profile", type=Path)
    args = parser.parse_args()
    require(bool(args.fixture_root) == bool(args.fixture_profile), "fixture profile boundary")
    require(args.release_data_fd is None or args.operation == "stage",
            "release data is accepted only by the private stage child")
    if args.operation == "ssh":
        require(os.environ.get("SSH_ORIGINAL_COMMAND") == COMMAND and args.fd is None
                and args.release_data_fd is None,
                "fixed SSH command required")
        signal.alarm(65)
        line = sys.stdin.buffer.readline(MAX_CONTROL + 1)
        require(0 < len(line) <= MAX_CONTROL and line.endswith(b"\n"), "control framing")
        envelope = strict_json_loads(line, max_bytes=MAX_CONTROL)
        size = envelope.get("bundle_size", 0)
        require(type(size) is int and 0 <= size <= MAX_BUNDLE, "content size")
        raw = sys.stdin.buffer.read(size + 1)
        require(len(raw) == size, "content framing")
        signal.alarm(0)
    release_data = None
    if args.release_data_fd is not None:
        require(args.fd is not None and args.fd != args.release_data_fd,
                "distinct private stage descriptors required")
        with os.fdopen(args.release_data_fd, "rb") as data_stream:
            release_data = Server._read_release_data_fd(data_stream.fileno())
    profile = args.fixture_profile or (LIGHTWEIGHT_STATE_PATH if release_data is not None else STATE_PATH)
    server = Server(profile, args.fixture_root, release_data=release_data)
    if args.operation == "stage":
        require(args.fd is not None and args.fd >= 3, "private staging process required")
        with os.fdopen(args.fd, "rb") as lock:
            # Never acquire an unrelated FD or run from a public SSH argument.
            expected = (server.directory / ds.ATTEMPT_LOCK_FILENAME).stat()
            held = os.fstat(lock.fileno())
            require((held.st_dev, held.st_ino) == (expected.st_dev, expected.st_ino), "attempt inode")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if release_data is not None:
                row, _ = server.owned(server.state())
                require(row["ci"] == release_data["ci"]
                        and row["target"] == release_data["target"],
                        "stage release data does not match admitted state")
            server.run_stages(lock.fileno())
    else:
        sys.stdout.buffer.write(canonical(server.dispatch(envelope, raw)) + b"\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print('{"error":"relay_denied_or_unconfirmed"}')
        raise SystemExit(1) from None
