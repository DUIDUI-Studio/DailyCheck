import hashlib
import os
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest

from scripts.hosting import HostingError, strict_json_loads
from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_lucy as lucy
from scripts.prod_agent import lightweight_release_source as source
from scripts.prod_agent import lightweight_release_source_run as orchestration
from scripts.prod_agent.lightweight_release_source_prepare import (
    ManagedPublisher,
    NativeProducer,
    event_payload,
)
from scripts.prod_agent.lightweight_release_source_run import (
    Pipeline,
)
from scripts.prod_agent.relay_protocol import canonical, digest
from tests.test_lightweight_release_lucy import OWNER, TICKET
from tests.test_lightweight_release_lucy import fixture as fixture
from tests.test_lightweight_release_lucy import human_instruction as human_instruction

RUN_ID = 941


def endow(f, *, original):
    f.ticket.update(objective="Synthetic workflow maintenance")
    f.criteria = [{"ticket_id": TICKET, "criterion_id": "release", "text": "Verify the exact candidate",
                   "check_kind": "manual", "label": None}]
    f.decisions = []
    if not original:
        raw = f"dailycheck-production-release {f.target['head']}\n".encode()
        sha = hashlib.sha256(raw).hexdigest()
        f.blob = f.work.state / "store" / "sha256" / sha[:2] / sha
        f.blob.parent.mkdir(parents=True, exist_ok=True)
        f.blob.write_bytes(raw)
        f.blob.chmod(0o444)
        f.artifact.update(sha256=sha, path=str(f.blob))
    else:
        for event in f.events[1:]:
            event["event_seq"] += 1
        instruction = "synthetic original authorized release"
        resolution = {
            "event_seq": 2, "ticket_id": TICKET, "actor": "human", "command": "human resolve", "revision_after": 1,
            "at_utc": f.events[0]["at_utc"], "payload_json": canonical({
                "ticket_id": TICKET, "escalation_id": "E-" + "6" * 32, "resolution": canonical({
                    "kind": "existing_authorization_source", "verified_by": "JARVIS",
                    "ticket_id": TICKET, "goal_version": f.binding.goal_version, "create_event": 1,
                    "dailycheck_release": {"action": source.SCOPE, "head": f.target["head"]},
                    "source": {
                        "thread_id": "synthetic-thread", "turn_id": "turn", "timestamp_utc": f.events[0]["at_utc"],
                        "role": "user", "line": 1, "text_sha256": hashlib.sha256(instruction.encode()).hexdigest(),
                        "record_sha256": "1" * 64, "text": instruction,
                    },
                }).decode(),
            }).decode(),
        }
        f.events.insert(1, resolution)
    f.permit["expires_at"] = int(source.epoch(f.wait["fallback_at_utc"]))
    f.intent["permit_sha256"] = digest(f.permit)
    return {"approval_ref": TICKET + ":2", "head": f.target["head"]}


def update_resolution(event, resolution):
    payload = event_payload(event)
    payload["resolution"] = canonical(resolution).decode() if isinstance(resolution, dict) else resolution
    event["payload_json"] = canonical(payload).decode()


def project_original(f):
    original, receipt, wait = f.events[1:]
    packet = strict_json_loads(event_payload(original)["resolution"])
    del packet["dailycheck_release"]
    packet["scope"] = "现有环境首次流程维护、切换及下线"
    update_resolution(original, packet)
    f.events.pop()
    initial = f.permit["issued_at"]

    def add(command, payload, *, actor=OWNER, revision=None):
        f.event(command, payload, actor=actor, revision=revision)
        row = f.events[-1]
        row["at_utc"] = datetime.fromtimestamp(initial + len(f.events), timezone.utc).isoformat().replace("+00:00", "Z")
        return row

    for index in range(25):
        add("progress", {"ticket_id": TICKET, "step_id": f.binding.step_id, "revision": index + 4,
                         "progress_artifact": f"A-{index + 16:032x}"}, revision=index + 4)
    for index in range(2):
        add("human resolve", {"ticket_id": TICKET, "escalation_id": f"E-{index + 41:032x}",
                              "resolution": "合成接口咨询已处理"}, actor="human", revision=30 + index)
        reply = add("human reply", {"ticket_id": TICKET, "revision": 34 + index, "drive": "continue",
                                    "answer_artifact": f"A-{index + 41:032x}",
                                    "decision_ref": "codex:synthetic-thread:turn:item"}, actor="human", revision=34 + index)
        f.decisions.append({"decision_seq": index + 1, "ticket_id": TICKET, "step_id": f.binding.step_id,
                            "by_role": "human", "text": "合成说明，当前草稿不直接放行。", "at_utc": reply["at_utc"]})
    projection = {
        "version": 1, "kind": "dailycheck_release_binding", "verified_by": "JARVIS",
        "ticket_id": TICKET, "goal_version": f.binding.goal_version, "action": source.SCOPE,
        "source_event_seq": original["event_seq"], "source_event_sha256": lucy.instruction_event_digest(original),
        "reviewed_history_sha256": source.release_review_digest(f.events[2:], f.decisions),
        **{field: f.target[field] for field in ("head", "base", "tree")},
        "acceptance_event_seq": receipt["event_seq"], "acceptance_artifact": f.artifact["artifact_id"],
        "acceptance_sha256": f.artifact["sha256"],
    }
    bound = add("human resolve", {"ticket_id": TICKET, "escalation_id": "E-" + "7" * 32,
                                  "resolution": canonical(projection).decode()}, actor="human", revision=37)
    add("progress", {"ticket_id": TICKET, "step_id": f.binding.step_id, "revision": 38,
                     "progress_artifact": "A-" + "f" * 32}, revision=38)
    f.binding = replace(f.binding, wait_revision=39)
    f.ticket["revision"] = f.wait["wait_revision"] = 39
    wait_payload = event_payload(wait)
    wait_payload.update(revision=39, result_wait=dict(f.wait))
    add("checkpoint", wait_payload, revision=39)
    f.permit["issued_at"] = int(source.epoch(bound["at_utc"]))
    f.intent.update(permit_sha256=digest(f.permit), start_intent_at=f.permit["issued_at"] + 1)
    return bound


class Clock:
    def __init__(self):
        self.value = int(time.time())

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class Forge:
    workflow_id = 13
    workflow_blob = "f" * 40

    def __init__(self, f, clock):
        self.f, self.clock = f, clock
        self.posts = 0
        self.discovered_at = None
        self.dispatch_error = False
        self.verifications = 0

    def check(self, permit):
        assert permit == self.f.permit
        self.verifications += 1

    def dispatch(self, attempt):
        assert attempt == self.f.target["attempt"]
        self.posts += 1
        self.discovered_at = self.clock() + 10
        if self.dispatch_error:
            raise OSError("synthetic response lost after post")
        return {"status_code": 204}

    def find(self, permit, now):
        assert permit == self.f.permit
        if self.discovered_at is not None and now >= self.discovered_at:
            return {"status": "dispatch_observed", "run_id": RUN_ID}
        return {"status": "dispatch_unknown"}


class Driver:
    def __init__(self, f):
        self.f = f
        self.calls = []
        self.reads = []
        self.statuses = ["waiting", "delivered"]
        self.started = False

    def bridge(self):
        return self.f.bridge

    def read_original_terminal(self, permit, *, run_id):
        assert permit == self.f.permit and run_id == RUN_ID
        self.reads.append(permit["target"]["attempt"])
        if self.started and getattr(self, "terminal_readable", False):
            return {"status": "terminal_read_only", "phase": "settled", "outcome": "success"}
        return None

    def run(self, attempt, *, receipt_only=False, started_only=False, terminal_only=False):
        assert attempt == self.f.target["attempt"]
        if terminal_only:
            if not getattr(self, "terminal_available", False) or not self.started:
                return {"status": "unknown"}
            self.bridge().receive_result(self.f.notice)
            return {"status": "delivered"}
        self.calls.append((receipt_only, started_only))
        if started_only and not self.started:
            return {"status": "unknown"}
        if receipt_only:
            assert self.bridge().read_recorded_result(attempt) is not None
            return {"status": "delivered"}
        state = self.statuses.pop(0)
        self.started = True
        if state == "delivered":
            self.bridge().receive_result(self.f.notice)
        return {"status": state}


@pytest.fixture(params=["reply", "original_instruction", "projected_instruction"])
def flow(request):
    original = request.param != "reply"
    f = request.getfixturevalue("human_instruction" if original else "fixture")
    key = endow(f, original=original)
    projection = project_original(f) if request.param == "projected_instruction" else None
    for name in ("records", "permits", "bindings", "issuer", "plans"):
        (f.root / name).mkdir(mode=0o700)
    clock = Clock()
    f.bridge.clock = clock
    forge = Forge(f, clock)
    records = source.Records(f.root / "records", os.geteuid(), source.OWNER_RECORD, anchor=f.root)
    native = source.OwnerSource(records, OWNER, f.work, clock=clock, native_only=True)
    f.bridge.instruction_proof_reader = native.proof

    def github(head):
        assert head == f.target["head"]
        p = f.permit
        t = f.target
        return t["pr"], t["base"], t["tree"], {
            **t, "head_ref": t["ref"], "body_sha256": p["approved_body_sha256"],
            "ci": {"run_id": p["ci_run"], "run_attempt": p["ci_attempt"]},
        }

    def relay(pr):
        assert pr == f.target["pr"]
        return {"source": f.target["source"], "generation": f.target["generation"], "runtime_base": f.permit["runtime_base"]}

    owner = NativeProducer(f.work, github, relay, f.permit["actor_id"], forge_check=forge.check, owner=OWNER, clock=clock)

    def source_port(mode, body):
        attempt = issuer.request_id(body)
        if mode == "approval":
            return native.approval(attempt)
        proof = native.proof(attempt)
        return {"proof": asdict(proof) if proof else None}

    operation = issuer.Issuer(
        owner=OWNER, directories=(f.root / "permits", f.root / "bindings", f.root / "issuer"),
        source=source_port, work_v2=f.work, vps=None, github=forge, clock=clock, anchor=f.root,
    )
    driver = Driver(f)

    def workflow(permit, run_id):
        assert permit == f.permit and run_id == RUN_ID
        return "ready" if clock() >= forge.discovered_at + 10 else "waiting"

    pipeline = Pipeline(owner, ManagedPublisher(records), None, operation, driver, workflow, f.root / "plans",
                        clock=clock, sleep=clock.sleep, anchor=f.root)
    return SimpleNamespace(f=f, key=key, owner=owner, native=native, driver=driver,
                           pipeline=pipeline, forge=forge, operation=operation, clock=clock, projection=projection)


def revoke(f):
    f.f.event("human resolve", {"ticket_id": TICKET, "resolution": "release withdrawn"}, actor="human")


def test_single_lucy_trigger_posts_once_and_records_original_result(flow):
    f = flow
    f.forge.dispatch_error = True
    assert f.pipeline.run(f.key) == {"status": "delivered"}
    assert f.forge.posts == 1 and f.forge.verifications >= 3
    assert len(f.driver.calls) == 2 and f.f.record_calls == 1
    assert f.pipeline.run(f.key) == {"status": "delivered"}
    assert f.forge.posts == 1 and len(f.driver.calls) == 2


@pytest.mark.parametrize("failure", ["unapproved", "wrong_head", "revoked", "paused", "stale_wait", "failed_ci"])
def test_invalid_input_never_dispatches_or_runs(flow, failure):
    f = flow
    key = dict(f.key)
    if failure == "unapproved":
        key["approval_ref"] = TICKET + ":999"
    elif failure == "wrong_head":
        key["head"] = "6" * 40
    elif failure == "revoked":
        revoke(f)
    elif failure == "paused":
        f.f.paused = True
    elif failure == "stale_wait":
        f.f.ticket["revision"] += 1
    else:
        def failed_ci(_):
            raise HostingError("github_not_ready:checks_failed")
        f.owner.github = failed_ci
        f.owner.relay = lambda _: pytest.fail("a failed CI must not open the Worker transport")
    with pytest.raises((ValueError, HostingError)):
        f.pipeline.run(key)
    assert not list(f.pipeline.plans.glob("*.json"))
    assert f.forge.posts == 0 and f.driver.calls == [] and f.f.record_calls == 0


def test_revocation_between_trigger_and_start_blocks_the_owner_session(flow):
    def changed(*_):
        revoke(flow)
        return "ready"

    flow.pipeline.github_run = changed
    with pytest.raises(ValueError, match="changed or was superseded"):
        flow.pipeline.run(flow.key)
    assert flow.forge.posts == 1 and flow.driver.calls == [] and flow.f.record_calls == 0


def test_unknown_driver_recovers_only_existing_start_without_a_second_post(flow):
    f = flow
    f.driver.statuses = ["unknown", "delivered"]
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    assert f.driver.calls == [(False, False)] and f.f.record_calls == 0
    assert f.pipeline.run(f.key) == {"status": "delivered"}
    assert f.driver.calls == [(False, False), (False, True)] and f.forge.posts == 1 and f.f.record_calls == 1


def test_an_ambiguous_native_result_submission_never_restarts(flow):
    f = flow
    f.driver.statuses = ["delivered"]
    f.f.record_without_commit = True
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    assert f.driver.calls == [(False, False)] and f.f.record_calls == 1 and f.forge.posts == 1


@pytest.mark.parametrize("stop", ["expired", "paused", "revoked"])
def test_terminal_can_be_read_after_authority_closes_without_restart_or_write(flow, stop):
    f = flow
    f.driver.statuses = ["unknown"]
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    f.driver.terminal_readable = True
    if stop == "expired":
        f.clock.value = f.f.permit["expires_at"] + 1
    elif stop == "paused":
        f.f.paused = True
    else:
        revoke(f)
        (f.f.root / "permits" / (f.f.target["attempt"] + ".json")).unlink()
    assert f.pipeline.run(f.key) == {"status": "terminal_read_only", "phase": "settled", "outcome": "success"}
    assert f.driver.calls == [(False, False)] and f.f.record_calls == 0 and f.forge.posts == 1
    assert f.driver.reads == [f.f.target["attempt"]]



def test_fixed_readback_does_not_load_authority_or_write_ports(flow, monkeypatch):
    f = flow
    f.driver.statuses = ["unknown"]
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    plan = f.pipeline.plans / f"{digest(f.key)}.json"
    original = plan.read_bytes()
    f.driver.terminal_readable = True
    f.clock.value = f.f.permit["expires_at"] + 1
    f.f.paused = True
    revoke(f)
    (f.f.root / "permits" / (f.f.target["attempt"] + ".json")).unlink()
    monkeypatch.setattr(f.driver, "bridge", lambda: pytest.fail("readback must not open a Lucy bridge"))
    monkeypatch.setattr(orchestration, "installed_pipeline", lambda: pytest.fail("readback must not open issuance"))
    monkeypatch.setattr(orchestration, "installed_readback", lambda key: orchestration.readback(
        key, f.pipeline.plans, f.driver, anchor=f.f.root))
    stdout = BytesIO()
    assert orchestration.serve(["readback"], BytesIO(canonical(f.key)), stdout) is False
    assert stdout.getvalue().strip() == canonical({"status": "terminal_read_only", "phase": "settled", "outcome": "success"})
    assert f.driver.calls == [(False, False)] and f.f.record_calls == 0 and f.forge.posts == 1
    assert plan.read_bytes() == original


def test_readback_without_plan_or_matching_candidate_does_not_open_ssh(flow):
    f = flow
    assert orchestration.readback(f.key, f.pipeline.plans, f.driver, anchor=f.f.root) == {"status": "run_unconfirmed"}
    f.driver.statuses = ["unknown"]
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    plan = f.pipeline.plans / f"{digest(f.key)}.json"
    replacement = {"approval_ref": f.key["approval_ref"], "head": "9" * 40}
    data = source.private_document(plan, os.geteuid(), anchor=f.f.root)
    different_plan = f.pipeline.plans / f"{digest(replacement)}.json"
    different_plan.write_bytes(canonical({**data, "key": replacement}))
    different_plan.chmod(0o600)
    assert orchestration.readback(replacement, f.pipeline.plans, f.driver, anchor=f.f.root) == {
        "status": "run_unconfirmed"
    }
    assert not f.driver.reads and f.f.record_calls == 0 and f.forge.posts == 1


@pytest.mark.parametrize("flow", ["original_instruction"], indirect=True)
def test_progress_alone_or_resolution_by_requester_cannot_satisfy_original_instruction(flow):
    f = flow
    resolution = f.f.events.pop(1)
    with pytest.raises(ValueError, match="absent or ambiguous"):
        f.owner.build(f.key)
    resolution["actor"] = OWNER
    f.f.events.insert(1, resolution)
    with pytest.raises(ValueError, match="original human resolution"):
        f.owner.build(f.key)
    assert f.forge.posts == 0


@pytest.mark.parametrize("change", ["unrelated", "text", "goal", "source-ref", "create-event", "scope"])
def test_native_resolve_content_is_part_of_the_human_proof(human_instruction, change):
    f = human_instruction
    key = endow(f, original=True)
    event = f.events[1]
    event_data = event_payload(event)
    resolved = strict_json_loads(event_data["resolution"])
    if change == "unrelated":
        resolved["kind"] = "incident-resolved"
    elif change == "text":
        resolved["source"]["text"] += " tampered"
    elif change == "goal":
        resolved["goal_version"] += 1
    elif change == "source-ref":
        resolved["source_ref"] = "codex:other:turn"
    elif change == "scope":
        resolved["dailycheck_release"]["head"] = "1" * 40
    else:
        resolved["create_event"] = 2
    event_data["resolution"] = canonical(resolved).decode()
    event["payload_json"] = canonical(event_data).decode()
    producer = NativeProducer(f.work, None, None, f.permit["actor_id"], owner=OWNER)
    with pytest.raises(ValueError, match="resolution|create event|digest or locator|scope differs"):
        producer.build(key)


def test_exact_run_failed_never_enters_owner_session(flow):
    f = flow
    f.pipeline.github_run = lambda permit, run: "failed"
    assert f.pipeline.run(f.key) == {"status": "workflow_failed"}
    assert f.forge.posts == 1 and f.driver.calls == []


@pytest.mark.parametrize("withdraw", [False, True])
@pytest.mark.parametrize("reason", ["checks_running", "checks_waiting_jobs"])
def test_ci_wait_automatically_rechecks_the_original_authorization(flow, withdraw, reason):
    original = flow.owner.github
    calls = []
    def checks(head):
        calls.append(head)
        if len(calls) == 1:
            raise HostingError("github_not_ready:" + reason)
        return original(head)
    def wait(seconds):
        flow.clock.sleep(seconds)
        if withdraw:
            revoke(flow)
    flow.owner.github = checks
    flow.pipeline.sleep = wait
    if withdraw:
        with pytest.raises(ValueError, match="changed or was superseded"):
            flow.pipeline.run(flow.key)
        assert len(calls) == 1 and flow.forge.posts == flow.f.record_calls == 0
    else:
        assert flow.pipeline.run(flow.key) == {"status": "delivered"}
        assert calls == [flow.key["head"], flow.key["head"]]
        assert flow.forge.posts == flow.f.record_calls == 1

def test_lost_result_ack_reuses_only_the_original_record_after_revocation(flow):
    f = flow
    def lost_ack(attempt, *, receipt_only=False, started_only=False):
        if not receipt_only:
            f.driver.calls.append((receipt_only, started_only))
            f.f.bridge.receive_result(f.f.notice)
            return {"status": "unknown"}
        assert f.f.bridge.read_recorded_result(attempt)["outcome"] == "success"
        f.driver.calls.append((receipt_only, started_only))
        return {"status": "delivered"}

    f.driver.run = lost_ack
    assert f.pipeline.run(f.key) == {"status": "run_unconfirmed"}
    revoke(f)
    assert f.pipeline.run(f.key) == {"status": "delivered"}
    assert f.pipeline.run(f.key) == {"status": "delivered"}
    assert f.driver.calls == [(False, False), (True, False)]
    assert f.forge.posts == f.f.record_calls == 1


def test_a_negated_or_quoted_reply_does_not_supply_positive_scope(fixture):
    f = fixture
    key = endow(f, original=False)
    raw = f"Do not run this example:\ndailycheck-production-release {key['head']}\n".encode()
    sha = hashlib.sha256(raw).hexdigest()
    blob = f.work.state / "store" / "sha256" / sha[:2] / sha
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(raw)
    blob.chmod(0o444)
    f.artifact.update(sha256=sha, path=str(blob))
    producer = NativeProducer(f.work, None, None, f.permit["actor_id"], owner=OWNER)
    with pytest.raises(ValueError, match="lacks exact production scope"):
        producer.build(key)

@pytest.mark.parametrize("flow", ["projected_instruction"], indirect=True)
@pytest.mark.parametrize("fault", ["wrong_source", "wrong_sha", "wrong_base", "wrong_tree", "owner_bound",
                                  "duplicate", "unreviewed_control", "revoked_before_binding", "missing", "ambiguous_receipt",
                                  "new_decision", "original_wrong_head", "extend_original_deadline"])
def test_binding_refuses_wrong_evidence_or_unreviewed_changes(flow, fault):
    f = flow.f
    row = flow.projection
    packet = strict_json_loads(event_payload(row)["resolution"])
    if fault == "wrong_source":
        packet["source_event_sha256"] = "1" * 64
    elif fault == "wrong_sha":
        packet["acceptance_sha256"] = "2" * 64
    elif fault in ("wrong_base", "wrong_tree"):
        packet[fault.split("_")[1]] = "3" * 40
    elif fault == "owner_bound":
        row["actor"] = OWNER
    elif fault == "duplicate":
        f.event("human resolve", event_payload(row), actor="human")
    elif fault == "unreviewed_control":
        consult = next(e for e in f.events[2:] if e["command"] == "human resolve" and e != row)
        update_resolution(consult, "合成变更，撤回刚才的授权。")
    elif fault == "revoked_before_binding":
        earlier = next(e for e in f.events[2:] if e["command"] == "human resolve" and e != row)
        update_resolution(earlier, {"kind": "dailycheck_release_revocation",
                                    "source_event_seq": packet["source_event_seq"]})
        packet["reviewed_history_sha256"] = source.release_review_digest(f.events[2:f.events.index(row)], f.decisions)
    elif fault == "missing":
        f.events.remove(row)
    elif fault == "ambiguous_receipt":
        earlier = next(e for e in f.events if e["command"] == "progress"
                       and event_payload(e).get("progress_artifact") != f.artifact["artifact_id"])
        earlier["payload_json"] = canonical(event_payload(earlier) | {
            "progress_artifact": f.artifact["artifact_id"],
        }).decode()
    elif fault in ("original_wrong_head", "extend_original_deadline"):
        original = f.events[1]
        original_packet = strict_json_loads(event_payload(original)["resolution"])
        if fault == "original_wrong_head":
            original_packet["dailycheck_release"] = {"action": source.SCOPE, "head": "4" * 40}
        else:
            original_packet["dailycheck_release"] = {
                "action": source.SCOPE, "head": f.target["head"], "expires_at": f.permit["expires_at"] - 1,
            }
            packet["expires_at"] = f.permit["expires_at"]
        update_resolution(original, original_packet)
        packet["source_event_sha256"] = lucy.instruction_event_digest(original)
    else:
        f.decisions.append({**f.decisions[-1], "decision_seq": 3, "text": "暂停发布"})
    update_resolution(row, packet)
    flow.owner.relay = lambda _: pytest.fail("invalid binding must not open the Worker transport")
    with pytest.raises(ValueError):
        flow.pipeline.run(flow.key)
    assert flow.forge.posts == f.record_calls == 0
    assert not flow.driver.calls


@pytest.mark.parametrize("stop", ["expired", "revoked"])
@pytest.mark.parametrize("phase", ["rolled_back", "settled"])
def test_pipeline_reconnects_to_close_only_the_original_terminal(flow, stop, phase):
    flow.driver.statuses = ["unknown"]
    assert flow.pipeline.run(flow.key) == {"status": "run_unconfirmed"}
    verdict = flow.f.bridge.approval_verdict(flow.f.query())
    assert verdict["active"] is True
    flow.f.intent.update(start_intent_at=verdict["checked_at"], approval_verdict=verdict)
    flow.f.terminal(phase)
    flow.f.status["finished_at"] = flow.clock()
    flow.driver.terminal_available = True
    if stop == "expired":
        flow.clock.value = flow.f.permit["expires_at"] + 1
    else:
        revoke(flow)
    assert flow.pipeline.run(flow.key) == {"status": "delivered"}
    assert flow.pipeline.run(flow.key) == {"status": "delivered"}
    assert flow.driver.calls == [(False, False)]
    assert flow.f.record_calls == flow.forge.posts == 1
