"""Offline tests of the fixed issuer transports and their authorization boundaries."""

import json
import socket
import subprocess
from copy import deepcopy
from io import BytesIO

import pytest

from scripts.prod_agent import lightweight_release_issuer as issuer
from scripts.prod_agent import lightweight_release_issuer_ports as ports
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent.relay_protocol import canonical
from tests.test_lightweight_release_issuer import (
    ACTOR,
    ATTEMPT,
    CHECKPOINT,
    OWNER,
    RUN_ID,
    WORKFLOW_BLOB,
    WORKFLOW_ID,
)
from tests.test_lightweight_release_issuer import demo as demo

WORKFLOW_PATH = f"{release.API}/actions/workflows/{WORKFLOW_ID}"


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("issuer transport test attempted network")

    monkeypatch.setattr(socket, "create_connection", deny)


class FakeReader:
    def __init__(self, demo):
        self.demo = demo
        self.lookups = []

    def verify_repository(self):
        return {"id": release.REPOSITORY_ID, "full_name": release.REPO, "default_branch": "main"}

    def get(self, path):
        self.lookups.append(path)
        if path == WORKFLOW_PATH:
            return {"id": WORKFLOW_ID, "path": release.WORKFLOW, "state": "active"}
        if path == f"{release.API}/contents/{release.WORKFLOW}?ref={self.demo.target['base']}":
            return deepcopy(self.demo.workflow)
        if path == f"{release.API}/git/commits/{self.demo.target['head']}":
            return {"sha": self.demo.target["head"], "tree": {"sha": self.demo.target["tree"]}}
        assert path == f"{release.API}/actions/runs/{RUN_ID}"
        return deepcopy(self.demo.run)

    def pages(self, path, *, key, params):
        assert path == WORKFLOW_PATH + "/runs" and key == "workflow_runs"
        assert params == {"branch": "main", "event": "workflow_dispatch", "created": ">=2027-01-15T07:59:50Z"}
        return deepcopy(self.demo.rows)


class FakeActions:
    def __init__(self, demo):
        self.demo = demo
        self.sent = 0
        self.drop = False
        self.actor_id = ACTOR

    def actor(self):
        return self.actor_id

    def dispatch(self, attempt):
        assert attempt == ATTEMPT
        assert (self.demo.journal / f"{ATTEMPT}.post.json").is_file()
        self.sent += 1
        if self.drop:
            raise OSError("synthetic lost HTTP response")
        self.demo.discover()
        return {"status_code": 204}


@pytest.fixture
def actual_port(demo, monkeypatch):
    actors, reader = FakeActions(demo), FakeReader(demo)

    def readiness(client, pr, head, base):
        assert (client, pr, head, base) == (reader, demo.target["pr"], demo.target["head"], demo.target["base"])
        return {
            "pr_id": demo.target["pr_id"], "pr_node": demo.target["pr_node"], "head_ref": demo.target["ref"],
            "head": head, "base": base, "ci": {"run_id": 31, "run_attempt": 2}, "body_sha256": "5" * 64,
        }

    monkeypatch.setattr(ports, "_github_preconditions", readiness)
    port = ports.GitHubPort(
        actors=actors, reader=reader, policy={
            "actor_id": ACTOR, "workflow_id": WORKFLOW_ID, "workflow_blob": WORKFLOW_BLOB, "owner": OWNER,
        }, permits=demo.permits, bindings=demo.bindings, journal=demo.journal, source=demo.source,
        work_v2=demo.work, vps=demo.vps, clock=lambda: demo.now, anchor=demo.root,
    )
    demo.owner.github = issuer.GitHubRequest(port, WORKFLOW_ID, WORKFLOW_BLOB, ACTOR)
    return port, actors, reader


def payload():
    return {"method": "POST", "path": WORKFLOW_PATH + "/dispatches",
            "body": {"ref": "main", "inputs": {"request_id": ATTEMPT}}}


def test_issuer_drives_actual_fixed_port_through_observed_run(demo, actual_port):
    port, actors, _ = actual_port
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_observed", "run_id": RUN_ID}
    assert demo.owner.reconcile(ATTEMPT) == {"status": "dispatch_observed", "run_id": RUN_ID}
    assert actors.sent == 1
    with pytest.raises(ValueError, match="original durable intent"):
        port("dispatch", payload())


def test_unclear_http_fences_direct_and_issuer_replays(demo, actual_port):
    port, actors, _ = actual_port
    actors.drop = True
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_unknown"}
    with pytest.raises(ValueError, match="may already have occurred"):
        port("dispatch", payload())
    assert demo.owner.issue(ATTEMPT) == {"status": "dispatch_unknown"}
    demo.discover()
    assert demo.owner.reconcile(ATTEMPT) == {"status": "dispatch_observed", "run_id": RUN_ID}
    assert actors.sent == 1


@pytest.mark.parametrize("mutate", [
    lambda value: value.update(path="/graphql"),
    lambda value: value.update(method="PATCH"),
    lambda value: value["body"].update(ref="other"),
    lambda value: value["body"]["inputs"].update(extra="synthetic"),
    lambda value: value["body"]["inputs"].update(request_id="../attacker"),
])
def test_dispatch_rejects_nonfixed_target(actual_port, mutate):
    port, actors, reader = actual_port
    body = payload()
    mutate(body)
    with pytest.raises(ValueError):
        port("dispatch", body)
    assert not actors.sent and not reader.lookups


def test_only_matching_approved_preflight_and_repository_reads(demo, actual_port):
    port, actors, reader = actual_port
    with pytest.raises(ValueError, match="preflight target differs"):
        port("preflight", {"request_id": ATTEMPT, "workflow_id": WORKFLOW_ID, "pr": 999,
                           "head": demo.target["head"], "base": demo.target["base"]})
    assert reader.lookups == []
    actors.actor_id = 99
    with pytest.raises(ValueError, match="actor changed"):
        demo.owner.issue(ATTEMPT)
    assert not actors.sent

    actors.actor_id = ACTOR
    assert demo.owner.issue(ATTEMPT)["status"] == "dispatch_observed"
    with pytest.raises(ValueError, match="outside issuer scope"):
        port("read", {"request_id": ATTEMPT, "path": f"{release.API}/issues/123"})
    demo.run["display_title"] = "Unrelated run"
    with pytest.raises(ValueError, match="not the original issuer run"):
        port("read", {"request_id": ATTEMPT, "path": f"{release.API}/actions/runs/{RUN_ID}"})


def test_http_dispatch_never_follows_location_or_retries():
    requests = []

    class Redirect:
        status = 302

    class FakeConnection:
        def request(self, *args, **kwargs):
            requests.append((args, kwargs))

        def getresponse(self):
            return Redirect()

        def close(self):
            pass

    def connection(host, timeout):
        assert host == ports.HOST and timeout == 8
        return FakeConnection()

    actions = ports.ActionsHTTPS("synthetic-token", WORKFLOW_PATH, connect=connection)
    assert actions.dispatch(ATTEMPT) == {"status_code": 302}
    assert len(requests) == 1
    args, kwargs = requests[0]
    assert args == ("POST", WORKFLOW_PATH + "/dispatches")
    assert json.loads(kwargs["body"]) == payload()["body"]
    assert kwargs["headers"]["Authorization"] == "Bearer synthetic-token"


def test_ssh_uses_fixed_command_pinned_host_and_no_forwarding(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    key, known = root / "synthetic key", root / "synthetic host pin"
    for file in (key, known):
        file.write_bytes(b"synthetic fixture only")
        file.chmod(0o600)
    projection = {"version": 1, "permit_sha256": "a" * 64, "binding_sha256": "b" * 64,
                  "checkpoint_id": CHECKPOINT}
    calls = []

    def ssh(argv, **kwargs):
        calls.append(argv)
        assert argv[0:4] == ["/usr/bin/ssh", "-F", "/dev/null", "-T"]
        assert argv[-2] == "synthetic-user@vps.example.invalid"
        assert "BatchMode=yes" in argv and "StrictHostKeyChecking=yes" in argv
        assert "IdentityAgent=none" in argv and "ClearAllForwardings=yes" in argv and "ForwardAgent=no" in argv
        assert f'UserKnownHostsFile="{known}"' in argv and str(key) in argv
        assert json.loads(kwargs["input"]) == {"request_id": ATTEMPT}
        return subprocess.CompletedProcess(argv, 0, canonical(projection))

    monkeypatch.setattr(ports.subprocess, "run", ssh)
    transport = ports.AdmissionSSH({"host": "vps.example.invalid", "user": "synthetic-user", "port": 2222,
                                    "identity": str(key), "known_hosts": str(known)}, anchor=root)
    for mode in ("stage", "verify"):
        assert transport(mode, {"request_id": ATTEMPT}) == projection
        assert calls[-1][-1] == ports.SSH_COMMANDS[mode]
    with pytest.raises(ValueError, match="fixed issuer request"):
        transport("stage", {"request_id": ATTEMPT, "command": "sh"})
    with pytest.raises(ValueError, match="invalid admission SSH operation"):
        transport("arbitrary", {"request_id": ATTEMPT})
    assert len(calls) == 2


def test_forced_ssh_command_maps_only_to_vps_project_and_verify():
    arguments = []

    def serve(argv, stdin, stdout):
        arguments.append(argv)
        assert json.load(stdin) == {"request_id": ATTEMPT}
        assert stdout.getvalue() == b""
        return False

    for command in ports.SSH_COMMANDS.values():
        assert ports.ingress(command, BytesIO(canonical({"request_id": ATTEMPT})), BytesIO(), serve) is False
    for command in ("", "bash", ports.SSH_COMMANDS["stage"] + " extra", ports.SSH_COMMANDS["verify"] + "\n"):
        with pytest.raises(ValueError, match="unrecognized"):
            ports.ingress(command, BytesIO(), BytesIO(), serve)
    assert arguments == [["vps-project"], ["vps-verify"]]


def test_existing_owner_session_uses_the_fixed_bridge():
    from types import SimpleNamespace

    stdin, stdout = BytesIO(), BytesIO()
    expected = "dailycheck-release-owner-session-v1"
    calls = []
    bridge = SimpleNamespace(
        SESSION_COMMAND=expected, Frames=lambda inp, out: (inp, out),
        relay_profile=lambda: {"version": 1},
        vps_session=lambda *args, **kw: calls.append((args, kw)),
    )
    ports.owner_session_ingress(expected, stdin, stdout, bridge=bridge, engine_factory=lambda: "synthetic-engine")
    assert calls == [(((stdin, stdout), {"version": 1}, "synthetic-engine"), {})]
    for command in ports.SSH_COMMANDS.values():
        with pytest.raises(ValueError, match="unrecognized"):
            ports.owner_session_ingress(command, stdin, stdout, bridge=bridge, engine_factory=lambda: None)


def test_release_read_port_uses_the_existing_public_repository_identity():
    from scripts.hosting import AccessRole

    client = ports.release_reader("synthetic-credential")
    assert client.config.role is AccessRole.READ
    assert client.config.repo == release.REPO and client.config.repo_id == release.REPOSITORY_ID
