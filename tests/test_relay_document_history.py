"""Keep an application release anchored to the real runtime across doc edits."""

import subprocess

import pytest

from scripts.prod_agent.release_docs import document_paths, verify_document_history


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _commit(repo):
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-qm", "fixture")
    return _git(repo, "rev-parse", "HEAD")


def test_docs_advance_main_without_relabeling_application(tmp_path):
    _git(tmp_path, "init", "--template=")
    code = tmp_path / "app.py"
    code.write_text("VERSION = 1\n")
    runtime = _commit(tmp_path)
    doc = tmp_path / "README.md"
    doc.write_text("# Release notes\n")
    first = _commit(tmp_path)
    doc.write_text("# Updated release notes\n")
    second = _commit(tmp_path)

    assert document_paths(tmp_path, runtime, second) == ["README.md"]
    verify_document_history(tmp_path, runtime, second)
    verify_document_history(tmp_path, first, second)
    verify_document_history(tmp_path, runtime, runtime)

    code.write_text("VERSION = 2\n")
    _commit(tmp_path)
    code.write_text("VERSION = 1\n")
    doc.write_text("# Another revision\n")
    reverted = _commit(tmp_path)
    with pytest.raises(ValueError, match="non-documentation"):
        verify_document_history(tmp_path, runtime, reverted)


@pytest.mark.parametrize("machine_input", ["docs/ARCHITECTURE_MAP.md", "requirements.txt", ".github/workflows/ci.yml"])
def test_machine_input_disqualifies_pure_documentation(tmp_path, machine_input):
    _git(tmp_path, "init", "--template=")
    doc = tmp_path / "README.md"
    doc.write_text("# Original\n")
    base = _commit(tmp_path)
    other = tmp_path / machine_input
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("machine input\n")
    doc.write_text("# Updated\n")
    head = _commit(tmp_path)
    with pytest.raises(ValueError, match="non-documentation"):
        document_paths(tmp_path, base, head)


def test_only_bound_ci_maintenance_can_bridge_runtime(tmp_path):
    _git(tmp_path, "init", "--template=")
    app = tmp_path / "app.py"
    app.write_text("VERSION = 1\n")
    runtime = _commit(tmp_path)
    workflow = tmp_path / ".github/workflows/ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: Test\n")
    adopted = _commit(tmp_path)
    (tmp_path / "README.md").write_text("# Workflow\n")
    base = _commit(tmp_path)
    authority = {"from": runtime, "to": adopted, "paths": [".github/workflows/ci.yml"]}
    verify_document_history(tmp_path, runtime, base, authority)
    with pytest.raises(ValueError, match="non-documentation"):
        verify_document_history(tmp_path, runtime, base)

    app.write_text("VERSION = 2\n")
    unrelated = _commit(tmp_path)
    with pytest.raises(ValueError, match="application content"):
        verify_document_history(tmp_path, runtime, unrelated, {
            **authority, "to": unrelated, "paths": [".github/workflows/ci.yml", "README.md", "app.py"],
        })
