"""Installed relay port for DailyCheck's protected blue/green shell helpers."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import pwd
import re
import secrets
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from scripts.blue_green import deploy_state as ds
from scripts.prod_agent import relay_git
from scripts.prod_agent.native_pipeline import (
    RELEASE_MODES,
    SHIPMENT_EXPORT_MCP_GID_KEY,
    SHIPMENT_EXPORT_MCP_KEY,
    SHIPMENT_EXPORT_MCP_PROFILE,
    SHIPMENT_EXPORT_MCP_SOURCE,
    SHIPMENT_EXPORT_PROFILE_KEY,
    SHIPMENT_EXPORT_PROFILE_SOURCE,
    SHIPMENT_EXPORT_WEB_PROFILE,
    ProtectedPipeline,
    ensure_shipment_export_mcp_projection,
    literal_tree,
    parse_application_environment,
    shipment_export_mcp_enabled,
    shipment_export_mcp_gid,
    shipment_export_web_gid,
    verify_literal_release,
    write_literal_release,
)
from scripts.prod_agent.native_ports import SystemdObserver, protected_path, read_protected
from scripts.prod_agent.relay_protocol import (
    STATE_PATH,
    SYSTEM_ENV,
    RoutingSwitchBlocked,
    StageFailure,
    digest,
    hex_id,
    require,
)

UNITS = {
    "blue": ["dailycheck.service", "dailycheck-mcp.service"],
    "green": ["dailycheck-green.service", "dailycheck-green-mcp.service"],
}
GREEN_WEB_PORT = 8091
ROUTING_PROOF_FILE = STATE_PATH.parent / "routing-proof.env"
ROUTING_PROOF_CREDENTIAL = "dailycheck-routing-proof"
ROUTING_PROOF_KEY = "DAILYCHECK_ROUTING_PROBE_SECRET"
ROUTING_PROOF_PORT = "DAILYCHECK_ROUTING_WEB_PORT"
ROUTING_MODE_KEY = "DAILYCHECK_MULTI_WAREHOUSE"
ROUTING_KEY_PATTERN = rb"DAILYCHECK_ROUTING_PROBE_SECRET=([A-Za-z0-9_-]{32,128})\n"

# The systemd unit already starts as root to run the fixed setpriv command.
# This isolated stdlib launcher projects the original allowlisted environment
# and reads just the credential staged by the unit manager. It passes the key
# in execve's environment so it never becomes a command-line argument.
_ROUTING_EXEC = (
    "import os,re,sys; "
    "cut=sys.argv.index('--'); "
    "pairs=[word.partition('=') for word in sys.argv[1:cut]]; "
    "env={key: value if sep else os.environ[key] for key,sep,value in pairs}; "
    f"path=os.path.join(os.environ['CREDENTIALS_DIRECTORY'],'{ROUTING_PROOF_CREDENTIAL}'); "
    "raw=open(path,'rb').read(256); "
    f"match=re.fullmatch({ROUTING_KEY_PATTERN!r},raw); "
    "match or sys.exit('invalid routing proof credential'); "
    f"env['{ROUTING_PROOF_KEY}']=match[1].decode('ascii'); "
    "argv=sys.argv[cut+1:]; os.execve(argv[0],argv,env)"
)


def _routing_proof_key(profile):
    enabled = profile.get("routing_mode_proof", False)
    require(type(enabled) is bool, "invalid routing proof opt-in")
    if not enabled:
        return None
    path = ROUTING_PROOF_FILE
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_nlink == 1, "unprotected routing proof credential")
    raw = read_protected(path, 0)
    match = re.fullmatch(ROUTING_KEY_PATTERN, raw)
    require(match and os.path.samestat(info, path.lstat()), "invalid routing proof credential")
    return match[1]


def _routing_unit(content, unit, control_python):
    prefix, marker, command = content.partition("ExecStart=/usr/bin/env -i ")
    line, newline, suffix = command.partition("\n")
    assignments, separator, launch = line.partition(" /usr/bin/setpriv ")
    require(marker and newline and separator and unit in UNITS["green"], "unexpected routing unit recipe")
    require(re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(control_python)),
            "invalid routing launcher interpreter")
    if unit == UNITS["green"][0]:
        require(f" --bind 127.0.0.1:{GREEN_WEB_PORT} " in launch, "routing Web port changed")
    selected = []
    for word in assignments.split():
        key, equal, value = word.partition("=")
        require(equal and (value == "${" + key + "}" or "$" not in value),
                "unexpected application input reference")
        if key != ROUTING_MODE_KEY:
            selected.append(key if value.startswith("${") else word)
    selected.append(f"{ROUTING_MODE_KEY}=true")
    if unit == UNITS["green"][1]:
        selected.append(f"{ROUTING_PROOF_PORT}={GREEN_WEB_PORT}")
    environment = " ".join(selected)
    program = _ROUTING_EXEC.replace("\\", "\\\\").replace('"', '\\"')
    return (prefix + f"LoadCredential={ROUTING_PROOF_CREDENTIAL}:{ROUTING_PROOF_FILE}\n"
            + f'ExecStart={control_python} -I -S -B -c "{program}" {environment} -- '
            + "/usr/bin/setpriv " + launch + newline + suffix)


def _verify_routing_environment(environment, key, web):
    expected = {
        ROUTING_PROOF_KEY: key,
        ROUTING_MODE_KEY: b"true",
        ROUTING_PROOF_PORT: None if web else str(GREEN_WEB_PORT).encode(),
    }
    for name, value in expected.items():
        prefix = name.encode() + b"="
        require([entry for entry in environment if entry.startswith(prefix)] ==
                ([] if value is None else [prefix + value]), "runtime routing proof input mismatch")


def _verify_routing_witness(master, key):
    nonce = secrets.token_hex(32)
    challenge = hmac.digest(key, b"request:" + nonce.encode() + b":", "sha256").hex()
    code, body = _http(GREEN_WEB_PORT, "/health", headers={
        "X-DailyCheck-Routing-Nonce": nonce, "X-DailyCheck-Routing-Proof": challenge,
    })
    try:
        envelope = json.loads(body)
        snapshot = envelope["snapshot"].encode()
        signature = hmac.digest(key, b"response:" + nonce.encode() + b":" + snapshot, "sha256").hex()
        info = master.stat()
        inode = hashlib.sha256(f"{info.st_dev}:{info.st_ino}".encode()).hexdigest()
        mode = json.loads(snapshot)
        require(code == 200 and hmac.compare_digest(signature, envelope["proof"])
                and mode["database"] == inode and mode["multi_warehouse"] is True
                and mode["dry_run"] is False, "runtime routing witness mismatch")
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("runtime routing witness mismatch") from None


def _mcp_order_changes_enabled(server, release_sha=None):
    """Installed opt-in: approved release SHAs may expose ORDER_CHANGES to MCP."""
    approved = server.profile.get("mcp_order_changes_releases", [])
    require(isinstance(approved, list), "invalid protected MCP order change releases")
    if not approved:
        return False
    head = server.expected["head"]
    known_releases = {head, server.runtime_base}
    require(all(hex_id(sha, 40) and sha in known_releases for sha in approved)
            and len(set(approved)) == len(approved), "invalid protected MCP order change releases")
    return (head if release_sha is None else release_sha) in approved


def _verify_mcp_order_changes(environment, enabled):
    values = [entry for entry in environment if entry.startswith(b"DAILYCHECK_ORDER_CHANGES=")]
    require(values == ([b"DAILYCHECK_ORDER_CHANGES=true"] if enabled else []),
            "runtime MCP order change input mismatch")


def verification_uid(profile):
    uid = profile.get("verification_uid")
    require(type(uid) is int and uid > 0 and uid != profile["app_uid"],
            "a separate preview UID is required")
    account = pwd.getpwnam("dc-relay-verify")
    gid = profile["pipeline"]["app_gid"]
    require(account.pw_uid == uid and account.pw_gid == gid
            and account.pw_shell == "/usr/sbin/nologin"
            and os.getgrouplist(account.pw_name, gid) == [gid],
            "dedicated preview account is absent or has unexpected access")
    return uid


def _audit_inode(path, uid, gid):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and (info.st_uid, info.st_gid) == (uid, gid) and stat.S_IMODE(info.st_mode) == 0o600,
            "private application-owned admin audit file required")
    require(not os.statvfs(path).f_flag & os.ST_RDONLY, "admin audit mount is read-only")
    return info.st_dev, info.st_ino


def admin_audit_path(server, web_gid):
    profile = server.profile
    pipeline = profile["pipeline"]
    path = Path(profile["admin_audit_log"])
    require(path.name == "admin_audit.log" and path == path.resolve() and ".." not in path.parts
            and re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(path)), "canonical admin audit path required")
    protected_path(path.parent, 0)
    other = [server.authority, server.directory, server.seed, STATE_PATH.parent,
             Path("/root"), Path("/etc/dailycheck-native"), Path("/etc/dailycheck-release"),
             Path("/var/lib/dailycheck-release")]
    other += [Path(profile[key]) for key in ("release_root", "baseline_blue", "baseline_green",
              "worker_signers", "control_python")
              if key in profile]
    other += [Path(pipeline[key]) for key in ("source_db", "green_db", "scratch_root",
              "unit_directory", "backup_directory", "log_directory") if key in pipeline]
    other += [Path(pipeline[key]) for key in ("app_environment_file", "app_python",
              "nginx_conf", "blue_access_log", "green_access_log") if key in pipeline]
    external = profile.get("external_warehouse_dbs", {})
    require(isinstance(external, dict) and all(isinstance(value, str) for value in external.values()),
            "invalid external warehouse registration")
    other += [Path(value).parent for value in external.values()]
    require(not any(path.parent.is_relative_to(item) or item.is_relative_to(path.parent)
                    for item in other), "admin audit directory overlaps a protected or data domain")
    _audit_inode(path, profile["app_uid"], web_gid)
    return path


class Policy:
    fixture = anchor = None
    owner = 0
    path = STATE_PATH

    def __init__(self, server):
        self.authority = server.authority
        self.python = Path(server.profile["control_python"])
        self.value = server.profile
        self.server = server
        protected_path(self.python.resolve(), 0)

    def location(self, key):
        if key == "repo":
            row = self.server.state()["worker_relay"]
            lane = {"anonymous_https": "direct.git", "incremental_bundle": "bundle.git"}
            return self.server.work / lane[row["source_method"]]
        if key == "directory":
            return self.server.directory
        if key == "release_root":
            return self.server.path(key)
        # The relay reads no release App credentials or native issuer state.
        return self.path.parent / key


class RelayPipeline(ProtectedPipeline):
    def __init__(self, server):
        self.server = server
        super().__init__(Policy(server))

    def _application_environment(self, raw):
        return parse_application_environment(raw)

    def _private_paths(self):
        return [str(self.server.directory), str(STATE_PATH.parent),
                "-/etc/dailycheck-release", "-/etc/dailycheck-native",
                "-/root", "-/var/lib/dailycheck-release"]

    def _owned(self, candidate=None):
        row, lock = self.server.owned(self.server.state())
        identity = ds.AttemptIdentity.from_env()
        require(ds.process_lock_fd() is not None and identity is not None and identity.owns(lock)
                and row["phase"] in {"staging", "rollback_started"}, "relay pipeline owner lost")
        return self._candidate_manifest()

    def _candidate_manifest(self):
        expected = self.server.expected
        return {"manifest": {"group_sha": expected["head"], "tree_sha": expected["tree"],
                             "subject_pr_number": expected["pr"]}}

    def _observed_candidate_manifest(self, role):
        """Read the sealed candidate for exact post-observation status/finalize readback.

        PR #85/gen57 attempt d940d12a5ac3465ebf674e82af41bc3b remains compatible
        under the same exact binding. Later attempts (including PR #88) reuse this
        path without the generation/attempt hard-gate; write gates stay on
        owned()/settled checks.
        """
        expected = self.server.expected
        if role != "green":
            return self._owned()
        state = self.server.state()
        row = state.get("worker_relay") or {}
        phase = row.get("phase")
        if phase not in {"verified", "armed", "settlement_pending", "settled"}:
            return self._owned()
        require(row.get("target") == expected and state["generation"] == expected["generation"],
                "post-observation target changed")
        if phase != "settled":
            self.server.owned(state)
        else:
            deployed = state.get("deployed") or {}
            outcome = state["outcomes"].get(expected["attempt"]) or {}
            require(state["lock"] is None and (deployed.get("pr"), deployed.get("sha"),
                    deployed.get("generation"), deployed.get("outcome_id")) ==
                    (expected["pr"], expected["head"], expected["generation"], expected["attempt"])
                    and outcome.get("result") == "success"
                    and outcome.get("public_receipt") == row.get("receipt"),
                    "settled candidate readback changed")
        return self._candidate_manifest()

    def _control_env(self, candidate):
        return {**super()._control_env(candidate), "DC_RELAY_MODE": "1",
                "DC_RELAY_HOSTED_VERIFY": "1" if self.server.profile.get("hosted_verify") is True else "0",
                "BLUE_SERVICE_UNIT": UNITS["blue"][0], "GREEN_SERVICE_UNIT": UNITS["green"][0]}

    def _admin_audit_log(self):
        web_gid = shipment_export_web_gid(self.app_env, self.value["app_gid"])
        return admin_audit_path(self.server, web_gid)

    def _database_write_paths(self):
        paths = super()._database_write_paths()
        profile = self.server.profile
        external = profile.get("external_warehouse_dbs", {})
        require(isinstance(external, dict), "invalid external warehouse registration")
        if not external:
            return paths
        require(database_identity(self.path("source_db"), external) == profile["source_db_identity"],
                "approved external warehouse identity changed")
        protected = (self.server.authority, self.server.directory, self.server.seed,
                     STATE_PATH.parent, Path("/root"), Path("/etc"))
        parents = tuple(Path(target).parent for target in external.values())
        require(all(str(parent) != "/" and re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(parent))
                    and not any(parent.is_relative_to(path) or path.is_relative_to(parent)
                                for path in protected)
                    for parent in parents), "external warehouse write directory overlaps control paths")
        return tuple(dict.fromkeys((*paths, *parents)))

    def _preview_uid(self):
        return verification_uid(self.server.profile)

    def _hidden_database_paths(self):
        source, *external = self._database_write_paths()[1:]
        return (source, *external)

    def _preview_masks(self):
        return (*self._private_paths(), *(str(path) for path in self._hidden_database_paths()))

    def _candidate_access_log(self, *, promoted):
        access = super()._candidate_access_log(promoted=promoted)
        return access if promoted else access.with_name("dailycheck-relay-preview-access.log")

    def _candidate_routing_proof(self):
        key = _routing_proof_key(self.server.profile)
        if key is not None:
            require(self._stockout_release(self.server.expected["head"]),
                    "routing proof requires a stockout release")
            require(self.app_env.get(ROUTING_MODE_KEY, "").lower() in {"true", "on", "1", "yes"},
                    "routing proof requires explicit multi-warehouse mode")
        return key

    def _candidate_units(self, candidate, *, promoted=False):
        db = self.path("source_db" if promoted else "green_db")
        require(re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(db)) and ".." not in db.parts,
                "invalid protected database launch path")
        proof = promoted and self._candidate_routing_proof() is not None
        mcp_order_changes = _mcp_order_changes_enabled(self.server)
        for unit, content in super()._candidate_units(candidate, promoted=promoted):
            # The legacy up/promote shell calls inspect both Environment and
            # ExecStart. Render these two fixed policy values literally in both
            # locations so neither shell changes the protected unit recipe.
            values = {"DRY_RUN": "false" if promoted else "true", "DAILYCHECK_DB_DIR": str(db)}
            for key, value in values.items():
                reference = f"{key}=${{{key}}}"
                require(content.count(reference) == 1 and f"Environment={key}={value}\n" in content,
                        "unexpected protected unit declaration")
                content = content.replace(reference, f"{key}={value}", 1)
            if unit == UNITS["green"][1] and mcp_order_changes:
                launcher = " /usr/bin/setpriv "
                require(content.count(launcher) == 1 and "DAILYCHECK_ORDER_CHANGES=" not in content,
                        "unexpected protected MCP unit declaration")
                content = content.replace(launcher, " DAILYCHECK_ORDER_CHANGES=true" + launcher, 1)
            yield unit, _routing_unit(content, unit, self.policy.python.resolve()) if proof else content

    def _candidate_role_settings(self, settings, role, *, promoted):
        access_log = self._candidate_access_log(promoted=promoted)
        if promoted:
            paths = (*self._hidden_database_paths(), access_log)
            settings["read_write_paths"] = " ".join(map(str, paths))
            return settings
        settings.update(
            app_uid=self._preview_uid(),
            read_write_paths=f"{self.path('green_db')} {access_log}",
            inaccessible_paths=" ".join(self._preview_masks()),
            protect_proc="invisible",
            environment_file=str(self.server.work / "preview.env"),
            admin_audit_log=(self.path("green_db") / ".preview-admin-audit.log"
                             if role == "app" else None),
        )
        return settings

    def prepare_services(self):
        self._owned()
        self._stop_green_on_blue()
        ensure_shipment_export_mcp_projection(self.app_env, self.value["app_gid"])
        # The unit manager reads this file before applying the namespace. Preview
        # processes get new local credentials and only the same feature switches.
        preview = {"DAILYCHECK_SECRET_KEY": secrets.token_urlsafe(48),
                   "DAILYCHECK_MCP_TOKEN": secrets.token_urlsafe(48)}
        for key in ("DAILYCHECK_MULTI_WAREHOUSE", "DAILYCHECK_ORDER_CHANGES",
                    SHIPMENT_EXPORT_PROFILE_KEY):
            if key in self.app_env:
                preview[key] = self.app_env[key]
        path = self.server.work / "preview.env"
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as output:
            output.writelines(f"{key}={value}\n" for key, value in preview.items())
        retry = self.server.profile.get("verified_retry") is not None
        suffix = ".attempt-" + self.server.expected["attempt"] if retry else ""
        super().prepare_services(backup_suffix=suffix)

    def _copy_candidate_database(self, db, scratch):
        # Trusted isolated Python is the only preview-stage caller allowed to
        # see the source. It starts outside the release and never imports it.
        code = "import shutil,sys; shutil.copytree(sys.argv[1],sys.argv[2],dirs_exist_ok=True,symlinks=False)"
        result = super()._lower(["-c", code, str(self.path("source_db")), str(db)],
                                db=db, scratch=scratch, cwd=Path("/"))
        require(result.returncode == 0, "application-authority DB copy failed")
        uid, gid = self._preview_uid(), self.value["app_gid"]
        for path in db.rglob("*"):
            require(not path.is_symlink(), "unexpected symlink inside preview copy")
            os.chown(path, uid, gid)
        os.chown(db, uid, gid)
        web_gid = shipment_export_web_gid(self.app_env, gid)
        fd = os.open(db / ".preview-admin-audit.log", os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as sink:
            os.fchown(sink.fileno(), uid, web_gid)

    def copy_db(self):
        self._owned()
        require(_route(self.path("nginx_conf").read_text()) == "blue",
                "copy requires the green route to have zero traffic")
        self._check_green_stopped()
        super().copy_db()

    def _check_green_stopped(self):
        for unit in UNITS["green"]:
            properties = subprocess.check_output(
                ["/usr/bin/systemctl", "show", unit, "-p", "ActiveState", "-p", "MainPID"],
                env=SYSTEM_ENV, text=True)
            values = dict(line.split("=", 1) for line in properties.splitlines())
            require(values["ActiveState"] in {"inactive", "failed"} and values["MainPID"] == "0",
                    "green service still has an active process")

    def _stop_green_on_blue(self):
        row, _ = self.server.owned(self.server.state())
        require(self.server.runtime("blue") == row["rollback_runtime"],
                "confirmed Web and MCP traffic on the original blue runtime required")
        self._stop_green()

    def _stop_green(self):
        subprocess.run(["/usr/bin/systemctl", "stop", *UNITS["green"]], env=SYSTEM_ENV, check=True)
        self._check_green_stopped()

    def _lower(self, args, *, db, scratch, input=None, extra=None, output=None, cwd=None):
        candidate = self._owned()
        launcher = protected_path(Path("/usr/bin/systemd-run"), 0)
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(scratch),
               "TMPDIR": str(scratch), "PYTHONDONTWRITEBYTECODE": "1",
               "DAILYCHECK_DB_DIR": str(db), **(extra or {})}
        writable = [str(scratch)]
        if db == self.path("green_db"):
            writable.append(str(db))
        command = [str(launcher), "--quiet", "--wait", "--pipe", "--collect",
                   "--service-type=exec", "--expand-environment=no",
                   "--uid=" + str(self._preview_uid()), "--gid=" + str(self.value["app_gid"]),
                   "--working-directory=" + str(cwd or self._release(candidate)),
                   "--property=NoNewPrivileges=yes", "--property=CapabilityBoundingSet=",
                   "--property=ProtectProc=invisible", "--property=ProtectSystem=strict",
                   "--property=PrivateTmp=yes",
                   "--property=InaccessiblePaths=" + " ".join(self._preview_masks()),
                   "--property=ReadWritePaths=" + " ".join(writable)]
        if db != self.path("green_db"):
            command.append("--property=PrivateNetwork=yes")
        command += ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()),
                    str(self.python), "-I", "-B", *args]
        return subprocess.run(command, cwd="/", env=SYSTEM_ENV, input=input,
                              stdin=None if input is not None else subprocess.DEVNULL,
                              stdout=output if output is not None else subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, check=False)

    def verify_preview_storage(self):
        self._owned()
        db = self.path("green_db")
        scopes = self._hidden_database_paths()
        source = self.path("source_db")
        expected = {path.relative_to(source): path.stat()
                    for path in (source / "master.db", *sorted((source / "warehouses").glob("*.db")))}
        mcp_order_changes = _mcp_order_changes_enabled(self.server)
        for unit in UNITS["green"]:
            pid = int(subprocess.check_output(
                ["/usr/bin/systemctl", "show", unit, "-p", "MainPID", "--value"], env=SYSTEM_ENV))
            require(pid > 1, "preview process is absent")
            proc = Path("/proc") / str(pid)
            status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines())
            require(status["Uid"].split() == [str(self._preview_uid())] * 4
                    and status["NoNewPrivs"].strip() == "1"
                    and int(status["CapEff"], 16) == 0,
                    "preview must run under the dedicated, unprivileged UID")
            options = (proc / "environ").read_bytes().split(b"\0")
            require([value for value in options if value.startswith(b"DAILYCHECK_DB_DIR=")] ==
                    [os.fsencode("DAILYCHECK_DB_DIR=" + str(db))]
                    and b"DRY_RUN=true" in options, "preview uses an unexpected database or mode")
            if unit == UNITS["green"][1]:
                _verify_mcp_order_changes(options, mcp_order_changes)
            root = proc / "root"
            for path in scopes:
                view = root / path.relative_to("/")
                # The mounted root is only inspected by the operator. No open for
                # write and no application-level mutation is used as evidence.
                try:
                    mode = view.stat().st_mode
                except (FileNotFoundError, PermissionError):
                    continue
                require(stat.S_IMODE(mode) == 0, "production DB path is visible in preview")
            for file, original in expected.items():
                actual = (root / db.relative_to("/") / file).lstat()
                require(stat.S_ISREG(actual.st_mode)
                        and (actual.st_dev, actual.st_ino) != (original.st_dev, original.st_ino)
                        and actual.st_uid == self._preview_uid(), "preview DB is not an independent local file")
        print("Preview storage: both services use independent copies; production paths are masked.")

    def promote_services(self):
        candidate = self._owned()
        require(_route(self.path("nginx_conf").read_text()) == "blue",
                "promotion refuses to replace the route carrying traffic")
        self.verify_preview_storage()
        preview_units = dict(self._candidate_units(candidate))
        live_units = dict(self._candidate_units(candidate, promoted=True))
        for unit, preview in preview_units.items():
            installed = read_protected(self.path("unit_directory") / unit, 0, private=False)
            require(installed == preview.encode(), "preview unit has changed since verification")
        self._prepare_access_log(promoted=True)
        for unit, payload in live_units.items():
            path = self.path("unit_directory") / unit
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
                replacement = Path(output.name)
                try:
                    output.write(payload)
                    output.flush()
                    os.fchmod(output.fileno(), 0o644)
                    os.replace(replacement, path)
                finally:
                    replacement.unlink(missing_ok=True)

    def _pytest(self, scratch):
        self._owned()
        audit = scratch / "admin_audit.log"
        fd = os.open(audit, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as sink:
            os.fchown(sink.fileno(), self._preview_uid(), self.value["app_gid"])
        # This sibling of the UID-owned scratch is root-prepared and root-owned.
        # Runtime and control paths, including the repo's seed alternate, stay private.
        with tempfile.TemporaryDirectory(prefix="relay-check1-", dir=self.path("scratch_root")) as tmp:
            parent = Path(tmp)
            checkout = parent / "source"
            prepare_test_checkout(self.policy.location("repo"), self.server.expected, checkout)
            parent.chmod(0o711)
            return super()._pytest(scratch, cwd=checkout, extra={
                "DAILYCHECK_ADMIN_AUDIT_LOG": str(audit),
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                "GIT_CONFIG_VALUE_0": str(checkout),
            })

    def prepare(self, repo):
        candidate = self._owned()
        self._verify_stage_database()
        self._candidate_routing_proof()
        self._admin_audit_log()
        expected = self.server.expected
        require(repo == self.policy.location("repo"), "wrong protected source store")
        tree, entries = literal_tree(repo, expected["head"])
        require(tree == expected["tree"], "literal candidate tree changed")
        reuse = "verify" if self.server.profile.get("verified_retry") is not None else "reject"
        release = self._release(candidate)
        write_literal_release(repo, expected["head"], tree, release, entries, existing=reuse)
        require(not release.stat().st_mode & 0o222
                and all(path.lstat().st_uid == 0 for path in (release, *release.rglob("*"))),
                "immutable root-owned release required")
        relay_git.git(repo, "update-ref", "--no-deref", "HEAD", expected["head"])

    def verification_plan(self):
        self._owned()
        require(self.server.profile.get("hosted_verify") is True,
                "hosted verification is not enabled for this lane")
        self.server.source()
        row, _ = self.server.owned(self.server.state())
        expected = self.server.expected
        repo = self.policy.location("repo")
        ci = row["ci"]
        require(hex_id(ci, 64)
                and relay_git.git(repo, "rev-parse", "HEAD").strip().decode() == expected["head"],
                "signed hosted validation or checked-out head unavailable")
        changed = relay_git.git(repo, "diff", "--no-renames", "--name-only", "-z",
                                expected["base"], expected["head"]).split(b"\0")
        require(changed[-1:] == [b""] and len(changed) >= 2, "empty verification change set")
        docs = all(path in {b"docs/DEV_ENV.md", b"README.md", b"CHANGELOG.md"} for path in changed[:-1])
        print("docs-only" if docs else "user-paths")
        print(json.dumps({"commit": expected["head"], "signed_ci_sha256": ci,
                          "hosted_checks": ["test", "agent-framework-reports"]}, sort_keys=True))

    def _stockout_release(self, sha):
        present = relay_git.stockout_release(self.policy.location("repo"), sha)
        require(present is not None, "stockout object lookup failed")
        return present

    def _verify_stage_database(self):
        source = self.path("source_db")
        profile = self.server.profile
        try:
            identity = database_identity(source, profile.get("external_warehouse_dbs"))
            require(identity == profile["source_db_identity"], "live DB identity changed")
        except (OSError, ValueError) as exc:
            raise RoutingSwitchBlocked("database_identity_unavailable") from exc

    def stage(self, name):
        candidate = self._owned()
        self._verify_stage_database()
        self._run_stage(name, candidate)

    def _run_stage(self, name, candidate):
        expected = self.server.expected
        if name != "rollback":
            repo = self.policy.location("repo")
            require(relay_git.git(repo, "rev-parse", "HEAD").strip().decode() == expected["head"],
                    "protected stage cursor changed")
        args = {"up": ("up.sh", str(expected["pr"]), expected["head"]),
                "verify": ("verify.sh", str(expected["pr"])), "promote": ("promote.sh",),
                "switch": ("switch.sh", "green", "100"),
                "rollback": ("switch.sh", "blue", "100")}[name]
        script, *argv = args
        log = self.server.work / (name + ".log")
        env = self._control_env(candidate)
        if name == "verify" and self.server.profile.get("hosted_verify") is True:
            verify_dir = self.server.work / "verification"
            verify_dir.mkdir(mode=0o700)
            env.update(REPORT_DIR=str(verify_dir), DC_NATIVE_LOG_DIR=str(verify_dir))
        with log.open("xb") as stream:
            with subprocess.Popen(
                ["/bin/bash", str(self.policy.authority / "scripts/blue_green" / script), *argv],
                env=env, cwd=self.policy.authority,
                pass_fds=(ds.process_lock_fd(),), stdin=subprocess.DEVNULL,
                stdout=stream, stderr=subprocess.STDOUT,
            ) as child:
                while True:
                    try:
                        exit_code = child.wait(timeout=15)
                        break
                    except subprocess.TimeoutExpired:
                        self.server._set()
        if exit_code > 0:
            raise StageFailure(name)
        require(exit_code == 0, "stage died without a normal exit")
        if name == "rollback":
            self._stop_green_on_blue()


def prepare_test_checkout(repo, expected, checkout):
    """Build an independent local Git view using only literal bytes and Git plumbing."""
    head, base = expected["head"], expected["base"]
    relay_git.check_objects(repo, expected)
    tree, entries = literal_tree(repo, head)
    require(tree == expected["tree"], "test checkout candidate tree changed")
    write_literal_release(repo, head, tree, checkout, entries)
    checkout.chmod(0o755)
    (checkout / "release.json").unlink()
    # Preserve usual Git working-tree modes on the test view. The root owner
    # is still the only writer, and tests can mutate their own copies of blobs.
    for path in checkout.rglob("*"):
        if path.is_dir():
            path.chmod(0o755)
    for row in entries:
        (checkout / row["path"]).chmod(RELEASE_MODES[row["mode"]] | stat.S_IWUSR)
    relay_git.git(checkout, "init", "--template=")
    metadata = checkout / ".git"
    # No local clone, external alternate, hardlinks, transport, hooks or candidate
    # checkout/filter execution. Copy H's object graph, including exact ancestor B.
    relay_git.git(repo, "pack-objects", "--revs", str(metadata / "objects/pack/pack"),
                  input=(head + "\n").encode())
    for key, value in (("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"),
                       ("credential.helper", ""), ("protocol.allow", "never")):
        relay_git.git(checkout, "config", key, value)
    relay_git.git(checkout, "update-ref", "--no-deref", "HEAD", head)
    relay_git.git(checkout, "update-ref", "refs/remotes/origin/main", base)
    relay_git.git(checkout, "read-tree", head)
    relay_git.check_objects(checkout, expected)
    for path in metadata.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    metadata.chmod(0o555)


def candidate_operation(operation):
    from scripts.prod_agent.relay_vps import Server

    fd = ds.process_lock_fd()
    require(os.geteuid() == 0 and fd is not None, "private protected helper")
    probe = {k: os.environ[k] for k in ("SIM_USER_USER", "SIM_USER_PASSWORD")}
    server = Server(STATE_PATH)
    server._bind_owner(fd)
    os.environ.update(probe)
    pipeline = RelayPipeline(server)
    pipeline._owned()
    if operation == "prepare-services":
        pipeline.prepare_services()
    elif operation == "copy-db":
        pipeline.copy_db()
    elif operation == "preview-storage":
        pipeline.verify_preview_storage()
    elif operation == "promote-services":
        pipeline.promote_services()
    elif operation == "verification-plan":
        pipeline.verification_plan()
    else:
        return pipeline.operation(operation)
    return 0


def _http(port, path, token=None, *, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        request_headers = dict(headers or ())
        if token:
            request_headers["Authorization"] = "Bearer " + token
        connection.request("GET", path, headers=request_headers)
        response = connection.getresponse()
        return response.status, response.read(65537)
    finally:
        connection.close()


def _protected_baseline_mcp_projection(color, app_env, app_gid, pipeline) -> bool:
    """Return whether the installed baseline MCP unit already carries the opt-in projection.

    First-enable leaves previous/standby/blue on Web-only MCP while the protected
    env already authorizes the candidate. After that release lands, baseline unit
    refresh installs the same projection fingerprint; subsequent observes and
    rollbacks must expect that enabled baseline, not the legacy Web-only one.
    """
    if not shipment_export_mcp_enabled(app_env):
        return False
    web_gid = shipment_export_web_gid(app_env, app_gid)
    mcp_gid = shipment_export_mcp_gid(app_env, app_gid, web_gid)
    unit_path = protected_path(Path(pipeline["unit_directory"]) / UNITS[color][1], 0)
    content = read_protected(unit_path, 0, private=False).decode("ascii")
    mount = f"BindReadOnlyPaths={SHIPMENT_EXPORT_MCP_SOURCE}:{SHIPMENT_EXPORT_MCP_PROFILE}"
    has_mount = mount in content
    has_gid = f"--regid={mcp_gid}" in content
    has_lock_group = f"--groups={app_gid}" in content
    has_path = f"{SHIPMENT_EXPORT_PROFILE_KEY}={SHIPMENT_EXPORT_MCP_PROFILE}" in content
    markers = (has_mount, has_gid, has_lock_group, has_path)
    if any(markers) and not all(markers):
        raise ValueError("protected baseline MCP projection fingerprint is incomplete")
    return all(markers)


def _observe_mcp_projection(role, app_env, *, baseline_mcp_projection=False) -> bool:
    """Decide whether this observe stage requires the opt-in MCP projection.

    Candidate green always follows the approved env opt-in. Baseline roles
    (previous/standby/blue) follow the installed protected baseline fingerprint:
    legacy Web-only stays app-gid/no-mount; an already-enabled baseline keeps
    its projection through prepare and rollback.
    """
    if not shipment_export_mcp_enabled(app_env):
        return False
    if role in {"green", "candidate-standby"}:
        return True
    return baseline_mcp_projection


def _expected_runtime_gids(color, role, app_env, app_gid, *, baseline_mcp_projection=False):
    """Map observed units to the GID boundary for this release stage."""
    web_gid = shipment_export_web_gid(app_env, app_gid)
    mcp_enabled = _observe_mcp_projection(
        role, app_env, baseline_mcp_projection=baseline_mcp_projection)
    mcp_gid = shipment_export_mcp_gid(app_env, app_gid, web_gid)
    return {
        UNITS[color][0]: web_gid if SHIPMENT_EXPORT_PROFILE_KEY in app_env else app_gid,
        UNITS[color][1]: mcp_gid if mcp_enabled else app_gid,
    }, web_gid, mcp_gid, mcp_enabled


def _expected_supplementary_groups(color, *, mcp_enabled, app_gid):
    """Exact Groups set per unit. Only enabled MCP projection may carry {app_gid}."""
    web_unit, mcp_unit = UNITS[color]
    groups = {web_unit: frozenset(), mcp_unit: frozenset()}
    if mcp_enabled:
        groups[mcp_unit] = frozenset({app_gid})
    return groups


def _verify_shipment_profile_process(proc, role, app_env, app_gid, web_gid, mcp_gid, *,
                                     mcp_enabled):
    """Verify role-specific profile path, RO mount and source/projection digest."""
    raw_env = (proc / "environ").read_bytes().split(b"\0")
    fields = {}
    for item in raw_env:
        if item and b"=" in item:
            key, value = item.split(b"=", 1)
            fields[key.decode("ascii")] = value.decode("ascii")
    if SHIPMENT_EXPORT_MCP_KEY in fields or SHIPMENT_EXPORT_MCP_GID_KEY in fields:
        raise ValueError("shipment control inputs reached an application process")
    if SHIPMENT_EXPORT_PROFILE_KEY not in app_env:
        if SHIPMENT_EXPORT_PROFILE_KEY in fields:
            raise ValueError("shipment profile appeared without protected configuration")
        allowed_mounts = {str(SHIPMENT_EXPORT_WEB_PROFILE), str(SHIPMENT_EXPORT_MCP_PROFILE)}
        mounted = [line.split()[4] for line in (proc / "mountinfo").read_text().splitlines()
                   if len(line.split()) > 4 and line.split()[4] in allowed_mounts]
        if mounted:
            raise ValueError("shipment profile mount appeared without protected configuration")
        return None
    source = protected_path(SHIPMENT_EXPORT_PROFILE_SOURCE, 0)
    source_stat = source.lstat()
    if (not stat.S_ISREG(source_stat.st_mode) or source_stat.st_uid != 0
            or source_stat.st_nlink != 1 or stat.S_IMODE(source_stat.st_mode) != 0o440
            or source_stat.st_gid != web_gid):
        raise ValueError("protected shipment source identity mismatch")
    source_digest = hashlib.sha256(read_protected(source, 0, private=False)).hexdigest()
    if role == "web":
        expected_path = str(SHIPMENT_EXPORT_WEB_PROFILE)
        backing = source
    elif role == "mcp" and mcp_enabled:
        if mcp_gid is None or mcp_gid in {app_gid, web_gid}:
            raise ValueError("MCP shipment group is not isolated")
        projection = protected_path(SHIPMENT_EXPORT_MCP_SOURCE, 0)
        projection_stat = projection.lstat()
        projection_digest = hashlib.sha256(read_protected(
            projection, 0, private=False)).hexdigest()
        if (not stat.S_ISREG(projection_stat.st_mode) or projection_stat.st_uid != 0
                or projection_stat.st_gid != mcp_gid or projection_stat.st_nlink != 1
                or stat.S_IMODE(projection_stat.st_mode) != 0o440
                or projection_digest != source_digest):
            raise ValueError("MCP shipment projection identity or digest mismatch")
        expected_path = str(SHIPMENT_EXPORT_MCP_PROFILE)
        other_path = str(SHIPMENT_EXPORT_WEB_PROFILE)
        backing = projection
    else:
        if SHIPMENT_EXPORT_PROFILE_KEY in fields:
            raise ValueError("MCP shipment profile is not explicitly enabled")
        allowed_mounts = {str(SHIPMENT_EXPORT_WEB_PROFILE), str(SHIPMENT_EXPORT_MCP_PROFILE)}
        mount_rows = [line.split() for line in (proc / "mountinfo").read_text().splitlines()
                      if len(line.split()) > 4 and line.split()[4] in allowed_mounts]
        if mount_rows:
            raise ValueError("shipment profile mounted into MCP without explicit enablement")
        return source_digest
    if fields.get(SHIPMENT_EXPORT_PROFILE_KEY) != expected_path:
        raise ValueError("runtime shipment profile path differs from its role")
    target = proc / "root" / Path(expected_path).relative_to("/")
    mountpoint = expected_path.replace(" ", "\\040")
    if role == "web":
        other_path = str(SHIPMENT_EXPORT_MCP_PROFILE)
    rows = [line.split() for line in (proc / "mountinfo").read_text().splitlines()
            if len(line.split()) > 5 and line.split()[4] == mountpoint]
    other_rows = [line.split() for line in (proc / "mountinfo").read_text().splitlines()
                  if len(line.split()) > 4 and line.split()[4] == other_path.replace(" ", "\\040")]
    target_stat = target.lstat()
    descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(descriptor)
        target_digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            for block in iter(lambda: stream.read(65536), b""):
                target_digest.update(block)
    finally:
        os.close(descriptor)
    if (len(rows) != 1 or other_rows or "ro" not in rows[0][5].split(",")
            or not stat.S_ISREG(target_stat.st_mode)
            or (opened.st_dev, opened.st_ino) != (target_stat.st_dev, target_stat.st_ino)
            or not os.path.samefile(target, backing)
            or not os.statvfs(target).f_flag & os.ST_RDONLY
            or target_digest.hexdigest() != source_digest):
        raise ValueError("runtime shipment profile is not the approved read-only projection")
    return source_digest


def _tail(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "instance log identity")
        stream.seek(max(0, info.st_size - 512 * 1024))
        return stream.read(1024 * 1024)


def _route(config):
    result = []
    config = re.sub(r"(?m)#[^\n]*", "", config)
    for name, blue, green in (("dailycheck", 8090, 8091), ("dailycheck-mcp", 5100, 5101)):
        body = re.findall(r"(?m)^\s*upstream " + name + r"\s*\{([^{}]+)\}", config)
        require(len(body) == 1, "unknown Nginx upstream")
        server_line = r"server\s+127\.0\.0\.1:(\d+)\s+(down|weight=100)"
        directives = body[0].strip().split(";")
        matches = [re.fullmatch(server_line, line.strip()) for line in directives[:-1]]
        require(not directives[-1].strip() and all(matches), "unexpected upstream directive")
        matches = [match.groups() for match in matches]
        require(len(matches) == 2 and {p for p, _ in matches} == {str(blue), str(green)}
                and {mode for _, mode in matches} == {"down", "weight=100"},
                "upstream must be pinned at 100 percent")
        active = next(p for p, mode in matches if mode == "weight=100")
        result.append("blue" if active == str(blue) else "green")
    require(result[0] == result[1], "app/MCP routes diverged")
    return result[0]


def database_identity(path, external=None, *, view=Path("/")):
    """Physical identity of the approved directory, Master and each warehouse DB."""
    def entry(file, file_type):
        info = file.lstat()
        require(stat.S_IFMT(info.st_mode) == file_type, "unexpected DB layout or symlink")
        return [info.st_dev, info.st_ino, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)]

    external = external if external is not None else {}
    require(isinstance(external, dict), "invalid external warehouse registration")
    path = view / path.relative_to("/")
    for parent in path.parents:
        if parent == view:
            break
        entry(parent, stat.S_IFDIR)
    warehouses = path / "warehouses"
    for directory in (path, warehouses):
        require(not os.statvfs(directory).f_flag & os.ST_RDONLY, "runtime DB mount is read-only")
    master = path / "master.db"
    require(not os.statvfs(master).f_flag & os.ST_RDONLY, "master DB mount is read-only")
    identity = {".": entry(path, stat.S_IFDIR), "master.db": entry(master, stat.S_IFREG),
                "warehouses": entry(warehouses, stat.S_IFDIR)}
    physical = {tuple(identity["master.db"][:2])}
    files = {file.name: file for file in warehouses.glob("*.db")}
    require(external.keys() <= files.keys(), "registered external warehouse absent")
    for name, file in sorted(files.items()):
        key = "warehouses/" + name
        if name in external:
            target = Path(external[name])
            require(target.is_absolute() and ".." not in target.parts,
                    "canonical external warehouse path required")
            lexical = os.readlink(file)
            declared = Path(lexical)
            if not declared.is_absolute():
                declared = Path(os.path.normpath(str(Path("/") / warehouses.relative_to(view) / declared)))
            require(declared == target, "external warehouse target changed")
            actual = view / target.relative_to("/")
            for parent in actual.parents:
                if parent == view:
                    break
                entry(parent, stat.S_IFDIR)
            info = entry(actual, stat.S_IFREG)
            require(not os.statvfs(actual).f_flag & os.ST_RDONLY
                    and not os.statvfs(actual.parent).f_flag & os.ST_RDONLY,
                    "external warehouse mount is read-only")
            identity[key] = [entry(file, stat.S_IFLNK), lexical, str(target), info]
        else:
            info = entry(file, stat.S_IFREG)
            require(not os.statvfs(file).f_flag & os.ST_RDONLY, "warehouse DB mount is read-only")
            identity[key] = info
        device_inode = tuple(info[:2])
        require(device_inode not in physical, "duplicate physical database")
        physical.add(device_inode)
    return digest(identity)


def _journal(unit, since):
    result = subprocess.run(
        ["/usr/bin/journalctl", "-q", "-u", unit, "--since", "@" + str(since),
         "--lines=5000", "--no-pager"], env=SYSTEM_ENV, timeout=15, capture_output=True,
         check=True)
    require(not result.stderr, "runtime journal unavailable")
    require(len(result.stdout.splitlines()) < 5000, "runtime journal window overflow")
    return result.stdout


def _runtime_observation_stage(role, pipeline, app_uid, preview_uid=None):
    """Bind each observed release stage to its approved identity and DB target.

    `candidate-standby` is the post-promote / pre-switch probe: traffic stays on
    blue while green already runs as the promoted app UID on the real DB with
    DRY_RUN=false. Isolated preview (preview UID / green_db / DRY_RUN=true) is
    enforced earlier by verify / pre-promote checks, never by this observation.
    """
    del preview_uid  # preview isolation is verify-only; observation never uses it
    require(role in {"previous", "standby", "blue", "green", "candidate-standby"},
            "unknown runtime observation role")
    database = Path(pipeline["source_db"])
    return {"isolated": False, "app_uid": app_uid, "database": database,
            "dry_run": "false", "audit": None}


def live_route(server, role):
    policy = Policy(server)
    pipeline = policy.value["pipeline"]
    config = protected_path(Path(pipeline["nginx_conf"]), 0)
    active = _route(config.read_text())
    candidate = role in {"green", "candidate-standby"}
    color = {"previous": active, "standby": "blue", "candidate-standby": "green"}.get(role, role)
    if role == "candidate-standby":
        require(active == "blue", "candidate standby requires blue traffic")
    else:
        require(role == "standby" or active == color, "wrong live route")
    expected = server.expected
    sha = expected["head"] if candidate else server.runtime_base
    if candidate:
        repo, release = policy.location("repo"), policy.location("release_root") / sha
    else:
        repo = server.seed
        release = server.path("baseline_" + color)
    protected_path(release, 0)
    tree, entries = literal_tree(repo, sha)
    if candidate:
        require(tree == expected["tree"], "live candidate tree changed")
    verify_literal_release(repo, sha, tree, release, entries)
    require(all(path.lstat().st_uid == 0 for path in (release, *release.rglob("*")))
            and not release.stat().st_mode & 0o222, "live release ownership or mode changed")
    stage = _runtime_observation_stage(role, pipeline, policy.value["app_uid"])
    isolated_stage = stage["isolated"]
    process_uid = stage["app_uid"]
    policy.value = {**policy.value, "units": UNITS[color], "app_uid": process_uid}
    require(type(policy.value["app_uid"]) is int and policy.value["app_uid"] > 0
            and type(pipeline["app_gid"]) is int and pipeline["app_gid"] > 0,
            "nonroot runtime principal required")
    env_path = protected_path(Path(pipeline["app_environment_file"]), 0, private=True)
    app_env = parse_application_environment(env_path.read_bytes())
    routing_key = _routing_proof_key(server.profile) if candidate else None
    web_unit = UNITS[color][0]
    baseline_mcp_projection = False
    if not candidate:
        baseline_mcp_projection = _protected_baseline_mcp_projection(
            color, app_env, pipeline["app_gid"], pipeline)
    expected_gids, web_gid, mcp_gid, mcp_enabled = _expected_runtime_gids(
        color, role, app_env, pipeline["app_gid"],
        baseline_mcp_projection=baseline_mcp_projection)
    expected_groups = _expected_supplementary_groups(
        color, mcp_enabled=mcp_enabled, app_gid=pipeline["app_gid"])
    observer = SystemdObserver(exact_unit=True, expected_gids=expected_gids,
                               expected_groups=expected_groups)
    processes = observer.observe(policy)
    require(len({row["pid"] for row in processes}) == 2
            and all(row["cwd"] == str(release) for row in processes),
            "serving processes are not the exact protected release")
    if candidate:
        relay = RelayPipeline(server)
        staged_units = dict(relay._candidate_units(
            relay._observed_candidate_manifest(role), promoted=not isolated_stage))
        unit_root = Path(pipeline["unit_directory"])
        for unit, expected_content in staged_units.items():
            installed = protected_path(unit_root / unit, 0)
            require(read_protected(installed, 0, private=False) == expected_content.encode(),
                    "runtime unit differs from the approved relay stage")
    source_db = Path(pipeline["source_db"])
    require(source_db.is_absolute() and source_db.resolve() == source_db
            and not source_db.is_relative_to(release), "canonical external DB required")
    stage_db = stage["database"]
    if isolated_stage:
        require(stage_db != source_db and not stage_db.is_relative_to(source_db)
                and not source_db.is_relative_to(stage_db),
                "candidate database must remain separate from the live source")
        db_identity = database_identity(stage_db)
    else:
        stage_db = source_db
        db_identity = policy.value["source_db_identity"]
    external = policy.value.get("external_warehouse_dbs")
    audit = stage["audit"] if isolated_stage else admin_audit_path(server, web_gid) if candidate else None
    audit_id = _audit_inode(audit, process_uid, web_gid) if audit else None
    web_inputs = {key: app_env[key] for key in ("DAILYCHECK_ORDER_CHANGES",) if key in app_env}
    mcp_order_changes = _mcp_order_changes_enabled(server, sha)
    shipment_digests = {}

    def verify_data():
        require(database_identity(source_db, external) == policy.value["source_db_identity"],
                "approved live DB identity changed")
        require(database_identity(stage_db, None if isolated_stage else external) == db_identity,
                "approved stage DB identity changed")
        for row in processes:
            proc = Path("/proc") / str(row["pid"])
            environment = (proc / "environ").read_bytes().split(b"\0")
            options = {"DRY_RUN": stage["dry_run"],
                       "DAILYCHECK_ENV": "production", "DAILYCHECK_DB_DIR": str(stage_db)}
            if row["unit"] == web_unit:
                options.update(web_inputs)
            else:
                # Installed field verification: approved releases may expose
                # ORDER_CHANGES to MCP; shipment profile stays projection-gated.
                _verify_mcp_order_changes(environment, mcp_order_changes)
            shipment_digests[row["unit"]] = _verify_shipment_profile_process(
                proc, "web" if row["unit"] == web_unit else "mcp", app_env,
                pipeline["app_gid"], web_gid, mcp_gid, mcp_enabled=mcp_enabled)
            if audit is not None and row["unit"] == web_unit:
                options["DAILYCHECK_ADMIN_AUDIT_LOG"] = str(audit)
                uid = policy.value["app_uid"]
                require(_audit_inode(proc / "root" / audit.relative_to("/"), uid, web_gid) == audit_id,
                        "process admin audit inode differs")
            elif audit is not None:
                require(not any(field.startswith(b"DAILYCHECK_ADMIN_AUDIT_LOG=")
                                for field in environment), "admin audit input reached MCP")
            for key, value in options.items():
                prefix = os.fsencode(key + "=")
                require([x for x in environment if x.startswith(prefix)] ==
                        [prefix + os.fsencode(value)], "runtime is not on the approved write route")
            if routing_key is not None:
                _verify_routing_environment(environment, routing_key, row["unit"] == web_unit)
            require(database_identity(stage_db, None if isolated_stage else external,
                                      view=proc / "root") == db_identity,
                    "process stage DB identity changed")

    verify_data()
    app_port, mcp_port = (8090, 5100) if color == "blue" else (GREEN_WEB_PORT, 5101)
    token = app_env["DAILYCHECK_MCP_TOKEN"]
    for port, credential in ((app_port, None), (mcp_port, token)):
        code, body = _http(port, "/health", credential)
        require(code == 200 and len(body) <= 65536, "direct app/MCP health failed")
    require(_http(mcp_port, "/health")[0] == 401, "direct MCP auth exclusion failed")
    if routing_key is not None:
        _verify_routing_witness(source_db / "master.db", routing_key)
    if role not in {"standby", "candidate-standby"}:
        nonce = ("dc_relay_" + secrets.token_hex(16)).encode()
        code, body = _http(8080, "/health?" + nonce.decode() + "=1")
        require(code == 200 and len(body) <= 65536, "public app route unhealthy")
        for _ in range(10):
            if nonce in _tail(Path(pipeline[color + "_access_log"])):
                break
            time.sleep(0.2)
        other = "blue" if color == "green" else "green"
        require(nonce in _tail(Path(pipeline[color + "_access_log"]))
                and nonce not in _tail(Path(pipeline[other + "_access_log"])),
                "public route landing unproven")
        since = int(time.time())
        path = "/api/mcp/?" + nonce.decode() + "=1"
        require(_http(8080, path)[0] == 401, "public MCP auth exclusion failed")
        code, body = _http(8080, path, token)
        require(code in {200, 400, 405, 406} and len(body) <= 65536, "public MCP route unhealthy")
        for _ in range(10):
            if nonce in _journal(UNITS[color][1], since):
                break
            time.sleep(0.2)
        else:
            raise ValueError("public MCP route landing unproven")
        require(nonce not in _journal(UNITS[other][1], since), "public MCP reached standby")
    if role == "green":
        row = server.state()["worker_relay"]
        switch = next(s for s in row["journal"] if s["stage"] == "switch")
        require(b"[dry_run] BLOCKED" not in _journal(UNITS["green"][0], switch["started_at"]),
                "live writes blocked")
    require(observer.observe(policy) == processes and _route(config.read_text()) == active,
            "runtime changed during observation")
    verify_data()
    identity = {"tree": tree, "processes": processes, "database": db_identity, "admin_audit": audit_id}
    if mcp_enabled:
        identity["shipment_profile_sha256"] = shipment_digests
    if routing_key is not None:
        identity["routing_proof"] = True
    return {"sha": sha, "route": color, "identity": digest(identity)}
