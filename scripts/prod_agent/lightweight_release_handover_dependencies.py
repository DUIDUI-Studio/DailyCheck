"""Literal Git runtime closure and host dependency evidence for first installation."""
from __future__ import annotations

import ast
import hashlib
import os
import shutil
import stat
import subprocess
from pathlib import Path

from scripts.hosting import strict_json_loads
from scripts.prod_agent import relay_git
from scripts.prod_agent.lightweight_release_cutover_ingress import INGRESS_SOURCE
from scripts.prod_agent.lightweight_release_handover_baseline import commit_tree
from scripts.prod_agent.native_pipeline import (
    CONTROL_PATH,
    HELPERS,
    TOOL_NAMES,
    application_runtime,
)
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import SYSTEM_ENV, hex_id, require

LAUNCHER_SOURCE = "deploy/scripts/dailycheck-release-fixed"
LAUNCHER_PYTHON = Path("/usr/bin/python3")
LAUNCHER_AUTHORITY = Path("/opt/dailycheck-relay/fixed-authority")
VPS_LAUNCHERS = {
    LAUNCHER_SOURCE: ("lightweight_release_engine",),
    INGRESS_SOURCE: ("lightweight_release_cutover_ingress",),
    "deploy/scripts/lightweight-release-forge-auth": ("lightweight_release_forge",),
    "deploy/scripts/lightweight-release-forge-source": ("lightweight_release_forge",),
    "deploy/scripts/lightweight-release-issuer-vps": ("lightweight_release_issuer", "lightweight_release_issuer_ports"),
    "deploy/scripts/lightweight_release_bridge-vps-port": ("lightweight_release_bridge",),
    "deploy/scripts/lightweight_release_source-vps": ("lightweight_release_source",),
    "deploy/scripts/lightweight_release_source-manager": ("lightweight_release_source_admin",),
    "deploy/scripts/lightweight_release_source-operator": ("lightweight_release_source_operator",),
    "deploy/scripts/lightweight_release_source-receipt": ("lightweight_release_source_operator",),
    "deploy/scripts/lightweight_release_source-reviewed-vps": ("lightweight_release_source_operator",),
}
OWNER_LAUNCHERS = {
    "deploy/scripts/lightweight-release-issuer-owner": ("lightweight_release_issuer", "lightweight_release_issuer_ports"),
    "deploy/scripts/lightweight_release_bridge-owner": ("lightweight_release_bridge",),
    "deploy/scripts/lightweight_release_source-owner": ("lightweight_release_source",),
    "deploy/scripts/lightweight_release_source-admin": ("lightweight_release_source_operator",),
    "deploy/scripts/lightweight_release_source-run": ("lightweight_release_source_run",),
}
ENTRY_MODULES = (
    "lightweight_release_bridge", "lightweight_release_cutover", "lightweight_release_cutover_ingress",
    "lightweight_release_engine", "lightweight_release_handover",
    "lightweight_release_forge", "lightweight_release_forge_source", "lightweight_release_issuer",
    "lightweight_release_issuer_ports", "lightweight_release_lucy",
    "lightweight_release_source", "lightweight_release_source_admin", "lightweight_release_source_operator",
    "lightweight_release_source_prepare",
    "lightweight_release_source_run", "native_pipeline", "relay_pipeline", "relay_v13",
    "relay_v13_linux", "relay_vps",
)
# The explicit floor also covers dynamic stage dispatch and modules imported inside handlers.
MINIMUM_FILES = frozenset({
    *VPS_LAUNCHERS, *OWNER_LAUNCHERS, "routing_writer_fence.py", *HELPERS,
    "scripts/agent_framework/check_mcp_impact.py",
    "scripts/blue_green/deploy_merge.py", "scripts/blue_green/deploy_report.py",
    "scripts/blue_green/deploy_state.py", "scripts/blue_green/deploy_triage_pure.py",
    "scripts/blue_green/publication_authority.py",
    "scripts/blue_green/verify_pytest.py", "scripts/check_routing_web_rollback.py",
    "scripts/ci/candidate_binding.py", "scripts/ci/merge_group.py",
    "scripts/ci/permission_coverage.py", "scripts/ci/pytest_summary.py",
    "scripts/ci/select_affected_tests.py", "scripts/ci/trusted_producer.py", "scripts/hosting.py",
    *(f"scripts/prod_agent/{name}.py" for name in ENTRY_MODULES),
    *(f"scripts/prod_agent/{name}.py" for name in (
        "github_intake", "github_readiness", "lightweight_release_handover_baseline",
        "lightweight_release_handover_dependencies", "lightweight_release_request",
        "native_controller", "native_gate", "native_ports", "native_prepare", "native_queue",
        "relay_git", "relay_github", "relay_protocol", "relay_publication", "relay_worker",
    )),
})
FIXED_EXECUTABLES = (
    "/bin/sh", "/bin/bash", "/usr/bin/curl", "/usr/bin/env", "/usr/bin/git",
    "/usr/bin/journalctl", "/usr/bin/setpriv", "/usr/bin/ssh-keygen", "/usr/bin/systemctl", "/usr/bin/systemd-run",
)
IMPORT_PROBE = """
import importlib,importlib.util,json,os,stat,sys
from pathlib import Path
root=Path(sys.argv[1])
sys.path.insert(0,str(root))
for name in sys.argv[3:]:
    module=importlib.import_module('scripts.prod_agent.'+name)
    if not Path(module.__file__).resolve().is_relative_to(root):
        raise ValueError('fixed module came from outside the reviewed authority')
from scripts.prod_agent.native_pipeline import HELPERS, TOOL_NAMES
identity=None
if sys.argv[2]=='control':
    for name in ('jwt', 'cryptography'):
        spec=importlib.util.find_spec(name)
        package=Path(spec.origin).resolve().parent
        for path in (package,*package.parents,*package.rglob('*')):
            info=path.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_mode & 0o022 or info.st_uid not in (0,os.geteuid()):
                raise ValueError('control Python package is exposed to a non-controller writer')
    from scripts.prod_agent.native_ports import runtime_identity
    identity=runtime_identity()
print(json.dumps({'version':list(sys.version_info[:3]),'identity':identity,
                  'helpers':sorted(HELPERS),'tools':sorted(TOOL_NAMES)}))
"""


def _local_dependencies(index, path, raw):
    package = path.removesuffix(".py").split("/")[:-1]
    def exists(name):
        local = name.replace(".", "/")
        return local + ".py" in index or any(candidate.startswith(local + "/") for candidate in index)

    def require_local(name):
        if name == "scripts" or name.startswith("scripts.") or name == "routing_writer_fence":
            require(exists(name), "reviewed authority import missing: " + name)

    names = {".".join(package[:depth]) for depth in range(1, len(package) + 1)}
    for node in ast.walk(ast.parse(raw, filename=path)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                require_local(alias.name)
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            relative = package[:len(package) - node.level + 1] if node.level else []
            module = ".".join([*relative, *([node.module] if node.module else [])])
            if module:
                require_local(module)
                names.add(module)
                namespace = (module.startswith("scripts") and module.replace(".", "/") + ".py" not in index
                             and module.replace(".", "/") + "/__init__.py" not in index)
                for alias in node.names:
                    name = f"{module}.{alias.name}"
                    if namespace and alias.name != "*":
                        require_local(name)
                    names.add(name)
    files = set()
    for name in names:
        if "." not in name:
            # Several blue_green modules deliberately import from a sibling after
            # adding that authority directory to sys.path.
            sibling = Path(path).parent / (name + ".py")
            blue_green = Path("scripts/blue_green") / (name + ".py")
            files.update(str(local) for local in (sibling, blue_green) if str(local) in index)
        parts = name.split(".")
        for depth in range(1, len(parts) + 1):
            base = "/".join(parts[:depth])
            files.update(candidate for candidate in (base + ".py", base + "/__init__.py") if candidate in index)
    return files


def authority_closure(repo, head, tree):
    """Resolve declared entry points and all literal local imports from reviewed Git."""
    require(commit_tree(repo, head) == tree, "reviewed authority tree differs")
    index = {}
    listing = relay_git.git(repo, "ls-tree", "-rz", "--full-tree", head)
    for entry in listing.split(b"\0")[:-1]:
        metadata, filename = entry.split(b"\t", 1)
        index[os.fsdecode(filename)] = metadata.decode("ascii").split()
    pending = set(MINIMUM_FILES)
    payload = {}
    while pending:
        path = min(pending)
        pending.remove(path)
        require(path in index, "reviewed authority dependency missing: " + path)
        mode, kind, oid = index[path]
        require(kind == "blob" and mode in {"100644", "100755"}, "unsafe authority dependency: " + path)
        raw = relay_git.git(repo, "cat-file", "blob", oid)
        payload[path] = (0o555 if mode == "100755" else 0o444, raw)
        if path.endswith(".py"):
            discovered = _local_dependencies(index, path, raw)
            require(all(dep == "routing_writer_fence.py" or dep.startswith("scripts/") for dep in discovered),
                    "authority imports code outside the protected control tree")
            pending.update(discovered - payload.keys())
    for path, modules in VPS_LAUNCHERS.items():
        mode, launcher = payload[path]
        entry = launcher.replace(b'insert(0, "', b'insert(0,"')
        authority = os.fsencode(LAUNCHER_AUTHORITY)
        if path == INGRESS_SOURCE:
            fixed_entry = (
                b'[ "$#" -eq 0 ] || exit 64' in launcher
                and b'root = "' + authority + b'"' in launcher
                and b'sys.path.insert(0, root)' in launcher
                and b'name = "scripts.prod_agent.lightweight_release_cutover_ingress"' in launcher
                and b'runpy.run_module(name, run_name="__main__")' in launcher
            )
        else:
            fixed_entry = (b'sys.path.insert(0,"' + authority + b'")' in entry
                           and b'runpy.run_module("scripts.prod_agent.' in launcher)
        require(mode == 0o555 and launcher.startswith(b"#!/bin/sh\n")
                and os.fsencode(LAUNCHER_PYTHON) + b" -I -B -c " in launcher
                and fixed_entry and all(module.encode() in launcher for module in modules),
                "reviewed launcher differs from its fixed interpreter or authority contract: " + path)
    for path, modules in OWNER_LAUNCHERS.items():
        mode, launcher = payload[path]
        require(mode == 0o555 and launcher.startswith(b"#!/bin/sh\n")
                and b"/opt/homebrew/bin/python3.12 -I -B -c " in launcher
                and b"pwd.getpwuid(os.geteuid()).pw_dir" in launcher
                and b"Library/Application Support/LucyV2/dailycheck-release-bridge/authority" in launcher
                and b'runpy.run_module("scripts.prod_agent.' in launcher
                and all(module.encode() in launcher for module in modules),
                "reviewed launcher differs from its fixed account or interpreter contract: " + path)
    return payload


def executable_evidence(path):
    path = Path(path)
    require(path.is_absolute() and ".." not in path.parts, "absolute executable path required")
    resolved = protected_path(path.resolve(strict=True), os.geteuid())
    mode = resolved.stat().st_mode
    require(stat.S_ISREG(mode) and mode & 0o111, "fixed dependency is not executable: " + str(path))
    if path != resolved:
        for parent in path.parents:
            info = parent.stat()
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o022,
                    "unprotected executable path: " + str(path))
    fingerprint = hashlib.sha256()
    with resolved.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            fingerprint.update(chunk)
    return {"path": str(path), "resolved": str(resolved), "sha256": fingerprint.hexdigest()}


def system_evidence(profile):
    pipeline = profile["pipeline"]
    require(set(pipeline["tools"]) == TOOL_NAMES, "fixed pipeline tool inventory differs")
    binaries = {}
    for name in sorted(TOOL_NAMES):
        located = shutil.which(name, path=CONTROL_PATH)
        require(located is not None, "fixed pipeline tool absent: " + name)
        binary = executable_evidence(located)
        require(binary["sha256"] == pipeline["tools"][name], "fixed pipeline tool changed: " + name)
        binaries[name] = binary
    fixed = {name: executable_evidence(name) for name in FIXED_EXECUTABLES}
    return {
        "tools": binaries, "fixed": fixed,
        "launcher_python": executable_evidence(LAUNCHER_PYTHON),
        "control_python": executable_evidence(profile["control_python"]),
        "app_python": executable_evidence(pipeline["app_python"]),
    }


def validate_runtime_evidence(evidence):
    require(type(evidence) is dict and set(evidence) == {
        "tools", "fixed", "launcher_python", "control_python", "app_python", "python",
    } and type(evidence["tools"]) is dict and set(evidence["tools"]) == TOOL_NAMES
        and type(evidence["fixed"]) is dict and set(evidence["fixed"]) == set(FIXED_EXECUTABLES)
        and type(evidence["python"]) is dict and set(evidence["python"]) == {"launcher", "control"},
        "installation runtime evidence is incomplete")
    entries = [*evidence["tools"].values(), *evidence["fixed"].values(),
               *(evidence[name] for name in ("launcher_python", "control_python", "app_python"))]
    require(all(type(entry) is dict and set(entry) == {"path", "resolved", "sha256"}
                and hex_id(entry["sha256"], 64) for entry in entries),
            "installation executable pins are incomplete")


def probe_python(executable, authority, kind):
    try:
        raw = subprocess.check_output(
            [executable, "-I", "-B", "-c", IMPORT_PROBE, str(authority), kind, *ENTRY_MODULES],
            env=SYSTEM_ENV, cwd="/", stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"reviewed authority import or {kind} Python dependency failed") from exc
    result = strict_json_loads(raw)
    require(result["version"][:2] >= [3, 10], f"{kind} Python 3.10 or later required")
    require(result.pop("helpers") == sorted(HELPERS) and result.pop("tools") == sorted(TOOL_NAMES),
            "reviewed pipeline helper or tool contract differs from the installer")
    if kind == "control":
        require(set(result["identity"]["packages"]) == {"jwt", "cryptography"},
                "control Python package evidence missing")
    return result


def runtime_evidence(profile, authority):
    result = system_evidence(profile)
    require(application_runtime(Path(profile["pipeline"]["app_python"])) == profile["pipeline"]["app_runtime"],
            "application Python runtime differs from the protected legacy pin")
    result["python"] = {
        name: probe_python(result[name + "_python"]["path"], authority, name)
        for name in ("launcher", "control")
    }
    require(result["python"]["control"]["identity"]["python_sha256"] == result["control_python"]["sha256"],
            "control Python import identity differs from the executable")
    return result
