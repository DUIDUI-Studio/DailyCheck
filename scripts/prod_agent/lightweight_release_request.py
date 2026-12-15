"""Admit an approved DailyCheck release from a GitHub Actions request."""

import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from scripts.blue_green.deploy_report import _payload_digest
from scripts.hosting import strict_json_loads
from scripts.prod_agent.relay_github import _github_preconditions
from scripts.prod_agent.relay_protocol import (
    REPO,
    canonical,
    checked_file,
    digest,
    hex_id,
    positive,
    require,
    target,
)

REPOSITORY_ID = 1448986421
WORKFLOW = ".github/workflows/dailycheck-release-request.yml"
TITLE = "DailyCheck release "
API = f"/repos/{REPO}"
START_APPROVAL_FIELDS = {
    "version", "nonce", "attempt", "ticket", "approval", "permit_sha256",
    "active", "paused", "checked_at",
}


def _epoch(value):
    require(isinstance(value, str) and value.endswith("Z"), "release workflow time is invalid")
    return int(datetime.fromisoformat(value[:-1] + "+00:00").timestamp())


def validate_permit(permit):
    """Validate a permit already read from the protected Lucy authorization source."""
    required = {
        "version", "ticket", "approval", "target", "actor_id", "ci_run",
        "ci_attempt", "approved_body_sha256", "runtime_base", "issued_at", "expires_at",
    }
    require(isinstance(permit, dict) and required <= set(permit)
            and set(permit) <= required | {"retry_of"}, "release permit shape")
    require(type(permit["version"]) is int and permit["version"] == 1, "release permit version")
    require(isinstance(permit["ticket"], str)
            and re.fullmatch(r"W2-[0-9]{6}-[A-F0-9]{8}", permit["ticket"])
            and isinstance(permit["approval"], str) and permit["approval"].startswith("A-")
            and hex_id(permit["approval"][2:], 32)
            and hex_id(permit["approved_body_sha256"], 64)
            and hex_id(permit["runtime_base"], 40), "release approval reference")
    require(all(positive(permit[field]) for field in
                ("actor_id", "ci_run", "ci_attempt", "issued_at", "expires_at"))
            and permit["issued_at"] < permit["expires_at"], "release permit window")
    target(permit["target"])
    if "retry_of" in permit:
        require(hex_id(permit["retry_of"], 32) and permit["retry_of"] != permit["target"]["attempt"],
                "release retry identity")
    return permit


def read_permit(directory, request_id, *, fixture_root=None):
    require(hex_id(request_id, 32), "release request ID")
    path = checked_file(Path(directory) / f"{request_id}.json", anchor=fixture_root)
    with path.open("rb") as stream:
        permit = validate_permit(strict_json_loads(stream.read(8193), max_bytes=8192))
    require(permit["target"]["attempt"] == request_id, "release permit file mismatch")
    return permit


def request_run_ids(client, permit, *, workflow_id):
    """Discover hints for a protected permit, without reading an unauthenticated command."""
    require(positive(workflow_id), "release workflow ID")
    permit = validate_permit(permit)
    since = datetime.fromtimestamp(permit["issued_at"], timezone.utc).isoformat(timespec="seconds")
    rows = client.pages(f"{API}/actions/workflows/{workflow_id}/runs", key="workflow_runs", params={
        "branch": "main", "event": "workflow_dispatch", "status": "success", "created": f">={since}",
    })
    title = TITLE + permit["target"]["attempt"]
    return sorted(row["id"] for row in rows
                  if positive(row.get("id")) and row.get("display_title") == title)


def verify_request(client, permit, *, run_id, workflow_id, workflow_blob, actor_id, now):
    """Re-read the workflow run and all independent release facts before admission."""
    permit = validate_permit(permit)
    require(all(positive(value) for value in (run_id, workflow_id, now))
            and hex_id(workflow_blob, 40), "release request identity")
    require(positive(actor_id) and permit["actor_id"] == actor_id, "release dispatch actor differs from configured identity")
    require(permit["issued_at"] <= now < permit["expires_at"], "release permit expired")
    candidate = permit["target"]
    repo = client.verify_repository()
    require(repo.get("id") == REPOSITORY_ID and repo.get("full_name") == REPO
            and repo.get("default_branch") == "main", "release repository changed")
    run = client.get(f"{API}/actions/runs/{run_id}")
    actors = (run.get(field) for field in ("actor", "triggering_actor"))
    require(all(isinstance(actor, dict) and positive(actor.get("id")) and actor["id"] == actor_id
                for actor in actors),
            "release workflow actor differs from configured identity")
    require(run.get("id") == run_id and run.get("workflow_id") == workflow_id
            and run.get("path") in (WORKFLOW, WORKFLOW + "@main", WORKFLOW + "@refs/heads/main")
            and run.get("head_branch") == "main" and run.get("head_sha") == candidate["base"]
            and run.get("event") == "workflow_dispatch" and run.get("status") == "completed"
            and run.get("conclusion") == "success" and run.get("run_attempt") == 1
            and run.get("repository", {}).get("id") == REPOSITORY_ID
            and run.get("head_repository", {}).get("id") == REPOSITORY_ID
            and run.get("display_title") == TITLE + candidate["attempt"],
            "release workflow run does not match permit")
    require(permit["issued_at"] <= _epoch(run["created_at"]) <= now, "release workflow run is stale")
    workflow = client.get(f"{API}/contents/{WORKFLOW}?" + urlencode({"ref": candidate["base"]}))
    require(workflow.get("type") == "file" and workflow.get("path") == WORKFLOW
            and workflow.get("sha") == workflow_blob, "release workflow bytes changed")
    jobs = client.pages(f"{API}/actions/runs/{run_id}/attempts/1/jobs", key="jobs")
    require(len(jobs) == 1 and jobs[0].get("name") == "request"
            and jobs[0].get("head_sha") == candidate["base"]
            and jobs[0].get("run_id") == run_id and jobs[0].get("run_attempt") == 1
            and jobs[0].get("status") == "completed" and jobs[0].get("conclusion") == "success",
            "release workflow job did not succeed")
    steps = [step for step in jobs[0].get("steps", [])
             if step.get("name") == "Validate the release request ID"]
    require(len(steps) == 1 and steps[0].get("status") == "completed"
            and steps[0].get("conclusion") == "success", "release workflow validation did not succeed")

    ready = _github_preconditions(client, candidate["pr"], candidate["head"], candidate["base"])
    require(ready["pr_id"] == candidate["pr_id"] and ready["pr_node"] == candidate["pr_node"]
            and ready["head_ref"] == candidate["ref"]
            and ready["ci"]["run_id"] == permit["ci_run"]
            and ready["ci"]["run_attempt"] == permit["ci_attempt"], "release CI identity changed")
    require(ready["body_sha256"] == permit["approved_body_sha256"], "release approved PR body changed")
    commit = client.get(f"{API}/git/commits/{candidate['head']}")
    require(commit.get("sha") == candidate["head"] and commit.get("tree", {}).get("sha") == candidate["tree"],
            "release tree changed")
    return ready


def claim(connection, permit, *, run_id):
    """Durably claim the target once. A prior claim can only be resumed by the engine."""
    permit = validate_permit(permit)
    require(positive(run_id), "release run identity")
    candidate = permit["target"]
    attempt = candidate["attempt"]
    frozen = canonical(permit)
    with connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS lightweight_release_claim (
                attempt TEXT PRIMARY KEY,
                pr INTEGER NOT NULL,
                head TEXT NOT NULL,
                request_run INTEGER UNIQUE NOT NULL,
                permit BLOB NOT NULL,
                start_intent_at INTEGER,
                retry_of TEXT UNIQUE,
                confirmed_failure BLOB
            )
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS lightweight_initial_release
            ON lightweight_release_claim (pr, head) WHERE retry_of IS NULL
        """)
        previous = permit.get("retry_of")
        if previous is not None:
            failure = connection.execute(
                "SELECT permit, confirmed_failure FROM lightweight_release_claim WHERE attempt = ?",
                (previous,),
            ).fetchone()
            require(failure is not None and failure[1] is not None, "release retry failure is unconfirmed")
            old = strict_json_loads(failure[0])
            old_target = old["target"]
            previous_result = strict_json_loads(failure[1])
            minimum_generation = old_target["generation"] + (previous_result.get("mode") != "expired_unstarted")
            require(old["ticket"] == permit["ticket"] and old["approval"] != permit["approval"]
                    and candidate == {**old_target, "attempt": attempt, "generation": candidate["generation"]}
                    and candidate["generation"] >= minimum_generation,
                    "release retry is not newly approved for the same target")
        result = connection.execute(
            "INSERT INTO lightweight_release_claim (attempt, pr, head, request_run, permit, retry_of) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (attempt, candidate["pr"], candidate["head"], run_id, frozen, previous),
        )
        admitted = result.rowcount == 1
        row = connection.execute(
            "SELECT permit FROM lightweight_release_claim WHERE attempt = ?", (attempt,)
        ).fetchone()
        require(row is not None and row[0] == frozen, "release target already claimed by another permit")
    return "start" if admitted else "resume"


def admit(client, connection, permit, *, run_id, workflow_id, workflow_blob, actor_id, now):
    permit = validate_permit(permit)
    require(positive(run_id), "release run identity")
    require(positive(actor_id) and permit["actor_id"] == actor_id, "release dispatch actor differs from configured identity")
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'lightweight_release_claim'"
    ).fetchone()
    def existing():
        prior = connection.execute(
            "SELECT permit, request_run, start_intent_at FROM lightweight_release_claim WHERE attempt = ?",
            (permit["target"]["attempt"],),
        ).fetchone()
        if prior:
            require(prior[0] == canonical(permit), "previous release permit changed")
            return "resume", {"request_run": prior[1], "start_intent_at": prior[2]}
    if table:
        previous = existing()
        if previous:
            return previous
    evidence = verify_request(client, permit, run_id=run_id, workflow_id=workflow_id,
                              workflow_blob=workflow_blob, actor_id=actor_id, now=now)
    if claim(connection, permit, run_id=run_id) == "resume":
        return existing()
    return "start", evidence


def start_approval_matches(verdict, permit, started_at):
    """Validate the normal approval verdict committed with this original start."""
    return (isinstance(verdict, dict) and set(verdict) == START_APPROVAL_FIELDS
            and type(verdict["version"]) is int and verdict["version"] == 1 and hex_id(verdict["nonce"], 32)
            and verdict["attempt"] == permit["target"]["attempt"] and verdict["ticket"] == permit["ticket"]
            and verdict["approval"] == permit["approval"] and verdict["permit_sha256"] == digest(permit)
            and verdict["active"] is True and verdict["paused"] is False
            and positive(verdict["checked_at"]) and positive(started_at)
            and permit["issued_at"] <= verdict["checked_at"] <= started_at < permit["expires_at"]
            and started_at - verdict["checked_at"] <= 10)


def read_start_approval(connection, attempt):
    """Older claims have no verdict and require independent historical approval."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                          "AND name = 'lightweight_release_start_approval'").fetchone():
        row = connection.execute("SELECT verdict FROM lightweight_release_start_approval WHERE attempt = ?",
                                 (attempt,)).fetchone()
        if row is not None:
            value = strict_json_loads(row[0])
            require(isinstance(value, dict), "invalid recorded start approval")
            return value
    return None


def authorize_start(client, connection, permit, *, workflow_id, workflow_blob, actor_id,
                    recheck_approval, expected_evidence=None, clock=time.time):
    """Record one start intent using the original run. Caller must hold the VPS fence
    and have confirmed that the exact attempt is absent.
    """
    permit = validate_permit(permit)
    candidate = permit["target"]
    row = connection.execute(
        "SELECT permit, request_run, start_intent_at, confirmed_failure "
        "FROM lightweight_release_claim WHERE attempt = ?",
        (candidate["attempt"],),
    ).fetchone()
    require(row is not None and row[0] == canonical(permit), "release start was not claimed")
    require(row[2] is None and row[3] is None, "release start intent requires reconciliation")
    evidence = verify_request(client, permit, run_id=row[1], workflow_id=workflow_id,
                              workflow_blob=workflow_blob, actor_id=actor_id, now=int(clock()))
    require(expected_evidence is None or expected_evidence == evidence,
            "verified release facts changed before start")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        verdict = recheck_approval(permit)
        now = int(clock())
        require(permit["issued_at"] <= now < permit["expires_at"], "release permit expired before start")
        require(start_approval_matches(verdict, permit, now), "release approval or pause changed")
        update = connection.execute(
            "UPDATE lightweight_release_claim SET start_intent_at = ? "
            "WHERE attempt = ? AND start_intent_at IS NULL AND confirmed_failure IS NULL",
            (now, candidate["attempt"]),
        )
        require(update.rowcount == 1, "release start intent requires reconciliation")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS lightweight_release_start_approval (
                attempt TEXT PRIMARY KEY, verdict BLOB NOT NULL
            )
        """)
        connection.execute("INSERT INTO lightweight_release_start_approval (attempt, verdict) VALUES (?, ?)",
                           (candidate["attempt"], canonical(verdict)))
    return evidence


def retire_unstarted(connection, permit, status, *, clock=time.time):
    """Retire a lapsed claim after an installed, fenced status read proves it never started."""
    permit = validate_permit(permit)
    candidate = permit["target"]
    require(int(clock()) >= permit["expires_at"] and status.get("target") == candidate
            and status.get("phase") == "absent", "release is not an expired absent attempt")
    reason = canonical({"mode": "expired_unstarted"})
    with connection:
        saved = connection.execute(
            "UPDATE lightweight_release_claim SET confirmed_failure = ? "
            "WHERE attempt = ? AND permit = ? AND start_intent_at IS NULL "
            "AND (confirmed_failure IS NULL OR confirmed_failure = ?)",
            (reason, candidate["attempt"], canonical(permit), reason),
        )
        require(saved.rowcount == 1, "release claim cannot be retired as unstarted")


def terminal_result(permit, status, *, actual_main, live_runtime, remote_pr, comment,
                    report_actor_id, report_status):
    """Project authenticated relay and independent runtime/hosting reads for Lucy."""
    permit = validate_permit(permit)
    candidate = permit["target"]
    publication = status.get("publication") or {}
    phase = status.get("phase")
    require(status.get("target") == candidate and status.get("fixture") is False
            and isinstance(status.get("receipt"), str)
            and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", status["receipt"]),
            "release terminal identity is unconfirmed")
    require(remote_pr.get("id") == candidate["pr_id"] and remote_pr.get("node_id") == candidate["pr_node"]
            and remote_pr.get("head", {}).get("sha") == candidate["head"], "release PR identity changed")
    final_sha = candidate["head"] if phase == "settled" else permit["runtime_base"]
    require(live_runtime.get("web_sha") == live_runtime.get("mcp_sha") == final_sha
            and live_runtime.get("healthy") is True and hex_id(live_runtime.get("identity"), 64),
            "release runtime is unconfirmed")
    if phase == "settled":
        observed = status.get("observed") or {}
        remote = status.get("remote") or {}
        seconds = status.get("observation_seconds")
        require(status.get("live") is True and status.get("fixture") is False
                and remote_pr.get("merged") is True and remote_pr.get("merge_commit_sha") == final_sha
                and observed.get("sha") == actual_main == remote.get("main") == final_sha
                and remote.get("head") == candidate["head"]
                and remote.get("pr_id") == candidate["pr_id"]
                and remote.get("pr_node") == candidate["pr_node"]
                and observed.get("identity") == live_runtime["identity"]
                and positive(seconds) and seconds >= 600
                and positive(status.get("samples")) and status["samples"] >= 2,
                "release settlement is unconfirmed")
        outcome = "success"
    else:
        rollback = status.get("rollback_runtime") or {}
        require(actual_main == candidate["base"] and remote_pr.get("merged") is False,
                "release rollback remote state is unconfirmed")
        if phase == "rolled_back":
            require(status.get("live") is True and rollback.get("sha") == final_sha
                    and rollback.get("identity") == live_runtime["identity"],
                    "release rollback runtime is unconfirmed")
        else:
            require(phase == "rejected" and status.get("failed_stage") == "candidate",
                    "release is still nonterminal or uncertain")
        outcome = "failure"
    url = f"https://github.com/{REPO}/pull/{candidate['pr']}"
    if phase != "rejected":
        marker = (f"<!-- deploy-publication:v1 repo={REPOSITORY_ID} pr={candidate['pr']} "
                  f"head={candidate['head']} receipt={status['receipt']} -->")
        require(report_status.get("phase") == phase and report_status.get("target") == candidate,
                "release report status does not match attempt")
        report = report_status.get("publication") or {}
        facts = report.get("facts") or {}
        body = comment.get("body")
        require(isinstance(body, str) and facts.get("pr") == candidate["pr"]
                and facts.get("sha") == candidate["head"] and facts.get("receipt") == status["receipt"]
                and type(facts.get("rc")) is int and (facts["rc"] == 0) == (phase == "settled")
                and report.get("state") == "linked" and report.get("comment_id") == publication.get("comment_id")
                and report.get("outcome") == digest({"target": candidate, "payload": _payload_digest(body),
                                                     "receipt": facts["receipt"]}), "release report facts changed")
        require(publication.get("state") == "linked" and positive(publication.get("comment_id"))
                and positive(report_actor_id) and comment.get("id") == publication["comment_id"]
                and comment.get("user", {}).get("id") == report_actor_id
                and comment.get("issue_url") == f"https://api.github.com{API}/issues/{candidate['pr']}"
                and marker in body.splitlines(), "release publication is unconfirmed")
        url += f"#issuecomment-{publication['comment_id']}"
    return {
        "run_id": f"dailycheck-release:{candidate['attempt']}",
        "candidate": candidate["head"],
        "outcome": outcome,
        "evidence": f"{phase} {final_sha} {status['receipt']} {url}",
    }


def record_retryable_failure(connection, permit, status, **readbacks):
    result = terminal_result(permit, status, **readbacks)
    require(result["outcome"] == "failure", "settled releases cannot be retried")
    evidence = canonical(result)
    with connection:
        saved = connection.execute(
            "UPDATE lightweight_release_claim SET confirmed_failure = ? "
            "WHERE attempt = ? AND permit = ? AND start_intent_at IS NOT NULL "
            "AND (confirmed_failure IS NULL OR confirmed_failure = ?)",
            (evidence, permit["target"]["attempt"], canonical(permit), evidence),
        )
        require(saved.rowcount == 1, "release failure does not match the original start")
