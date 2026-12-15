"""Integrated fixed-entry contract with a local forge, authorizer and relay."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts.blue_green import deploy_state as ds
from scripts.prod_agent import lightweight_release_request as requests
from scripts.prod_agent.relay_protocol import digest
from tests import test_relay_integration
from tests.test_relay_integration import CANARY, REPO, ROOT, executable, read, unused_port, write

relay = test_relay_integration.relay

WORKFLOW_ID = 61
WORKFLOW_BLOB = "a" * 40
REQUEST_RUN = 78

RUN_ENGINE = """
import os, sys
sys.path.insert(0, sys.argv[1])
from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine, Server, LocalWorker, serve
from io import BytesIO
from scripts.prod_agent.relay_protocol import SYSTEM_ENV, canonical
from pathlib import Path
path, request_id, inject = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
os.environ.clear()
os.environ.update(SYSTEM_ENV, DAILYCHECK_GITHUB_LANE="ordinary", DAILYCHECK_HOSTING_PROVIDER="github")
if inject == "lost_start":
    admit = Server.admit_local
    def lost(self, *args, **kwargs):
        admit(self, *args, **kwargs)
        raise TimeoutError("lost start response after admission")
    Server.admit_local = lost
elif inject in {"lost_finalize", "drain_lost_finalize"}:
    def lost(self):
        raise TimeoutError("lost finalize response after transport")
    LocalWorker.reconcile = lost
elif inject == "lost_ack_before_admit":
    authorize = Server.admit_local
    def lost(self, *args, **kwargs):
        original = kwargs["authorize"]
        def crash():
            original()
            raise TimeoutError("lost process after durable start intent")
        return authorize(self, *args, authorize=crash)
    Server.admit_local = lost
engine = LightweightReleaseEngine(path, fixture_root=path.parent, stage_timeout=15)
if inject == "terminal_projection":
    from contextlib import closing
    with closing(engine._claims()) as connection:
        permit, run, _, _ = engine._prior_claim(connection, request_id)
    worker = LocalWorker(engine, permit, run, None)
    server = engine._server(worker, engine._load_local_record(worker, permit))
    fixture_status = server.status
    # Exercise the contract with a production-shaped terminal receipt. Real
    # fixture observation stays short and is never passed to Lucy.
    server.status = lambda: {**fixture_status(), "fixture": False, "observation_seconds": 600}
    print(canonical(engine._publish_terminal(worker, permit, server, server.status())).decode())
else:
    if inject == "drain_delivery":
        real_resume = engine._resume_lifecycle
        def production_shaped(worker, permit, server):
            result = real_resume(worker, permit, server)
            assert result["outcome"] == "fixture" and result["phase"] == "settled"
            fixture_status = server.status
            server.status = lambda: {**fixture_status(), "fixture": False, "observation_seconds": 600}
            return engine._publish_terminal(worker, permit, server, server.status())
        engine._resume_lifecycle = production_shaped
    if inject in {"evidence_readback", "evidence_expired"}:
        if inject == "evidence_expired":
            import time
            before = time.time()
            time.time = lambda: before + 600
            def forbidden_authority(*_args, **_kwargs):
                raise AssertionError("evidence consulted mutable issuance or approval authority")
            LocalWorker.client = forbidden_authority
            engine.current_approval = forbidden_authority
        real_server = engine._server
        def production_readback(worker, record):
            server = real_server(worker, record)
            fixture_status = server.status
            server.status = lambda: {**fixture_status(), "fixture": False, "observation_seconds": 600}
            return server
        engine._server = production_readback
    operation = "drain" if inject.startswith("drain") else (
        "evidence" if inject.startswith("evidence") else "run")
    serve([operation], BytesIO(b"" if operation == "drain" else canonical({"request_id": request_id})),
          sys.stdout.buffer, factory=lambda: engine)

"""


class FixedRelease:
    def __init__(self, relay, permit, profile, permit_file):
        self.relay = relay
        self.permit = permit
        self.profile = profile
        self.file = permit_file
        self.database = relay.state / "lightweight-release-claims.sqlite3"
        self.id = permit["target"]["attempt"]

    def process(self, inject=""):
        return subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", RUN_ENGINE, str(REPO), str(self.profile),
             self.id, inject], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "GH_TOKEN": CANARY + "ambient"},
        )

    def result(self, process, *, error=None):
        with process:
            stdout, stderr = process.communicate(timeout=50)
        assert CANARY.encode() not in stdout + stderr
        if error is not None:
            assert process.returncode != 0 and error.encode() in stderr, (stdout, stderr)
        else:
            assert process.returncode == 0, (stdout, stderr)
            return requests.strict_json_loads(stdout)

    def run(self, inject="", *, error=None):
        return self.result(self.process(inject), error=error)

    def claim(self):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(
                "SELECT request_run, start_intent_at, confirmed_failure "
                "FROM lightweight_release_claim WHERE attempt=?", (self.id,),
            ).fetchone()

    def approvals(self):
        log = self.relay.root / "approval-reads.log"
        return log.read_text().splitlines() if log.exists() else []

    def change_api(self, path, **values):
        table = read(self.relay.root / "api.json")
        table[path]["data"].update(values)
        write(self.relay.root / "api.json", table)


@pytest.fixture
def fixed_release(relay):
    root, expected = relay.root, relay.expected
    now = int(time.time())
    permit = {
        "version": 1, "ticket": "W2-000000-00000000", "approval": "A-" + "5" * 32,
        "target": expected, "runtime_base": expected["base"], "actor_id": 18, "ci_run": 40,
        "ci_attempt": 2, "approved_body_sha256": relay.config["approved_body_sha256"],
        "issued_at": now - 20, "expires_at": now + 300,
    }
    permits = root / "permits"
    permits.mkdir(mode=0o700)
    permit_file = permits / (expected["attempt"] + ".json")
    write(permit_file, permit)
    bridge = root / "approval-checker"
    bridge_pin = executable(bridge, f"""
import fcntl, json, os, sys, time
from pathlib import Path
root = Path({str(root)!r})
assert set(os.environ) <= {{'PATH', 'LANG', 'LC_CTYPE', '__CF_USER_TEXT_ENCODING'}}
assert all(not Path('/dev/fd', str(i)).exists() for i in range(3, 64))
query = json.load(sys.stdin)
assert set(query) == {{'version', 'nonce', 'attempt', 'ticket', 'approval', 'permit_sha256'}}
assert query['attempt'] == {expected["attempt"]!r} and query['ticket'] == {permit["ticket"]!r}
options = json.loads((root / 'control.json').read_text())
log = root / 'approval-reads.log'
with log.open('a') as stream:
    stream.write(query['nonce'] + '\\n')
reads = len(log.read_text().splitlines())
if reads == 2 and options.get('assert_shared_fence'):
    with (root / 'state' / '.attempt.lock').open('rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError("start recheck ran outside the shared deployment fence")
if options.get('unavailable_approval_read') == reads:
    sys.exit(1)
if options.get('stale_approval_read') == reads:
    query['nonce'] = '0' * 32
print(json.dumps(dict(query, checked_at=int(time.time()),
                      active=options.get('revoke_at', 99) > reads,
                      paused=options.get('pause_at', 99) <= reads)))
""")
    receiver = root / "result-receiver"
    receiver_pin = executable(receiver, f"""
import json, os, sys
from pathlib import Path
root = Path({str(root)!r})
assert set(os.environ) <= {{'PATH', 'LANG', 'LC_CTYPE', '__CF_USER_TEXT_ENCODING'}}
envelope = json.load(sys.stdin)
assert set(envelope) == {{'outcome', 'phase', 'target', 'receipt', 'publication', 'actual_main', 'result'}}
assert envelope['target'] == {expected!r} and envelope['phase'] == 'settled'
assert envelope['actual_main'] == {expected["head"]!r} and envelope['publication']['state'] == 'linked'
assert set(envelope['result']) == {{'candidate', 'run_id', 'outcome', 'evidence'}}
out = dict(envelope['result'], ticket_id={permit["ticket"]!r}, checkpoint_id="P-fixture")
receipt = root / "receiver-result.json"
duplicate = receipt.exists()
if duplicate:
    assert json.loads(receipt.read_text()) == out
else:
    receipt.write_text(json.dumps(out))
with (root / "receiver-calls.log").open("a") as log:
    log.write("duplicate\\n" if duplicate else "first\\n")
if not duplicate and json.loads((root / "control.json").read_text()).get("lose_result_ack"):
    sys.exit(1)
print(json.dumps(dict(out, duplicate=duplicate, made_due=not duplicate)))
""")
    table = read(root / "api.json")
    table[ROOT]["data"]["default_branch"] = "main"
    repository = table[ROOT]["data"]
    title = requests.TITLE + expected["attempt"]
    req_path = ROOT + f"/actions/runs/{REQUEST_RUN}"
    table.update({
        ROOT + f"/actions/workflows/{WORKFLOW_ID}/runs?page=1": {"data": {
            "total_count": 1, "workflow_runs": [{"id": REQUEST_RUN, "display_title": title}]}},
        req_path: {"data": {
            "id": REQUEST_RUN, "workflow_id": WORKFLOW_ID, "path": requests.WORKFLOW,
            "event": "workflow_dispatch", "head_branch": "main", "head_sha": expected["base"],
            "status": "completed", "conclusion": "success", "run_attempt": 1,
            "repository": repository, "head_repository": repository,
            "actor": {"id": 18}, "triggering_actor": {"id": 18}, "display_title": title,
            "created_at": datetime.fromtimestamp(now - 10, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}},
        ROOT + f"/contents/{requests.WORKFLOW}": {"data": {
            "type": "file", "path": requests.WORKFLOW, "sha": WORKFLOW_BLOB}},
        req_path + "/attempts/1/jobs?page=1": {"data": {"total_count": 1, "jobs": [{
            "id": 501, "name": "request", "run_id": REQUEST_RUN, "run_attempt": 1,
            "head_sha": expected["base"], "status": "completed", "conclusion": "success",
            "steps": [{"name": "Validate the release request ID", "status": "completed",
                       "conclusion": "success"}]}]}},
        ROOT + "/git/commits/" + expected["head"]: {"data": {
            "sha": expected["head"], "tree": {"sha": expected["tree"]}}},
    })
    write(root / "api.json", table)
    profile = root / "fixed-release.json"
    worker_ports = {key: relay.config[key] for key in (
        "worker_state", "worker_binding", "auth", "auth_sha256", "installation_id",
        "fixture_curl", "fixture_curl_sha256", "report_actor_id")}
    # Only the old SSH process has its own synthetic signing/transport material.
    vps = {key: value for key, value in relay.vps.items() if key not in {"target", "worker_signers"}}
    write(profile, {**vps, **worker_ports, "fixture_fetch_url": relay.config["fixture_git_url"],
                    "release_permit_directory": str(permits), "release_workflow_id": WORKFLOW_ID, "release_actor_id": 18,
                    "release_workflow_blob": WORKFLOW_BLOB, "release_approval_checker": str(bridge),
                    "release_approval_checker_sha256": bridge_pin,
                    "release_result_receiver": str(receiver),
                    "release_result_receiver_sha256": receiver_pin})
    return FixedRelease(relay, permit, profile, permit_file)


@pytest.mark.parametrize("inject", ["", "lost_start"])
def test_first_admission_and_duplicate_resume_use_the_real_contract(fixed_release, inject):
    release = fixed_release
    (release.relay.state / ds.FLOCK_FILENAME).touch(mode=0o600)
    release.relay.options(assert_shared_fence=True, assert_preflight_outside_state_lock=True)
    first = release.run(inject)
    assert (release.relay.root / "preflight-grants.log").read_text().splitlines() == ["scoped preflight"] * 2
    release.file.unlink()  # Revocation can remove the active permit completely.
    second = release.run()
    assert first == second
    assert first["outcome"] == "fixture" and first["phase"] == "settled"
    assert "result" not in first
    assert first["publication"] == {"state": "linked", "comment_id": 456}
    run, start, failed = release.claim()
    assert run == REQUEST_RUN and start and failed is None
    record = read(release.relay.worker / (release.id + ".json"))
    assert record["ci"] == digest(record["verified_facts"])
    assert record["release_data"]["permit_sha256"] == digest(release.permit)
    assert release.relay.journal() == ["up", "verify", "promote", "switch"]
    assert len(release.relay.posts()) == 1
    assert (release.relay.root / "report-posts.log").read_text().splitlines() == ["POST"]
    assert len(set(release.approvals())) == len(release.approvals()) == 4
    assert release.relay.legacy().returncode == 0


def test_claimed_without_intent_resumes_with_original_run_after_pause(fixed_release):
    release = fixed_release
    release.relay.options(pause_at=2)
    release.run(error="release approval or pause changed")
    assert release.claim() == (REQUEST_RUN, None, None) and not release.relay.journal()
    release.change_api(ROOT + f"/actions/workflows/{WORKFLOW_ID}/runs?page=1",
                       total_count=0, workflow_runs=[])
    release.relay.options()
    assert release.run()["phase"] == "settled"
    assert release.claim()[0] == REQUEST_RUN and len(release.relay.posts()) == 1


@pytest.mark.parametrize("option,error", [
    ("pause_at", "release approval or pause changed"),
    ("revoke_at", "release approval or pause changed"),
    ("stale_approval_read", "current approval readback is unconfirmed"),
    ("unavailable_approval_read", "returned non-zero exit status"),
])
def test_changed_or_unconfirmed_approval_at_start_denies(fixed_release, option, error):
    release = fixed_release
    release.relay.options(**{option: 2})
    release.run(error=error)
    assert release.claim() == (REQUEST_RUN, None, None)
    assert not release.relay.journal() and not release.relay.posts()
    assert read(release.relay.state / "state.json")["generation"] == 20


@pytest.mark.parametrize("paused_at", [3, 4])
def test_pause_after_start_rolls_back_without_merge(fixed_release, paused_at):
    release = fixed_release
    release.relay.options(pause_at=paused_at)
    result = release.run()
    assert result["phase"] == "rolled_back" and result["publication"]["state"] == "linked"
    assert release.relay.journal() == ["up", "verify", "promote", "switch", "rollback"]
    assert not release.relay.posts()
    assert read(release.relay.root / "route.json")["sha"] == release.permit["runtime_base"]


def test_start_intent_with_absent_relay_is_never_sent_again(fixed_release):
    release = fixed_release
    first = release.run("lost_ack_before_admit")
    assert first["outcome"] == "unknown" and first["phase"] == "absent"
    assert release.claim()[1] and release.run() == first
    assert not release.relay.posts() and not release.relay.journal()


def test_expired_absent_unstarted_claim_is_retired_under_the_real_fence(fixed_release):
    release = fixed_release
    expired = {**release.permit, "expires_at": int(time.time()) - 1}
    write(release.file, expired)
    with closing(sqlite3.connect(release.database)) as connection:
        assert requests.claim(connection, expired, run_id=REQUEST_RUN) == "start"
    release.database.chmod(0o600)
    result = release.run()
    assert result["outcome"] == "expired_unstarted" and result["phase"] == "absent"
    assert requests.strict_json_loads(release.claim()[2]) == {"mode": "expired_unstarted"}
    assert not release.approvals() and not release.relay.journal()


def test_concurrent_and_legacy_entries_share_the_deployment_fence(fixed_release):
    release = fixed_release
    hold = release.relay.root / "hold"
    hold.touch()
    with release.process() as running:
        try:
            deadline = time.monotonic() + 15
            while not release.relay.journal() and running.poll() is None and time.monotonic() < deadline:
                time.sleep(.05)
            assert release.relay.journal() == ["up"]
            assert release.relay.legacy().returncode == 10
            release.run(error="Resource temporarily unavailable")
        finally:
            hold.unlink()
        assert release.result(running)["phase"] == "settled"


def test_existing_write_intent_reconciles_without_second_post(fixed_release):
    release = fixed_release
    release.relay.options(merge_mode="lost")
    release.run("lost_finalize", error="lost finalize response after transport")
    assert len(release.relay.posts()) == 1
    release.file.unlink()
    assert release.run()["phase"] == "settled"
    assert len(release.relay.posts()) == 1


def test_uncertain_comment_never_reposts(fixed_release):
    release = fixed_release
    release.relay.options(report_mode="unknown")
    for _ in range(2):
        row = release.run()
        assert row["phase"] == "settled" and row["publication"]["state"] == "uncertain"
        assert "result" not in row
    assert release.relay.legacy().returncode == 10
    assert len(release.relay.posts()) == 1
    assert (release.relay.root / "report-posts.log").read_text().splitlines() == ["POST"]


def test_failed_request_workflow_never_admits(fixed_release):
    release = fixed_release
    release.change_api(ROOT + f"/actions/runs/{REQUEST_RUN}", conclusion="failure")
    release.run(error="release workflow run does not match permit")
    assert not release.relay.journal() and not release.relay.posts()
    assert read(release.relay.state / "state.json")["generation"] == 20


def test_observation_failure_rolls_back_without_touching_fixture_inventory(fixed_release):
    release = fixed_release
    profile = read(release.profile)
    profile["fixture_observation_port"] = unused_port()
    write(release.profile, profile)
    database = release.relay.root / "inventory.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE stock (quantity INTEGER NOT NULL)")
        connection.execute("INSERT INTO stock VALUES (71)")
    before = hashlib.sha256(database.read_bytes()).digest()
    row = release.run()
    assert row["phase"] == "rolled_back" and row["failed_stage"] == "observe"
    assert row["publication"]["state"] == "linked" and len(release.relay.posts()) == 0
    assert hashlib.sha256(database.read_bytes()).digest() == before
    assert ds.load_state(release.relay.state)["deployed"]["sha"] == release.permit["runtime_base"]


def test_failed_live_ci_never_admits(fixed_release):
    release = fixed_release
    path = ROOT + "/commits/" + release.permit["target"]["head"] + "/check-runs?page=1"
    table = read(release.relay.root / "api.json")
    checks = table[path]["data"]["check_runs"]
    release.change_api(path, check_runs=[{**checks[0], "conclusion": "failure"}, checks[1]])
    release.run(error="github_")
    assert not release.relay.journal() and not release.relay.posts()
    assert read(release.relay.state / "state.json")["generation"] == 20


def test_wrong_live_baseline_never_records_start_intent(fixed_release):
    release = fixed_release
    write(release.relay.root / "route.json", {"route": "blue", "sha": "a" * 40})
    release.run(error="runtime route/version unproven")
    assert release.claim() == (REQUEST_RUN, None, None)
    assert not release.relay.journal() and not release.relay.posts()


def test_terminal_projection_uses_linked_comment_and_rejects_tampering(fixed_release):
    release = fixed_release
    assert release.run()["phase"] == "settled"
    result = release.run("terminal_projection")["result"]
    assert result["outcome"] == "success" and result["run_id"] == "dailycheck-release:" + release.id
    assert result["candidate"] == release.permit["target"]["head"]
    comments = release.relay.root / "comments.json"
    (comment,) = read(comments)
    write(comments, [{**comment, "body": comment["body"] + "\nchanged"}])
    release.run("terminal_projection", error="release report facts changed")
    assert (release.relay.root / "report-posts.log").read_text().splitlines() == ["POST"]


def test_fixed_entry_rejects_caller_supplied_fields(fixed_release):
    release = fixed_release
    entry = ("import runpy,sys; sys.path.insert(0, sys.argv[1]); "
             "runpy.run_module('scripts.prod_agent.lightweight_release_engine', run_name='__main__')")
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", entry, str(REPO)],
                          input=requests.canonical({"request_id": release.id, "command": "start"}),
                          capture_output=True, timeout=10)
    assert proc.returncode == 1 and b"release_unconfirmed" in proc.stdout
    assert not release.database.exists() and not release.approvals()


def test_fixed_driver_discovers_trigger_without_request_id_and_recovers(fixed_release):
    release = fixed_release
    path = ROOT + f"/actions/workflows/{WORKFLOW_ID}/runs?page=1"
    hint = read(release.relay.root / "api.json")[path]["data"]
    release.change_api(path, total_count=0, workflow_runs=[])
    assert release.run("drain") == {"outcome": "idle", "phase": "no_eligible_request"}
    assert not release.relay.journal()
    release.change_api(path, **hint)
    release.relay.options(merge_mode="lost")
    release.run("drain_lost_finalize", error="lost finalize response after transport")
    release.file.unlink()
    release.change_api(path, total_count=0, workflow_runs=[])
    assert release.run("drain")["phase"] == "settled"
    assert release.claim()[0] == REQUEST_RUN and len(release.relay.posts()) == 1
    assert not list(release.relay.state.rglob("*.bundle"))
    assert [p.name for p in release.relay.state.glob("relay-*/direct.git")] == ["direct.git"]


def test_fixed_driver_reuses_terminal_notice_after_lucy_ack_is_lost(fixed_release):
    release = fixed_release
    release.relay.options(lose_result_ack=True)
    release.run("drain_delivery", error="returned non-zero exit status")
    notice = read(release.relay.state / f"release-delivery-{release.id}.notice.json")
    assert notice["result"]["run_id"] == "dailycheck-release:" + release.id
    # Recovery uses the durable output, so it need not re-run terminal relay or
    # use the active permit directory, even if the result record response was lost.
    release.file.unlink()
    delivered = release.run("drain")
    assert delivered["notice"] == notice
    assert delivered["lucy"]["duplicate"] is True
    assert delivered["outcome"] == "delivered"
    assert release.run("drain") == {"outcome": "idle", "phase": "no_eligible_request"}
    assert (release.relay.root / "receiver-calls.log").read_text().splitlines() == ["first", "duplicate"]
    assert len(release.relay.posts()) == 1
    assert (release.relay.root / "report-posts.log").read_text().splitlines() == ["POST"]
    assert not list(release.relay.state.rglob("*.bundle"))


def test_driver_cannot_start_with_an_unprotected_result_port(fixed_release):
    release = fixed_release
    profile = read(release.profile)
    profile["release_result_receiver_sha256"] = "0" * 64
    write(release.profile, profile)
    release.run("drain", error="installed file pin changed")
    assert not release.relay.journal() and not release.relay.posts()


def test_fixed_evidence_uses_claim_and_sanitized_live_report(fixed_release):
    release = fixed_release
    release.run("evidence", error="No such file")
    assert not release.database.exists()
    assert release.run()["phase"] == "settled"
    release.run("evidence", error="protected terminal required")
    evidence = release.run("evidence_readback")
    assert evidence["start"] == {"permit_sha256": digest(release.permit), "request_run": REQUEST_RUN,
                                 "start_intent_at": release.claim()[1]}
    assert evidence["relay"]["target"] == release.permit["target"]
    assert evidence["relay"]["publication"] == {"comment_id": 456, "state": "linked"}
    assert evidence["report"]["publication"]["facts"]["receipt"] == evidence["relay"]["receipt"]
    assert "intent" not in evidence["relay"] and "intent" not in evidence["report"]["publication"]
    head = release.permit["target"]["head"]
    assert evidence["runtime"]["web_sha"] == evidence["runtime"]["mcp_sha"] == head
    assert evidence["runtime"]["identity"] == evidence["relay"]["observed"]["identity"]
    assert evidence["runtime"]["healthy"] is True



def test_expired_evidence_uses_frozen_terminal_without_new_grant_or_write(fixed_release):
    release = fixed_release
    assert release.run()["phase"] == "settled"
    evidence = release.run("evidence_readback")
    release.file.unlink()
    profile = read(release.profile)
    Path(profile["auth"]).unlink()
    Path(profile["worker_binding"], "bindings.json").unlink()
    Path(profile["state"], "bindings.json").unlink()
    state = release.relay.state / "state.json"
    record = Path(profile["worker_state"], release.id + ".json")
    snapshots = {path: path.read_bytes() for path in (state, record, release.database)}
    assert release.run("evidence_expired") == evidence
    assert release.run("evidence_expired") == evidence
    assert all(path.read_bytes() == before for path, before in snapshots.items())
    assert len(release.relay.posts()) == 1
    assert (release.relay.root / "report-posts.log").read_text().splitlines() == ["POST"]


def test_evidence_never_replays_an_unsettled_github_write(fixed_release):
    release = fixed_release
    release.relay.options(merge_mode="lost")
    release.run("lost_finalize", error="lost finalize response after transport")
    profile = read(release.profile)
    release.file.unlink()
    Path(profile["auth"]).unlink()
    state = release.relay.state / "state.json"
    record = Path(profile["worker_state"], release.id + ".json")
    assert read(state)["worker_relay"]["phase"] == "armed"
    assert read(record)["post_at"] > 0
    snapshots = {path: path.read_bytes() for path in (state, record, release.database)}
    release.run("evidence_expired", error="protected terminal required")
    assert all(path.read_bytes() == before for path, before in snapshots.items())
    assert len(release.relay.posts()) == 1
    assert not (release.relay.root / "report-posts.log").exists()
