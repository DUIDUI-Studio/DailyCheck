"""Recognize commits that can advance GitHub without replacing the runtime."""

import argparse
import json
from pathlib import Path

from scripts.prod_agent.relay_git import git
from scripts.prod_agent.relay_protocol import hex_id, require


def _regular_changes(repo, base, head):
    require(hex_id(base, 40) and hex_id(head, 40), "invalid documentation commit")
    delta = git(repo, "diff-tree", "--no-commit-id", "-r", "--raw", "--no-renames",
                "-z", base, head, "--")
    records = delta.split(b"\0")
    require(records[-1] == b"" and len(records) > 1 and len(records) % 2 == 1,
            "missing documentation diff")
    paths = set()
    for metadata, path in zip(records[0:-1:2], records[1:-1:2], strict=True):
        modes = metadata.split()
        require(len(modes) == 5 and modes[0] in {b":000000", b":100644"}
                and modes[1] in {b"000000", b"100644"} and modes[4] in {b"A", b"D", b"M"},
                "change includes special file modes")
        paths.add(path.decode("utf-8"))
    return sorted(paths)


def document_paths(repo, base, head):
    """Return eligible paths, or fail closed on empty or mixed changes."""
    paths = _regular_changes(repo, base, head)
    require(all(path in {"README.md", "CHANGELOG.md"} or (
        path.startswith("docs/") and path.endswith(".md")
        and path != "docs/ARCHITECTURE_MAP.md"
        and not path.startswith("docs/integrations/dailycheck-mcp/")
    ) for path in paths), "change includes non-documentation content")
    return paths


def _ci_maintenance_path(path):
    return path in {
        ".github/workflows/ci.yml", "scripts/check_known_failures.py",
        "scripts/prod_agent/github_readiness.py", "docs/ARCHITECTURE.md",
        "docs/agent-framework/ci-affected-tests-adoption.md",
    } or path.startswith(("scripts/ci/", "tests/"))


def verify_document_history(repo, runtime, base, ci_maintenance=None):
    """Check every main-line step from the actual deployed commit to GitHub base."""
    require(hex_id(runtime, 40) and hex_id(base, 40), "invalid runtime or GitHub base")
    if runtime == base:
        return
    history = git(repo, "rev-list", "--first-parent", base,
                  "^" + runtime, "--").decode("ascii").splitlines()
    require(history and history[0] == base, "documentation history missing")
    first_parent = git(repo, "rev-parse", "--verify", history[-1] + "^1").strip().decode("ascii")
    require(first_parent == runtime, "runtime is not on the protected main lineage")
    if ci_maintenance is not None:
        require(isinstance(ci_maintenance, dict)
                and set(ci_maintenance) == {"from", "to", "paths"}
                and ci_maintenance["from"] == runtime and ci_maintenance["to"] in history,
                "protected CI maintenance identity does not match history")
        paths = _regular_changes(repo, runtime, ci_maintenance["to"])
        require(paths == ci_maintenance["paths"] and all(map(_ci_maintenance_path, paths)),
                "protected CI maintenance changed application content")
        history = history[:history.index(ci_maintenance["to"])]
        runtime = ci_maintenance["to"]
    parent = runtime
    for commit in reversed(history):
        direct_parent = git(repo, "rev-parse", "--verify", commit + "^1").strip().decode("ascii")
        require(direct_parent == parent, "runtime is not on the protected main lineage")
        document_paths(repo, parent, commit)
        parent = commit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("base")
    parser.add_argument("head")
    args = parser.parse_args()
    paths = document_paths(args.repo, args.base, args.head)
    verify_document_history(args.repo, args.base, args.head)
    print(json.dumps({"base": args.base, "head": args.head, "paths": paths}, sort_keys=True))


if __name__ == "__main__":
    main()
