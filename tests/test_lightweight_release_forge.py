"""Offline checks for the fixed local VPS signer and both source consumers."""

import fcntl
import hashlib
import json
import socket
import subprocess
import time
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from scripts.blue_green import deploy_state as ds
from scripts.blue_green import publication_authority as pub
from scripts.hosting import AccessRole, HostingError, github_ff_payload
from scripts.prod_agent import lightweight_release_forge as forge
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent import lightweight_release_source_admin as admin
from scripts.prod_agent.lightweight_release_engine import LocalWorker
from scripts.prod_agent.lightweight_release_forge_source import FormalSource, register_reader
from scripts.prod_agent.relay_protocol import canonical, digest

NOW = 1_800_000_000
ATTEMPT = "a" * 32
PRIOR = "b" * 32
CONFIG = {"app_id": 31, "app_slug": "synthetic-app", "installation_id": 42,
          "installation_account": "synthetic-org", "report_permission": None}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("forge test attempted a real network connection")

    monkeypatch.setattr(socket, "create_connection", deny)


def write(path, value):
    path.write_bytes(canonical(value))
    path.chmod(0o600)


@pytest.fixture
def candidate(tmp_path):
    root = tmp_path.resolve()
    entry = {"pr": 11, "public": ds.PUBLIC_CODE_HOSTING,
             "source": dict(zip(pub.SOURCE_KEYS, ("github", *pub.GITHUB_SOURCE_IDENTITY, "issue", 12), strict=True)),
             "issue_identities": {"public": {"number": 13, "id": 14}, "source": {"id": 15}}}
    checksum = hashlib.sha256(pub._canonical({"version": 1, "binding": entry}).encode()).hexdigest()
    target = {"pr": 11, "pr_id": 17, "pr_node": "PR_synthetic", "head": "1" * 40, "base": "2" * 40,
              "tree": "3" * 40, "ref": "refs/heads/fix/synthetic", "attempt": ATTEMPT,
              "source": checksum, "generation": 6}
    permit = {"version": 1, "ticket": "W2-000000-00000000", "approval": "A-" + "4" * 32, "target": target,
              "runtime_base": "5" * 40, "actor_id": 18, "ci_run": 19, "ci_attempt": 2,
              "approved_body_sha256": "6" * 64, "issued_at": NOW - 20, "expires_at": NOW + 100}
    for name in ("permits", "state", "worker", "formal"):
        (root / name).mkdir(mode=0o700)
    write(root / "permits" / f"{ATTEMPT}.json", permit)
    document = {"version": 1, "bindings": [entry]}
    write(root / "formal" / "bindings.json", document)
    source = FormalSource(root / "permits", register_reader(root / "formal", anchor=root),
                          [root / "state", root / "worker"], anchor=root)
    return SimpleNamespace(root=root, entry=entry, permit=permit, target=target, source=source, document=document)


class Shim:
    def __init__(self):
        self.calls = []
        self.minted = None
        self.install = {
            "id": CONFIG["installation_id"], "app_id": CONFIG["app_id"], "suspended_at": None,
            "account": {"login": CONFIG["installation_account"]},
            "permissions": {**forge.READ, "contents": "write", "issues": "write"},
        }
        self.app = {"id": CONFIG["app_id"], "slug": CONFIG["app_slug"]}
        self.override = {}

    def jwt(self):
        return "synthetic-jwt"

    def request(self, method, route, bearer, payload=None):
        assert bearer == "synthetic-jwt"
        self.calls.append((method, route, payload))
        if method == "GET":
            return deepcopy(self.app if route == "/app" else self.install)
        assert route == f"/app/installations/{CONFIG['installation_id']}/access_tokens"
        self.minted = payload
        return {
            "token": "synthetic-test-only", "permissions": {**payload["permissions"], "metadata": "read"},
            "repositories": [{"id": release.REPOSITORY_ID, "full_name": release.REPO}],
            "expires_at": datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
            **self.override,
        }


@pytest.mark.parametrize("phase", list(forge.PERMISSIONS))
def test_issues_exact_existing_phase_permissions_and_worker_contract(candidate, phase):
    shim = Shim()
    checks = []

    def check(actual_phase, actual_target):
        assert (actual_phase, actual_target) == (phase, candidate.target)
        checks.append(shim.minted is not None)
        return "stable"

    result = forge.issue({"phase": phase, "target": candidate.target}, CONFIG, SimpleNamespace(check=check),
                         lambda: shim, clock=lambda: NOW)
    assert result == {"phase": phase, "target": candidate.target, "repo_id": release.REPOSITORY_ID,
                      "installation_id": CONFIG["installation_id"], "expires": NOW + 3600,
                      "token": "synthetic-test-only"}
    assert checks == [False, False, True]
    assert shim.minted == {"repository_ids": [release.REPOSITORY_ID], "permissions": forge.PERMISSIONS[phase]}


@pytest.mark.parametrize("field,value", [
    ("repositories", [{"id": 1}]),
    ("permissions", {"contents": "write", "metadata": "read"}),
    ("expires_at", "2027-01-15T08:00:00"),
    ("token", "synthetic-token\nnot-allowed"),
])
def test_invalid_or_broader_shim_response_is_withheld(candidate, field, value):
    shim = Shim()
    shim.override[field] = value
    with pytest.raises(ValueError):
        forge.issue({"phase": "preflight", "target": candidate.target}, CONFIG,
                    SimpleNamespace(check=lambda *_: "same"), lambda: shim, clock=lambda: NOW)
    assert sum(method == "POST" for method, *_ in shim.calls) == 1


@pytest.mark.parametrize("mutation", ["suspended", "wrong_installation", "wrong_app", "missing_phase_permission"])
def test_unknown_identity_or_permission_denied_before_mint(candidate, mutation):
    shim = Shim()
    if mutation == "suspended":
        shim.install["suspended_at"] = "synthetic-time"
    elif mutation == "wrong_installation":
        shim.install["id"] = 2
    elif mutation == "wrong_app":
        shim.app["id"] = 3
    else:
        del shim.install["permissions"]["contents"]
    with pytest.raises(ValueError):
        forge.app_grant("finalize", candidate.target, CONFIG, shim, lambda: NOW, lambda: None)
    assert not shim.minted


def test_report_default_denied_and_explicit_existing_permission_is_exact(candidate):
    shim = Shim()
    with pytest.raises(ValueError, match="not been verified"):
        forge.app_grant("report", candidate.target, CONFIG, shim, lambda: NOW, lambda: None)
    assert not shim.calls
    forge.app_grant("report", candidate.target, {**CONFIG, "report_permission": "issues"}, shim, lambda: NOW, lambda: None)
    assert shim.minted["permissions"] == {**forge.NARROW, "issues": "write"}


def test_revocation_or_state_change_after_mint_discards_the_grant(candidate):
    shim = Shim()
    with pytest.raises(ValueError, match="authority changed"):
        forge.issue({"phase": "merge-read", "target": candidate.target}, CONFIG,
                    SimpleNamespace(check=lambda *_: "after" if shim.minted else "before"),
                    lambda: shim, clock=lambda: NOW)
    assert sum(method == "POST" for method, *_ in shim.calls) == 1


def test_lost_token_response_never_retries_in_same_call(candidate):
    shim = Shim()
    direct = shim.request

    def lost(*args, **kwargs):
        result = direct(*args, **kwargs)
        if args[0] == "POST":
            raise TimeoutError("synthetic response loss")
        return result

    shim.request = lost
    with pytest.raises(TimeoutError):
        forge.issue({"phase": "preflight", "target": candidate.target}, CONFIG,
                    SimpleNamespace(check=lambda *_: "same"), lambda: shim, clock=lambda: NOW)
    assert sum(method == "POST" for method, *_ in shim.calls) == 1


def test_shim_reads_only_exact_regular_private_pinned_bytes(candidate):
    shim = candidate.root / "shim.py"
    raw = b'def jwt(): return "synthetic"\ndef request(*args): return {}\n'
    shim.write_bytes(raw)
    shim.chmod(0o600)
    spec = {"path": str(shim), "sha256": hashlib.sha256(raw).hexdigest()}
    assert forge.load_shim(spec, anchor=candidate.root).jwt() == "synthetic"
    shim.chmod(0o644)
    with pytest.raises(ValueError):
        forge.load_shim(spec, anchor=candidate.root)
    shim.chmod(0o600)
    shim.write_bytes(raw + b"\n")
    with pytest.raises(ValueError, match="bytes differ"):
        forge.load_shim(spec, anchor=candidate.root)
    link = candidate.root / "link"
    link.symlink_to(shim)
    with pytest.raises(ValueError):
        forge.load_shim({**spec, "path": str(link)}, anchor=candidate.root)


def test_expiry_during_app_lookup_prevents_token_post(candidate):
    shim = Shim()
    checks = iter(("stable", "expired"))
    with pytest.raises(ValueError, match="authority changed"):
        forge.issue({"phase": "preflight", "target": candidate.target}, CONFIG,
                    SimpleNamespace(check=lambda *_: next(checks)), lambda: shim, clock=lambda: NOW)
    assert [call[0] for call in shim.calls] == ["GET", "GET"]


def test_local_worker_pins_real_formal_source_to_its_engine_profile(candidate, monkeypatch):
    profile = {"worker_state": str(candidate.root / "worker"), "worker_binding": str(candidate.root / "state")}
    raw = canonical(profile)
    engine = SimpleNamespace(profile=profile, fixture=candidate.root, profile_sha256=hashlib.sha256(raw).hexdigest())
    worker = LocalWorker(engine, candidate.permit, None, None)
    worker.fixture = None
    monkeypatch.setattr(forge, "installed_source", lambda: (candidate.source, lambda: raw))
    worker.source()
    engine.profile_sha256 = "0" * 64
    with pytest.raises(ValueError, match="profiles differ"):
        worker.source()


def test_admin_and_formal_permit_use_the_same_source_before_and_after_issuance(candidate, monkeypatch):
    import scripts.prod_agent.lightweight_release_engine as engine_module

    state_directory = candidate.root / "state"
    state = ds._empty_state()
    state.update(generation=candidate.target["generation"] - 1, deployed={"sha": candidate.permit["runtime_base"]})
    ds.save_state(state_directory, state)
    monkeypatch.setattr(engine_module, "LightweightReleaseEngine", lambda: SimpleNamespace(state_dir=state_directory))
    permit_path = candidate.root / "permits" / f"{ATTEMPT}.json"
    permit_path.unlink()
    facts = admin.relay_facts(candidate.target["pr"], binding_source=candidate.source)
    assert facts == {"source": candidate.target["source"], "runtime_base": candidate.permit["runtime_base"],
                     "generation": candidate.target["generation"]}
    write(permit_path, candidate.permit)
    assert candidate.source.verify(candidate.target)["source_sha256"] == facts["source"]
    monkeypatch.setattr(admin, "intake_policy", lambda: {})
    with pytest.raises(ValueError, match="fixed candidate binding source is unavailable"):
        admin.installed_binding_port()


def test_formal_registry_interoperates_with_both_legacy_source_locations(candidate):
    state, worker = (candidate.root / kind for kind in ("state", "worker"))
    same = candidate.source.verify(candidate.target)
    assert same["source_sha256"] == candidate.target["source"]
    assert candidate.source("candidate-binding", {"repository_id": release.REPOSITORY_ID, "pr": candidate.target["pr"]}) == {
        key: value for key, value in same.items() if key != "permit_sha256"
    }
    assert not list(state.iterdir()) and not list(worker.iterdir())
    for directory in (state, worker):
        write(directory / "bindings.json", candidate.document)
        assert candidate.source.verify(candidate.target) == same
    for directory in (state, worker):
        conflicting = deepcopy(candidate.document)
        conflicting["bindings"][0]["source"]["number"] += 1
        path = directory / "bindings.json"
        write(path, conflicting)
        with pytest.raises(ValueError, match="conflicts"):
            candidate.source.verify(candidate.target)
        assert json.loads(path.read_bytes()) == conflicting
        write(path, candidate.document)


@pytest.mark.parametrize("change", ["permit", "candidate", "registry", "duplicate"])
def test_rejects_source_authority_drift(candidate, change):
    if change == "permit":
        altered = {**candidate.permit, "target": {**candidate.target, "source": "8" * 64}}
        write(candidate.root / "permits" / f"{ATTEMPT}.json", altered)
    elif change == "candidate":
        candidate.target["head"] = "8" * 40
    elif change == "registry":
        candidate.document["bindings"][0]["issue_identities"]["source"]["id"] = 45
    else:
        candidate.document["bindings"].append(deepcopy(candidate.entry))
    write(candidate.root / "formal" / "bindings.json", candidate.document)
    with pytest.raises((ValueError, HostingError)):
        candidate.source.verify(candidate.target)


def predecessor(candidate):
    old = {**candidate.target, "generation": 5, "attempt": PRIOR, "head": candidate.permit["runtime_base"]}
    return {"generation": 5, "native_queue": None, "lock": None, "last_attempt": None,
            "deployed": {"sha": old["head"], "generation": 5, "pr": old["pr"], "outcome_id": PRIOR},
            "worker_relay": {"target": old, "phase": "settled", "receipt": "synthetic-receipt"},
            "outcomes": {PRIOR: {"attempt_id": PRIOR, "result": "success", "generation": 5, "sha": old["head"],
                                 "pr": old["pr"], "public_receipt": "synthetic-receipt"}},
            "publications": {PRIOR: {"state": "linked", "generation": 5, "comment_id": 71}}}


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(lock={"attempt_id": ATTEMPT}),
    lambda s: s["deployed"].update(sha="9" * 40),
    lambda s: s["worker_relay"].update(receipt="other"),
    lambda s: s["publications"][PRIOR].update(state="uncertain"),
    lambda s: s["deployed"].update(generation=4),
])
def test_unlinked_or_foreign_predecessor_does_not_authorize(candidate, mutate):
    state = predecessor(candidate)
    forge.check_predecessor(state, candidate.permit, False)
    mutate(state)
    with pytest.raises(ValueError):
        forge.check_predecessor(state, candidate.permit, False)


def test_mint_through_existing_local_worker_client_uses_only_private_pipe(candidate, monkeypatch):
    root = candidate.root
    permit = deepcopy(candidate.permit)
    now = int(time.time())
    permit["issued_at"], permit["expires_at"] = now - 20, now + 100
    config = {"worker_state": str(root / "worker"), "worker_binding": str(root / "state"),
              "installation_id": CONFIG["installation_id"], "fixture_curl": "/synthetic/curl"}
    engine = SimpleNamespace(profile=config, fixture=root, authority_program=lambda key: root / "auth")
    worker = LocalWorker(engine, permit, None, None)
    shim = Shim()

    def signer(argv, **kwargs):
        assert argv == [str(root / "auth")] and kwargs["cwd"] == "/"
        value = json.loads(kwargs["input"])
        reply = forge.issue(value, CONFIG, SimpleNamespace(check=lambda *_: "same"), lambda: shim,
                            clock=lambda: NOW)
        reply["expires"] = now + 100
        return subprocess.CompletedProcess(argv, 0, canonical(reply))

    monkeypatch.setattr(subprocess, "run", signer)
    monkeypatch.setattr(LocalWorker, "pinned", lambda self, key: root / key)
    client, expires = worker.client("preflight", AccessRole.READ)
    assert expires > now and client.config.token == "synthetic-test-only"
    assert "synthetic-test-only" not in worker.grants.read_text()


def test_shared_state_lock_denies_nested_signer_call(candidate, monkeypatch):
    state_dir = candidate.root / "state"
    for name in (forge.ENGINE_LOCK, ds.FLOCK_FILENAME):
        path = state_dir / name
        path.touch(mode=0o600)
    engine = SimpleNamespace(profile={"worker_state": str(candidate.root / "worker")}, state_dir=state_dir,
                             fixture=candidate.root, _read_permit=lambda _: candidate.permit,
                             current_approval=lambda _: True, _claims=lambda **kw: None)
    site = forge.Site(engine, candidate.source, lambda: None, clock=lambda: NOW)
    with pytest.raises(ValueError, match="writer lock is not held"):
        site.check("preflight", candidate.target)
    engine._prior_claim = lambda *_: None
    engine._claims = lambda **kw: SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(ds, "load_state", lambda *_args, **_kwargs: predecessor(candidate))
    with (state_dir / forge.ENGINE_LOCK).open("rb") as active:
        fcntl.flock(active, fcntl.LOCK_EX)
        assert len(site.check("preflight", candidate.target)) == 64
        engine.current_approval = lambda _: False
        with pytest.raises(ValueError, match="approval is inactive"):
            site.check("preflight", candidate.target)
        engine.current_approval = lambda _: True
        with (state_dir / ds.FLOCK_FILENAME).open("rb") as exclusive:
            fcntl.flock(exclusive, fcntl.LOCK_EX)
            with pytest.raises(BlockingIOError):
                site.check("preflight", candidate.target)


def verified_phase(candidate):
    evidence = {"sha": candidate.target["head"], "route": "green", "identity": "9" * 64}
    record = {"ci": "8" * 64, "release_data": {"synthetic": True}}
    row = {"phase": "verified", "target": candidate.target, "ci": record["ci"], "fixture": False,
           "release_data": digest(record["release_data"]), "observed": evidence, "observation_seconds": 600,
           "samples": 2, "journal": [{"stage": name, "started_at": NOW - 2, "completed_at": NOW - 1}
                                    for name in (*forge.STAGES, "observe")]}
    state = {"native_queue": None, "generation": candidate.target["generation"], "worker_relay": row}
    server = SimpleNamespace(runtime=lambda _: deepcopy(evidence), owned=lambda actual: actual is state)
    site = SimpleNamespace(server_for=lambda _: (record, server))
    return state, record, server, site


@pytest.mark.parametrize("mutation", ["phase", "intent", "ci", "runtime", "claim", "observation"])
def test_finalize_requires_exact_armed_candidate_preconditions(candidate, mutation):
    state, record, server, site = verified_phase(candidate)
    claim = candidate.permit, 17, NOW - 1, None
    forge.phase_state(site, "finalize", candidate.permit, state, claim)
    row = state["worker_relay"]
    if mutation == "phase":
        row["phase"] = "armed"
    elif mutation == "intent":
        record["pre_arm_at"] = NOW
    elif mutation == "ci":
        row["release_data"] = "0" * 64
    elif mutation == "runtime":
        server.runtime = lambda _: {"sha": candidate.permit["runtime_base"]}
    elif mutation == "claim":
        claim = claim[0], claim[1], None, None
    else:
        row["observation_seconds"] = 599
    with pytest.raises(ValueError):
        forge.phase_state(site, "finalize", candidate.permit, state, claim)


def test_unauthorized_request_fields_and_phase_cannot_reach_shim(candidate):
    def denied(*_):
        pytest.fail("invalid operation reached a protected dependency")

    for value in ({"phase": "preflight", "target": candidate.target, "permissions": {"contents": "write"}},
                  {"phase": "dispatch", "target": candidate.target},
                  {"phase": "preflight", "target": {**candidate.target, "head": "untrusted"}}):
        with pytest.raises((ValueError, HostingError)):
            forge.issue(value, CONFIG, SimpleNamespace(check=denied), denied, clock=lambda: NOW)


def test_source_admin_candidate_query_works_without_permit_and_has_exact_envelope(candidate):
    path = candidate.root / "permits" / f"{ATTEMPT}.json"
    path.unlink()
    pr = candidate.target["pr"]
    query = {"repository_id": release.REPOSITORY_ID, "pr": pr}
    response = candidate.source("candidate-binding", query)
    assert response == {**query, "provider": "github", "source_sha256": candidate.target["source"]}
    assert response["source_sha256"] == pub.resolve_source_binding(candidate.root / "formal", pr).binding_sha256
    with pytest.raises(FileNotFoundError):
        candidate.source("permit-binding", {"request_id": ATTEMPT})
    write(path, candidate.permit)
    assert candidate.source("permit-binding", {"request_id": ATTEMPT}) == {
        **response, "permit_sha256": digest(candidate.permit),
    }
    for invalid in ({**query, "head": candidate.target["head"]}, {**query, "repository_id": 3}):
        with pytest.raises(ValueError):
            candidate.source("candidate-binding", invalid)


def test_original_worker_reconciles_lost_finalize_post_without_resending(candidate):
    """Exercise the unchanged Worker write/reconcile methods with a local fake forge."""
    engine = SimpleNamespace(
        profile={"worker_state": str(candidate.root / "worker"), "worker_binding": str(candidate.root / "state")},
        fixture=candidate.root, current_approval=lambda _: True,
    )
    worker = LocalWorker(engine, candidate.permit, 81, None)
    frozen = {"target": candidate.target, "ci": "synthetic-ci", "ci_evidence": {}}
    write(worker.file, frozen)
    worker.source = lambda: candidate.source.verify(candidate.target)
    worker.preflight = lambda _: frozen["ci"]
    worker.verified = lambda *_: "synthetic-observation"
    now = int(time.time())
    state = {"phase": "verified", "target": candidate.target}
    posts = []

    def ssh(action, **data):
        if action == "status":
            return dict(state)
        if action == "arm":
            state.update(phase="armed", intent="3" * 32, armed_at=now)
        if action == "settle":
            state.update(phase="settlement_pending", remote=data["remote"])
        if action == "confirm":
            state.update(phase="settled", receipt="synthetic-terminal-receipt")
        return dict(state)

    def request(method, path, payload, *, guard_fd, attempt_fd):
        assert method == "POST" and path == "/graphql"
        assert payload == github_ff_payload(candidate.target["base"], candidate.target["head"],
                                           candidate.target["ref"], ATTEMPT)
        assert worker.record()["post_at"] >= now
        posts.append((method, path, guard_fd, attempt_fd))
        raise HostingError("synthetic_response_loss")

    def remote(_, *, merged):
        if not merged:
            return {"merged": False}
        return {"pr_id": candidate.target["pr_id"], "pr_node": candidate.target["pr_node"],
                "head": candidate.target["head"], "main": candidate.target["head"],
                "merged_at": datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z")}

    worker.ssh, worker.remote = ssh, remote
    worker.client = lambda phase, role=AccessRole.READ: (SimpleNamespace(request=request), now + 120)
    assert worker.finalize(7, 8)["phase"] == "settled"
    assert worker.reconcile()["phase"] == "settled"
    assert posts == [("POST", "/graphql", 7, 8)]
