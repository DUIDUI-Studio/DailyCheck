"""Exact, offline proof for the first reviewed maintenance main above serving B."""
from __future__ import annotations

import hashlib
import re
from pathlib import PurePosixPath

from scripts.hosting import strict_json_loads
from scripts.prod_agent import relay_git
from scripts.prod_agent.relay_protocol import digest, hex_id, require

CONTROL_FILES = frozenset({
    "scripts/check_routing_web_rollback.py",
    "deploy/scripts/dailycheck-release-fixed",
    "deploy/scripts/lightweight_release_bridge-owner",
    "deploy/scripts/lightweight_release_bridge-vps-port",
})
RELEASE_DOCS = frozenset({"README.md", "CHANGELOG.md"})
REGULAR_MODES = frozenset({"100644", "100755"})
CI_WORKFLOW = ".github/workflows/ci.yml"
REQUEST_WORKFLOW = ".github/workflows/dailycheck-release-request.yml"
PRODUCER_MANIFEST = "scripts/ci/producer_manifest.json"
SELECTOR = "scripts/ci/select_affected_tests.py"
REQUEST_TEST = "tests/test_dailycheck_release_request_workflow.py"
SELECTOR_TEST = "tests/test_select_affected_tests.py"
CI_BOOTSTRAP = {
    CI_WORKFLOW: "M", REQUEST_WORKFLOW: "A", PRODUCER_MANIFEST: "M", SELECTOR: "M",
    REQUEST_TEST: "A", SELECTOR_TEST: "M", "docs/ARCHITECTURE.md": "M",
}
CI_PATHS = CI_BOOTSTRAP.keys() - {"docs/ARCHITECTURE.md"}
CI_JOBS = re.compile(rb"(?ms)^  (test|agent-framework-reports):[^\n]*\n(.*?)(?=^  [\w-]+:|\Z)")
MANIFEST_PIN = re.compile(rb"(?m)^([ ]+CI_PRODUCER_MANIFEST_BLOB: )([0-9a-f]{40})$")


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _maintenance_path(path):
    if path in CI_PATHS or path in CONTROL_FILES | RELEASE_DOCS:
        return True
    if any(part.startswith(".") for part in PurePosixPath(path).parts):
        return False
    return (
        path.startswith("docs/") and path.endswith(".md")
        or re.fullmatch(r"scripts/(?:prod_agent|blue_green)/[a-zA-Z0-9_]+\.(?:py|sh)", path)
        or re.fullmatch(r"tests/test_(?:lightweight_release|relay)[a-zA-Z0-9_]*\.py", path)
    )


def commit_tree(repo, commit):
    require(hex_id(commit, 40), "full maintenance commit SHA required")
    require(relay_git.git(repo, "cat-file", "-t", commit) == b"commit\n",
            "maintenance pin is not a commit")
    tree = relay_git.git(repo, "rev-parse", commit + "^{tree}").decode("ascii").strip()
    require(hex_id(tree, 40), "Git commit tree is unavailable")
    return tree


def _blob(repo, mode, oid):
    if mode == "000000" and oid == "0" * 40:
        return None
    require(mode in REGULAR_MODES and hex_id(oid, 40), "non-regular maintenance change")
    return {"mode": mode, "oid": oid, "sha256": sha256(relay_git.git(repo, "cat-file", "blob", oid))}


def _ci_pins(repo, changes, end):
    workflow = changes[CI_WORKFLOW][end]["oid"]
    manifest = changes[PRODUCER_MANIFEST][end]["oid"]
    selector = changes[SELECTOR][end]["oid"]
    raw_workflow = relay_git.git(repo, "cat-file", "blob", workflow)
    raw_manifest = relay_git.git(repo, "cat-file", "blob", manifest)
    record = strict_json_loads(raw_manifest)
    require(type(record) is dict and type(record.get("files")) is dict
            and record["files"].get(SELECTOR) == selector, "producer selector blob pin differs")
    jobs = [(job, MANIFEST_PIN.findall(body)) for job, body in CI_JOBS.findall(raw_workflow)]
    pin = manifest.encode("ascii")
    require(sorted(job for job, _ in jobs) == [b"agent-framework-reports", b"test"]
            and all([value for _, value in pins] == [pin] for _, pins in jobs)
            and len(MANIFEST_PIN.findall(raw_workflow)) == 2, "CI dual manifest pins differ")
    return {
        "workflow_blob_sha": workflow, "producer_manifest_blob_sha": manifest,
        "selector_blob_sha": selector,
    }, raw_workflow, record


def _ci_bootstrap_proof(repo, changes, statuses):
    require(statuses == CI_BOOTSTRAP, "release request maintenance must change the exact CI file set")
    indexed = {row["path"]: row for row in changes}
    require(all(blob["mode"] == "100644" for row in changes
                for blob in (row["before"], row["after"]) if blob is not None),
            "release request maintenance changed a protected file mode")
    before, old_workflow, old_manifest = _ci_pins(repo, indexed, "before")
    after, new_workflow, new_manifest = _ci_pins(repo, indexed, "after")
    next_pin = after["producer_manifest_blob_sha"].encode("ascii")
    require(MANIFEST_PIN.sub(lambda match: match[1] + next_pin, old_workflow) == new_workflow,
            "protected CI workflow changed outside the two manifest pins")
    old_manifest["files"][SELECTOR] = after["selector_blob_sha"]
    require(old_manifest == new_manifest, "producer manifest changed outside the selector pin")
    return {"before": before, "after": after, "request_workflow_blob_sha": indexed[REQUEST_WORKFLOW]["after"]["oid"]}


def maintenance_manifest(repo, runtime_base, main_base):
    """Build a review packet from local Git objects. The packet grants no authority."""
    runtime_tree = commit_tree(repo, runtime_base)
    main_tree = commit_tree(repo, main_base)
    require(runtime_base != main_base and runtime_tree != main_tree,
            "maintenance proof requires different commits and trees")
    relay_git.git(repo, "merge-base", "--is-ancestor", runtime_base, main_base)
    raw = relay_git.git(
        repo, "diff-tree", "-r", "--no-commit-id", "--raw", "--no-renames", "--no-abbrev",
        "-z", runtime_base, main_base, "--",
    )
    fields = raw.split(b"\0")
    require(fields[-1] == b"" and len(fields) > 1 and len(fields) % 2 == 1,
            "maintenance change inventory unavailable")
    changes = []
    statuses = {}
    for meta, filename in zip(fields[:-1:2], fields[1::2], strict=True):
        path = filename.decode("utf-8")
        parts = PurePosixPath(path).parts
        require(path == "/".join(parts) and all(part not in {"/", ".", ".."} for part in parts)
                and path.isascii()
                and _maintenance_path(path), "maintenance tree changes an unapproved runtime path")
        old_mode, new_mode, old_oid, new_oid, status = meta.decode("ascii").removeprefix(":").split()
        require(status in {"A", "D", "M"}, "unsupported maintenance tree change")
        old = _blob(repo, old_mode, old_oid)
        new = _blob(repo, new_mode, new_oid)
        changes.append({"path": path, "before": old, "after": new})
        statuses[path] = status
    changes.sort(key=lambda row: row["path"])
    require(len({row["path"] for row in changes}) == len(changes), "duplicate maintenance path")
    manifest = {
        "version": 1, "runtime_base": runtime_base, "runtime_tree": runtime_tree,
        "main_base": main_base, "main_tree": main_tree, "changes": changes,
        "changes_sha256": digest(changes),
    }
    if CI_PATHS.intersection(statuses):
        manifest["release_request_ci"] = _ci_bootstrap_proof(repo, changes, statuses)
    return manifest


def verify_maintenance_baseline(repo, runtime_base, main_base, manifest=None, *,
                                approved_sha256=None):
    """Verify one reviewed commit pair against freshly obtained local Git objects."""
    require(hex_id(approved_sha256, 64) and type(manifest) is dict
            and digest(manifest) == approved_sha256
            and manifest.get("runtime_base") == runtime_base
            and manifest.get("main_base") == main_base, "exact reviewed maintenance approval required")
    actual = maintenance_manifest(repo, runtime_base, main_base)
    require(digest(actual) == approved_sha256 and actual == manifest,
            "reviewed maintenance manifest differs from Git")
    return actual


def verify_first_maintenance_baseline(repo, profile, runtime_base, main_base=None):
    """Use only the exact bridge authorized by the protected green B profile."""
    configured = profile.get("first_maintenance_baseline")
    transition = profile.get("v13_transition")
    require(type(configured) is dict and set(configured) == {"manifest", "approved_sha256"}
            and type(transition) is dict and transition.get("baseline") == runtime_base
            and transition.get("baseline_color") == "green",
            "exact reviewed maintenance approval required")
    manifest = configured["manifest"]
    if main_base is None:
        require(type(manifest) is dict, "exact reviewed maintenance approval required")
        main_base = manifest.get("main_base")
    return verify_maintenance_baseline(repo, runtime_base, main_base, manifest,
                                       approved_sha256=configured["approved_sha256"])
