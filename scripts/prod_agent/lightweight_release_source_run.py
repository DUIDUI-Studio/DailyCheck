"""One-shot release from the original Lucy owner and the fixed Worker session."""
from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from dataclasses import asdict
from functools import cache

from scripts.hosting import (
    HostingError,
    strict_json_loads,
)
from scripts.prod_agent import lightweight_release_bridge as bridge
from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_issuer_ports as ports
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent import lightweight_release_source as source
from scripts.prod_agent.lightweight_release_source_prepare import (
    AwaitingCI,
    ManagedPublisher,
    NativeProducer,
    exact_github,
    expected_delivery,
)
from scripts.prod_agent.relay_protocol import (
    digest,
    hex_id,
    lock_file,
    positive,
    require,
    save_file,
)

STATES = {"prepared", "running", "waiting", "delivered"}


def validate_plan(plan, key):
    source.exact(plan, {"version", "key", "permit", "record_sha256", "deadline", "run_id", "state"},
                 "protected orchestration plan shape")
    permit = release.validate_permit(plan["permit"])
    require(source.version(plan["version"]) and plan["key"] == key and plan["state"] in STATES
            and permit["ticket"] == key["approval_ref"].partition(":")[0] and permit["target"]["head"] == key["head"]
            and hex_id(plan["record_sha256"], 64)
            and positive(plan["deadline"]) and plan["deadline"] <= permit["expires_at"]
            and (plan["run_id"] is None or positive(plan["run_id"]))
            and (plan["state"] == "prepared" or positive(plan["run_id"])),
            "protected orchestration plan differs")
    return plan


def terminal_read_only(driver, plan):
    try:
        return driver.read_original_terminal(plan["permit"], run_id=plan["run_id"]) or {"status": "run_unconfirmed"}
    except (OSError, ValueError, subprocess.SubprocessError, HostingError):
        return {"status": "run_unconfirmed"}


def readback(key, plans, driver, *, anchor=None):
    """Use the frozen plan and the fixed terminal session without a signing or issuance port."""
    key = source.review_request(key)
    directory = issuer.private_directory(plans, anchor)
    try:
        data = source.private_document(directory / f"{digest(key)}.json", os.geteuid(), anchor=anchor)
        plan = validate_plan(data, key)
    except (OSError, ValueError):
        return {"status": "run_unconfirmed"}
    if plan["run_id"] is None:
        return {"status": "run_unconfirmed"}
    return terminal_read_only(driver, plan)


class Pipeline:
    def __init__(self, producer, owner_publisher, admission, issue, driver, github_run, plans, *,
                 clock=time.time, sleep=time.sleep, poll_seconds=10, anchor=None):
        self.producer, self.owner_publisher, self.admission = producer, owner_publisher, admission
        self.issue, self.driver, self.github_run = issue, driver, github_run
        self.plans, self.anchor = issuer.private_directory(plans, anchor), anchor
        require(positive(poll_seconds), "configured polling interval required")
        self.clock, self.sleep, self.poll_seconds = clock, sleep, poll_seconds

    def _prepare(self, key):
        record, _ = self.producer.build(key)
        expected = expected_delivery(record)
        attempt = record["approval"]["target"]["attempt"]
        if self.admission is not None:
            require(self.admission("stage", {"request_id": attempt}) == {
                field: val for field, val in expected.items() if field != "record_sha256"
            }, "prior VPS admission delivery is unconfirmed")
        require(self.owner_publisher.publish(record) == expected, "owner source publication is unconfirmed")
        _, permit, binding = source.approval_and_binding(record, attempt, int(self.clock()), fresh=True)
        return {"version": 1, "key": key, "permit": permit, "record_sha256": expected["record_sha256"],
                "deadline": min(permit["expires_at"], int(source.epoch(binding.fallback_at_utc))),
                "run_id": None, "state": "prepared"}

    def run(self, key):
        key = source.review_request(key)
        name = digest(key)
        path = self.plans / f"{name}.json"
        with lock_file(self.plans, f"{name}.lock") as guard:
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                data = source.private_document(path, os.geteuid(), anchor=self.anchor)
            except FileNotFoundError:
                while True:
                    try:
                        plan = validate_plan(self._prepare(key), key)
                    except AwaitingCI as waiting:
                        remaining = waiting.deadline - self.clock()
                        if remaining <= 0:
                            return {"status": "authority_elapsed"}
                        self.sleep(min(remaining, self.poll_seconds))
                    else:
                        save_file(path, plan)
                        break
            else:
                plan = validate_plan(data, key)
            attempt = plan["permit"]["target"]["attempt"]
            if plan["state"] == "delivered":
                require(self.driver.bridge().read_recorded_result(attempt) is not None,
                        "original delivered result no longer reads back")
                return {"status": "delivered"}
            if plan["state"] == "running" or (plan["state"] == "waiting" and self.clock() >= plan["deadline"]):
                return self._recover(plan, path, attempt)
            if self.clock() >= plan["deadline"]:
                return {"status": "authority_elapsed"}
            return self._follow(plan, path, attempt)

    def _recover(self, plan, path, attempt):
        local = self.driver.bridge()
        try:
            journal = local._read_journal(local._journal_path(attempt))
            recorded = local.read_recorded_result(attempt)
        except (OSError, ValueError):
            return terminal_read_only(self.driver, plan)
        if recorded is not None:
            try:
                status = self.driver.run(attempt, receipt_only=True)
            except (OSError, ValueError, subprocess.SubprocessError, HostingError):
                return {"status": "recorded_read_only"}
            if status.get("status") == "delivered":
                save_file(path, {**plan, "state": "delivered"})
                return {"status": "delivered"}
            return {"status": "recorded_read_only"}
        if journal is not None:
            return terminal_read_only(self.driver, plan)
        if self.clock() >= plan["deadline"]:
            return self._close_rollback(plan, path, attempt, local)
        try:
            if self.issue.reconcile(attempt) != {"status": "dispatch_observed", "run_id": plan["run_id"]}:
                return terminal_read_only(self.driver, plan)
            self.issue.approved(attempt)
        except (OSError, ValueError, subprocess.SubprocessError, HostingError):
            return self._close_rollback(plan, path, attempt, local)
        try:
            # The VPS must independently prove the original durable start;
            # active authority never turns uncertain recovery into new start.
            result = self.driver.run(attempt, started_only=True)
        except (OSError, ValueError, subprocess.SubprocessError, HostingError):
            return terminal_read_only(self.driver, plan)
        if result.get("status") != "delivered":
            return terminal_read_only(self.driver, plan)
        require(local.read_recorded_result(attempt) is not None, "original result is unconfirmed after recovery")
        save_file(path, {**plan, "state": "delivered"})
        return {"status": "delivered"}

    def _close_rollback(self, plan, path, attempt, local):
        try:
            result = self.driver.run(attempt, rollback_only=True)
        except (OSError, ValueError, subprocess.SubprocessError, HostingError):
            return terminal_read_only(self.driver, plan)
        if result.get("status") != "delivered":
            return terminal_read_only(self.driver, plan)
        require(local.read_recorded_result(attempt) is not None, "original rollback result is unconfirmed")
        save_file(path, {**plan, "state": "delivered"})
        return {"status": "delivered"}

    def _follow(self, plan, path, attempt):
        state = self.issue.reconcile(attempt)
        if state.get("status") == "not_started":
            require(plan["run_id"] is None and plan["state"] == "prepared", "original dispatch intent missing")
            self.issue.approved(attempt)  # live original Lucy authorization and wait
            state = self.issue.issue(attempt)  # issuer's durable intent owns the only POST
        while self.clock() < plan["deadline"]:
            status = state.get("status")
            if status == "dispatch_conflict":
                return {"status": "dispatch_conflict"}
            if status == "dispatch_observed":
                run_id = state.get("run_id")
                require(positive(run_id) and plan["run_id"] in (None, run_id), "observed run changed")
                plan = {**plan, "run_id": run_id}
                save_file(path, plan)
                readiness = self.github_run(plan["permit"], run_id)
                if readiness == "failed":
                    return {"status": "workflow_failed"}
                require(readiness in ("waiting", "ready"), "unknown exact workflow state")
                if readiness == "ready":
                    self.issue.approved(attempt)
                    if self.clock() >= plan["deadline"]:
                        break
                    save_file(path, {**plan, "state": "running"})
                    try:
                        response = self.driver.run(attempt)
                    except lucy.ResultRecordUnconfirmed:
                        return {"status": "run_unconfirmed"}
                    if response.get("status") == "delivered":
                        require(self.driver.bridge().read_recorded_result(attempt) is not None,
                                "original Lucy result event is unconfirmed")
                        save_file(path, {**plan, "state": "delivered"})
                        return {"status": "delivered"}
                    if response.get("status") != "waiting":
                        return {"status": "run_unconfirmed"}
                    plan = {**plan, "state": "waiting"}
                    save_file(path, plan)
            else:
                require(status in ("dispatch_unknown", "dispatch_accepted"), "unexpected issuer state")
            until = plan["deadline"] - self.clock()
            if until <= 0:
                break
            self.sleep(min(until, self.poll_seconds))
            state = self.issue.reconcile(attempt)
        return {"status": "authority_elapsed"}


def installed_pipeline():
    require(sys.platform == "darwin" and os.geteuid() != 0, "original owner identity required")
    workflow = ports.profile(lucy.owner_profile("issuer.json"), {
        "owner", "workspace", "permit_dir", "binding_dir", "journal_dir",
        "workflow_id", "workflow_blob", "actor_id",
    })
    policy = ports.profile(lucy.owner_profile("source-run.json"), {"plans", "poll_seconds"})
    native = source.installed_owner()
    require(workflow["owner"] == native.owner, "original Lucy owner required")
    driver = bridge.Owner()
    driver.check_workspace()
    require(all(driver.profile[key] == workflow[key] for key in ("owner", "workspace", "permit_dir", "binding_dir")),
            "issuer, owner driver and source are in different protected contexts")

    def live_approval(attempt):
        current = native.approval(attempt)
        require(asdict(driver.binding(attempt)) == native.records.read(attempt)["binding"],
                "original Lucy waiting checkpoint differs from the locally published binding")
        return current

    def approval(mode, body):
        attempt = issuer.request_id(body)
        if mode == "approval":
            return native.approval(attempt)
        require(mode == "instruction-proof", "fixed Lucy proof operation required")
        proof = native.proof(attempt)
        return {"proof": asdict(proof) if proof else None}

    driver.live_approval = live_approval

    @cache
    def github():
        # The same existing identity and issuer's journalled POST. Delay
        # credential loading so completed local readback needs no GitHub access.
        token = ports.existing_gh_token(ports.profile(lucy.owner_profile("issuer-github.json"), {"gh"})["gh"])
        reader = ports.release_reader(token)
        actor = ports.ActionsHTTPS(token, f"{release.API}/actions/workflows/{workflow['workflow_id']}")
        return ports.GitHubPort(
            actors=actor, reader=reader, policy=workflow, permits=workflow["permit_dir"], bindings=workflow["binding_dir"],
            journal=workflow["journal_dir"], source=approval, work_v2=native.work_v2, vps=None,
        )

    def github_call(mode, value):
        return github()(mode, value)

    gate = issuer.GitHubRequest(github_call, workflow["workflow_id"], workflow["workflow_blob"], workflow["actor_id"])

    def verify_facts(permit):
        # Verification before owner records exist: use exact existing issuer
        # fact comparison with the read-only preflight facts adapter.
        facts = issuer.GitHubRequest(lambda mode, body: github()._facts(permit),
                                    workflow["workflow_id"], workflow["workflow_blob"], workflow["actor_id"])
        facts.check(permit)

    def verify_run(permit, run_id):
        reader = github().reader
        run = reader.get(f"{release.API}/actions/runs/{run_id}")
        require(run.get("id") == run_id and run.get("run_attempt") == 1, "original workflow run changed")
        if run.get("status") in ("queued", "in_progress", "waiting", "requested", "pending"):
            return "waiting"
        require(run.get("status") == "completed", "unknown original workflow run state")
        if run.get("conclusion") != "success":
            return "failed"
        release.verify_request(reader, permit, run_id=run_id, workflow_id=workflow["workflow_id"],
                               workflow_blob=workflow["workflow_blob"], actor_id=workflow["actor_id"], now=int(time.time()))
        return "ready"

    operation = issuer.Issuer(
        owner=native.owner, directories=(workflow["permit_dir"], workflow["binding_dir"], workflow["journal_dir"]),
        source=approval, work_v2=native.work_v2, vps=None, github=gate,
    )
    producer = NativeProducer(native.work_v2, lambda head: exact_github(github().reader, head),
                              driver.release_facts, workflow["actor_id"], owner=native.owner, forge_check=verify_facts)
    return Pipeline(producer, ManagedPublisher(native.records), None,
                    operation, driver, verify_run, policy["plans"], poll_seconds=policy["poll_seconds"])


def installed_readback(key):
    require(sys.platform == "darwin" and os.geteuid() != 0, "original owner identity required")
    policy = ports.profile(lucy.owner_profile("source-run.json"), {"plans", "poll_seconds"})
    driver = bridge.Owner()
    driver.check_workspace()
    return readback(key, policy["plans"], driver)


def serve(argv, stdin, stdout):
    require(argv in (["run"], ["readback"]), "fixed source orchestration mode required")
    key = source.review_request(strict_json_loads(stdin.read(8193), max_bytes=8192))
    if argv == ["readback"]:
        result = installed_readback(key)
    else:
        result = installed_pipeline().run(key)
    bridge.write(stdout, result)
    return result.get("status") != ("terminal_read_only" if argv == ["readback"] else "delivered")


if __name__ == "__main__":
    try:
        require(sys.flags.isolated, "fixed isolated source orchestration required")
        os.umask(0o077)
        failed = serve(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        bridge.write(sys.stdout.buffer, {"status": "source_run_denied_or_unconfirmed"})
        failed = True
    raise SystemExit(int(failed))
