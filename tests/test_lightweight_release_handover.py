"""The installer only publishes verified files; all runtime routing stays in v13."""
from __future__ import annotations

import shutil
import subprocess
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path

import pytest

from scripts.blue_green import deploy_state as ds
from scripts.prod_agent import lightweight_release_handover as handover
from scripts.prod_agent import lightweight_release_handover_baseline as baseline
from scripts.prod_agent import lightweight_release_handover_dependencies as dependencies
from scripts.prod_agent import relay_git, relay_publication
from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine
from scripts.prod_agent.lightweight_release_handover_baseline import (
    commit_tree,
    maintenance_manifest,
    sha256,
    verify_maintenance_baseline,
)
from scripts.prod_agent.native_pipeline import HELPERS, TOOL_NAMES
from scripts.prod_agent.relay_pipeline import UNITS
from scripts.prod_agent.relay_protocol import canonical, digest, save_file


@pytest.fixture
def repo(tmp_path):
    repository = tmp_path / "objects"
    repository.mkdir()
    relay_git.git(repository, "init", "--template=")
    return repository


def commit(repo, files):
    for path, data in files.items():
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        if path in dependencies.VPS_LAUNCHERS or path in dependencies.OWNER_LAUNCHERS:
            file.chmod(0o755)
    relay_git.git(repo, "add", "-A")
    relay_git.git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "--no-gpg-sign", "-m", "Synthetic commit")
    return relay_git.git(repo, "rev-parse", "HEAD").decode().strip()


def test_exact_maintenance_manifest_checks_real_git_and_content(repo):
    runtime = commit(repo, {"app.py": b"unchanged", "scripts/prod_agent/control.py": b"before"})
    main = commit(repo, {
        "scripts/prod_agent/control.py": b"after", "docs/runbooks/maintenance.md": b"review",
    })
    manifest = maintenance_manifest(repo, runtime, main)
    pin = digest(manifest)
    assert verify_maintenance_baseline(repo, runtime, main, manifest, approved_sha256=pin) == manifest
    change = next(row for row in manifest["changes"] if row["path"].endswith("control.py"))
    assert change["before"]["sha256"] == sha256(b"before")
    assert change["after"]["sha256"] == sha256(b"after")
    with pytest.raises(ValueError, match="approval required"):
        verify_maintenance_baseline(repo, runtime, main, manifest)
    with pytest.raises(ValueError, match="approval required"):
        verify_maintenance_baseline(repo, runtime, runtime, manifest, approved_sha256=pin)
    change["after"]["sha256"] = sha256(b"another blob")
    manifest["changes_sha256"] = digest(manifest["changes"])
    with pytest.raises(ValueError, match="differs from Git"):
        verify_maintenance_baseline(repo, runtime, main, manifest, approved_sha256=digest(manifest))


@pytest.mark.parametrize("path", [
    "app.py", "db/master.py", "mcp_server/config.py", "scripts/hosting.py",
    ".github/workflows/test.yml", "docs/execute.py",
])
def test_maintenance_cannot_approve_application_or_unknown_paths(repo, path):
    runtime = commit(repo, {"README.md": b"fixture"})
    main = commit(repo, {path: b"unapproved path"})
    with pytest.raises(ValueError, match="unapproved runtime path"):
        maintenance_manifest(repo, runtime, main)


CI_YAML = b"""jobs:
  test:
    env:
      CI_PRODUCER_MANIFEST_BLOB: PIN
  agent-framework-reports:
    env:
      CI_PRODUCER_MANIFEST_BLOB: PIN
"""


def ci_files(repo, suffix, *, workflow=CI_YAML, extra_manifest=False, wrong_selector=False):
    selector = b"# selector " + suffix
    pin = relay_git.git(repo, "hash-object", "--stdin", input=selector).strip().decode()
    manifest = canonical({
        "files": {baseline.SELECTOR: "0" * 40 if wrong_selector else pin},
        "runtime": "different" if extra_manifest else "fixture",
    })
    manifest_pin = relay_git.git(repo, "hash-object", "--stdin", input=manifest).strip()
    return {
        baseline.CI_WORKFLOW: workflow.replace(b"PIN", manifest_pin),
        baseline.PRODUCER_MANIFEST: manifest,
        baseline.SELECTOR: selector,
        baseline.SELECTOR_TEST: b"# selector tests " + suffix,
        "docs/ARCHITECTURE.md": b"CI proof " + suffix,
    }


def ci_after(repo, **kwargs):
    return {
        **ci_files(repo, b"after", **kwargs),
        baseline.REQUEST_WORKFLOW: b"name: request fixture",
        baseline.REQUEST_TEST: b"# request workflow contract",
    }


def test_engine_fetch_requires_exact_protected_first_maintenance_pair(repo, tmp_path, monkeypatch):
    runtime = commit(repo, {**ci_files(repo, b"before"), "README.md": b"serving"})
    docs = commit(repo, {"README.md": b"ordinary documentation"})
    docs_head = commit(repo, {"app.py": b"separate candidate over normal documentation"})
    relay_git.git(repo, "checkout", "-b", "first-maintenance", runtime)
    main = commit(repo, ci_after(repo))
    extra = commit(repo, {"docs/runbooks/unreviewed.md": b"extra maintenance content"})
    head = commit(repo, {"app.py": b"candidate, reviewed separately by the normal admission"})
    manifest = maintenance_manifest(repo, runtime, main)
    assert len(manifest["changes"]) == 7
    assert manifest["release_request_ci"]
    seed = tmp_path / "seed.git"
    subprocess.run(["git", "clone", "--bare", "--no-local", str(repo), str(seed)], check=True)
    seed.chmod(0o700)
    state, permits = (tmp_path / name for name in ("state", "permits"))
    for path in (state, permits):
        path.mkdir(mode=0o700)
    ca = tmp_path / "fixture-ca"
    ca.touch(mode=0o600)
    profile_path = tmp_path / "profile.json"
    profile = {"state": str(state), "seed": str(seed), "release_permit_directory": str(permits),
               "release_workflow_id": 5, "release_actor_id": 7, "release_workflow_blob": "a" * 40,
               "fixture_fetch_url": "https://127.0.0.1:1234/objects", "fixture_ca": str(ca),
               "v13_transition": {"baseline": runtime, "baseline_color": "green"}}

    def load_from_local_git(object_store, candidate, **kwargs):
        assert kwargs == {"fixture_root": tmp_path, "url": profile["fixture_fetch_url"], "ca": ca}
        relay_git.check_objects(object_store, candidate)
        return True

    monkeypatch.setattr(relay_git, "fetch", load_from_local_git)

    def fetch(base, config=None):
        save_file(profile_path, {**profile, **(config or {})})
        engine = LightweightReleaseEngine(profile_path, fixture_root=tmp_path)
        selected = docs_head if base == docs else head
        candidate = {"base": base, "head": selected, "tree": commit_tree(repo, selected)}
        with engine._fetch(candidate, runtime) as available:
            assert relay_git.git(available, "cat-file", "-t", selected).strip() == b"commit"

    # Same commit and the existing three-path docs whitelist still work without a proof.
    fetch(runtime)
    fetch(docs)
    with pytest.raises(ValueError, match="non-document changes"):
        fetch(main)
    grant = {"first_maintenance_baseline": {"manifest": manifest, "approved_sha256": digest(manifest)}}
    fetch(main, grant)
    fetch(docs, grant)
    with pytest.raises(ValueError, match="approval required"):
        fetch(extra, grant)
    with pytest.raises(ValueError, match="approval required"):
        fetch(main, {**grant, "v13_transition": {**profile["v13_transition"], "baseline_color": "blue"}})
    modified = deepcopy(manifest)
    modified["changes"][0]["after"]["sha256"] = "d" * 64
    with pytest.raises(ValueError, match="differs from Git"):
        fetch(main, {"first_maintenance_baseline": {"manifest": modified, "approved_sha256": digest(modified)}})


def test_release_request_bootstrap_binds_all_seven_files_and_pins(repo):
    runtime = commit(repo, ci_files(repo, b"before"))
    main = commit(repo, ci_after(repo))
    manifest = maintenance_manifest(repo, runtime, main)
    approved = digest(manifest)
    assert verify_maintenance_baseline(repo, runtime, main, manifest, approved_sha256=approved) == manifest
    assert {row["path"] for row in manifest["changes"]} == set(baseline.CI_BOOTSTRAP)
    ci = manifest["release_request_ci"]
    assert ci["before"]["workflow_blob_sha"] == relay_git.git(
        repo, "rev-parse", f"{runtime}:{baseline.CI_WORKFLOW}",
    ).strip().decode()
    assert ci["after"]["producer_manifest_blob_sha"] == relay_git.git(
        repo, "rev-parse", f"{main}:{baseline.PRODUCER_MANIFEST}",
    ).strip().decode()
    mutated = {**manifest, "release_request_ci": {**ci, "request_workflow_blob_sha": "0" * 40}}
    with pytest.raises(ValueError, match="differs from Git"):
        verify_maintenance_baseline(repo, runtime, main, mutated, approved_sha256=digest(mutated))
    later = commit(repo, {baseline.REQUEST_TEST: b"# changed test bytes"})
    with pytest.raises(ValueError, match="approval required"):
        verify_maintenance_baseline(repo, runtime, later, manifest, approved_sha256=approved)


@pytest.mark.parametrize("path", [
    ".github/workflows/dailycheck-release-request-copy.yml",
    ".github/workflows/dailycheck-release-request.yaml",
    ".github/workflows/sub/dailycheck-release-request.yml",
    ".github/workflow/dailycheck-release-request.yml",
    ".github/workflows/ci-copy.yml",
    "scripts/ci/select_affected_tests_copy.py",
    "tests/test_dailycheck_release_request_workflow_copy.py",
])
def test_release_request_bootstrap_rejects_nearby_paths_even_with_valid_pins(repo, path):
    runtime = commit(repo, ci_files(repo, b"before"))
    main = commit(repo, {**ci_after(repo), path: b"extra file"})
    with pytest.raises(ValueError, match="unapproved runtime path"):
        maintenance_manifest(repo, runtime, main)


@pytest.mark.parametrize(("fault", "reason"), [
    ("missing_test", "exact CI file set"),
    ("missing_selector_test", "exact CI file set"),
    ("extra_docs", "exact CI file set"),
    ("one_ci_pin", "CI dual manifest pins differ"),
    ("other_ci_edit", "outside the two manifest pins"),
    ("producer_runtime", "outside the selector pin"),
    ("wrong_selector", "producer selector blob pin differs"),
])
def test_release_request_bootstrap_rejects_partial_or_broader_ci_change(repo, fault, reason):
    runtime = commit(repo, ci_files(repo, b"before"))
    workflow = CI_YAML
    if fault == "one_ci_pin":
        workflow = workflow.replace(b"PIN", b"0" * 40, 1)
    elif fault == "other_ci_edit":
        workflow = b"name: changed\n" + workflow
    modified = ci_after(repo, workflow=workflow, extra_manifest=fault == "producer_runtime",
                        wrong_selector=fault == "wrong_selector")
    if fault == "missing_test":
        del modified[baseline.REQUEST_TEST]
    elif fault == "missing_selector_test":
        del modified[baseline.SELECTOR_TEST]
    elif fault == "extra_docs":
        modified["docs/runbooks/extra.md"] = b"unreviewed scope"
    main = commit(repo, modified)
    with pytest.raises(ValueError, match=reason):
        maintenance_manifest(repo, runtime, main)


def test_proof_rejects_divergence_and_nonregular_files(repo):
    base = commit(repo, {"README.md": b"base"})
    main = commit(repo, {"README.md": b"main"})
    relay_git.git(repo, "checkout", "--detach", base)
    side = commit(repo, {"README.md": b"side"})
    with pytest.raises(subprocess.CalledProcessError):
        maintenance_manifest(repo, side, main)
    (repo / "docs").mkdir()
    (repo / "docs" / "maintenance.md").symlink_to("../README.md")
    symlink = commit(repo, {})
    with pytest.raises(ValueError, match="non-regular"):
        maintenance_manifest(repo, side, symlink)


def dependency_files():
    files = {path: b"# " + path.encode() for path in handover.MINIMUM_FILES}
    for path in (*dependencies.VPS_LAUNCHERS, *dependencies.OWNER_LAUNCHERS):
        files[path] = (Path(__file__).resolve().parents[1] / path).read_bytes()
    return files


def test_authority_uses_reviewed_tree_not_worktree(repo):
    files = dependency_files()
    head = commit(repo, files)
    manifest = {"authority_commit": head, "authority_tree": commit_tree(repo, head),
                "files": {path: sha256(raw) for path, raw in files.items()}}
    helper = "scripts/blue_green/switch.sh"
    (repo / helper).write_bytes(b"uncommitted other content")
    profile = {"pipeline": {"helpers": {name: manifest["files"][name] for name in HELPERS}}}
    payload = handover.authority_payload(repo, manifest, profile)
    assert payload[helper] == (0o444, files[helper])
    assert payload[handover.LAUNCHER_SOURCE][0] == 0o555
    manifest["files"]["scripts/prod_agent/relay_v13.py"] = "0" * 64
    with pytest.raises(ValueError, match="reviewed pin"):
        handover.authority_payload(repo, manifest, profile)


@pytest.mark.parametrize("missing", [
    "scripts/__init__.py", "scripts/prod_agent/native_ports.py", "scripts/prod_agent/native_queue.py",
    "scripts/prod_agent/native_pipeline.py", "scripts/prod_agent/relay_worker.py",
    "scripts/prod_agent/relay_github.py", "scripts/prod_agent/relay_publication.py",
    "scripts/ci/merge_group.py", "scripts/blue_green/deploy_report.py",
    "scripts/blue_green/publication_authority.py", "scripts/blue_green/up.sh",
    "scripts/blue_green/verify.sh", "scripts/blue_green/promote.sh",
    "scripts/playwright/sim_user.py", "tests/known_failures.txt",
])
def test_missing_reviewed_runtime_dependency_is_rejected(repo, missing):
    files = dependency_files()
    files.pop(missing)
    head = commit(repo, files)
    with pytest.raises(ValueError, match="reviewed authority dependency missing:") as error:
        dependencies.authority_closure(repo, head, commit_tree(repo, head))
    assert missing in str(error.value)


@pytest.mark.parametrize("launcher", sorted(dependencies.VPS_LAUNCHERS))
def test_wrong_authority_directory_is_rejected(repo, launcher):
    files = dependency_files()
    files[launcher] = files[launcher].replace(b"/fixed-authority", b"/authority")
    head = commit(repo, files)
    with pytest.raises(ValueError, match="fixed interpreter or authority contract"):
        dependencies.authority_closure(repo, head, commit_tree(repo, head))


@pytest.mark.parametrize("launcher", sorted(dependencies.OWNER_LAUNCHERS))
def test_owner_launcher_requires_registered_account_home(repo, launcher):
    files = dependency_files()
    files[launcher] = files[launcher].replace(b"pwd.getpwuid(os.geteuid()).pw_dir", b'"/some/untrusted/home"')
    head = commit(repo, files)
    with pytest.raises(ValueError, match="fixed account or interpreter contract"):
        dependencies.authority_closure(repo, head, commit_tree(repo, head))


def test_lazy_local_import_is_included_in_the_exact_manifest(repo):
    files = dependency_files()
    extra = "scripts/prod_agent/fixture_late_dependency.py"
    files["scripts/prod_agent/relay_worker.py"] = b"""def lazy():
    from . import fixture_late_dependency
    return fixture_late_dependency
"""
    files[extra] = b"present = True"
    head = commit(repo, files)
    manifest = {"authority_commit": head, "authority_tree": commit_tree(repo, head),
                "files": {path: sha256(raw) for path, raw in files.items()}}
    profile = {"pipeline": {"helpers": {name: manifest["files"][name] for name in HELPERS}}}
    assert extra in handover.authority_payload(repo, manifest, profile)
    (repo / extra).unlink()
    missing = commit(repo, {})
    with pytest.raises(ValueError, match="authority import missing: scripts.prod_agent.fixture_late_dependency"):
        dependencies.authority_closure(repo, missing, commit_tree(repo, missing))
    manifest["files"].pop(extra)
    with pytest.raises(ValueError, match="runtime closure"):
        handover.authority_payload(repo, manifest, profile)


def test_system_tools_require_all_original_pins(monkeypatch):
    profile = {"control_python": "/fixture/control.py", "pipeline": {
        "app_python": "/fixture/app.py", "tools": dict.fromkeys(TOOL_NAMES, "f" * 64),
    }}
    monkeypatch.setattr(dependencies.shutil, "which", lambda name, path: None if name == "nginx" else "/bin/" + name)
    monkeypatch.setattr(dependencies, "executable_evidence", lambda path: {
        "path": str(path), "resolved": str(path), "sha256": "f" * 64,
    })
    with pytest.raises(ValueError, match="absent: nginx"):
        dependencies.system_evidence(profile)
    monkeypatch.setattr(dependencies.shutil, "which", lambda name, path: "/bin/" + name)
    profile["pipeline"]["tools"]["nginx"] = "0" * 64
    with pytest.raises(ValueError, match="changed: nginx"):
        dependencies.system_evidence(profile)


@pytest.fixture
def installation(tmp_path):
    anchor = tmp_path.resolve()
    return handover.Installation(
        {"scripts/prod_agent/tool.py": (0o444, b"fixture-tool"),
         handover.LAUNCHER_SOURCE: (0o555, b"fixture-launcher")},
        b"fixture-profile", anchor / "authority", anchor / "profile", anchor / "launcher",
        anchor=anchor,
    )


def test_inspect_is_read_only_and_prepare_resumes_before_launcher(installation):
    assert installation.readback(complete=False) == dict(authority=False, profile=False, launcher=False)
    assert list(installation.authority.parent.iterdir()) == []
    boundaries = []

    def interrupted():
        boundaries.append(installation.readback(complete=False))
        if len(boundaries) == 3:
            raise ValueError("interrupted before launcher")

    with pytest.raises(ValueError, match="interrupted"):
        installation.prepare(interrupted, verify_authority=lambda _: None)
    assert installation.readback(complete=False) == dict(authority=True, profile=True, launcher=False)
    assert not installation.launcher.exists()
    inode = installation.authority.stat().st_ino
    assert installation.prepare(lambda: None, verify_authority=lambda _: None) == dict(authority=True, profile=True, launcher=True)
    assert installation.authority.stat().st_ino == inode
    assert installation.prepare(
        lambda: pytest.fail("must not republish"), verify_authority=lambda _: None,
    ) == installation.readback()


def test_import_failure_leaves_protected_launcher_inactive(installation):
    def failed_import(authority):
        assert authority == installation.authority
        assert installation.readback(complete=False) == dict(authority=True, profile=False, launcher=False)
        raise ValueError("missing import fixture")

    with pytest.raises(ValueError, match="missing import"):
        installation.prepare(lambda: None, verify_authority=failed_import)
    assert not installation.profile.exists() and not installation.launcher.exists()
    assert installation.prepare(lambda: None, verify_authority=lambda _: None)["launcher"]


def test_prepare_detects_tampering_and_foreign_slots(installation):
    installation.prepare(lambda: None, verify_authority=lambda _: None)
    installation.profile.write_bytes(b"unexpected")
    with pytest.raises(ValueError, match="profile differs"):
        installation.prepare(lambda: None, verify_authority=lambda _: None)
    assert installation.profile.read_bytes() == b"unexpected"


@pytest.mark.parametrize("directory", [False, True])
def test_publication_never_replaces_a_destination(tmp_path, directory):
    source, destination = (tmp_path / name for name in ("source", "destination"))
    if directory:
        source.mkdir()
        destination.mkdir()
    else:
        source.write_bytes(b"ours")
        destination.write_bytes(b"theirs")
    inode = destination.stat().st_ino
    with pytest.raises(FileExistsError):
        handover._publish_new(source, destination)
    assert destination.stat().st_ino == inode and source.exists()


@pytest.fixture
def settlement():
    previous = {
        "attempt": "a" * 32, "pr": 1, "generation": 2, "head": "b" * 40,
        "base": "c" * 40, "tree": "d" * 40, "ref": "refs/heads/fixture-release",
        "source": "e" * 64, "pr_id": 3, "pr_node": "test",
    }
    attempt = previous["attempt"]
    head = previous["head"]
    receipt = "12345678-1234-5678-1234-567812345678"
    outcome = {
        "attempt_id": attempt, "generation": 2, "pr": 1, "sha": head,
        "hosting": ds.PUBLIC_CODE_HOSTING, "deployment": {
            "provider": "github", "host": "github.com",
            "repository": ds.PUBLIC_CODE_HOSTING["repository"], "pr": 1,
        },
        "result": "success", "rc": 0, "stage": "complete", "verification": "relay",
        "outcome_at": "2001-01-01T00:00:00Z", "public_receipt": receipt, "created_at": 1,
    }
    relay_publication.freeze(outcome)
    row = {
        "target": previous, "phase": "settled", "fixture": False, "receipt": receipt,
        "remote": {"head": head, "main": head, "pr_id": 3, "pr_node": "test",
                   "merged_at": "2001-01-01T00:00:00Z"},
        "observed": {"sha": head, "route": "green", "identity": "f" * 64},
    }
    state = {
        "generation": 2, "lock": None, "native_queue": None, "worker_relay": row,
        "deployed": {"sha": head, "pr": 1, "generation": 2, "outcome_id": attempt},
        "outcomes": {attempt: outcome}, "publications": {},
    }
    projected = relay_publication.projection(state, previous, row)
    state["publications"][attempt] = {
        "generation": 2, "binding_sha256": previous["source"],
        "payload_sha256": outcome["payload_sha256"], "relay_outcome": projected["outcome"],
        "relay_intent": "a" * 32, "comment_id": 17, "state": "linked",
    }
    return state, previous


def test_settlement_preserves_linked_receipt_and_original_route(settlement, tmp_path):
    state, previous = settlement
    target, proof = handover.settled_predecessor(state, tmp_path, previous["head"])
    assert target == previous and proof["comment_id"] == 17
    assert proof["settled_runtime"]["route"] == "green"


@pytest.mark.parametrize("fault", ["guard", "lock", "linked", "outcome", "route"])
def test_preflight_rejects_predecessor_drift(settlement, tmp_path, fault):
    state, previous = settlement
    if fault == "guard":
        (tmp_path / ds.NATIVE_GUARD_FILENAME).symlink_to(Path("missing"))
    elif fault == "lock":
        state["lock"] = {"attempt_id": "foreign"}
    elif fault == "linked":
        state["publications"][previous["attempt"]]["state"] = "uncertain"
    elif fault == "outcome":
        state["deployed"]["outcome_id"] = "foreign"
    else:
        state["worker_relay"]["observed"]["route"] = "blue"
    with pytest.raises(ValueError):
        handover.settled_predecessor(state, tmp_path, previous["head"])



def fixture_site(seed):
    fields = {key: "/fixture/" + key for key in handover.SITE_FIELDS}
    fields.update(seed=str(seed), report_actor_id=12, installation_id=13, release_workflow_id=14, release_actor_id=15)
    return fields


def test_draft_translates_real_legacy_shape_without_promoting_retired_blue(settlement, tmp_path, repo, monkeypatch):
    state, previous = settlement
    old_blue = "a" * 40
    directory, releases = tmp_path / "state", tmp_path / "releases"
    db = tmp_path / "prod-db"
    green_log, blue_log = tmp_path / "green.log", tmp_path / "blue.log"
    fence = directory.parent / "dc102-writer-fence"
    common = (f"WorkingDirectory={releases / previous['head']}\nEnvironment=DAILYCHECK_DB_DIR={db}\n"
              "Environment=DRY_RUN=false\n"
              f"ExecStart=/usr/bin/python3 launch_v13_writer {fence} {db}/master.db green ")
    web, mcp = UNITS["green"]
    greens = {
        web: (f"StandardOutput=append:{green_log}\n" + common
              + f"gunicorn --bind 127.0.0.1:8091 --log {green_log} app\n").encode(),
        mcp: (f"StandardOutput=append:{green_log}\n" + common
              + "DAILYCHECK_ROUTING_WEB_PORT=8091 mcp --host 127.0.0.1 --port 5101\n").encode(),
    }
    legacy = {
        "target": previous, "runtime_base": old_blue, "state": str(directory),
        "authority": str(tmp_path / "legacy-authority"), "release_root": str(releases),
        "baseline_blue": str(releases / old_blue), "seed": str(tmp_path / "legacy-seed"),
        "control_python": "/opt/control/bin/python3", "app_uid": 1000, "verification_uid": 1001,
        "admin_audit_log": str(tmp_path / "admin_audit.log"),
        "routing_mode_proof": True, "hosted_verify": True, "source_db_identity": "6" * 64,
        "pipeline": {"source_db": str(db), "green_access_log": str(green_log), "blue_access_log": str(blue_log)},
        "pr105_transition": {"control_lock_dir": str(tmp_path), "blue_recipes": dict.fromkeys(UNITS["blue"], "1" * 64),
                             "green_recipes": dict.fromkeys(UNITS["green"], "2" * 64)},
        "mcp_order_changes_releases": [previous["head"]],
        "external_warehouse_dbs": {"fixture": str(tmp_path / "warehouse.db")},
        "anonymous_proxy": "http://release-proxy.example.invalid:8080",
        "unused_secret": "never copy arbitrary legacy fields",
    }
    state["worker_relay"]["pr105_green_recipes"] = {name: sha256(raw) for name, raw in greens.items()}
    captured, _ = handover.settled_predecessor(state, directory, previous["head"])
    evidence = {"manifest": {"release_request_ci": {"request_workflow_blob_sha": "7" * 40}},
                "approved_sha256": "8" * 64}
    locks = {"attempt": [1, 2], "global": [1, 3], "writers": [1, 4]}
    args = dict(directory=directory, locks=locks, layout="9" * 64, green_recipes=greens,
                settled_green=handover._settled_green_pins(state))
    profile = handover.draft_profile(legacy, captured, fixture_site(tmp_path / "fresh-seed"), evidence, **args)
    assert profile["runtime_base"] == previous["head"] != legacy["runtime_base"]
    assert profile["baseline_blue"] == profile["baseline_green"] == str(releases / previous["head"])
    assert profile["v13_transition"]["locks"] == locks
    assert profile["v13_transition"]["baseline_mcp_order_changes"] is True
    assert profile["v13_transition"]["green_baseline_recipes"] != legacy["pr105_transition"]["green_recipes"]
    assert profile["v13_transition"]["blue_recipes"] != legacy["pr105_transition"]["blue_recipes"]
    assert profile["seed"] != legacy["seed"] and "unused_secret" not in profile and "pr105_transition" not in profile
    assert profile["external_warehouse_dbs"] == legacy["external_warehouse_dbs"]
    assert profile["anonymous_proxy"] == legacy["anonymous_proxy"]
    successor = {**captured, "head": "2" * 40, "attempt": "3" * 32,
                 "generation": captured["generation"] + 1}
    with pytest.raises(ValueError, match="linked serving target differ"):
        handover.draft_profile(legacy, successor, fixture_site(tmp_path / "fresh-seed"), evidence, **args)
    from scripts.prod_agent import relay_v13_linux as linux

    # Exercise the full proposed packet with fixture-only read ports and real file descriptors.
    payload_source = dependency_files()
    reviewed = commit(repo, payload_source)
    ports = {name: tmp_path / name for name in locks}
    for file in ports.values():
        file.touch()
    legacy["pipeline"].update(unit_directory=str(tmp_path), nginx_conf=str(tmp_path / "nginx.conf"),
                              helpers=dict.fromkeys(HELPERS, "a" * 64))
    raw_legacy = canonical(legacy)
    readable = {handover.STATE_PATH: raw_legacy, tmp_path / "nginx.conf": b"fixture nginx",
                **{tmp_path / name: raw for name, raw in greens.items()}}
    monkeypatch.setattr(handover, "protected_path", lambda path, *args, **kwargs: path)
    monkeypatch.setattr(handover, "read_protected", lambda path, *args, **kwargs: readable[path])
    monkeypatch.setattr(linux, "paths", lambda *args: ports)
    monkeypatch.setattr(linux, "nginx_identity", lambda raw: ("green", "9" * 64))
    monkeypatch.setattr(ds, "load_state", lambda *args, **kwargs: state)
    monkeypatch.setattr(handover, "_verify_fixed_ports", lambda *args: None)
    monkeypatch.setattr(handover, "verify_seed", lambda *args: None)
    monkeypatch.setattr(handover, "_review_payload_runtime", lambda *args: {"fixture": "runtime"})

    @contextmanager
    def fixture_locks(paths):
        with ExitStack() as stack:
            yield {name: stack.enter_context(path.open("rb")).fileno() for name, path in paths.items()}

    monkeypatch.setattr(handover, "_locked_paths", fixture_locks)
    monkeypatch.setattr(handover, "Preflight", lambda *args: type(
        "FixtureReadback", (), {"prove": lambda self, fds: {"observed": captured["head"]}},
    )())
    monkeypatch.setattr(handover, "Installation", lambda *args: pytest.fail("draft must not install"))
    result = handover.generate_draft(repo, reviewed, commit_tree(repo, reviewed), raw_legacy,
                                     fixture_site(tmp_path / "fresh-seed"), evidence)
    assert result["kind"] == "review_draft"
    assert result["manifest_sha256"] == digest(result["manifest"])
    assert result["manifest"]["profile_sha256"] == digest(result["profile"])
    assert result["manifest"]["retired_blue_recipes"] == legacy["pr105_transition"]["blue_recipes"]
    assert result["profile"]["pipeline"]["helpers"] == {name: sha256(payload_source[name]) for name in HELPERS}
    assert not directory.exists()

    greens[mcp] += b"# changed"
    with pytest.raises(ValueError, match="green recipes differ"):
        handover.draft_profile(legacy, captured, fixture_site(tmp_path / "fresh-seed"), evidence, **args)


def test_only_an_independent_complete_seed_with_both_approved_trees_is_accepted(repo, tmp_path, monkeypatch):
    base = commit(repo, {**ci_files(repo, b"before"), "README.md": b"unchanged serving content"})
    base_objects = tmp_path / "base-objects"
    shutil.copytree(repo / ".git/objects", base_objects)
    main = commit(repo, ci_after(repo))
    manifest = maintenance_manifest(repo, base, main)
    legacy_seed, seed, base_only = (tmp_path / name for name in ("legacy.git", "approved.git", "base-only.git"))
    for path in (legacy_seed, seed, base_only):
        path.mkdir()
        relay_git.git(path, "init", "--bare", "--template=")
    monkeypatch.setattr(handover, "protected_path", lambda path, *args, **kwargs: path.resolve())
    legacy = {"seed": str(legacy_seed)}
    profile = {
        "seed": str(seed), "authority": str(handover.FIXED_AUTHORITY), "runtime_base": base,
        "target": {"head": base, "tree": commit_tree(repo, base)},
        "v13_transition": {"baseline": base, "baseline_color": "green"},
        "release_workflow_blob": manifest["release_request_ci"]["request_workflow_blob_sha"],
        "first_maintenance_baseline": {"manifest": manifest, "approved_sha256": digest(manifest)},
    }
    with pytest.raises(subprocess.CalledProcessError):
        handover.verify_seed(profile, legacy)
    shutil.copytree(base_objects, base_only / "objects", dirs_exist_ok=True)
    with pytest.raises(subprocess.CalledProcessError):
        handover.verify_seed({**profile, "seed": str(base_only)}, legacy)
    shutil.copytree(repo / ".git/objects", seed / "objects", dirs_exist_ok=True)
    handover.verify_seed(profile, legacy)
    # The maintenance delta does not mention this blob, so check the actual
    # reachable object set as well as the reviewed delta and its two trees.
    oid = relay_git.git(seed, "rev-parse", base + ":README.md").strip().decode()
    unchanged = seed / "objects" / oid[:2] / oid[2:]
    content = unchanged.read_bytes()
    unchanged.unlink()
    with pytest.raises(subprocess.CalledProcessError):
        handover.verify_seed(profile, legacy)
    unchanged.write_bytes(content)
    with pytest.raises(ValueError, match="independent private seed"):
        handover.verify_seed({**profile, "seed": str(legacy_seed)}, legacy)
    with pytest.raises(subprocess.CalledProcessError):
        relay_git.git(legacy_seed, "cat-file", "-t", base)
    (seed / "objects/info/alternates").write_text(str(legacy_seed / "objects"))
    with pytest.raises(ValueError, match="independent private seed"):
        handover.verify_seed(profile, legacy)


def test_exact_authority_and_candidate_win_over_site_scripts(repo, tmp_path):
    import subprocess
    import sys

    files = dependency_files()
    files["scripts/__init__.py"] = b""
    files["scripts/prod_agent/relay_worker.py"] = b"origin = 'reviewed'\n"
    head = commit(repo, files)
    authority = tmp_path / "authority"
    for name, (_, raw) in dependencies.authority_closure(repo, head, commit_tree(repo, head)).items():
        destination = authority / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
    foreign = tmp_path / "dist-packages" / "scripts"
    foreign.mkdir(parents=True)
    (foreign / "__init__.py").write_text("raise RuntimeError('third-party scripts package selected')\n")
    code = """
import importlib, pathlib, sys
root, site = map(pathlib.Path, sys.argv[1:])
sys.path.insert(0, str(site))
sys.path.insert(0, str(root))
pkg = importlib.import_module("scripts")
worker = importlib.import_module("scripts.prod_agent.relay_worker")
assert pathlib.Path(pkg.__file__).resolve() == (root / "scripts/__init__.py").resolve()
assert worker.origin == "reviewed"
"""
    for root in (repo, authority):
        subprocess.run([sys.executable, "-I", "-B", "-c", code, str(root), str(foreign.parent)], check=True)


@pytest.mark.parametrize("failure", [None, "foreign escrow", "readback drift", "runtime drift",
                                    "final boundary unavailable", "response lost"])
def test_exact_authority_upgrade_exchange_preserves_profile_and_launcher(installation, failure):
    import sys

    from scripts.prod_agent import lightweight_release_authority_upgrade as upgrade

    if sys.platform != "linux":
        pytest.skip("requires Linux renameat2(RENAME_EXCHANGE)")
    installation.prepare(lambda: None, verify_authority=lambda _: None)
    pin = installation.authority.stat().st_ino
    common = (installation.profile, installation.launcher)
    updated = (0o444, b"verified-new-code")
    name = "scripts/prod_agent/tool.py"
    old_payload = {**installation.tree, handover.LAUNCHER_SOURCE: installation.launcher_data}
    new_payload = {**old_payload, name: updated}
    escrow = installation.authority.with_name("escrow")
    updated_slot = handover.Installation(new_payload, b"fixture-profile", escrow, *common, anchor=installation.anchor)
    old_escrow = handover.Installation(old_payload, b"fixture-profile", escrow, *common, anchor=installation.anchor)
    updated_current = handover.Installation(
        new_payload, b"fixture-profile", installation.authority, *common, anchor=installation.anchor)
    unchanged = {file: (file.stat().st_ino, file.read_bytes()) for file in common}
    reads = []
    boundary = {"state": "idle"}

    def verify_boundary():
        reads.append((installation.authority / name).read_bytes())
        if len(reads) > 3:
            pytest.fail("apply rechecked the boundary after committing the exchange")
        if len(reads) == 3:
            assert reads[-1] == updated[1]
            if failure == "final boundary unavailable":
                raise OSError("boundary unavailable")
            if failure == "readback drift":
                return {"state": "changed"}
        return boundary

    def verify_runtime(authority):
        assert (authority / name).read_bytes() == updated[1]
        if failure == "runtime drift" and authority == installation.authority:
            raise ValueError("changed runtime")

    slots = (installation, updated_slot, old_escrow, updated_current)
    observed = iter((boundary, boundary))
    assert upgrade.run_operation("inspect", *slots, lambda: next(observed), verify_runtime) == boundary
    assert not escrow.exists()

    if failure == "foreign escrow":
        updated_slot._publish_tree()
        (escrow / name).chmod(0o644)
        (escrow / name).write_text("unexpected")

    def apply():
        return upgrade.run_operation(
            "apply", *slots, verify_boundary, verify_runtime, inspection_sha256=digest(boundary),
        )

    if failure == "final boundary unavailable":
        with pytest.raises(OSError, match="boundary unavailable"):
            apply()
    elif failure in {"foreign escrow", "readback drift", "runtime drift"}:
        with pytest.raises(ValueError, match="manifest differs|boundary changed|changed runtime"):
            apply()
    elif failure == "response lost":
        from unittest.mock import Mock

        output = Mock()
        output.write.side_effect = BrokenPipeError("reply lost")
        with pytest.raises(BrokenPipeError, match="reply lost"):
            print(apply(), file=output)
        observed = iter((boundary, {"state": "changed"}))
        with pytest.raises(ValueError, match="boundary changed during authority readback"):
            upgrade.run_operation("readback", *slots, lambda: next(observed), verify_runtime)
        observed = iter((boundary, boundary))
        assert upgrade.run_operation("readback", *slots, lambda: next(observed), verify_runtime) == boundary
    else:
        assert apply() == boundary

    if failure in {None, "response lost", "readback drift", "final boundary unavailable"}:
        assert reads == [old_payload[name][1], old_payload[name][1], updated[1]]
    if failure in {None, "response lost"}:
        assert updated_current.readback()["authority"] and old_escrow.readback()["authority"]
        assert escrow.stat().st_ino == pin
    else:
        assert installation.readback()["authority"]
        assert installation.authority.stat().st_ino == pin
        if failure != "foreign escrow":
            assert updated_slot.readback()["authority"]
    assert {file: (file.stat().st_ino, file.read_bytes()) for file in common} == unchanged


def test_authority_upgrade_pins_both_git_packages_and_refuses_helper_changes(repo):
    from scripts.prod_agent import lightweight_release_authority_upgrade as upgrade

    original = dependency_files()
    profile = {"pipeline": {"helpers": {name: sha256(original[name]) for name in HELPERS}}}

    def approved(files):
        head = commit(repo, files)
        return {"authority_commit": head, "authority_tree": commit_tree(repo, head),
                "files": {path: sha256(raw) for path, raw in {**original, **files}.items()}}

    old = approved(original)
    relay = "scripts/prod_agent/relay_v13.py"
    new = approved({relay: b"# updated handoff\n"})
    (repo / relay).write_bytes(b"# dirty bytes\n")
    old_payload = handover.authority_payload(repo, old, profile)
    new_payload = handover.authority_payload(repo, new, profile)
    assert new_payload[relay][1] == b"# updated handoff\n"
    upgrade.verify_packages(old_payload, new_payload)
    with pytest.raises(ValueError, match="launcher"):
        upgrade.verify_packages(old_payload, {**new_payload, handover.LAUNCHER_SOURCE: (0o555, b"other")})

    helper = "scripts/blue_green/switch.sh"
    altered = approved({relay: new_payload[relay][1], helper: b"# changes protected helper\n"})
    with pytest.raises(ValueError, match="helper differs"):
        handover.authority_payload(repo, altered, profile)
