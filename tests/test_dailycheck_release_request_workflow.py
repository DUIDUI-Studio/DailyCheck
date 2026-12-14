import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.ci.select_affected_tests import map_path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/dailycheck-release-request.yml"


@pytest.fixture(scope="module")
def workflow():
    # BaseLoader keeps the GitHub Actions key "on" as a string.
    return yaml.load((ROOT / WORKFLOW).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_release_request_workflow_is_scoped_and_has_no_permissions(workflow):
    assert workflow["permissions"] == {}
    assert set(workflow["on"]) == {"workflow_dispatch"}
    dispatch_inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert set(dispatch_inputs) == {"request_id"}
    assert dispatch_inputs["request_id"]["required"] == "true"
    assert dispatch_inputs["request_id"]["type"] == "string"

    assert set(workflow["jobs"]) == {"request"}
    job = workflow["jobs"]["request"]
    assert job["if"] == "github.repository_id == '1448986421' && github.ref == 'refs/heads/main'"
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["timeout-minutes"] == "2"
    assert set(job) == {"if", "runs-on", "timeout-minutes", "steps"}
    step, = job["steps"]
    assert set(step) == {"name", "env", "shell", "run"}
    assert step["env"] == {"REQUEST_ID": "${{ inputs.request_id }}"}
    assert step["shell"] == "bash"


@pytest.mark.parametrize(("request_id", "expected_exit"), [
    ("0123456789abcdef" * 2, 0),
    ("", 1),
    ("a" * 31, 1),
    ("a" * 33, 1),
    ("A" + "0" * 31, 1),
    ("g" + "0" * 31, 1),
    ("0" * 32 + "\n", 1),
])
def test_release_request_runs_the_workflows_bash_validation(workflow, request_id, expected_exit):
    step, = workflow["jobs"]["request"]["steps"]
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        env={"REQUEST_ID": request_id},
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == expected_exit
    assert result.stderr == ("Invalid release request ID\n" if expected_exit else "")
    assert result.stdout == ""


def test_release_request_workflow_selects_its_offline_contract(tmp_path):
    selected, reason = map_path(ROOT, WORKFLOW)
    assert Path(__file__).relative_to(ROOT).as_posix() in selected
    assert reason == f"ci_workflow:{WORKFLOW}"
    assert map_path(tmp_path, WORKFLOW) == (None, None)
