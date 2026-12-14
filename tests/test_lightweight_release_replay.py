"""Portable checks for the private replay harness selected by hosted CI."""

import json
import subprocess
from io import BytesIO
from pathlib import Path

import pytest

from tests.lightweight_release_replay import replay


def case(base="a" * 40, head="b" * 40):
    return {
        "number": 1, "baseRefOid": base, "headRefOid": head,
        "mergeCommit": {"oid": head}, "historical_successful_job_ids": {},
        "files": [{"path": "README.md", "changeType": "MODIFIED", "additions": 1, "deletions": 0}],
    }


def test_private_manifest_accepts_synthetic_cases_and_rejects_duplicate_ids():
    sample = case()
    assert replay.load_manifest(BytesIO(json.dumps({"samples": [sample]}).encode())) == [sample]
    with pytest.raises(ValueError, match="case ID"):
        replay.load_manifest(BytesIO(json.dumps({"samples": [sample, sample]}).encode()))
    with pytest.raises(ValueError, match="commit identity"):
        invalid = {**sample, "headRefOid": "--head"}
        replay.load_manifest(BytesIO(json.dumps({"samples": [invalid]}).encode()))


def test_replay_matches_exact_git_tree_and_diff_without_historical_data(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "--quiet", "--template=")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Replay fixture")
    git("config", "core.hooksPath", "/dev/null")
    git("config", "commit.gpgsign", "false")
    doc = tmp_path / "README.md"
    doc.write_text("base\n")
    git("add", "README.md")
    git("commit", "--quiet", "-m", "Synthetic baseline")
    base = git("rev-parse", "HEAD")
    doc.write_text("base\nhead\n")
    git("commit", "--quiet", "-am", "Synthetic change")
    head = git("rev-parse", "HEAD")
    sample = case(base, head)
    facts = replay.git_facts(tmp_path, sample)
    assert facts["inventory_match"] and facts["historical_merge_matches_head"]
    assert facts["merge_base"] == base and facts["head_tree"] == git("rev-parse", "HEAD^{tree}")
    sample["files"][0]["additions"] = 2
    assert replay.git_facts(tmp_path, sample)["inventory_match"] is False


def test_launcher_passes_manifest_via_stdin_and_mounts_sources_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("REPLAY_IMAGE", "fixture-image")
    launcher = Path(replay.__file__).with_name("run.sh")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text("#!/bin/sh\nprintf '%s\\n' aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n")
    fake_docker = fake_bin / "docker"
    fake_docker.write_text('#!/bin/sh\nprintf "%s\\n" "$@"; cat\n')
    for path in (fake_git, fake_docker):
        path.chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
    command = subprocess.run(["sh", str(launcher), str(tmp_path), str(tmp_path)],
                             input="synthetic manifest\n", capture_output=True, text=True, check=True)
    args = command.stdout.splitlines()
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--pull") + 1] == "never"
    assert all(any(f"dst={dest},readonly" in arg for arg in args)
               for dest in ("/replay", "/integration", "/objects"))
    assert "-i" in args and "--read-only" in args and args[-1] == "synthetic manifest"
