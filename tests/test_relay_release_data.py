"""Target-bound local admission handoff into the existing protected relay."""
from __future__ import annotations

import hashlib
import json
import os
import time

import pytest

from scripts.prod_agent import relay_git
from scripts.prod_agent.relay_protocol import canonical
from scripts.prod_agent.relay_vps import Server
from tests import test_relay_integration

relay = test_relay_integration.relay


@pytest.fixture(autouse=True)
def preserve_test_environment():
    original = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(original)


def _release_data(path, target, ci="f" * 64):
    profile = path.read_bytes()
    return {
        "target": target,
        "runtime_base": target["base"],
        "ci": ci,
        "profile_sha256": hashlib.sha256(profile).hexdigest(),
        "permit_sha256": "a" * 64,
        "verified_receipt_sha256": ci,
    }


def _wait(server, phase):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        row = server.status()
        if row["phase"] == phase:
            return row
        time.sleep(.05)
    pytest.fail(f"expected {phase}; latest phase was {row['phase']}")


def test_stage_child_uses_authorized_target_and_same_profile(relay):
    profile_path = relay.root / "vps.json"
    profile = json.loads(profile_path.read_bytes())
    profile["target"] = {**relay.expected, "attempt": "5" * 32}
    profile_path.write_bytes(canonical(profile))
    profile_path.chmod(0o600)
    profile_hash = hashlib.sha256(profile_path.read_bytes()).hexdigest()
    release_data = _release_data(profile_path, relay.expected)
    assert release_data["profile_sha256"] == profile_hash

    server = Server(profile_path, relay.root, release_data=release_data)
    incoming = relay.state / "synthetic-fetch"
    incoming.mkdir(mode=0o700)
    repo = relay_git.make_store(incoming / "direct.git", server.seed)
    assert relay_git.fetch(repo, relay.expected, fixture_root=relay.root,
                           url=relay.config["fixture_git_url"], ca=relay.root / "cert.pem")
    response = server.admit_local(repo, authorize=lambda: None)
    assert not list(server.work.glob("*.bundle"))
    assert response == {"phase": "accepted", "target": relay.expected}
    result = _wait(server, "verified")
    assert result["target"] == relay.expected and result["ci"] == release_data["ci"]
    assert result["observed"]["sha"] == relay.expected["head"]
    assert relay.journal() == ["up", "verify", "promote", "switch"]
    assert hashlib.sha256(profile_path.read_bytes()).hexdigest() == profile_hash
    last_stage = json.loads((relay.root / "last_stage_pid.json").read_bytes())
    assert last_stage["operation"] == "green" and last_stage["pid"] != os.getpid()


def test_changed_protected_profile_rejects_release_data_before_admission(relay):
    profile_path = relay.root / "vps.json"
    release_data = _release_data(profile_path, relay.expected)
    profile = json.loads(profile_path.read_bytes())
    profile["report_actor_id"] += 1
    profile_path.write_bytes(canonical(profile))
    profile_path.chmod(0o600)
    with pytest.raises(ValueError, match="protected profile changed since permit verification"):
        Server(profile_path, relay.root, release_data=release_data)
    assert relay.journal() == []
    assert relay.call("status")["phase"] == "absent"


@pytest.mark.parametrize("field,value", [
    ("command", "switch green 100"),
    ("profile_path", "/tmp/attacker-profile.json"),
])
def test_release_data_rejects_caller_paths_and_commands(relay, field, value):
    profile_path = relay.root / "vps.json"
    release_data = _release_data(profile_path, relay.expected)
    release_data[field] = value
    with pytest.raises(ValueError, match="release data shape"):
        Server(profile_path, relay.root, release_data=release_data)
    assert relay.journal() == []
