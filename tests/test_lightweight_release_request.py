import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy

import pytest

from scripts.hosting import HostingError
from scripts.prod_agent import lightweight_release_request as requests


@pytest.fixture
def release():
    candidate = {
        "attempt": "1" * 32, "pr": 42, "pr_id": 712, "pr_node": "P_712",
        "base": "b" * 40, "head": "c" * 40, "tree": "d" * 40, "generation": 6,
        "ref": "refs/heads/fix/synthetic-release-request", "source": "e" * 64,
    }
    permit = {
        "version": 1, "ticket": "W2-000000-00000000", "approval": "A-" + "f" * 32,
        "target": candidate, "actor_id": 18, "ci_run": 12, "ci_attempt": 2,
        "approved_body_sha256": "3" * 64, "runtime_base": "5" * 40,
        "issued_at": 1797256800, "expires_at": 1797260400,
    }
    repo = {"id": requests.REPOSITORY_ID, "full_name": requests.REPO, "default_branch": "main"}
    run = {
        "id": 42, "workflow_id": 61, "path": requests.WORKFLOW, "event": "workflow_dispatch",
        "head_branch": "main", "head_sha": candidate["base"], "status": "completed",
        "conclusion": "success", "run_attempt": 1, "repository": repo, "head_repository": repo,
        "actor": {"id": 18}, "triggering_actor": {"id": 18},
        "display_title": requests.TITLE + candidate["attempt"], "created_at": "2026-12-14T14:05:00Z",
    }
    return permit, repo, run


class Forge:
    def __init__(self, repo, run, candidate):
        self.repo = repo
        self.run = run
        self.blob = "a" * 40
        self.candidate = candidate

    def verify_repository(self):
        return self.repo

    def pages(self, path, *, key):
        assert path.endswith("/actions/runs/42/attempts/1/jobs") and key == "jobs"
        return [{
            "name": "request", "head_sha": self.candidate["base"], "run_id": 42,
            "run_attempt": 1, "status": "completed", "conclusion": "success",
            "steps": [{"name": "Validate the release request ID",
                       "status": "completed", "conclusion": self.run.get("step", "success")}],
        }]

    def get(self, path):
        if path.endswith("/actions/runs/42"):
            return self.run
        if "/contents/" in path:
            return {"type": "file", "path": requests.WORKFLOW, "sha": self.blob}
        if path.endswith("/git/commits/" + self.candidate["head"]):
            return {"sha": self.candidate["head"], "tree": {"sha": self.candidate["tree"]}}
        raise AssertionError(path)


def admit(connection, release, monkeypatch, *, ci_attempt=2, workflow_blob="a" * 40, body="3" * 64):
    permit, repo, run = release
    candidate = permit["target"]
    def exact_ci(_, pr, head, base):
        assert (pr, head, base) == (candidate["pr"], candidate["head"], candidate["base"])
        return {"pr_id": 712, "pr_node": "P_712", "head_ref": candidate["ref"],
                "ci": {"run_id": 12, "run_attempt": ci_attempt}, "body_sha256": body}
    monkeypatch.setattr(requests, "_github_preconditions", exact_ci)
    return requests.admit(Forge(repo, run, candidate), connection, permit,
                          run_id=42, workflow_id=61, actor_id=18, workflow_blob=workflow_blob,
                          now=1797257400)[0]


def test_exact_request_claims_once_and_replay_resumes(release, monkeypatch, tmp_path):
    db = tmp_path / "claims.db"
    with closing(sqlite3.connect(db)) as connection:
        assert admit(connection, release, monkeypatch) == "start"
    with closing(sqlite3.connect(db)) as connection:
        assert requests.admit(None, connection, release[0], run_id=43, workflow_id=61, actor_id=18,
                              workflow_blob="a" * 40, now=1797260400) == (
                                  "resume", {"request_run": 42, "start_intent_at": None})
        permit = release[0]
        forge = Forge(release[1], release[2], permit["target"])
        verdict = {"version": 1, "nonce": "8" * 32, "attempt": permit["target"]["attempt"],
                   "ticket": permit["ticket"], "approval": permit["approval"], "permit_sha256": requests.digest(permit),
                   "active": True, "paused": False, "checked_at": 1797257400}
        with pytest.raises(ValueError, match="expired"):
            requests.authorize_start(forge, connection, release[0], workflow_id=61, actor_id=18,
                                     workflow_blob="a" * 40, recheck_approval=lambda _: verdict,
                                     clock=iter([1797257400, 1797260400]).__next__)
        with pytest.raises(ValueError, match="pause"):
            requests.authorize_start(forge, connection, release[0], workflow_id=61, actor_id=18,
                                     workflow_blob="a" * 40, recheck_approval=lambda _: False,
                                     clock=lambda: 1797257400)
        assert requests.read_start_approval(connection, permit["target"]["attempt"]) is None
        assert connection.execute("SELECT start_intent_at FROM lightweight_release_claim").fetchone() == (None,)
        requests.authorize_start(forge, connection, release[0], workflow_id=61, actor_id=18,
                                 workflow_blob="a" * 40, recheck_approval=lambda _: verdict,
                                 clock=lambda: 1797257400)
        with pytest.raises(ValueError, match="requires reconciliation"):
            requests.authorize_start(forge, connection, release[0], workflow_id=61, actor_id=18,
                                     workflow_blob="a" * 40, recheck_approval=lambda _: verdict,
                                     clock=lambda: 1797257400)
        assert connection.execute("SELECT count(*) FROM lightweight_release_claim").fetchone() == (1,)
        assert requests.read_start_approval(connection, permit["target"]["attempt"]) == verdict


@pytest.mark.parametrize(("field", "value"), [
    ("event", "pull_request"), ("head_branch", "fork"), ("head_sha", "0" * 40),
    ("display_title", "DailyCheck release " + "0" * 32), ("run_attempt", 2), ("conclusion", "failure"),
    ("workflow_id", 62), ("actor", {"id": 19}), ("triggering_actor", {"id": 19}),
    ("head_repository", {"id": 999}),
    ("created_at", "2026-12-14T13:59:00Z"), ("step", "skipped"),
])
def test_invalid_workflow_cannot_claim(field, value, release, monkeypatch):
    release[2][field] = value
    with closing(sqlite3.connect(":memory:")) as connection, pytest.raises(ValueError):
        admit(connection, release, monkeypatch)


def test_stale_or_declined_ci_and_drifted_workflow_do_not_claim(release, monkeypatch):
    with closing(sqlite3.connect(":memory:")) as connection:
        with pytest.raises(ValueError, match="CI identity"):
            admit(connection, release, monkeypatch, ci_attempt=3)
        with pytest.raises(ValueError, match="workflow bytes"):
            admit(connection, release, monkeypatch, workflow_blob="0" * 40)
        with pytest.raises(ValueError, match="PR body changed"):
            admit(connection, release, monkeypatch, body="9" * 64)
        def fail(*_):
            raise HostingError("github_not_ready:required_check_failed")
        monkeypatch.setattr(requests, "_github_preconditions", fail)
        permit, repo, run = release
        with pytest.raises(HostingError, match="required_check_failed"):
            requests.admit(Forge(repo, run, permit["target"]), connection, permit, run_id=42,
                           workflow_id=61, actor_id=18, workflow_blob="a" * 40, now=1797257400)
        assert connection.execute("SELECT * FROM sqlite_master").fetchall() == []


def test_concurrent_dispatch_and_distinct_permit_cannot_admit_same_target(release, tmp_path):
    permit = release[0]
    db = tmp_path / "claims.db"
    def attempt(run_id):
        with closing(sqlite3.connect(db)) as connection:
            return requests.claim(connection, permit, run_id=run_id)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(attempt, [40, 41, 42, 43])) == ["resume", "resume", "resume", "start"]
    different_request = deepcopy(permit)
    different_request["target"]["attempt"] = "2" * 32
    with closing(sqlite3.connect(db)) as connection, pytest.raises(ValueError, match="already claimed"):
        requests.claim(connection, different_request, run_id=44)


def test_lucy_receipt_requires_same_attempt_live_and_linked_publication(release):
    permit = release[0]
    candidate = permit["target"]
    status = {
        "target": candidate, "phase": "settled", "live": True, "fixture": False,
        "receipt": "12345678-1234-1234-1234-123456789abc",
        "publication": {"state": "linked", "comment_id": 500},
        "observed": {"sha": candidate["head"], "identity": "4" * 64},
        "remote": {"main": candidate["head"], "head": candidate["head"],
                   "pr_id": candidate["pr_id"], "pr_node": candidate["pr_node"]},
        "observation_seconds": 600, "samples": 19,
    }
    marker = (f"<!-- deploy-publication:v1 repo=1448986421 pr={candidate['pr']} head={candidate['head']} "
              f"receipt={status['receipt']} -->")
    def report(phase):
        success = phase == "settled"
        body = marker + ("\nSuccess" if success else "\nFailure")
        return {
            "comment": {
                "id": 500, "user": {"id": 82},
                "issue_url": f"https://api.github.com/repos/{requests.REPO}/issues/{candidate['pr']}",
                "body": body,
            },
            "report_status": {"phase": phase, "target": candidate, "publication": {
                "state": "linked", "comment_id": 500,
                "facts": {"pr": candidate["pr"], "sha": candidate["head"], "receipt": status["receipt"],
                          "rc": 0 if success else 1},
                "outcome": requests.digest({"target": candidate, "payload": requests._payload_digest(body),
                                            "receipt": status["receipt"]}),
            }},
        }
    facts = {
        "actual_main": candidate["head"],
        "live_runtime": {"web_sha": candidate["head"], "mcp_sha": candidate["head"],
                         "healthy": True, "identity": "4" * 64},
        "remote_pr": {"id": candidate["pr_id"], "node_id": candidate["pr_node"],
                      "head": {"sha": candidate["head"]}, "merged": True,
                      "merge_commit_sha": candidate["head"]},
        "report_actor_id": 82,
        **report("settled"),
    }
    output = requests.terminal_result(permit, status, **facts)
    assert output["outcome"] == "success"
    assert output["candidate"] == candidate["head"]
    assert output["run_id"] == "dailycheck-release:" + candidate["attempt"]
    assert output["evidence"].endswith(f"/pull/{candidate['pr']}#issuecomment-500")
    with pytest.raises(ValueError, match="settlement"):
        requests.terminal_result(permit, status, **{**facts, "actual_main": candidate["base"]})
    with pytest.raises(ValueError, match="publication"):
        requests.terminal_result(permit, status, **{**facts, "report_actor_id": 83})
    with pytest.raises(ValueError, match="report facts"):
        requests.terminal_result(permit, status,
                                 **{**facts, "comment": {**facts["comment"], "body": marker + "\nFailure"}})
    for change in (
        {"publication": {"state": "uncertain", "comment_id": 500}},
        {"target": {**candidate, "attempt": "0" * 32}},
        {"observation_seconds": 599}, {"samples": 1}, {"fixture": True}, {"live": False},
    ):
        with pytest.raises(ValueError):
            requests.terminal_result(permit, {**status, **change}, **facts)
    restored = permit["runtime_base"]
    rollback_facts = {**facts, **report("rolled_back"), "actual_main": candidate["base"],
                      "live_runtime": {"web_sha": restored, "mcp_sha": restored, "healthy": True,
                                       "identity": "5" * 64},
                      "remote_pr": {**facts["remote_pr"], "merged": False}}
    rollback = {**status, "phase": "rolled_back",
                "rollback_runtime": {"sha": restored, "identity": "5" * 64}}
    assert requests.terminal_result(permit, rollback, **rollback_facts)["outcome"] == "failure"
    with pytest.raises(ValueError, match="rollback"):
        requests.terminal_result(permit, rollback, **{**rollback_facts, "actual_main": candidate["head"]})
    rejected = {**status, "phase": "rejected", "failed_stage": "candidate", "publication": None}
    assert requests.terminal_result(permit, rejected, **rollback_facts)["outcome"] == "failure"

    retry = {**permit, "retry_of": candidate["attempt"], "approval": "A-" + "6" * 32,
             "target": {**candidate, "attempt": "7" * 32, "generation": 68}}
    with closing(sqlite3.connect(":memory:")) as conn:
        assert requests.claim(conn, permit, run_id=42) == "start"
        with pytest.raises(ValueError, match="failure is unconfirmed"):
            requests.claim(conn, retry, run_id=43)
        conn.execute("UPDATE lightweight_release_claim SET start_intent_at = 1")
        requests.record_retryable_failure(conn, permit, rejected, **rollback_facts)
        assert requests.claim(conn, retry, run_id=43) == "start"
        stale = {**retry, "approval": permit["approval"]}
        with pytest.raises(ValueError, match="not newly approved"):
            requests.claim(conn, stale, run_id=44)


def test_expired_unstarted_attempt_accepts_new_approval_without_skipping_generation(release):
    permit = release[0]
    candidate = permit["target"]
    retry = {**permit, "retry_of": candidate["attempt"], "approval": "A-" + "6" * 32,
             "target": {**candidate, "attempt": "7" * 32}}
    with closing(sqlite3.connect(":memory:")) as conn:
        assert requests.claim(conn, permit, run_id=42) == "start"
        absent = {"target": candidate, "phase": "absent"}
        with pytest.raises(ValueError, match="expired absent"):
            requests.retire_unstarted(conn, permit, absent, clock=lambda: permit["expires_at"] - 1)
        requests.retire_unstarted(conn, permit, absent, clock=lambda: permit["expires_at"])
        assert requests.claim(conn, retry, run_id=43) == "start"


def test_permit_source_rejects_world_readable_symlink_and_wrong_attempt(release, tmp_path):
    permit = release[0]
    attempt = permit["target"]["attempt"]
    path = tmp_path / (attempt + ".json")
    path.write_text(json.dumps(permit))
    path.chmod(0o600)
    assert requests.read_permit(tmp_path, attempt, fixture_root=tmp_path) == permit
    path.chmod(0o644)
    with pytest.raises(ValueError):
        requests.read_permit(tmp_path, attempt, fixture_root=tmp_path)
    other = "2" * 32
    path.chmod(0o600)
    (tmp_path / (other + ".json")).symlink_to(path)
    with pytest.raises(ValueError):
        requests.read_permit(tmp_path, other, fixture_root=tmp_path)
    (tmp_path / (other + ".json")).unlink()
    path.rename(tmp_path / (other + ".json"))
    with pytest.raises(ValueError, match="file mismatch"):
        requests.read_permit(tmp_path, other, fixture_root=tmp_path)


def test_matching_untrusted_permit_and_run_actors_cannot_claim(release, monkeypatch):
    permit, _, run = release
    permit["actor_id"] = 19
    run.update(actor={"id": 19}, triggering_actor={"id": 19})
    with closing(sqlite3.connect(":memory:")) as connection:
        with pytest.raises(ValueError, match="configured identity"):
            admit(connection, release, monkeypatch)
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []
