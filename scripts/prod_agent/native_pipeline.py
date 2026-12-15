"""Installed fixed G executor; never import application code in this process.

Only the protected controller constructs this port. Shell helpers call the
private operation entrypoint; candidate children receive neither its fence nor
its environment. Installation and independent runtime publication are separate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from scripts.ci.merge_group import commit, digest, git
from scripts.prod_agent.native_ports import InstalledPolicy, protected_path, read_protected
from scripts.prod_agent.native_queue import deploy_state

HELPERS = (
    "scripts/blue_green/up.sh", "scripts/blue_green/verify.sh",
    "scripts/blue_green/promote.sh", "scripts/blue_green/switch.sh",
    "scripts/agent_framework/prod_dryrun_evidence.sh",
    "scripts/check_known_failures.py", "scripts/ci/pytest_evidence.py",
    "tests/known_failures.txt", "scripts/playwright/sim_user.py",
)
CONTROL_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
TOOL_NAMES = frozenset((
    "bash", "python3", "git", "curl", "systemctl", "journalctl", "ss", "ab",
    "awk", "sed", "grep", "cut", "tr", "stat", "cp", "mv", "rm", "mkdir",
    "chmod", "chown", "flock", "date", "sleep", "tail", "head", "sort", "wc",
    "dirname", "basename", "mktemp", "cat", "tee", "setpriv", "nginx", "env",
))
OPERATIONS = frozenset({"pytest", "sim-user", "dryrun"})
BOOTSTRAP = ("import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
             "runpy.run_module('scripts.prod_agent.native_pipeline',run_name='__main__')")


RELEASE_MODES = {"100644": 0o444, "100755": 0o555}
RELEASE_EXCLUDED_PARTS = frozenset({".git", ".venv"})
CAPABILITY_BOUNDING_SET = "CAP_SETUID CAP_SETGID CAP_SETPCAP"
REQUIRED_APPLICATION_KEYS = ("DAILYCHECK_SECRET_KEY", "DAILYCHECK_MCP_TOKEN")
SHIPMENT_EXPORT_PROFILE_KEY = "DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH"
SHIPMENT_EXPORT_MCP_KEY = "DAILYCHECK_SHIPMENT_EXPORT_MCP_ENABLED"
SHIPMENT_EXPORT_MCP_GID_KEY = "DAILYCHECK_SHIPMENT_EXPORT_MCP_GID"
SHIPMENT_EXPORT_PROFILE_SOURCE = Path("/etc/dailycheck-application/shipment_export_profile.json")
SHIPMENT_EXPORT_WEB_PROFILE = Path("/run/dailycheck-web/shipment_export_profile.json")
SHIPMENT_EXPORT_MCP_SOURCE = Path("/etc/dailycheck-application/shipment_export_profile.mcp.json")
SHIPMENT_EXPORT_MCP_PROFILE = Path("/run/dailycheck-mcp/shipment_export_profile.json")
WMS_APPLICATION_KEYS = (
    "DAILYCHECK_WMS_HOST",
    "DAILYCHECK_WMS_PORT",
    "DAILYCHECK_WMS_USER",
    "DAILYCHECK_WMS_PASSWORD",
    "DAILYCHECK_WMS_DATABASE",
    "DAILYCHECK_WMS_CUSTOMER_ID",
)
APP_APPLICATION_KEYS = (
    "DAILYCHECK_MULTI_WAREHOUSE",
    "DAILYCHECK_ORDER_CHANGES",
    SHIPMENT_EXPORT_PROFILE_KEY,
    *WMS_APPLICATION_KEYS,
    "FEEDBACK_GITEA_TOKEN",
    "FEEDBACK_LLM_API_KEY",
    "FEEDBACK_LLM_BASE_URL",
    "FEEDBACK_LLM_MODEL",
    "WECOM_FEEDBACK_WEBHOOK",
    "WECOM_STORE_ORDER_WEBHOOK",
)
MCP_APPLICATION_KEYS = (*WMS_APPLICATION_KEYS, SHIPMENT_EXPORT_PROFILE_KEY)
OPTIONAL_APPLICATION_KEYS = APP_APPLICATION_KEYS
APPLICATION_ROLE_KEYS = {"app": APP_APPLICATION_KEYS, "mcp": MCP_APPLICATION_KEYS}
APPLICATION_CREDENTIAL_KEYS = ("FEEDBACK_GITEA_TOKEN", "FEEDBACK_LLM_API_KEY")
APPLICATION_ENVIRONMENT_KEYS = frozenset(
    REQUIRED_APPLICATION_KEYS + OPTIONAL_APPLICATION_KEYS
    + (SHIPMENT_EXPORT_MCP_KEY, SHIPMENT_EXPORT_MCP_GID_KEY))
_APPLICATION_TOKEN = re.compile(r"[a-zA-Z0-9_-]{32,200}")
_APPLICATION_CREDENTIAL = re.compile(r"[A-Za-z0-9_.:@+/=-]{8,256}")
_APPLICATION_URL = re.compile(r"[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]{1,512}")
_OPTIONAL_VALUE_FORMATS = {
    "DAILYCHECK_MULTI_WAREHOUSE": re.compile(r"(?i:1|true|yes|on|0|false|no|off)"),
    "DAILYCHECK_ORDER_CHANGES": re.compile(r"(?i:1|true|yes|0|false|no)"),
    SHIPMENT_EXPORT_PROFILE_KEY: re.compile(re.escape(str(SHIPMENT_EXPORT_WEB_PROFILE))),
    SHIPMENT_EXPORT_MCP_KEY: re.compile(r"true|false"),
    SHIPMENT_EXPORT_MCP_GID_KEY: re.compile(r"[0-9]{1,5}"),
    "DAILYCHECK_WMS_HOST": re.compile(r"[A-Za-z0-9._:-]{1,255}"),
    "DAILYCHECK_WMS_PORT": re.compile(r"[0-9]{1,5}"),
    "DAILYCHECK_WMS_USER": re.compile(r"[A-Za-z0-9_.@/\\-]{1,128}"),
    "DAILYCHECK_WMS_PASSWORD": re.compile(r"[ -~]{1,256}"),
    "DAILYCHECK_WMS_DATABASE": re.compile(r"[A-Za-z0-9_.$-]{1,128}"),
    "DAILYCHECK_WMS_CUSTOMER_ID": re.compile(r"[0-9]{1,10}"),
    "FEEDBACK_GITEA_TOKEN": _APPLICATION_CREDENTIAL,
    "FEEDBACK_LLM_API_KEY": _APPLICATION_CREDENTIAL,
    "FEEDBACK_LLM_BASE_URL": _APPLICATION_URL,
    "FEEDBACK_LLM_MODEL": re.compile(r"[A-Za-z0-9._:/-]{1,128}"),
    "WECOM_FEEDBACK_WEBHOOK": _APPLICATION_URL,
    "WECOM_STORE_ORDER_WEBHOOK": _APPLICATION_URL,
}


def parse_application_environment(raw: bytes) -> dict[str, str]:
    """Parse the one fixed application EnvironmentFile contract.

    Records are LF-delimited; CRLF is accepted as the same terminator. Bare CR,
    VT, FF, FS, GS, RS, TAB, DEL and every other ASCII control byte are rejected
    before any assignment or key presence is derived, so a control byte can
    never act as a hidden record boundary. The required keys stay unquoted
    tokens. Optional measured business keys use a single explicit
    representation: one printable ASCII value wrapped in single quotes, which
    systemd preserves verbatim with no escape processing. Missing optional keys
    stay missing so application source defaults hold. Unknown, duplicate,
    malformed or quoted required assignments are rejected without echoing any
    value.
    """
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("application environment must be ASCII") from None
    text = text.replace("\r\n", "\n")
    if (any(ord(character) < 0x20 and character != "\n" for character in text)
            or "\x7f" in text):
        raise ValueError("unsupported application environment control character")
    if text.endswith("\n"):
        text = text[:-1]
    lines = text.split("\n")
    if not lines or len(lines) > len(APPLICATION_ENVIRONMENT_KEYS):
        raise ValueError("invalid application environment line count")
    values: dict[str, str] = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if not separator or key not in APPLICATION_ENVIRONMENT_KEYS or key in values:
            raise ValueError("invalid application environment assignment")
        if key in REQUIRED_APPLICATION_KEYS:
            if _APPLICATION_TOKEN.fullmatch(value) is None:
                raise ValueError("invalid application environment token")
            values[key] = value
            continue
        if len(value) < 2 or value[0] != "'" or value[-1] != "'":
            raise ValueError("optional application input must be single-quoted")
        body = value[1:-1]
        if (not body or "'" in body
                or _OPTIONAL_VALUE_FORMATS[key].fullmatch(body) is None):
            raise ValueError("invalid optional application input")
        if key == "DAILYCHECK_WMS_PORT" and not 1 <= int(body) <= 65535:
            raise ValueError("invalid optional application input")
        values[key] = body
    if any(key not in values for key in REQUIRED_APPLICATION_KEYS):
        raise ValueError("required application environment keys absent")
    enabled = values.get(SHIPMENT_EXPORT_MCP_KEY) == "true"
    if (enabled and (SHIPMENT_EXPORT_PROFILE_KEY not in values
                     or SHIPMENT_EXPORT_MCP_GID_KEY not in values)
            or not enabled and SHIPMENT_EXPORT_MCP_GID_KEY in values):
        raise ValueError("MCP shipment export requires its protected profile and isolated GID")
    if SHIPMENT_EXPORT_MCP_GID_KEY in values and not 1 <= int(values[SHIPMENT_EXPORT_MCP_GID_KEY]) <= 65535:
        raise ValueError("invalid MCP shipment profile GID")
    return values


def validate_application_environment(raw: bytes, *, mcp_health_token: str,
                                    read_token: str) -> dict[str, str]:
    """Apply the application-input contract and the credential separations."""
    values = parse_application_environment(raw)
    if (values["DAILYCHECK_MCP_TOKEN"] != mcp_health_token
            or read_token in values.values()
            or any(values.get(key) == mcp_health_token
                   for key in APPLICATION_CREDENTIAL_KEYS)):
        raise ValueError("separate application environment required")
    return values


def shipment_export_web_gid(environment: dict[str, str], app_gid: int, *,
                            owner: int = 0, anchor: Path | None = None) -> int:
    if SHIPMENT_EXPORT_PROFILE_KEY not in environment:
        return app_gid
    profile = protected_path(SHIPMENT_EXPORT_PROFILE_SOURCE, owner, anchor=anchor)
    info = profile.stat()
    parent = profile.parent.lstat()
    parent_mode = stat.S_IMODE(parent.st_mode)
    parent_allowed = (parent.st_uid == owner and
                      (parent_mode == 0o700 or parent_mode == 0o710 and parent.st_gid == app_gid))
    if (not stat.S_ISDIR(parent.st_mode) or not parent_allowed
            or not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1
            or info.st_gid in {0, app_gid} or stat.S_IMODE(info.st_mode) != 0o440
            ):
        raise ValueError("protected shipment profile path, owner, group or mode required")
    return info.st_gid


def shipment_export_mcp_enabled(environment: dict[str, str]) -> bool:
    """Require explicit protected opt-in and a dedicated MCP-only profile GID."""
    enabled = environment.get(SHIPMENT_EXPORT_MCP_KEY) == "true"
    if (enabled and (SHIPMENT_EXPORT_PROFILE_KEY not in environment
                     or SHIPMENT_EXPORT_MCP_GID_KEY not in environment)
            or not enabled and SHIPMENT_EXPORT_MCP_GID_KEY in environment):
        raise ValueError("MCP shipment export requires its protected profile and isolated GID")
    return enabled


def shipment_export_mcp_gid(environment: dict[str, str], app_gid: int, web_gid: int) -> int | None:
    if not shipment_export_mcp_enabled(environment):
        return None
    gid = int(environment[SHIPMENT_EXPORT_MCP_GID_KEY])
    if gid in {0, app_gid, web_gid}:
        raise ValueError("MCP shipment profile GID must be dedicated")
    return gid


def _shipment_profile_parent(owner: int, app_gid: int, *, anchor: Path | None) -> Path:
    parent = protected_path(SHIPMENT_EXPORT_PROFILE_SOURCE.parent, owner, anchor=anchor)
    info = parent.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner
            or not (mode == 0o700 or mode == 0o710 and info.st_gid == app_gid)):
        raise ValueError("shipment profile directory must use an approved protected mode")
    return parent


def ensure_shipment_export_mcp_projection(environment: dict[str, str], app_gid: int, *,
                                          owner: int = 0,
                                          anchor: Path | None = None) -> dict | None:
    """Atomically maintain the MCP-only root-owned read-only copy of the Web source."""
    web_gid = shipment_export_web_gid(environment, app_gid, owner=owner, anchor=anchor)
    mcp_gid = shipment_export_mcp_gid(environment, app_gid, web_gid)
    if mcp_gid is None:
        return None
    parent = _shipment_profile_parent(owner, app_gid, anchor=anchor)
    source = protected_path(SHIPMENT_EXPORT_PROFILE_SOURCE, owner, anchor=anchor)
    source_before = source.lstat()
    raw = read_protected(source, owner, anchor=anchor, private=False)
    source_after = source.lstat()
    if (not os.path.samestat(source_before, source_after) or not stat.S_ISREG(source_after.st_mode)
            or source_after.st_nlink != 1 or stat.S_IMODE(source_after.st_mode) != 0o440
            or source_after.st_gid != web_gid or len(raw) > 1_048_576):
        raise ValueError("approved shipment source changed while projecting")
    target = SHIPMENT_EXPORT_MCP_SOURCE
    if target.parent != parent or not target.is_absolute():
        raise ValueError("MCP shipment projection path is not approved")
    try:
        existing = target.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_uid != owner
            or existing.st_gid != mcp_gid or existing.st_nlink != 1
            or stat.S_IMODE(existing.st_mode) != 0o440):
        raise ValueError("existing MCP shipment projection has unsafe identity")
    source_sha = hashlib.sha256(raw).hexdigest()
    if existing is None or hashlib.sha256(read_protected(
            target, owner, anchor=anchor, private=False)).hexdigest() != source_sha:
        fd, temporary = tempfile.mkstemp(prefix=".shipment-export-mcp-", dir=parent)
        try:
            os.fchown(fd, owner, mcp_gid)
            os.fchmod(fd, 0o440)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    result = target.lstat()
    projected = read_protected(target, owner, anchor=anchor, private=False)
    if (not stat.S_ISREG(result.st_mode) or result.st_uid != owner or result.st_gid != mcp_gid
            or result.st_nlink != 1 or stat.S_IMODE(result.st_mode) != 0o440
            or hashlib.sha256(projected).hexdigest() != source_sha):
        raise ValueError("MCP shipment projection integrity check failed")
    return {"path": str(target), "sha256": source_sha, "uid": owner,
            "gid": mcp_gid, "mode": "0440", "source": str(source)}


def application_runtime(python: Path) -> dict:
    """Non-importing fingerprint of a separately provisioned application venv."""
    root = python.parent.parent
    files = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(root.rglob("*")) if p.is_file()
             and p.suffix in {".py", ".so", ".pyd", ".pth"}}
    return {"python_sha256": hashlib.sha256(python.resolve().read_bytes()).hexdigest(),
            "files_sha256": digest(files)}


def literal_tree(repo: Path, sha_value: str) -> tuple[str, list[dict]]:
    """Return the complete literal tree as (tree, entries).

    Only regular executable/non-executable blobs are accepted. Symlinks,
    gitlinks, submodules, hooks/filters, ``.git``/``.venv`` aliases and the
    generated ``release.json`` name are rejected so an export can never
    execute or transform candidate-controlled bytes.
    """
    tree, _ = commit(repo, sha_value)
    raw = subprocess.check_output(["/usr/bin/git", "-C", str(repo), "ls-tree", "-rz",
                                   "--full-tree", sha_value],
                                  env={"PATH": "/usr/bin:/bin", "LANG": "C"})
    entries = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta, filename = item.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        name = Path(filename.decode("utf-8"))
        if (name.is_absolute() or ".." in name.parts or name.parts[0] in RELEASE_EXCLUDED_PARTS
                or kind != "blob" or mode not in RELEASE_MODES or str(name) == "release.json"):
            raise ValueError("unsupported release tree entry")
        entries.append({"path": str(name), "mode": mode, "oid": oid})
    return tree, entries


def _release_blob(repo: Path, oid: str) -> bytes:
    return subprocess.check_output(["/usr/bin/git", "-C", str(repo), "cat-file", "blob", oid],
                                   env={"PATH": "/usr/bin:/bin", "LANG": "C"})


def verify_literal_release(repo: Path, sha_value: str, tree: str, destination: Path,
                           entries: list[dict]) -> None:
    """Prove an existing release is exactly the approved immutable literal tree."""
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError("existing release is not an immutable directory")
    expected = {row["path"]: row for row in entries}
    found = set()
    for path in destination.rglob("*"):
        relative = str(path.relative_to(destination))
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_mode & 0o222:
            raise ValueError("existing release is mutable/aliased")
        if path.is_dir():
            if info.st_mode & 0o222:
                raise ValueError("existing release directory is writable")
            continue
        if relative == "release.json":
            continue
        if relative not in expected:
            raise ValueError("existing release has unexpected files")
        row = expected[relative]
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o777 != RELEASE_MODES[row["mode"]]
                or path.read_bytes() != _release_blob(repo, row["oid"])):
            raise ValueError("existing release blob/mode mismatch")
        found.add(relative)
    if found != set(expected):
        raise ValueError("existing release is incomplete")
    manifest = destination / "release.json"
    info = manifest.lstat()
    if (manifest.is_symlink() or not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o777 != 0o444 or info.st_uid != destination.stat().st_uid
            or manifest.read_bytes() != json.dumps({"sha": sha_value, "tree": tree}).encode()):
        raise ValueError("existing release manifest mismatch")


def write_literal_release(repo: Path, sha_value: str, tree: str, destination: Path,
                          entries: list[dict], *, existing: str = "reject") -> bool:
    """Create or verify one immutable literal-blob release.

    Returns ``True`` when a new release was written and ``False`` when an
    existing release was verified byte-for-byte. A mismatched/partial existing
    destination is never overwritten.
    """
    if existing not in {"reject", "verify"}:
        raise ValueError("invalid release destination policy")
    if destination.exists() or destination.is_symlink():
        if existing == "reject":
            raise ValueError("release already exists; reconcile instead of redeploy")
        verify_literal_release(repo, sha_value, tree, destination, entries)
        return False
    destination.mkdir(mode=0o755)
    for row in entries:
        target = destination / row["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_release_blob(repo, row["oid"]))
        target.chmod(RELEASE_MODES[row["mode"]])
    (destination / "release.json").write_text(json.dumps({"sha": sha_value, "tree": tree}))
    (destination / "release.json").chmod(0o444)
    for path in sorted(destination.rglob("*"), reverse=True):
        if path.is_dir():
            path.chmod(0o555)
    destination.chmod(0o555)
    return True


def render_unit(*, description: str, working_directory: str, environment_file: str,
                environment_lines: list[tuple[str, str]], read_write_paths: str,
                inaccessible_paths: str, module: str, python: str, app_uid: int, app_gid: int,
                application_role: str, application_inputs: tuple[str, ...] = (),
                shipment_export_mcp: bool = False,
                shipment_export_mcp_gid: int | None = None,
                shipment_export_lock_gid: int | None = None,
                admin_audit_log: Path | None = None,
                exec_start_pre: tuple[str, ...] = (), unit_conditions: tuple[str, ...] = (),
                user: int = 0, group: int = 0,
                capability_bounding_set: str = CAPABILITY_BOUNDING_SET,
                protect_home: str = "yes", protect_system: str = "strict",
                private_tmp: str = "yes", restart: str = "on-failure",
                protect_proc: str = "default") -> str:
    """Fixed protected unit recipe; no caller-supplied unit/command is consumed."""
    allowed = APPLICATION_ROLE_KEYS.get(application_role)
    if (allowed is None or len(set(application_inputs)) != len(application_inputs)
            or not set(application_inputs) <= set(allowed)):
        raise ValueError("invalid application input selection")
    if application_role == "mcp" and (
            shipment_export_mcp != (SHIPMENT_EXPORT_PROFILE_KEY in application_inputs)
            or shipment_export_mcp != (shipment_export_mcp_gid is not None)
            or shipment_export_mcp and app_gid != shipment_export_mcp_gid):
        raise ValueError("MCP shipment projection requires its isolated protected GID")
    # Production /etc/dailycheck-application is root:app_gid mode 0710. MCP keeps
    # primary mcp_gid for the 0440 projection, and only the existing app group as
    # a supplementary membership so routing-writes.lock stays reachable without
    # widening directory mode, ACL, or Web-only profile access.
    if shipment_export_mcp:
        if (shipment_export_lock_gid is None
                or shipment_export_lock_gid in {0, shipment_export_mcp_gid}
                or type(shipment_export_lock_gid) is not int):
            raise ValueError("MCP shipment projection requires the existing app lock group")
        group_clause = f"--groups={shipment_export_lock_gid}"
    else:
        if shipment_export_lock_gid is not None:
            raise ValueError("lock group is only valid with MCP shipment projection")
        group_clause = "--clear-groups"
    profile_mount = ""
    if SHIPMENT_EXPORT_PROFILE_KEY in application_inputs:
        source = (SHIPMENT_EXPORT_MCP_SOURCE if application_role == "mcp"
                  else SHIPMENT_EXPORT_PROFILE_SOURCE)
        target = (SHIPMENT_EXPORT_MCP_PROFILE if application_role == "mcp"
                  else SHIPMENT_EXPORT_WEB_PROFILE)
        profile_mount = f"BindReadOnlyPaths={source}:{target}\n"
    conditions = "".join(f"{line}\n" for line in unit_conditions)
    pretests = "".join(f"ExecStartPre={line}\n" for line in exec_start_pre)
    environment = "".join(f"Environment={key}={value}\n" for key, value in environment_lines)
    # Only present optional inputs get a ${KEY} word: an absent word keeps the
    # application source default, while an empty value would alter it. The role
    # projection keeps app-only feedback/webhook credentials out of MCP units.
    application_environment = "".join(
        f" {key}=${{{key}}}" for key in allowed if key in application_inputs
        and not (application_role == "mcp" and key == SHIPMENT_EXPORT_PROFILE_KEY))
    if application_role == "mcp" and shipment_export_mcp:
        application_environment += (f" {SHIPMENT_EXPORT_PROFILE_KEY}="
                                    f"{SHIPMENT_EXPORT_MCP_PROFILE}")
    if admin_audit_log is not None:
        if application_role != "app" or not re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(admin_audit_log)):
            raise ValueError("invalid Web admin audit path")
        environment += f"Environment=DAILYCHECK_ADMIN_AUDIT_LOG={admin_audit_log}\n"
        application_environment += " DAILYCHECK_ADMIN_AUDIT_LOG=${DAILYCHECK_ADMIN_AUDIT_LOG}"
        read_write_paths += f" {admin_audit_log}"
    exec_environment = ("PATH=/usr/bin:/bin LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 "
                        "DAILYCHECK_ENV=production DRY_RUN=${DRY_RUN} "
                        "DAILYCHECK_DB_DIR=${DAILYCHECK_DB_DIR} "
                        "DAILYCHECK_SECRET_KEY=${DAILYCHECK_SECRET_KEY} "
                        "DAILYCHECK_MCP_TOKEN=${DAILYCHECK_MCP_TOKEN}"
                        + application_environment)
    return f"""[Unit]
Description={description}
{conditions}After=network.target
[Service]
Type=simple
User={user}
Group={group}
SupplementaryGroups=
NoNewPrivileges=yes
CapabilityBoundingSet={capability_bounding_set}
AmbientCapabilities=
ProtectSystem={protect_system}
ProtectHome={protect_home}
PrivateTmp={private_tmp}
ProtectProc={protect_proc}
InaccessiblePaths={inaccessible_paths}
ReadWritePaths={read_write_paths}
WorkingDirectory={working_directory}
{environment}EnvironmentFile={environment_file}
{profile_mount}{pretests}ExecStart=/usr/bin/env -i {exec_environment} /usr/bin/setpriv --reuid={app_uid} --regid={app_gid} {group_clause} --bounding-set=-all --inh-caps=-all --ambient-caps=-all --no-new-privs {python} -B -m {module}
Restart={restart}
[Install]
WantedBy=multi-user.target
"""


def database_snapshot(directory: Path) -> dict:
    """Logical content, including updated values; never emit business rows."""
    files = sorted(directory.rglob("*.db"))
    if not files or not (directory / "master.db").is_file():
        raise ValueError("verification databases absent")
    result = {}
    for path in files:
        if path.is_symlink():
            raise ValueError("verification DB symlink")
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
            content = hashlib.sha256()
            for line in connection.iterdump():
                content.update(line.encode() + b"\n")
            result[str(path.relative_to(directory))] = content.hexdigest()
    return result


def validate_dryrun(before, after, response, journal):
    if (not before or before != after or response != {"login": True, "reset": True}
            or not re.search(r"\[dry_run\] BLOCKED write #\d+ .*UPDATE users SET password_hash=", journal)):
        raise ValueError("green intended UPDATE not proven isolated")


# The separate native dry-run evidence path shares the same pinned local
# session client. The current relay uses read-only preview-storage checks.
DRYRUN_HTTP = r'''
import html,json,os,re,runpy,sys,tempfile,urllib.parse
Probe=runpy.run_path(sys.argv[1])['Probe']
def csrf(body):
 m=re.search(r'name="csrf_token"[^>]*value="([^"]+)"',body)
 if not m: raise ValueError('green CSRF unavailable')
 return html.unescape(m[1])
def checked(result,expected):
 status,url,body=result
 if status!=200 or urllib.parse.urlsplit(url).path!=expected:
  raise ValueError('green route did not finish')
 return body
with tempfile.TemporaryDirectory(prefix='dc-native-probe-') as directory:
 probe=Probe('http://localhost:8091',directory)
 probe.csrf=csrf(checked(probe.get('/login'),'/login'))
 body=checked(probe.post('/login',{
  'username':os.environ['SIM_USER_USER'],'password':os.environ['SIM_USER_PASSWORD']}),'/select-warehouse')
 warehouse=re.search(r'/select-warehouse/(\d+)',body)
 if not warehouse: raise ValueError('green warehouse prerequisite absent')
 probe.csrf=csrf(body)
 checked(probe.post('/select-warehouse/'+warehouse[1],{}),'/land')
 probe.csrf=csrf(checked(probe.get('/users'),'/users'))
 body=checked(probe.post('/users/'+os.environ['DC_PROBE_USER_ID']+'/reset-password',{
  'password':os.environ['DC_PROBE_CHALLENGE']}),'/users')
 if '已重置' not in body or '的密码' not in body: raise ValueError('intended reset absent')
print(json.dumps({'login':True,'reset':True}))
'''


class ProtectedPipeline:
    def __init__(self, policy: InstalledPolicy):
        self.policy = policy
        value = policy.value.get("pipeline")
        keys = {"version", "helpers", "tools", "app_gid", "app_python", "app_runtime",
                "source_db", "green_db", "scratch_root", "log_directory", "backup_directory",
                "unit_directory", "nginx_conf", "app_environment_file", "blue_access_log", "green_access_log"}
        if (not isinstance(value, dict) or set(value) != keys or value["version"] != 1
                or set(value["helpers"]) != set(HELPERS)
                or set(value["tools"]) != TOOL_NAMES
                or type(value["app_gid"]) is not int or value["app_gid"] <= 0):
            raise ValueError("installed protected G executor policy required")
        self.value = value
        self.python = Path(value["app_python"])
        self._validate_installation()

    def _application_environment(self, raw):
        return validate_application_environment(
            raw, mcp_health_token=self.policy.mcp_health_token(), read_token=self.policy.read_token())

    def _private_paths(self):
        return [str(self.policy.location(k)) for k in (
            "directory", "review_directory", "key_file", "read_token_file", "runtime_file",
            "bootstrap_file")]

    def _admin_audit_log(self):
        return None

    def _database_write_paths(self):
        return (self.path("green_db"), self.path("source_db"))

    def path(self, key):
        path = Path(self.value[key])
        if not path.is_absolute() or ".." in path.parts or not re.fullmatch(r"[/a-zA-Z0-9_.-]+", str(path)):
            raise ValueError("invalid fixed pipeline path")
        return path

    def _validate_installation(self):
        p = self.policy
        if not p.fixture and sys.platform != "linux":
            raise ValueError("installed Linux executor required")
        for name, pin in self.value["helpers"].items():
            raw = read_protected(p.authority / name, p.owner,
                                 anchor=p.authority if p.fixture else None, private=False)
            if hashlib.sha256(raw).hexdigest() != pin:
                raise ValueError("protected pipeline helper changed")
        for name, pin in self.value["tools"].items():
            executable = shutil.which(name, path=CONTROL_PATH)
            if executable is None:
                raise ValueError("fixed pipeline tool absent: " + name)
            executable = Path(executable).resolve()
            protected_path(executable, executable.stat().st_uid if p.fixture else 0,
                           anchor=executable if p.fixture else None)
            if hashlib.sha256(executable.read_bytes()).hexdigest() != pin:
                raise ValueError("fixed pipeline tool changed: " + name)
        protected_path(self.python.resolve(), self.python.resolve().stat().st_uid if p.fixture else 0,
                       anchor=self.python.resolve() if p.fixture else None)
        root = self.python.parent.parent
        if root.is_relative_to(p.location("repo")) or root.is_relative_to(p.location("release_root")):
            raise ValueError("application runtime must be installed outside candidate")
        if self.value["app_runtime"] != application_runtime(self.python):
            raise ValueError("application runtime changed")
        if not p.fixture:
            for path in root.rglob("*"):
                protected_path(path.resolve() if path.is_symlink() else path, 0)
        for key in ("source_db", "green_db", "scratch_root", "log_directory", "backup_directory",
                    "unit_directory", "nginx_conf", "app_environment_file", "blue_access_log", "green_access_log"):
            path = self.path(key)
            # Mutable app DBs are separately owned; their parents stay protected.
            protected_path(path.parent if key in {"green_db", "source_db", "blue_access_log", "green_access_log"}
                           else path, p.owner, anchor=p.anchor, private=key == "log_directory")
        if not p.fixture and self.path("source_db").stat().st_uid != p.value["app_uid"]:
            raise ValueError("application-owned external production DB prerequisite absent")
        if (self.path("green_db") == self.path("source_db")
                or self.path("green_db").is_relative_to(self.path("source_db"))
                or p.authority.is_relative_to(p.location("repo"))
                or p.authority.is_relative_to(p.location("release_root"))):
            raise ValueError("candidate/control/DB domains overlap")
        private = [p.authority, p.path.parent, *(p.location(k) for k in (
            "repo", "directory", "review_directory", "key_file", "read_token_file", "runtime_file", "bootstrap_file")),
            self.path("app_environment_file"), self.path("log_directory")]
        for mutable in (self.path(k) for k in ("source_db", "green_db", "scratch_root", "green_access_log")):
            if any(mutable == path or mutable.is_relative_to(path) or path.is_relative_to(mutable) for path in private):
                raise ValueError("application write path overlaps protected control inputs")
        self.app_env = self._application_environment(
            read_protected(self.path("app_environment_file"), p.owner, anchor=p.anchor))
        shipment_export_web_gid(
            self.app_env, self.value["app_gid"], owner=p.owner, anchor=p.anchor)
        shipment_export_mcp_gid(
            self.app_env, self.value["app_gid"],
            shipment_export_web_gid(self.app_env, self.value["app_gid"],
                                     owner=p.owner, anchor=p.anchor))

    def _owned(self, candidate=None):
        active = deploy_state._native_owned(deploy_state.load_state(self.policy.location("directory")))
        if active["phase"] != "deploy" or candidate is not None and active["candidate"] != candidate:
            raise ValueError("protected executor attempt mismatch")
        return active["candidate"]

    def _release(self, candidate):
        return self.policy.location("release_root") / candidate["manifest"]["group_sha"]

    def _control_env(self, candidate):
        p = self.policy
        if not hasattr(self, "probe_env"):
            self.probe_env = {"SIM_USER_USER": "dcprobe_" + os.urandom(8).hex(),
                              "SIM_USER_PASSWORD": "dc" + os.urandom(24).hex()}
        return {"PATH": CONTROL_PATH, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
                **self.probe_env,
                "DAILYCHECK_DEPLOY_STATE_DIR": str(p.location("directory")),
                deploy_state.ATTEMPT_ENV: os.environ[deploy_state.ATTEMPT_ENV],
                deploy_state.ATTEMPT_FD_ENV: str(deploy_state.process_lock_fd()),
                "DC_NATIVE_POLICY": str(p.path), "DC_CONTROL_PYTHON": str(p.python),
                "DC_NATIVE_AUTHORITY": str(p.authority), "DC_NATIVE_REPO": str(p.location("repo")),
                "DAILYCHECK_APP_DIR": str(self._release(candidate)),
                "DAILYCHECK_SRC_DB_DIR": str(self.path("source_db")),
                "BLUE_MASTER": str(self.path("source_db") / "master.db"),
                "GREEN_DB": str(self.path("green_db")),
                "REPORT_DIR": str(self.path("log_directory")),
                "DC_NATIVE_LOG_DIR": str(self.path("log_directory")),
                "BLUE_ACCESS_LOG": str(self.path("blue_access_log")),
                "GREEN_ACCESS_LOG": str(self.path("green_access_log")),
                "BACKUP_DIR": str(self.path("backup_directory")),
                "EVIDENCE_BASE": str(self.path("log_directory")),
                "SYSTEMD_UNIT_DIR": str(self.path("unit_directory")),
                "NGINX_CONF": str(self.path("nginx_conf")),
                "GREEN_ENV_FILE": str(p.location("directory") / "unused-app.env"),
                "GREEN_MCP_ENV_FILE": str(p.location("directory") / "unused-mcp.env"),
                "NGINX_DAILYCHECK_CONF": str(self.path("nginx_conf"))}

    def _lower(self, args, *, db, scratch, input=None, extra=None, output=None, cwd=None):
        """The only candidate process boundary; no inherited descriptors/environment."""
        p = self.policy
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(scratch),
               "TMPDIR": str(scratch), "PYTHONDONTWRITEBYTECODE": "1",
               "DAILYCHECK_DB_DIR": str(db), **(extra or {})}
        command = ["/usr/bin/setpriv", "--reuid=" + str(p.value["app_uid"]),
                   "--regid=" + str(self.value["app_gid"]), "--clear-groups",
                   "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all",
                   "--no-new-privs", str(self.python), "-I", "-B", *args]
        candidate = self._owned()
        child = subprocess.Popen(command, cwd=cwd or self._release(candidate), env=env,
            close_fds=True, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=output if output is not None else subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True)
        stdout, _ = child.communicate(input)
        # Positive wait is mandatory; no timeout is relabelled as completion.
        return subprocess.CompletedProcess(command, child.returncode, stdout)

    def _scratch(self):
        scratch = Path(tempfile.mkdtemp(prefix="native-G-", dir=self.path("scratch_root")))
        os.chown(scratch, self._preview_uid(), self.value["app_gid"])
        scratch.chmod(0o700)
        return scratch

    def _export_release(self, candidate):
        """Export regular Git blobs only; no candidate hooks, symlinks or executables run."""
        p, manifest = self.policy, candidate["manifest"]
        release = self._release(candidate)
        if release.exists():
            raise ValueError("release already exists; reconcile instead of redeploy")
        tree, entries = literal_tree(p.location("repo"), manifest["group_sha"])
        if tree != manifest["tree_sha"]:
            raise ValueError("release tree changed")
        # Read literal blobs: archive/checkout attributes, filters and hooks
        # must never transform or execute candidate-controlled bytes as root.
        write_literal_release(p.location("repo"), manifest["group_sha"], tree, release,
                              entries, existing="reject")
        # The object-store checkout is never executed. Move only its detached
        # identity cursor under the existing state/attempt fences for core seal;
        # application bytes come from the immutable literal-blob release above.
        with deploy_state.state_transaction(p.location("directory")):
            self._owned(candidate)
            subprocess.run(["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-C", str(p.location("repo")), "update-ref", "--no-deref", "HEAD", manifest["group_sha"]],
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
                pass_fds=(deploy_state.process_lock_fd(),), check=True)

    def _stage(self, name, action):
        if deploy_state.cmd_native_stage(argparse.Namespace(stage=name, action=action)):
            raise ValueError("native journal rejected actual stage completion")

    def _candidate_units(self, candidate, *, promoted=False):
        p = self.policy
        release = self._release(candidate)
        app_env = getattr(self, "app_env", {})
        web_gid = shipment_export_web_gid(app_env, self.value["app_gid"], owner=p.owner, anchor=p.anchor)
        mcp_shipment_export = shipment_export_mcp_enabled(app_env)
        mcp_gid = shipment_export_mcp_gid(app_env, self.value["app_gid"], web_gid)
        access = self._candidate_access_log(promoted=promoted)
        config = {
            "environment_file": str(self.path("app_environment_file")),
            "read_write_paths": " ".join(str(path) for path in (*self._database_write_paths(), access)),
            "inaccessible_paths": " ".join(self._private_paths()),
            "app_uid": p.value["app_uid"],
            "admin_audit_log": self._admin_audit_log(),
        }
        database = self.path("source_db" if promoted else "green_db")
        for unit, module, role in (
                ("dailycheck-green.service", "gunicorn --workers 2 --bind 127.0.0.1:8091 --access-logfile " + str(access) + " app:create_app()", "app"),
                ("dailycheck-green-mcp.service", "mcp_server --transport http --host 127.0.0.1 --port 5101", "mcp")):
            settings = {**config, "app_gid": web_gid if role == "app" else
                        mcp_gid if mcp_shipment_export else self.value["app_gid"]}
            if role != "app":
                settings["admin_audit_log"] = None
            settings = self._candidate_role_settings(settings, role, promoted=promoted)
            yield unit, render_unit(
                description="DailyCheck protected native candidate",
                working_directory=str(release),
                environment_lines=[("PATH", "/usr/bin:/bin"), ("PYTHONDONTWRITEBYTECODE", "1"),
                                   ("DAILYCHECK_ENV", "production"),
                                   ("DRY_RUN", "false" if promoted else "true"),
                                   ("DAILYCHECK_DB_DIR", str(database))],
                module=module,
                python=str(self.python),
                application_role=role,
                application_inputs=tuple(
                    key for key in APPLICATION_ROLE_KEYS[role] if key in app_env
                    and (key != SHIPMENT_EXPORT_PROFILE_KEY or role == "app"
                         or mcp_shipment_export)),
                shipment_export_mcp=mcp_shipment_export if role == "mcp" else False,
                shipment_export_mcp_gid=mcp_gid if role == "mcp" else None,
                shipment_export_lock_gid=(self.value["app_gid"]
                                         if role == "mcp" and mcp_shipment_export else None),
                **settings,
            )

    def _candidate_role_settings(self, settings, role, *, promoted):
        return settings

    def _candidate_access_log(self, *, promoted):
        return self.path("green_access_log")

    def _prepare_access_log(self, *, promoted):
        access = self._candidate_access_log(promoted=promoted)
        uid = self.policy.value["app_uid"] if promoted else self._preview_uid()
        fd = os.open(access, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("green access log is not a dedicated file")
            os.fchown(fd, uid, self.value["app_gid"])
        finally:
            os.close(fd)

    def prepare_services(self, *, backup_suffix=""):
        """Fixed startup recipes; no candidate-provided unit/command is consumed."""
        if re.fullmatch(r"(?:|\.attempt-[0-9a-f]{32})", backup_suffix) is None:
            raise ValueError("invalid unit backup suffix")
        candidate = self._owned()
        p = self.policy
        if git(p.location("repo"), "rev-parse", "HEAD") != candidate["manifest"]["group_sha"]:
            raise ValueError("service release differs from fenced G")
        self._prepare_access_log(promoted=False)
        ensure_shipment_export_mcp_projection(
            getattr(self, "app_env", {}), self.value["app_gid"], owner=p.owner, anchor=p.anchor)
        for unit, content in self._candidate_units(candidate):
            path = self.path("unit_directory") / unit
            previous = read_protected(path, p.owner, anchor=p.anchor, private=False)
            # Preserve the pre-native recipe before replacing candidate import paths.
            backup = self.path("backup_directory") / (
                unit + ".native-" + candidate["manifest"]["group_sha"] + backup_suffix)
            with backup.open("xb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(previous)
            if any((self.path("unit_directory") / (unit + ".d")).glob("*.conf")):
                raise ValueError("unreviewed service drop-ins require installation reconciliation")
            path.write_text(content)
            path.chmod(0o644)
        subprocess.run(["/usr/bin/systemctl", "daemon-reload"],
                       env={"PATH": "/usr/bin:/bin"}, check=True)

    def _preview_uid(self):
        return self.policy.value["app_uid"]

    def _copy_candidate_database(self, db, scratch):
        code = "import shutil,sys; shutil.copytree(sys.argv[1],sys.argv[2],dirs_exist_ok=True,symlinks=False)"
        result = self._lower(["-c", code, str(self.path("source_db")), str(db)], db=db, scratch=scratch)
        if result.returncode:
            raise ValueError("application-authority DB copy failed")

    def copy_db(self):
        """Dereference the existing DB tree only with application read authority."""
        self._owned()
        db = self.path("green_db")
        if db.is_symlink():
            raise ValueError("green DB root cannot be a symlink")
        if db.exists():
            shutil.rmtree(db)
        db.mkdir(mode=0o700)
        os.chown(db, self.policy.value["app_uid"], self.value["app_gid"])
        scratch = self._scratch()
        try:
            self._copy_candidate_database(db, scratch)
        finally:
            shutil.rmtree(scratch)

    def execute(self, candidate, *, guard_fd, attempt):
        if (guard_fd != deploy_state.process_lock_fd()
                or json.loads(os.environ[deploy_state.ATTEMPT_ENV]) != attempt):
            raise ValueError("protected pipeline missing original fence/attempt")
        self._validate_installation()
        self._owned(candidate)
        env = self._control_env(candidate)
        with tempfile.TemporaryFile(mode="w+") as log:
            for stage in deploy_state.NATIVE_STAGES:
                self._owned(candidate)
                self._stage(stage, "start")
                if stage == "candidate":
                    self._export_release(candidate)
                    scratch = self._scratch()
                    try:
                        result = self._lower(["-m", "pip", "check"], db=scratch / "db", scratch=scratch)
                        if result.returncode:
                            raise ValueError("installed application dependencies incomplete")
                    finally:
                        shutil.rmtree(scratch)
                elif stage == "observe":
                    self._observe(candidate)
                else:
                    args = {"up": [str(candidate["manifest"]["subject_pr_number"]), candidate["manifest"]["group_sha"]],
                            "verify": [str(candidate["manifest"]["subject_pr_number"])],
                            "promote": [], "switch": ["green", "100"]}[stage]
                    result = subprocess.run(["/bin/bash", str(self.policy.authority / "scripts/blue_green" / (stage + ".sh")),
                                             *args], cwd=self.policy.authority, env=env,
                                            pass_fds=(guard_fd,), stdout=log, stderr=subprocess.STDOUT)
                    if result.returncode:
                        raise subprocess.CalledProcessError(result.returncode, stage)
                self._stage(stage, "done")

    def _observe(self, candidate):
        since = str(int(time.time()))
        deadline = time.monotonic() + self.policy.producer.minimum_observation_seconds
        while True:
            time.sleep(min(30, max(0, deadline - time.monotonic())))
            self._owned(candidate)
            try:
                for url in ("http://127.0.0.1:8080/", "http://127.0.0.1:8091/health"):
                    result = subprocess.run(["/usr/bin/curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                        "--max-time", "10", url], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
                    if result.returncode or result.stdout not in {"200", "302"}:
                        raise ValueError("native observation route failed")
                journal = subprocess.check_output(["/usr/bin/journalctl", "-u", "dailycheck-green.service",
                    "--since", "@" + since, "--no-pager"], env={"PATH": "/usr/bin:/bin"}, text=True)
                if "[dry_run] BLOCKED" in journal:
                    raise ValueError("native observation found blocked live writes")
            except Exception:
                self._rollback(candidate)
                raise
            if time.monotonic() >= deadline:
                return

    def _rollback(self, candidate):
        subprocess.run(["/bin/bash", str(self.policy.authority / "scripts/blue_green/switch.sh"), "blue", "100"],
            env=self._control_env(candidate), pass_fds=(deploy_state.process_lock_fd(),), check=True)

    def operation(self, operation):
        if operation not in OPERATIONS:
            raise ValueError("fixed candidate operation required")
        self._owned()
        scratch = self._scratch()
        try:
            if operation == "pytest":
                return self._pytest(scratch)
            user, password = (os.environ[k] for k in ("SIM_USER_USER", "SIM_USER_PASSWORD"))
            if operation == "sim-user":
                return self._sim_user(scratch, user, password)
            return self._dryrun(scratch)
        finally:
            shutil.rmtree(scratch)

    def _pytest(self, scratch, *, cwd=None, extra=None):
        log = self.path("log_directory") / "native-pytest.log"
        session = scratch / "session.json"
        code = ("import importlib.util,runpy,sys; "
                "s=importlib.util.spec_from_file_location('dc_approved_evidence',sys.argv.pop(1)); "
                "m=importlib.util.module_from_spec(s); sys.modules[s.name]=m; s.loader.exec_module(m); "
                "sys.path.insert(0,'.'); runpy.run_module('pytest',run_name='__main__')")
        with log.open("w") as output:
            result = self._lower(["-c", code, str(self.policy.authority / "scripts/ci/pytest_evidence.py"),
                "tests/", "--basetemp=" + str(scratch / "pytest"),
                "-q", "--tb=line", "-rfE", "--color=no", "-p", "no:cacheprovider", "-p", "dc_approved_evidence",
                "--dc-evidence=" + str(session)], db=scratch / "db", scratch=scratch, output=output,
                cwd=cwd, extra=extra)
        # Only the trusted checker decides from native exit and captured files.
        return subprocess.run([str(self.policy.python), "-I", "-B",
            str(self.policy.authority / "scripts/check_known_failures.py"), str(log),
            "--pytest-exit", str(result.returncode), "--session-file", str(session)],
            cwd=self.policy.authority, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            pass_fds=(deploy_state.process_lock_fd(),)).returncode

    def _sim_user(self, scratch, user, password):
        env = {"SIM_USER_USER": user, "SIM_USER_PASSWORD": password}
        code = "import runpy,sys; sys.path.insert(0,'.'); runpy.run_module('flask',run_name='__main__')"
        result = self._lower(["-c", code, "--app", "app", "create-user", "--admin", "--", user, password],
                             db=self.path("green_db"), scratch=scratch)
        if result.returncode:
            return result.returncode
        result = self._lower([str(self.policy.authority / "scripts/playwright/sim_user.py"),
                              "--base-url", "http://localhost:8091"],
                             db=self.path("green_db"), scratch=scratch, extra=env)
        # The probe logs only route outcomes, not request payloads or credentials.
        if result.stdout:
            print(result.stdout, end="")
        return result.returncode

    def _dryrun(self, scratch):
        db = self.path("green_db")
        if (db.resolve() == self.path("source_db").resolve()
                or os.path.samefile(db / "master.db", self.path("source_db") / "master.db")):
            raise ValueError("green probe cannot target production DB")
        env = {key: os.environ[key] for key in ("SIM_USER_USER", "SIM_USER_PASSWORD")}
        before = database_snapshot(db)
        with sqlite3.connect((db / "master.db").as_uri() + "?mode=ro", uri=True) as conn:
            rows = conn.execute("SELECT id FROM users WHERE username=? AND is_admin=1 AND is_active=1",
                                (env["SIM_USER_USER"],)).fetchall()
        if len(rows) != 1:
            raise ValueError("actual green verification user required")
        since = str(int(time.time()))
        result = self._lower(["-c", DRYRUN_HTTP,
                              str(self.policy.authority / "scripts/playwright/sim_user.py")],
                             db=db, scratch=scratch, extra={**env,
            "DC_PROBE_USER_ID": str(rows[0][0]), "DC_PROBE_CHALLENGE": "dc" + os.urandom(24).hex()})
        if result.returncode:
            raise ValueError("actual intended green probe failed")
        journal = subprocess.check_output(["/usr/bin/journalctl", "-u", "dailycheck-green.service",
            "--since", "@" + since, "--no-pager"], env={"PATH": "/usr/bin:/bin"}, text=True)
        validate_dryrun(before, database_snapshot(db), json.loads(result.stdout), journal)
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation", choices=sorted(OPERATIONS | {"prepare-services", "copy-db", "preview-storage", "promote-services", "verification-plan"}))
    args = parser.parse_args()
    if os.environ.get("DC_RELAY_MODE") == "1":
        from scripts.prod_agent.relay_pipeline import candidate_operation
        return candidate_operation(args.operation)
    # Policy path is fixed by the installed controller. This private helper is
    # never installed setuid or exposed to candidate code as a privileged RPC.
    from scripts.prod_agent.native_controller import POLICY_PATH

    policy = InstalledPolicy(POLICY_PATH)
    pipeline = ProtectedPipeline(policy)
    pipeline._owned()
    if args.operation == "prepare-services":
        pipeline.prepare_services()
        return 0
    if args.operation == "copy-db":
        pipeline.copy_db()
        return 0
    return pipeline.operation(args.operation)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("protected candidate operation failed", file=sys.stderr)
        raise SystemExit(1) from None
