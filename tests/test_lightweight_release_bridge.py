import hashlib
import os
import sqlite3
import subprocess
import threading
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.blue_green.deploy_report import PublicDeployFacts, render_public
from scripts.hosting import strict_json_loads
from scripts.prod_agent import lightweight_release_bridge as bridge
from scripts.prod_agent import lightweight_release_engine as fixed
from scripts.prod_agent import lightweight_release_request as request
from scripts.prod_agent.relay_protocol import canonical, digest, save_file
from tests.test_lightweight_release_lucy import ACTOR, OWNER, RECEIPT, Fixture


def store(path, value):
    path.write_bytes(canonical(value))
    path.chmod(0o600)
    return path


@pytest.fixture
def installed(tmp_path, monkeypatch):
    def prohibit(*args, **kwargs):
        raise AssertionError("offline test has no live transport")

    monkeypatch.setattr(bridge.socket, "socket", prohibit)
    monkeypatch.setattr(bridge.http.client, "HTTPSConnection", prohibit)
    return installation(Fixture(tmp_path, monkeypatch), monkeypatch)


def installation(fixture, monkeypatch, *, report_actor=ACTOR):
    root = fixture.root
    for name in ("permits", "bindings", "admission", "vps"):
        (root / name).mkdir(mode=0o700)
    endpoint = {"host": "synthetic.example.invalid", "user": "operator", "port": 2222,
                "identity": str(store(root / "identity", {})), "known_hosts": str(store(root / "hosts", {}))}
    profile = {"version": 1, "owner": OWNER, "workspace": str(root), "permit_dir": str(root / "permits"),
               "binding_dir": str(root / "bindings"), "result_dir": str(root / "results"),
               "operator_ssh": endpoint, "report_actor_id": report_actor}
    attempt = fixture.target["attempt"]
    permit_path = store(root / "permits" / f"{attempt}.json", fixture.permit)
    binding_path = store(root / "bindings" / f"{attempt}.json", {"attempt": attempt, **asdict(fixture.binding)})
    admission = bridge.admission_identity(fixture.permit, fixture.binding)
    admission_path = store(root / "admission" / f"{attempt}.json", admission)
    owner = bridge.Owner(store(root / "owner.json", profile), anchor=root, work_v2=fixture.work)
    actual_path = bridge.protected_path
    actual_checked = bridge.checked_file
    monkeypatch.setattr(bridge, "protected_path", lambda path, uid, **kwargs:
                        actual_path(path, uid, **({"anchor": root} | kwargs)))
    monkeypatch.setattr(bridge, "checked_file", lambda path, **kwargs:
                        actual_checked(path, **(kwargs | {"anchor": kwargs.get("anchor") or root})))
    return SimpleNamespace(fixture=fixture, owner=owner, endpoint=endpoint, attempt=attempt,
                           permit_path=permit_path, binding_path=binding_path, admission_path=admission_path,
                           vps={"admission_dir": str(root / "admission")}, vps_permits=root / "vps")


def terminal(fixture, phase):
    fixture.terminal(phase)
    if phase != "rejected":
        success = phase == "settled"
        facts = PublicDeployFacts(99, fixture.target["head"], RECEIPT, "2026-12-14T16:00:00Z",
                                  0 if success else 1, "complete" if success else "switch",
                                  "success" if success else "unknown", "undetermined",
                                  "unverifiable", "none" if success else "audit")
        body = render_public(facts)
        fixture.comment["body"] = body
        fixture.report["publication"].update(
            facts=asdict(facts),
            outcome=digest({"target": fixture.target, "payload": request._payload_digest(body), "receipt": RECEIPT}),
        )


def evidence_for(fixture):
    raw = {"start": fixture.intent, "relay": deepcopy(fixture.status),
           "report": {} if fixture.status["phase"] == "rejected" else fixture.report,
           "runtime": fixture.runtime}
    projected = bridge.project_evidence(fixture.target["attempt"], raw)
    return {**projected, "forge": bridge.forge_evidence(projected, fixture)}


class Engine:
    def __init__(self, installed):
        self.f = installed.fixture
        self.permit_dir = installed.vps_permits
        self.notice = self.f.notice
        self.drive_calls = 0
        self.acks = 0
        self.exchange = None
        self.held = False
        self.before_drive = None

    @contextmanager
    def _engine_lock(self):
        assert not self.held
        self.held = True
        try:
            yield
        finally:
            self.held = False

    def check_dispatch_actor(self, permit):
        if permit["actor_id"] != self.f.permit["actor_id"]:
            raise ValueError("incorrect dispatch actor")

    def _drive(self, permit):
        assert self.held
        self.drive_calls += 1
        if self.before_drive:
            self.before_drive()
        approval = self.exchange.callback("approval", bridge.approval_query(permit))
        if not approval["active"]:
            return {"outcome": "waiting"}
        save_file(self._driver_record(permit["target"]["attempt"], "notice"), self.notice)
        return {"outcome": "delivered", "lucy": self._delivery(permit, self.notice)}

    def _delivery(self, permit, notice):
        assert self.held
        ack = self.exchange.callback("result", notice)
        self.acks += 1
        return ack

    def authority_program(self, name):
        assert name in ("release_approval_checker", "release_result_receiver")

    def _claims(self, *, read_only):
        assert read_only
        return BytesIO()

    def _prior_claim(self, con, attempt):
        return self.f.permit, self.f.intent["request_run"], self.f.intent["start_intent_at"], None

    def _driver_record(self, attempt, suffix):
        assert attempt == self.f.target["attempt"]
        return self.permit_dir / f"{attempt}.{suffix}"

    def _read_delivery_file(self, path):
        return strict_json_loads(path.read_bytes())


def link_session(installed, monkeypatch, engine, *, evidence=None, record=None, drop_reply=False,
                 facts_reader=bridge.release_facts):
    calls = []

    @contextmanager
    def broker(profile, exchange, *, ack_only):
        engine.exchange = exchange
        yield

    def reader(attempt):
        calls.append(attempt)
        return evidence() if evidence is not None else evidence_for(installed.fixture)

    @contextmanager
    def session(_ssh):
        owner_to_vps = os.pipe()
        vps_to_owner = os.pipe()
        vps_errors = []

        class Trace:
            def __init__(self, frames, *, owner_side=False):
                self.frames = frames
                self.owner_side = owner_side

            def send(self, value):
                if record is not None:
                    record.append(value)
                if self.owner_side and drop_reply and value["kind"] == "result_reply":
                    raise BrokenPipeError("synthetic disconnect after Lucy ack")
                self.frames.send(value)

            def recv(self, timeout):
                return self.frames.recv(timeout)

        def remote():
            with os.fdopen(owner_to_vps[0], "rb") as source, os.fdopen(vps_to_owner[1], "wb") as sink:
                try:
                    bridge.vps_session(Trace(bridge.Frames(source, sink)), installed.vps, engine,
                                       broker=broker, evidence_reader=reader, facts_reader=facts_reader,
                                       admission=lambda *a, **kw: bridge.admission_binding(
                                           *a, anchor=installed.fixture.root, **kw))
                except Exception as error:
                    vps_errors.append(error)

        worker = threading.Thread(target=remote)
        worker.start()
        try:
            with os.fdopen(vps_to_owner[0], "rb") as source, os.fdopen(owner_to_vps[1], "wb") as sink:
                yield Trace(bridge.Frames(source, sink), owner_side=True)
        finally:
            worker.join(timeout=3)
            assert not worker.is_alive()
            assert not vps_errors or all(isinstance(exc, (ValueError, BrokenPipeError)) for exc in vps_errors)

    monkeypatch.setattr(bridge.FixedSSH, "session", session)
    return calls


@pytest.mark.parametrize("phase", ["settled", "rolled_back", "rejected"])
def test_one_outbound_session_delivers_and_reads_fresh_evidence(installed, monkeypatch, phase):
    terminal(installed.fixture, phase)
    engine = Engine(installed)
    frames = []
    calls = link_session(installed, monkeypatch, engine, record=frames)
    installed.admission_path.unlink()
    assert installed.owner.run(installed.attempt) == {"status": "delivered"}
    assert installed.fixture.record_calls == 1 and engine.drive_calls == engine.acks == 1
    assert calls == [installed.attempt, installed.attempt]
    uploaded = installed.vps_permits / f"{installed.attempt}.json"
    assert bridge.private_object(installed.admission_path) == bridge.admission_identity(
        installed.fixture.permit, installed.fixture.binding)
    assert strict_json_loads(uploaded.read_bytes()) == installed.fixture.permit
    assert uploaded.stat().st_mode & 0o777 == 0o600
    assert len({value["session"] for value in frames}) == 1
    assert [value["kind"] for value in frames] == [
        "open", "approval", "approval_reply", "approval", "approval_reply", "result",
        "evidence", "evidence_reply", "evidence", "evidence_reply", "result_reply", "finish",
    ]
    assert all("body" not in value["payload"].get("forge", {}).get("comment", {})
               for value in frames if value["payload"].get("forge", {}).get("comment"))


def test_same_force_command_reads_only_exact_candidate_facts(installed, monkeypatch):
    frames = []
    engine = Engine(installed)
    facts = {"runtime_base": "a" * 40, "generation": 1, "source": "b" * 64}
    def lookup(received, pr):
        assert received is engine and pr == 17
        return facts
    link_session(installed, monkeypatch, engine, record=frames, facts_reader=lookup)
    assert installed.owner.release_facts(17) == facts
    assert [frame["kind"] for frame in frames] == ["facts", "facts_reply"]
    assert engine.drive_calls == 0 and not list(installed.vps_permits.iterdir())



def test_admission_cannot_replace_the_original_wait_binding(installed, monkeypatch):
    engine = Engine(installed)
    link_session(installed, monkeypatch, engine)
    changed = bridge.admission_identity(installed.fixture.permit, installed.fixture.binding) | {"binding_sha256": "0" * 64}
    store(installed.admission_path, changed)
    assert installed.owner.run(installed.attempt) == {"status": "unknown"}
    assert engine.drive_calls == 0 and not list(installed.vps_permits.iterdir())


def test_started_only_session_cannot_start_an_unclaimed_attempt(installed, monkeypatch):
    engine = Engine(installed)
    engine._prior_claim = lambda con, attempt: None
    calls = link_session(installed, monkeypatch, engine)
    assert installed.owner.run(installed.attempt, started_only=True) == {"status": "unknown"}
    assert engine.drive_calls == 0 and installed.fixture.record_calls == 0 and calls == []
    assert not list(installed.vps_permits.glob("*.json"))


@pytest.mark.parametrize("started", [True, False])
def test_terminal_evidence_recovery_is_read_only_even_when_owner_permit_withdrawn(installed, monkeypatch, started):
    fixture = installed.fixture
    terminal(fixture, "settled")
    engine = Engine(installed)
    if not started:
        engine._prior_claim = lambda con, attempt: None
    engine._engine_lock = lambda: pytest.fail("terminal-read must not acquire the engine writer lock")
    frames = []
    calls = link_session(installed, monkeypatch, engine, record=frames)
    fixture.paused = True
    installed.permit_path.unlink()
    installed.admission_path.unlink()
    value = installed.owner.read_original_terminal(fixture.permit, run_id=fixture.intent["request_run"])
    if started:
        assert value == {"status": "terminal_read_only", "phase": "settled", "outcome": "success"}
        assert calls == [installed.attempt]
        assert [message["kind"] for message in frames] == ["open", "terminal-evidence"]
    else:
        assert value is None and calls == []
    assert engine.drive_calls == engine.acks == fixture.record_calls == 0



def test_terminal_read_rejects_evidence_for_a_different_run(installed, monkeypatch):
    fixture = installed.fixture
    terminal(fixture, "settled")
    engine = Engine(installed)
    link_session(installed, monkeypatch, engine)
    with pytest.raises(ValueError, match="terminal run differs"):
        installed.owner.read_original_terminal(fixture.permit, run_id=fixture.intent["request_run"] + 1)
    assert engine.drive_calls == engine.acks == fixture.record_calls == 0


def test_local_wait_pause_or_revision_blocks_ssh(installed, monkeypatch):
    def no_ssh(*args):
        pytest.fail("owner attempted an SSH connection without active local approval")

    monkeypatch.setattr(bridge.FixedSSH, "session", no_ssh)
    installed.fixture.paused = True
    with pytest.raises(ValueError, match="inactive"):
        installed.owner.run(installed.attempt)
    installed.fixture.paused = None
    installed.fixture.ticket["revision"] += 1
    with pytest.raises(ValueError, match="current"):
        installed.owner.run(installed.attempt)


def test_pause_between_upload_and_engine_start_refuses_grant(installed, monkeypatch):
    engine = Engine(installed)
    engine.before_drive = lambda: setattr(installed.fixture, "paused", True)
    link_session(installed, monkeypatch, engine)
    assert installed.owner.run(installed.attempt) == {"status": "waiting"}
    assert installed.fixture.record_calls == engine.acks == 0


def test_revoked_vps_admission_fences_a_positive_owner_verdict(installed, monkeypatch):
    engine = Engine(installed)
    engine.before_drive = installed.admission_path.unlink
    link_session(installed, monkeypatch, engine)
    assert installed.owner.run(installed.attempt) == {"status": "unknown"}
    assert engine.drive_calls == 1 and engine.acks == installed.fixture.record_calls == 0
    assert not engine._driver_record(installed.attempt, "notice").exists()


def test_digest_drift_between_two_evidence_reads_does_not_write(installed, monkeypatch):
    terminal(installed.fixture, "settled")
    baseline = evidence_for(installed.fixture)
    drift = deepcopy(baseline)
    drift["forge"]["comment"]["payload_sha256"] = "0" * 64
    snapshots = iter((baseline, drift))
    engine = Engine(installed)
    link_session(installed, monkeypatch, engine, evidence=lambda: next(snapshots))
    with pytest.raises(ValueError, match="evidence changed"):
        installed.owner.run(installed.attempt)
    assert installed.fixture.record_calls == engine.acks == 0


def test_unknown_lucy_ack_resumes_only_with_confirmed_original(installed, monkeypatch):
    terminal(installed.fixture, "settled")
    installed.fixture.drop_ack = True
    engine = Engine(installed)
    calls = link_session(installed, monkeypatch, engine)
    assert installed.owner.run(installed.attempt) == {"status": "unknown"}
    installed.fixture.paused = True
    installed.permit_path.unlink()
    assert installed.owner.bridge().read_recorded_result(installed.attempt)["outcome"] == "success"
    installed.admission_path.unlink()
    assert installed.owner.run(installed.attempt) == {"status": "delivered"}
    assert installed.fixture.record_calls == 1 and engine.drive_calls == 1 and engine.acks == 1
    assert len(calls) == 2


def test_confirmed_record_ack_recovery_never_calls_drive_again(installed, monkeypatch):
    terminal(installed.fixture, "settled")
    engine = Engine(installed)
    calls = link_session(installed, monkeypatch, engine, drop_reply=True)
    with pytest.raises(BrokenPipeError, match="synthetic disconnect"):
        installed.owner.run(installed.attempt)
    assert installed.fixture.record_calls == 1 and engine.drive_calls == 1 and engine.acks == 0
    installed.fixture.paused = True
    installed.permit_path.unlink()
    installed.admission_path.unlink()
    resumed = link_session(installed, monkeypatch, engine)
    assert installed.owner.run(installed.attempt) == {"status": "delivered"}
    assert installed.fixture.record_calls == 1 and engine.drive_calls == 1 and engine.acks == 1
    assert len(calls) == 2 and resumed == []


def test_prior_different_permit_cannot_be_overwritten(installed, monkeypatch):
    other = {**installed.fixture.permit, "expires_at": installed.fixture.permit["expires_at"] + 60}
    remote = store(installed.vps_permits / f"{installed.attempt}.json", other)
    engine = Engine(installed)
    link_session(installed, monkeypatch, engine)
    assert installed.owner.run(installed.attempt) == {"status": "unknown"}
    assert engine.drive_calls == 0 and strict_json_loads(remote.read_bytes()) == other


def test_ssh_uses_one_static_command_without_forwards(installed, monkeypatch):
    read1, write1 = os.pipe()
    read2, write2 = os.pipe()
    observed = []

    def launch(argv, **kwargs):
        observed.append((argv, kwargs))
        return SimpleNamespace(stdout=os.fdopen(read1, "rb"), stdin=os.fdopen(write2, "wb"),
                               wait=lambda *, timeout: 0, poll=lambda: 0)

    monkeypatch.setattr(bridge.subprocess, "Popen", launch)
    try:
        with bridge.FixedSSH(installed.endpoint, anchor=installed.fixture.root).session():
            pass
    finally:
        os.close(write1)
        os.close(read2)
    (argv, kwargs), = observed
    assert argv[-3:] == ["--", "operator@synthetic.example.invalid", bridge.SESSION_COMMAND]
    assert "StrictHostKeyChecking=yes" in argv and "IdentityAgent=none" in argv
    assert "ClearAllForwardings=yes" in argv and "ForwardAgent=no" in argv and "-T" in argv
    assert kwargs["stdin"] == kwargs["stdout"] == subprocess.PIPE


@pytest.mark.parametrize("raw,match", [
    (b'{"truncated":', "ended before newline"),
    (b"x" * (bridge.MAX_EVIDENCE + 1), "too large"),
    (b'{"version":1,"version":2}\n', "duplicate"),
], ids=["truncated", "oversize", "duplicate-key"])
def test_frames_fail_closed_on_truncated_oversize_and_duplicate_keys(raw, match):
    read1, write1 = os.pipe()
    read2, write2 = os.pipe()

    def input_bytes():
        with os.fdopen(write1, "wb") as source:
            try:
                source.write(raw)
            except BrokenPipeError:
                pass

    producer = threading.Thread(target=input_bytes)
    producer.start()
    try:
        with os.fdopen(read1, "rb") as reader, os.fdopen(write2, "wb") as writer:
            with pytest.raises(ValueError, match=match):
                bridge.Frames(reader, writer).recv(1)
    finally:
        producer.join(timeout=2)
        os.close(read2)


def test_frame_session_and_sequence_are_pinned():
    session = "1" * 32
    for other, seq in (("2" * 32, 1), (session, 2), (session, True)):
        with pytest.raises(ValueError, match="session frame"):
            bridge.unpack(bridge.frame(other, seq, "approval_reply", {}), session, 1, ("approval_reply",))


def test_comment_digest_and_private_projection(installed):
    fixture = installed.fixture
    terminal(fixture, "settled")
    fixture.status["private_path"] = "elided"
    fixture.report["publication"]["intent"] = "elided"
    proof = evidence_for(fixture)
    assert b"elided" not in canonical(proof)
    assert proof["forge"]["comment"]["payload_sha256"] == request._payload_digest(fixture.comment["body"])
    assert b"body" not in canonical(proof["forge"])
    client = bridge.Evidence(lambda attempt: proof, installed.owner.permit)
    client.start(installed.attempt)
    path = f"{request.API}/issues/comments/50"
    assert client.get(path)["body"] == fixture.comment["body"]
    proof["forge"]["comment"]["payload_sha256"] = "1" * 64
    with pytest.raises(ValueError, match="comment digest"):
        client.get(path)


def test_evidence_uses_pinned_vps_command_and_keeps_forge_body_off_wire(installed, monkeypatch):
    fixture = installed.fixture
    terminal(fixture, "settled")
    program = fixture.root / "fixed-release"
    program.write_bytes(b"synthetic immutable program")
    program.chmod(0o700)
    pin = hashlib.sha256(program.read_bytes()).hexdigest()
    monkeypatch.setattr(bridge, "FIXED_RELEASE", program)
    monkeypatch.setattr(bridge, "PublicGitHubRead", lambda: fixture)
    seen = []

    def invoke(argv, **kwargs):
        assert argv == [str(program), "evidence"]
        assert strict_json_loads(kwargs["input"]) == {"request_id": installed.attempt}
        seen.append(argv)
        return SimpleNamespace(stdout=canonical({"start": fixture.intent, "relay": fixture.status,
                                                 "report": fixture.report, "runtime": fixture.runtime}))

    monkeypatch.setattr(bridge.subprocess, "run", invoke)
    proof = bridge.vps_evidence(installed.attempt, pin)
    assert b"body" not in canonical(proof["forge"]) and len(seen) == 1
    with pytest.raises(ValueError, match="pin changed"):
        bridge.vps_evidence(installed.attempt, "0" * 64)
    assert len(seen) == 1


def test_with_original_engine_drive_approval_and_delivery(installed, monkeypatch):
    fixture = installed.fixture
    terminal(fixture, "settled")
    engine = Engine(installed)
    implementation = fixed.LightweightReleaseEngine
    engine._claims = lambda **_: sqlite3.connect(":memory:")
    engine._validate_delivery = implementation._validate_delivery
    engine._drive = implementation._drive.__get__(engine)
    engine._delivery = implementation._delivery.__get__(engine)
    engine.current_approval = implementation.current_approval.__get__(engine)
    engine._read_permit_if_present = implementation._read_permit_if_present.__get__(engine)
    engine._authority_verdict = implementation._authority_verdict.__get__(engine)
    monkeypatch.setattr(fixed, "LocalWorker", lambda *args: SimpleNamespace())
    engine._read_permit = lambda attempt: strict_json_loads((engine.permit_dir / f"{attempt}.json").read_bytes())
    engine.authority_program = lambda name: "/synthetic/" + name
    engine.fixture = None
    engine._load_local_record = lambda worker, permit: None
    def publication(envelope, *, frozen):
        assert envelope == {"op": "report_status"} and frozen is True
        return fixture.report

    engine._server = lambda worker, record: SimpleNamespace(
        status=lambda: fixture.status, publication=publication, runtime=lambda role: {
            "sha": fixture.runtime["web_sha"], "identity": fixture.runtime["identity"],
        })


    def execute(attempt, *, discover):
        assert discover and attempt == installed.attempt
        assert engine.current_approval(fixture.permit)
        return fixture.notice

    engine._execute_locked = execute

    def process(argv, *, input, **kwargs):
        mode = {"release_approval_checker": "approval", "release_result_receiver": "result"}[Path(argv[0]).name]
        return SimpleNamespace(stdout=canonical(engine.exchange.callback(mode, strict_json_loads(input))))

    monkeypatch.setattr(fixed, "subprocess", SimpleNamespace(run=process, PIPE=-1, DEVNULL=-3))

    def evidence():
        raw = implementation.terminal_evidence(engine, installed.attempt)
        projected = bridge.project_evidence(installed.attempt, raw)
        return {**projected, "forge": bridge.forge_evidence(projected, fixture)}

    link_session(installed, monkeypatch, engine, evidence=evidence)
    assert installed.owner.run(installed.attempt) == {"status": "delivered"}
    assert fixture.record_calls == 1
    assert engine._driver_record(installed.attempt, "ack").is_file()


def test_vps_checks_dispatch_pin_before_admission(installed, monkeypatch):
    engine = Engine(installed)
    trace = []
    link_session(installed, monkeypatch, engine, record=trace)
    wrong = {**installed.fixture.permit, "actor_id": ACTOR}
    assert wrong["actor_id"] != engine.f.permit["actor_id"]
    with bridge.FixedSSH(installed.endpoint, anchor=installed.fixture.root).session() as channel:
        reply = bridge.owner_session(installed.owner, channel, wrong, installed.fixture.binding)
    assert reply == {"status": "unknown"}
    assert [frame["kind"] for frame in trace] == ["open", "finish"]
    assert not list(engine.permit_dir.iterdir()) and engine.drive_calls == engine.acks == 0


@pytest.mark.parametrize("wrong_destination", [False, True])
def test_public_report_reader_paginates_without_credentials(monkeypatch, wrong_destination):
    from scripts.hosting import HostingError

    route = request.API + "/issues/99/comments"
    seen = []

    class Response(BytesIO):
        status = 200

        def getheader(self, name, default=None):
            assert name == "Link"
            host = "different.invalid" if wrong_destination else "api.github.com"
            if len(seen) == 1:
                return f'<https://{host}{route}?per_page=100&page=2>; rel="next"'
            return default

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "api.github.com" and timeout == 8

        def request(self, method, path, *, headers):
            assert method == "GET" and "Authorization" not in headers
            assert path == f"{route}?per_page=100&page={len(seen) + 1}"
            seen.append(path)

        def getresponse(self):
            return Response(canonical([{"id": len(seen)}]))

        def close(self):
            pass

    monkeypatch.setattr(bridge.http.client, "HTTPSConnection", Connection)
    reader = bridge.PublicGitHubRead()
    with pytest.raises(ValueError, match="unexpected GitHub public read"):
        reader.request("POST", route)
    if wrong_destination:
        with pytest.raises(HostingError, match="invalid_pagination_link"):
            reader.pages(route)
        assert len(seen) == 1
    else:
        assert reader.pages(route) == [{"id": 1}, {"id": 2}]
