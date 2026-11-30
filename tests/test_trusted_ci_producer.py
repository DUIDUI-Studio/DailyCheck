"""Producer boundary tests. Synthetic facts below test parsers, not isolation.

The opt-in fixture drives the literal approved native workflow entrypoint on the
Coordinator-owned runtime. It is never an application full-suite invocation.
"""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.ci.merge_group import write_preview_report
from scripts.ci.trusted_producer import (
    attest,
    blob_id,
    digest,
    identity,
    make_test_envelope,
    parse_manifest,
    validate_producer,
)

ROOT = Path(__file__).resolve().parents[1]


def test_docs_only_report_skips_smoke_only_for_trusted_selection(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: commands.append(command))
    env = {"HEAD_SHA": "a" * 40}
    with pytest.raises(ValueError, match="authenticated selection"):
        write_preview_report(tmp_path, 63, env, trusted=False, docs_only=True)
    write_preview_report(tmp_path, 63, env, trusted=True, docs_only=True)
    report = (tmp_path / "reports/pr-63/04-local-deploy-preview.md").read_text()
    assert "不适用" in report and "## 3. 启动日志摘要" in report and "## 7. 报告签名" in report
    assert env["HEAD_SHA"] in report and commands == []

    write_preview_report(tmp_path, 64, env, trusted=True)
    assert commands == [["bash", "scripts/agent_framework/preview.sh", "64", "--trusted-ci"]]


def approved():
    raw = (ROOT / "scripts/ci/producer_manifest.json").read_bytes()
    pin = blob_id(raw)
    return parse_manifest(raw, pin), pin


def test_workflow_pins_executed_closure_independently_of_candidate():
    manifest, pin = approved()
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    assert re.findall(r"CI_PRODUCER_MANIFEST_BLOB: ([0-9a-f]{40})", workflow) == [pin, pin]
    assert ".github/workflows/ci.yml" not in manifest["files"]
    assert "scripts/ci/producer_manifest.json" not in manifest["files"]
    for path, expected in manifest["files"].items():
        assert blob_id((ROOT / path).read_bytes()) == expected, path
    value = yaml.load(workflow, Loader=yaml.BaseLoader)
    for context, job in value["jobs"].items():
        native = next(s for s in job["steps"] if s["name"] == "Execute approved isolated native producer")
        assert native["env"]["NATIVE_CONTEXT"] == context
        assert "python3 -I" in native["run"] and "git\", \"cat-file\", \"blob" in native["run"]
        for step in job["steps"]:
            if step is native or "run" not in step:
                continue
            if any(p in step["run"] for p in ("scripts/ci/", "scripts/check_known_failures.py", "scripts/agent_framework/", "venv/bin/", "-m pytest")):
                assert "env.CI_NATIVE_PRODUCER != 'true'" in step.get("if", ""), step["name"]


def synthetic_proof():
    """Parser input only. Actual OS provenance is tested by the opt-in fixture."""
    manifest, pin = approved()
    binding = {"version": 3, "phase": "H", "CI_REPOSITORY": "DUIDUI-Studio/DailyCheck",
               "CI_RUN_ID": "41", "CI_RUN_ATTEMPT": "1", "CI_EVENT": "pull_request",
               "CI_HEAD_SHA": "1" * 40, "CI_EVENT_SHA": "2" * 40, "CI_BASE_SHA": "3" * 40,
               "tested_sha": "1" * 40, "CI_GROUP_SHA": None, "member_manifest_sha256": None,
               "workflow_path": ".github/workflows/ci.yml", "workflow_blob_sha": "4" * 40}
    session = {"schema_version": 1, "pytest_exit": 0, "selected": 2, "selected_unique": 2,
               "completed": 2, "uncompleted": [], "unexpected": [], "failed_nodeids": [], "error_nodeids": [],
               "counts": {"passed": 2, "failed": 0, "skipped": 0, "xfailed": 0, "xpassed": 0, "error": 0}}
    raw = b".. [100%]\n2 passed in 0.01s\n"
    import hashlib

    from scripts.ci.select_affected_tests import digest as selection_digest

    selection_body = {
        "version": 1, "status": "ok", "suite_mode": "explicit_full",
        "base_sha": "3" * 40, "head_sha": "1" * 40, "changed_paths": ["config.py"],
        "selected_paths": ["tests/"], "reasons": ["shared:config.py"], "error": None,
    }
    selection_body["selection_sha256"] = selection_digest({
        k: selection_body[k] for k in (
            "version", "status", "suite_mode", "base_sha", "head_sha",
            "changed_paths", "selected_paths", "reasons",
        )
    })
    capture = {"version": 1, "container_id": "5" * 64, "image": manifest["runtime"]["image"],
               "kind": "pytest", "context": "test", "binding_sha256": digest(binding),
               "native_exit": 0, "stdout_sha256": hashlib.sha256(raw).hexdigest(),
               "session_sha256": digest(session), "exited": True, "removed": True, "oom_killed": False}
    envelope = make_test_envelope(raw, session, capture, binding)
    producer = {"identity": identity(manifest, pin), "test_capture": capture,
                "lint_capture": {**capture, "kind": "lint", "session_sha256": None}, "gates": [],
                "selection": selection_body}
    return manifest, pin, envelope, producer


@pytest.mark.parametrize("damage", ["none", "missing", "manifest", "closure", "runtime", "native",
                                    "stdout", "session", "attempt", "run", "live", "removed", "oom", "lint"])
def test_native_provenance_rejects_foreign_or_rewritten_capture(damage):
    manifest, pin, envelope, producer = synthetic_proof()
    if damage == "missing":
        producer = None
    elif damage in {"manifest", "closure"}:
        producer["identity"][{"manifest": "manifest_blob_sha", "closure": "closure_sha256"}[damage]] = "0" * (40 if damage == "manifest" else 64)
    elif damage == "runtime":
        producer["identity"]["runtime"] = {**manifest["runtime"], "image": "sha256:" + "0" * 64}
    elif damage == "native":
        producer["test_capture"]["native_exit"] = 1
    elif damage in {"stdout", "session"}:
        producer["test_capture"][damage + "_sha256"] = "0" * 64
    elif damage in {"attempt", "run"}:
        envelope["binding"]["CI_RUN_ATTEMPT" if damage == "attempt" else "CI_RUN_ID"] = "2"
    elif damage in {"live", "removed", "oom"}:
        producer["test_capture"][{"live": "exited", "removed": "removed", "oom": "oom_killed"}[damage]] = damage == "oom"
    elif damage == "lint":
        producer["lint_capture"]["native_exit"] = 1
    if damage == "none":
        validate_producer(producer, manifest, pin, envelope, "test")
    else:
        with pytest.raises(ValueError):
            validate_producer(producer, manifest, pin, envelope, "test")


def test_reports_links_exact_native_capture_and_real_gate_exits():
    manifest, pin, envelope, producer = synthetic_proof()
    members = [{"number": 1, "head_sha": "1" * 40, "body_sha256": "6" * 64}]
    test = attest(envelope, members, "test", producer)
    producer = copy.deepcopy(producer)
    producer["gates"] = [{**producer["test_capture"], "kind": kind, "context": "agent-framework-reports",
                          "session_sha256": None} for kind in ("report-generate", "report-verify")]
    validate_producer(producer, manifest, pin, envelope, "agent-framework-reports")
    reports = attest(envelope, members, "agent-framework-reports", producer)
    assert reports["pytest_source"]["artifact_sha256"] == test["artifact_sha256"]
    assert reports["producer"]["test_capture"] == test["producer"]["test_capture"]
    for damage in ("missing", "failed"):
        bad = copy.deepcopy(producer)
        if damage == "missing":
            bad["gates"].pop()
        else:
            bad["gates"][1]["native_exit"] = 1
        with pytest.raises(ValueError):
            validate_producer(bad, manifest, pin, envelope, "agent-framework-reports")


def test_changed_producer_requires_new_explicit_pin():
    manifest, old_pin = approved()
    updated = copy.deepcopy(manifest)
    updated["files"]["scripts/ci/trusted_producer.py"] = "a" * 40
    raw = json.dumps(updated, sort_keys=True).encode()
    with pytest.raises(ValueError, match="unapproved"):
        parse_manifest(raw, old_pin)
    new_pin = blob_id(raw)
    assert parse_manifest(raw, new_pin) == updated
    # Parsing a proposed pin does not install it. The protected policy and
    # approved workflow must both be updated independently after review.
    assert new_pin not in (ROOT / ".github/workflows/ci.yml").read_text()


@pytest.mark.parametrize("attack", ["venv", "system_exit", "os_exit"])
def test_trusted_preview_requires_driver_normal_return(tmp_path, attack):
    repo = tmp_path / "candidate"
    for name in ("scripts/agent_framework/preview.sh", "scripts/dev_smoke_t11_e2e.py"):
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    authority = tmp_path / "authority"
    (authority / "scripts/ci").mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts/ci/trusted_producer.py", authority / "scripts/ci/trusted_producer.py")
    marker = repo / "venv-hit"
    payload = (f"from pathlib import Path\nPath({str(marker)!r}).write_text('imported')\n"
               "print('=== T11 E2E SMOKE PASSED ===')\nraise SystemExit(0)\n")
    if attack == "venv":
        shadow = repo / ".venv/lib/python3.12/site-packages/app.py"
        shadow.parent.mkdir(parents=True)
        shadow.write_text(payload)
        (repo / "app.py").write_text("raise RuntimeError('real candidate app selected')\n")
    elif attack == "system_exit":
        (repo / "app.py").write_text(payload)
    else:
        (repo / "app.py").write_text("import os\nprint('=== T11 E2E SMOKE PASSED ===',flush=True)\nos._exit(0)\n")
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
           "DAILYCHECK_CI_TMP": str(tmp_path), "DAILYCHECK_DB_DIR": str(tmp_path / "db"),
           "DAILYCHECK_CI_AUTHORITY": str(authority)}
    result = subprocess.run(["bash", str(repo / "scripts/agent_framework/preview.sh"), "3", "--trusted-ci"],
                            cwd=repo, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL" in (repo / "reports/pr-3/04-local-deploy-preview.md").read_text()
    if attack == "venv":
        assert not marker.exists()


@pytest.mark.parametrize("body,expected", [
    ("return None", 0),
    ("raise SystemExit(0)", 1),
    ("import os; os._exit(0)", 1),
    ("raise RuntimeError('incomplete')", 1),
])
def test_python_gate_observes_normal_return_not_stdout_or_native_zero(tmp_path, body, expected):
    # Synthetic driver tests the supervisor's call/return contract. The runtime
    # cohort separately executes the real pinned T11 assertions and application.
    repo = tmp_path / "candidate"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/dev_smoke_t11_e2e.py").write_text(
        "def e2e_smoke():\n    print('normal driver completion',flush=True)\n    " + body + "\n")
    result = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/ci/trusted_producer.py"),
                             "python-gate", "--gate", "preview", "--repo", str(repo)],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == expected, result.stdout + result.stderr


def test_trusted_preview_keeps_runtime_dependencies_ahead_of_candidate(tmp_path):
    repo = tmp_path / "candidate"
    for name in ("scripts/agent_framework/preview.sh", "scripts/dev_smoke_t11_e2e.py"):
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    shadow_hit = repo / "shadow-hit"
    selected = repo / "selected-runtime"
    (repo / "flask.py").write_text(
        f"from pathlib import Path\nPath({str(shadow_hit)!r}).write_text('shadow')\nraise SystemExit(0)\n")
    (repo / "app.py").write_text(
        f"import flask\nfrom pathlib import Path\nPath({str(selected)!r}).write_text(flask.__file__)\n"
        "raise RuntimeError('stop after dependency control')\n")
    authority = tmp_path / "authority"
    (authority / "scripts/ci").mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts/ci/trusted_producer.py", authority / "scripts/ci/trusted_producer.py")
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
           "DAILYCHECK_CI_AUTHORITY": str(authority), "DAILYCHECK_CI_TMP": str(tmp_path)}
    result = subprocess.run(["bash", str(repo / "scripts/agent_framework/preview.sh"), "3", "--trusted-ci"],
                            cwd=repo, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1
    assert not shadow_hit.exists()
    assert not Path(selected.read_text()).is_relative_to(repo)


def test_legacy_preview_keeps_direct_driver_and_failure(tmp_path):
    repo = tmp_path / "candidate"
    (repo / "scripts/agent_framework").mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts/agent_framework/preview.sh", repo / "scripts/agent_framework/preview.sh")
    (repo / "scripts/dev_smoke_t11_e2e.py").write_text("print('legacy driver really ran')\nraise SystemExit(1)\n")
    env = {key: value for key, value in os.environ.items() if key != "DAILYCHECK_CI_AUTHORITY"}
    env["DAILYCHECK_CI_TMP"] = str(tmp_path)
    result = subprocess.run(["bash", str(repo / "scripts/agent_framework/preview.sh"), "3"],
                            cwd=repo, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1
    assert "legacy driver really ran" in (tmp_path / "preview-smoke-3.txt").read_text()


@pytest.mark.skipif(not os.environ.get("DAILYCHECK_NATIVE_PRODUCER_FIXTURE_DRIVER"),
                    reason="requires exact Coordinator-owned local runtime grant")
def test_actual_isolated_producer_fixture():
    import runpy

    # The owned driver is kept with command/log evidence, not an installed tool.
    runpy.run_path(os.environ["DAILYCHECK_NATIVE_PRODUCER_FIXTURE_DRIVER"], run_name="__main__")
