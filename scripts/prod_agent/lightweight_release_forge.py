"""VPS-local GitHub App grants for the fixed DailyCheck release worker."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
import sys
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from scripts.blue_green import deploy_state as ds
from scripts.hosting import strict_json_loads
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent import relay_publication
from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine
from scripts.prod_agent.lightweight_release_forge_source import (
    FormalSource,
    protected_blob,
    register_reader,
)
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import (
    LIGHTWEIGHT_STATE_PATH,
    canonical,
    digest,
    hex_id,
    positive,
    require,
    target,
)
from scripts.prod_agent.relay_vps import MARKER, MINIMUM, STAGES, TERMINAL, Server

PROFILE = LIGHTWEIGHT_STATE_PATH.with_name("lightweight-release-forge.json")
SOURCE_PROGRAM = LIGHTWEIGHT_STATE_PATH.with_name("lightweight-release-forge-source")
SOURCE_LAUNCHER = "deploy/scripts/lightweight-release-forge-source"
ENGINE_LOCK = ".lightweight-release-engine.lock"
READ = {"actions": "read", "administration": "read", "checks": "read", "contents": "read", "pull_requests": "read"}
NARROW = {"contents": "read", "pull_requests": "read"}
PERMISSIONS = {
    "preflight": READ, "merge-read": READ, "finalize": {**READ, "contents": "write"},
    "abort-read": NARROW, "reject-read": NARROW, "reconcile": NARROW,
}
STATES = {
    "merge-read": {"verified"}, "finalize": {"verified"}, "abort-read": {"verified"},
    "reject-read": {"armed"}, "reconcile": {"armed", "settlement_pending", *TERMINAL},
    "report": {"settled", "rolled_back"},
}
TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def exact(value, keys, reason):
    require(isinstance(value, dict) and set(value) == keys, reason)
    return value


def pinned(value):
    exact(value, {"path", "sha256"}, "forge pin fields differ")
    require(isinstance(value["path"], str) and Path(value["path"]).is_absolute()
            and hex_id(value["sha256"], 64), "invalid forge path or pin")
    return value


def permissions_for(phase, config):
    require(isinstance(phase, str), "invalid release auth phase")
    if phase == "report":
        permission = config["report_permission"]
        require(permission == "issues", "report installation permission has not been verified")
        return {**NARROW, permission: "write"}
    require(phase in PERMISSIONS, "unsupported release auth phase")
    return PERMISSIONS[phase]


def app_grant(phase, candidate, config, shim, clock, recheck):
    """Use the existing local SHIM. The only POST issues one installation grant."""
    permission = permissions_for(phase, config)
    bearer = shim.jwt()
    require(isinstance(bearer, str) and TOKEN.fullmatch(bearer), "existing App JWT unavailable")
    installation = config["installation_id"]
    route = f"/app/installations/{installation}"
    app = shim.request("GET", "/app", bearer)
    install = shim.request("GET", route, bearer)
    require(positive(app.get("id")) and app["id"] == config["app_id"] and app.get("slug") == config["app_slug"]
            and positive(install.get("id")) and install["id"] == installation
            and positive(install.get("app_id")) and install["app_id"] == config["app_id"]
            and (install.get("account") or {}).get("login") == config["installation_account"]
            and "suspended_at" in install and install["suspended_at"] is None,
            "GitHub App installation identity differs")
    installed_permissions = install.get("permissions")
    require(isinstance(installed_permissions, dict)
            and all(installed_permissions.get(key) == access
                    or access == "read" and installed_permissions.get(key) == "write"
                    for key, access in permission.items()), "GitHub installation lacks an original phase permission")
    recheck()
    issued = shim.request("POST", route + "/access_tokens", bearer,
                          {"repository_ids": [release.REPOSITORY_ID], "permissions": permission})
    repos = issued.get("repositories")
    require(isinstance(repos, list) and len(repos) == 1 and isinstance(repos[0], dict)
            and positive(repos[0].get("id")) and repos[0]["id"] == release.REPOSITORY_ID
            and repos[0].get("full_name", release.REPO) == release.REPO
            and issued.get("permissions") == {**permission, "metadata": "read"}
            and isinstance(issued.get("token"), str) and TOKEN.fullmatch(issued["token"]),
            "returned installation grant exceeds phase or repository")
    stamp = datetime.fromisoformat(issued["expires_at"].replace("Z", "+00:00"))
    require(stamp.tzinfo is not None, "installation expiry lacks timezone")
    expiry = int(stamp.timestamp())
    require(30 < expiry - clock() <= 3700, "installation grant expiry differs")
    return {"phase": phase, "target": candidate, "repo_id": release.REPOSITORY_ID,
            "installation_id": installation, "expires": expiry, "token": issued["token"]}


def load_shim(spec, *, anchor=None):
    path = spec["path"]
    raw = protected_blob(path, 1024 * 1024, mode=0o600, sha256=spec["sha256"], anchor=anchor)
    namespace = {"__file__": path, "__name__": "_installed_dailycheck_forge_shim"}
    exec(compile(raw, path, "exec"), namespace)
    require(callable(namespace.get("jwt")) and callable(namespace.get("request")), "existing SHIM API differs")
    return SimpleNamespace(jwt=namespace["jwt"], request=namespace["request"])


@contextmanager
def protected_lock(directory, name, anchor=None):
    path = protected_path(directory / name, os.geteuid(), anchor=anchor)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(lock.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                and not info.st_mode & 0o022 and os.path.samestat(info, path.lstat()), "release lock inode differs")
        yield lock


def held(directory, name, anchor=None):
    with protected_lock(directory, name, anchor) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        raise ValueError("required release writer lock is not held")


def check_predecessor(state, permit, marker_exists):
    candidate = permit["target"]
    deployed, prior = state.get("deployed"), state.get("worker_relay")
    attempt = candidate["attempt"]
    require(candidate["generation"] == state.get("generation", -1) + 1
            and isinstance(deployed, dict) and deployed.get("sha") == permit["runtime_base"]
            and positive(deployed.get("generation")) and deployed["generation"] <= state["generation"]
            and state.get("lock") is None and state.get("native_queue") is None and not marker_exists
            and all(attempt not in state.get(key, {}) for key in ("worker_relay_history", "outcomes", "publications")),
            "preflight predecessor or generation is not settled")
    require(isinstance(prior, dict) and prior.get("phase") in TERMINAL, "durable previous relay is missing")
    old = target(prior["target"])
    old_attempt, outcome_id = old["attempt"], deployed.get("outcome_id")
    require(old_attempt != attempt and old["generation"] == state["generation"]
            and isinstance(outcome_id, str) and ds.ATTEMPT_ID.fullmatch(outcome_id),
            "previous relay identity differs")
    outcome = state["outcomes"].get(outcome_id) or {}
    publication = state["publications"].get(outcome_id) or {}
    require(outcome.get("attempt_id") == outcome_id and outcome.get("result") == "success"
            and outcome.get("generation") == deployed["generation"] and outcome.get("sha") == deployed["sha"]
            and outcome.get("pr") == deployed.get("pr") and publication.get("state") == "linked"
            and publication.get("generation") == outcome["generation"] and positive(publication.get("comment_id")),
            "deployed predecessor lacks its linked successful outcome")
    if prior["phase"] == "settled":
        require(old_attempt == outcome_id and old["head"] == deployed["sha"]
                and old["pr"] == deployed["pr"] and prior["receipt"] == outcome.get("public_receipt")
                and state.get("last_attempt") is None, "last relay differs from the deployed predecessor")
    else:
        last = state.get("last_attempt") or {}
        previous_result = state["outcomes"].get(old_attempt) or {}
        require(last.get("outcome_id") == old_attempt and last.get("sha") == old["head"]
                and last.get("pr") == old["pr"] and last.get("generation") == old["generation"]
                and previous_result.get("public_receipt") == prior.get("receipt")
                and previous_result.get("result") == "failed", "previous failed relay is unresolved")
        if prior["phase"] == "rolled_back":
            require(relay_publication.projection(state, old, prior)["state"] == "linked",
                    "previous rollback report is unlinked")
        else:
            require(prior.get("failed_stage") == "candidate" and prior.get("journal") == [],
                    "previous rejection did not positively stop at candidate preflight")


def phase_state(site, phase, permit, state, claim):
    candidate = permit["target"]
    require(state.get("native_queue") is None, "native release is active")
    if phase == "preflight":
        require(claim is None or claim[0] == permit and claim[2] is None and claim[3] is None,
                "preflight requires the same unstarted claim")
        check_predecessor(state, permit, site.marker_present())
        require(not os.path.lexists(site.engine.state_dir / ("relay-" + candidate["attempt"])),
                "release work directory already exists")
        return

    require(claim is not None and claim[0] == permit and positive(claim[1]) and positive(claim[2])
            and permit["issued_at"] <= claim[2] < permit["expires_at"],
            "durable local start is not bound to the permit")
    row = state.get("worker_relay") or {}
    require(row.get("target") == candidate and state.get("generation") == candidate["generation"]
            and row.get("phase") in STATES[phase] and row.get("fixture") is False,
            "release phase or target does not permit this grant")
    record, server = site.server_for(permit)
    stage = row["phase"]
    require(row.get("release_data") == digest(record["release_data"]) and row.get("ci") == record["ci"],
            "release state differs from durable admission")
    if stage in {"verified", "armed", "settlement_pending", "settled"}:
        evidence = row.get("observed") or {}
        require(evidence.get("sha") == candidate["head"] and evidence.get("route") == "green"
                and hex_id(evidence.get("identity"), 64) and positive(row.get("observation_seconds"))
                and row["observation_seconds"] >= MINIMUM and positive(row.get("samples")) and row["samples"] >= 2
                and [entry["stage"] for entry in row["journal"]] == [*STAGES, "observe"]
                and all(positive(entry.get("started_at")) and positive(entry.get("completed_at"))
                        and entry["completed_at"] >= entry["started_at"] for entry in row["journal"]),
                "validated green observation is unavailable")
    if phase == "finalize":
        require(server.runtime("green") == row["observed"], "live green identity changed before grant")
    if phase == "report":
        color = "green" if stage == "settled" else "blue"
        evidence_key = "observed" if color == "green" else "rollback_runtime"
        require(server.runtime(color) == row[evidence_key], "live terminal identity changed before report grant")
        if stage == "rolled_back":
            require(row[evidence_key]["route"] == "blue" and row[evidence_key]["sha"] == permit["runtime_base"],
                    "live rollback report does not prove the original blue base")
    if stage not in TERMINAL:
        server.owned(state)
        if stage == "verified":
            require(not row.get("intent") and not row.get("routing_block"), "verified phase has an unresolved intent")
            if phase == "finalize":
                require(not {"pre_arm_at", "post_at"} & record.keys(), "prior finalization intent exists")
        else:
            require(hex_id(row.get("intent"), 32), "release write intent is unavailable")
        return

    require(state.get("lock") is None and (state.get("outcomes", {}).get(candidate["attempt"]) or {}).get(
            "public_receipt") == row.get("receipt") and isinstance(row.get("receipt"), str),
            "durable terminal receipt differs")
    if stage == "settled":
        deployed = state.get("deployed") or {}
        require(deployed.get("sha") == candidate["head"] and deployed.get("pr") == candidate["pr"]
                and deployed.get("generation") == candidate["generation"]
                and deployed.get("outcome_id") == candidate["attempt"] and state.get("last_attempt") is None,
                "settled deployment differs")
    else:
        failed = state.get("last_attempt") or {}
        require(failed.get("outcome_id") == candidate["attempt"] and failed.get("sha") == candidate["head"]
                and (state.get("deployed") or {}).get("sha") == permit["runtime_base"],
                "failed release does not prove the original serving base")
    if stage == "rejected" or relay_publication.projection(state, candidate, row)["state"] == "linked":
        require(not site.marker_present(), "terminal release fence has not cleared")
    else:
        require(site.read_marker() == server.marker, "unlinked release has lost its fence")


class Site:
    """Protected local view shared by the grant and formal source adapters."""

    def __init__(self, engine, formal_source, verify_config, *, clock=time.time):
        self.engine, self.formal_source, self.verify_config, self.clock = engine, formal_source, verify_config, clock
        self.state_dir = engine.state_dir
        self.worker_dir = protected_path(Path(engine.profile["worker_state"]), os.geteuid(),
                                         anchor=engine.fixture, private=True)

    def marker_present(self):
        return os.path.lexists(self.state_dir / MARKER)

    def read_marker(self):
        return strict_json_loads(protected_blob(self.state_dir / MARKER, 1024, anchor=self.engine.fixture))

    def server_for(self, permit):
        attempt = permit["target"]["attempt"]
        record = SimpleNamespace(record=lambda: strict_json_loads(protected_blob(
            self.worker_dir / f"{attempt}.json", 65536, anchor=self.engine.fixture)))
        data = self.engine._load_local_record(record, permit)
        server = Server(self.engine.profile_path, self.engine.fixture, release_data=data["release_data"], local=True)
        return data, server

    def check(self, phase, candidate):
        self.verify_config()
        held(self.state_dir, ENGINE_LOCK, self.engine.fixture)
        if phase in {"merge-read", "finalize", "abort-read", "reject-read", "report"}:
            for lock in (".guard.lock", ".worker.lock"):
                held(self.worker_dir, lock, self.engine.fixture)
        with protected_lock(self.state_dir, ds.FLOCK_FILENAME, self.engine.fixture) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            state = ds.load_state(self.state_dir, strict=True)
            if phase == "preflight":
                require(not ds.native_blocked(self.state_dir, state), "native writer fence is blocked")
            try:
                connection = self.engine._claims(read_only=True)
            except FileNotFoundError:
                claim = None
            else:
                with closing(connection):
                    claim = self.engine._prior_claim(connection, candidate["attempt"])
            row = state.get("worker_relay") or {}
            rollback_first = phase == "report" and row.get("phase") == "rolled_back"
            if rollback_first:
                require(claim is not None, "original rollback claim is missing")
                permit = claim[0]
            else:
                permit = self.engine._read_permit(candidate["attempt"])
                require(permit["issued_at"] <= self.clock() < permit["expires_at"], "release permit is inactive or changed")
            require(canonical(permit["target"]) == canonical(candidate), "release permit target changed")
            phase_state(self, phase, permit, state, claim)
            if phase == "report":
                require(relay_publication.projection(state, candidate, row)["state"]
                        in relay_publication.UNSENT, "existing report send requires readback only")
            marker = self.read_marker() if self.marker_present() else None
        if rollback_first:
            from scripts.prod_agent.lightweight_release_bridge import PublicGitHubRead
            from scripts.prod_agent.lightweight_release_engine import LocalWorker

            binding = self.formal_source.verify_candidate(candidate)
            LocalWorker(self.engine, permit, claim[1], None).remote(PublicGitHubRead(), merged=False)
            require(self.engine.terminal_closeout(permit), "original rollback result wait inactive or paused")
        else:
            binding = self.formal_source.verify(candidate)
            require(self.engine.current_approval(permit), "current release approval is inactive")
            require(self.engine._read_permit(candidate["attempt"]) == permit, "release permit changed during phase check")
        self.verify_config()
        claim_fact = None
        if claim is not None:
            claim_fact = [*claim[:3], strict_json_loads(claim[3]) if claim[3] is not None else None]
        return digest({"permit": permit, "binding": binding["source_sha256"], "state": state, "marker": marker,
                       "claim": claim_fact})


def issue(value, config, site, shim_reader, *, clock=time.time):
    exact(value, {"phase", "target"}, "fixed worker grant request fields differ")
    phase, candidate = value["phase"], target(value["target"])
    permissions_for(phase, config)
    before = site.check(phase, candidate)
    def recheck():
        require(site.check(phase, candidate) == before, "release authority changed during grant")

    grant = app_grant(phase, candidate, config, shim_reader(), clock, recheck)
    recheck()
    require(grant["expires"] - clock() > 30, "release grant expired before delivery")
    return grant


def installed_config(path):
    raw = protected_blob(path, 8192, mode=0o600)
    config = strict_json_loads(raw)
    exact(config, {"version", "engine_profile", "shim", "app_id", "app_slug", "installation_id",
                   "installation_account", "report_permission", "source_binding_directory"},
          "invalid installed forge profile")
    require(type(config["version"]) is int and config["version"] == 1
            and positive(config["app_id"]) and positive(config["installation_id"])
            and all(isinstance(config[key], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}", config[key])
                    for key in ("app_slug", "installation_account"))
            and config["report_permission"] in (None, "issues"), "invalid installed App identity")
    for key in ("engine_profile", "shim"):
        pinned(config[key])
    require(Path(config["engine_profile"]["path"]) == LIGHTWEIGHT_STATE_PATH,
            "forge and fixed release use different profile paths")
    registered = Path(config["source_binding_directory"])
    require(registered.is_absolute(), "formal issue registration path must be absolute")

    def verify_config():
        require(protected_blob(path, 8192, mode=0o600) == raw, "forge profile changed")
        return protected_blob(config["engine_profile"]["path"], 1024 * 1024,
                              sha256=config["engine_profile"]["sha256"])

    return config, verify_config


def source_from(config, engine_profile):
    registered = Path(config["source_binding_directory"])
    legacy = [engine_profile["state"]]
    if engine_profile.get("worker_binding"):
        legacy.append(engine_profile["worker_binding"])
    return FormalSource(engine_profile["release_permit_directory"], register_reader(registered),
                        [path for path in legacy if Path(path) != registered])


def installed(path=PROFILE):
    config, verify_config = installed_config(path)
    verify_config()
    engine = LightweightReleaseEngine(config["engine_profile"]["path"])
    require(engine.profile_sha256 == config["engine_profile"]["sha256"]
            and engine.profile.get("installation_id") == config["installation_id"], "engine and forge pins differ")
    return config, Site(engine, source_from(config, engine.profile), verify_config)


def installed_source():
    config, verify_config = installed_config(PROFILE)
    return source_from(config, strict_json_loads(verify_config())), verify_config


def verify_release_source(expected, *, profile_sha256=None, frozen=False):
    """Shared drop-in source hook for the fixed LocalWorker and VPS Server."""
    source, verify_config = installed_source()
    answer = source.verify_candidate(expected) if frozen else source.verify(expected)
    current_profile = verify_config()
    require(profile_sha256 is None or hashlib.sha256(current_profile).hexdigest() == profile_sha256,
            "formal source and fixed worker profiles differ")
    return answer


def serve_source(mode, stdin, stdout):
    require(sys.platform == "linux" and os.geteuid() == 0 and sys.flags.isolated, "installed source authority required")
    os.umask(0o077)
    query = strict_json_loads(stdin.read(8193), max_bytes=8192)
    source, verify_config = installed_source()
    answer = source(mode, query)
    verify_config()
    stdout.write(canonical(answer) + b"\n")


def main():
    require(sys.platform == "linux" and os.geteuid() == 0 and sys.flags.isolated, "installed local VPS root required")
    os.umask(0o077)
    require(len(sys.argv) == 1, "fixed grant accepts no arguments")
    # The conventional Worker client captures this private stdout pipe locally.
    require(stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode), "local Worker pipe required")
    value = strict_json_loads(sys.stdin.buffer.read(8193), max_bytes=8192)
    config, site = installed()
    grant = issue(value, config, site, lambda: load_shim(config["shim"]))
    sys.stdout.buffer.write(canonical(grant) + b"\n")
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2 and sys.argv[1] in ("candidate-binding", "permit-binding"):
            serve_source(sys.argv[1], sys.stdin.buffer, sys.stdout.buffer)
        else:
            main()
    except Exception:
        # Exception text, subprocess output and App credentials remain private.
        sys.stderr.write("fixed release grant denied or unconfirmed\n")
        raise SystemExit(1) from None
