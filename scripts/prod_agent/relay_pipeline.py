"""Installed relay port for DailyCheck's protected blue/green shell helpers."""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import http.client
import json
import os
import pwd
import re
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from routing_writer_fence import routing_writer_fence
from scripts.blue_green import deploy_state as ds
from scripts.check_routing_web_rollback import active_holds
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
    literal_tree,
    parse_application_environment,
    shipment_export_web_gid,
    verify_literal_release,
    write_literal_release,
)
from scripts.prod_agent.native_ports import SystemdObserver, protected_path, read_protected
from scripts.prod_agent.relay_protocol import (
    LIGHTWEIGHT_STATE_PATH,
    STATE_PATH,
    SYSTEM_ENV,
    RoutingSwitchBlocked,
    StageFailure,
    checked_file,
    digest,
    hex_id,
    read_file,
    require,
    secure_profile,
    target,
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


def _verify_routing_environment(environment, key, web, *, port=GREEN_WEB_PORT):
    expected = {
        ROUTING_PROOF_KEY: key,
        ROUTING_MODE_KEY: b"true",
        ROUTING_PROOF_PORT: None if web else str(port).encode(),
    }
    for name, value in expected.items():
        prefix = name.encode() + b"="
        require([entry for entry in environment if entry.startswith(prefix)] ==
                ([] if value is None else [prefix + value]), "runtime routing proof input mismatch")


def _verify_routing_witness(master, key, *, port=GREEN_WEB_PORT):
    nonce = secrets.token_hex(32)
    challenge = hmac.digest(key, b"request:" + nonce.encode() + b":", "sha256").hex()
    code, body = _http(port, "/health", headers={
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
        if getattr(server, "v13", False):
            self.path = LIGHTWEIGHT_STATE_PATH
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
        return parse_application_environment(raw, v13=self.server.v13)

    def _private_paths(self):
        return [str(self.server.directory), str(STATE_PATH.parent),
                "-/etc/dailycheck-release", "-/etc/dailycheck-native",
                "-/root", "-/var/lib/dailycheck-release"]

    def _owned(self, candidate=None):
        row, lock = self.server.owned(self.server.state())
        identity = ds.AttemptIdentity.from_env()
        require(ds.process_lock_fd() is not None and identity is not None and identity.owns(lock)
                and row["phase"] in {"staging", "rollback_started"}, "relay pipeline owner lost")
        expected = self.server.expected
        return {"manifest": {"group_sha": expected["head"], "tree_sha": expected["tree"],
                             "subject_pr_number": expected["pr"]}}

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
        v13 = promoted and getattr(self.server, "v13", False)
        mcp_group = v13_mcp_group(self.app_env, self.value["app_gid"]) if v13 else None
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
            if v13 and unit == UNITS["green"][1]:
                content = v13_mcp_recipe(content, self.app_env, mcp_group)
            if proof:
                content = _routing_unit(content, unit, self.policy.python.resolve())
            if v13:
                from scripts.prod_agent.relay_v13 import writer_recipe
                content = writer_recipe(self.server, content, "green")
            yield unit, content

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
        retry = self.server.is_retry()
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
        if self.server.v13:
            from scripts.prod_agent.relay_v13 import V13, no_migration

            no_migration(repo, self.server.expected)
            with V13(self.server).candidate_baseline(ds.process_lock_fd()):
                self._candidate_routing_proof()
                self._prepare_release(repo, candidate)
        else:
            with self._routing_switch_guard("candidate"):
                self._candidate_routing_proof()
            self._prepare_release(repo, candidate)

    def _prepare_release(self, repo, candidate):
        self._admin_audit_log()
        expected = self.server.expected
        require(repo == self.policy.location("repo"), "wrong protected source store")
        tree, entries = literal_tree(repo, expected["head"])
        require(tree == expected["tree"], "literal candidate tree changed")
        reuse = "verify" if self.server.is_retry() else "reject"
        release = self._release(candidate)
        write_literal_release(repo, expected["head"], tree, release, entries, existing=reuse)
        require(not release.stat().st_mode & 0o222
                and all(path.lstat().st_uid == 0 for path in (release, *release.rglob("*"))),
                "immutable root-owned release required")
        relay_git.git(repo, "update-ref", "--no-deref", "HEAD", expected["head"])

    def verify_v13_baseline(self):
        """Check the routed B without issuing a transition during preview."""
        self._owned()
        row, _ = self.server.owned(self.server.state())
        require(self.server.v13 and self.server.runtime("blue") == row["rollback_runtime"],
                "v13 preview lost the established rollback runtime")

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
        repo = self.policy.location("repo")
        return bool(relay_git.git(repo, "ls-tree", sha, "--", "migrations/routing_stockout.py").strip())

    @contextmanager
    def _routing_switch_guard(self, stage):
        with ExitStack() as scope:
            source = self.path("source_db")
            external = self.server.profile.get("external_warehouse_dbs")
            expected = self.server.profile["source_db_identity"]
            base = self._stockout_release(self.server.runtime_base)
            candidate = self._stockout_release(self.server.expected["head"])
            fence = None
            if base or candidate:
                try:
                    fence = scope.enter_context(routing_writer_fence(switching=True))
                except OSError as exc:
                    raise RoutingSwitchBlocked("writer_unfenced") from exc
            try:
                require(database_identity(source, external) == expected, "live DB identity changed")
                pre_feature = not base and (
                    not candidate or stage != "switch"
                    and _route(self.path("nginx_conf").read_text()) == "blue"
                )
                count = active_holds(source / "master.db", pre_feature=pre_feature,
                                     bootstrap=not base and candidate)
                require(base or candidate or count is None, "stockout schema with legacy-only releases")
                require(database_identity(source, external) == expected, "live DB identity changed")
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise RoutingSwitchBlocked("hold_state_unavailable") from exc
            if count:
                raise RoutingSwitchBlocked("active_holds")
            yield fence

    def stage(self, name):
        candidate = self._owned()
        if self.server.v13:
            from scripts.prod_agent.relay_v13 import V13

            adapter = V13(self.server, self)
            try:
                if name in {"switch", "rollback"}:
                    return adapter.transition("green" if name == "switch" else "blue", ds.process_lock_fd())
                return adapter.prepare_stage(name, lambda fd: self._run_stage(name, candidate, global_fd=fd))
            except (BlockingIOError, subprocess.TimeoutExpired) as exc:
                raise RoutingSwitchBlocked("protected v13 transition still has an unconfirmed owner") from exc
            except subprocess.CalledProcessError as exc:
                if exc.returncode < 0:
                    raise RoutingSwitchBlocked("protected v13 transition helper was interrupted") from exc
                raise StageFailure(name) from exc
            except (OSError, ValueError) as exc:
                raise StageFailure(name) from exc
        with self._routing_switch_guard(name) as routing_fd:
            self._run_stage(name, candidate, routing_fd)

    def _run_stage(self, name, candidate, routing_fd=None, *, global_fd=None):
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
        inherited = (ds.process_lock_fd(),) if routing_fd is None else (ds.process_lock_fd(), routing_fd)
        if global_fd is not None:
            from scripts.prod_agent.relay_v13_linux import GLOBAL_LOCK, V13_ENV, global_directory
            directory = global_directory(self.server.profile["v13_transition"]["control_lock_dir"])
            env.update({V13_ENV: str(global_fd), "DAILYCHECK_BG_LOCK_HELD": "1",
                        "DAILYCHECK_BG_LOCK_FILE": str(directory / GLOBAL_LOCK)})
            inherited += (global_fd,)
        with log.open("xb") as stream:
            with subprocess.Popen(
                ["/bin/bash", str(self.policy.authority / "scripts/blue_green" / script), *argv],
                env=env, cwd=self.policy.authority,
                pass_fds=inherited, stdin=subprocess.DEVNULL,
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


def fixed_helper_server(fd, global_fd):
    from scripts.prod_agent.relay_v13 import installed_settings
    from scripts.prod_agent.relay_v13_linux import check_lock, paths
    from scripts.prod_agent.relay_vps import Server

    profile, _ = secure_profile(LIGHTWEIGHT_STATE_PATH, None)
    directory = Path(profile["state"])
    require(Path(os.environ["DAILYCHECK_DEPLOY_STATE_DIR"]) == directory, "v13 helper state path changed")
    state = ds.load_state(directory, strict=True)
    row = state.get("worker_relay") or {}
    candidate = target(row.get("target"))
    record = read_file(checked_file(directory / f"relay-{candidate['attempt']}" / "release-data.json"))
    require(record.get("target") == candidate and digest(record) == row.get("release_data")
            and record.get("ci") == row.get("ci") and row.get("v13"), "v13 helper admission changed")
    server = Server(LIGHTWEIGHT_STATE_PATH, release_data=record, local=True)
    limits = installed_settings(server)
    locks = paths(directory, limits)
    check_lock(locks["attempt"], fd, limits["locks"]["attempt"])
    check_lock(locks["global"], global_fd, limits["locks"]["global"])
    fcntl.flock(global_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    server.owned(state)
    return server


def candidate_operation(operation):
    from scripts.prod_agent.relay_vps import Server

    fd = ds.process_lock_fd()
    require(os.geteuid() == 0 and fd is not None, "private protected helper")
    probe = {k: os.environ[k] for k in ("SIM_USER_USER", "SIM_USER_PASSWORD")}
    from scripts.prod_agent.relay_v13_linux import V13_ENV
    global_fd = os.environ.get(V13_ENV)
    if global_fd is None:
        server = Server(STATE_PATH)
    else:
        server = fixed_helper_server(fd, int(global_fd))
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
    elif operation == "v13-baseline-route":
        pipeline.verify_v13_baseline()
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


def v13_mcp_group(environment, app_gid):
    enabled = environment.get(SHIPMENT_EXPORT_MCP_KEY, "").lower() in {"1", "true", "on", "yes"}
    configured = environment.get(SHIPMENT_EXPORT_MCP_GID_KEY)
    if not enabled:
        require(configured is None, "MCP shipment GID supplied without projection")
        return None
    web_gid = shipment_export_web_gid(environment, app_gid)
    require(SHIPMENT_EXPORT_PROFILE_KEY in environment and configured is not None
            and configured.isdecimal() and 0 < int(configured) < 2**32 - 1
            and int(configured) not in {app_gid, web_gid}, "unsafe protected MCP projection GID")
    source = SHIPMENT_EXPORT_PROFILE_SOURCE.lstat()
    projection = SHIPMENT_EXPORT_MCP_SOURCE.lstat()
    require(all(stat.S_ISREG(entry.st_mode) and entry.st_uid == 0 and entry.st_nlink == 1
                and stat.S_IMODE(entry.st_mode) == 0o440 for entry in (source, projection))
            and (source.st_gid, projection.st_gid) == (web_gid, int(configured))
            and read_protected(SHIPMENT_EXPORT_PROFILE_SOURCE, 0, private=False)
            == read_protected(SHIPMENT_EXPORT_MCP_SOURCE, 0, private=False),
            "MCP projection is not the approved read-only copy")
    return int(configured)


def v13_mcp_recipe(content, environment, group):
    require(content.count("ExecStart=/usr/bin/env -i ") == 1, "unexpected protected MCP unit")
    if "DAILYCHECK_ORDER_CHANGES" in environment:
        content = content.replace("ExecStart=/usr/bin/env -i ",
                                  "ExecStart=/usr/bin/env -i DAILYCHECK_ORDER_CHANGES=${DAILYCHECK_ORDER_CHANGES} ", 1)
    if group is not None:
        marker = "ExecStart=/usr/bin/env -i "
        require(content.count(" --clear-groups ") == 1, "unexpected protected MCP groups")
        content = content.replace(" --clear-groups ", f" --groups={group} ", 1)
        content = content.replace(
            marker, f"BindReadOnlyPaths={SHIPMENT_EXPORT_MCP_SOURCE}:{SHIPMENT_EXPORT_MCP_PROFILE}\n"
            + marker + f"{SHIPMENT_EXPORT_PROFILE_KEY}={SHIPMENT_EXPORT_MCP_PROFILE} ", 1)
    return content


def _baseline_mcp_group(raw, group, app_gid):
    """An already-pinned baseline may predate the isolated MCP projection."""
    recipe = raw.decode("ascii")
    path = f"{SHIPMENT_EXPORT_PROFILE_KEY}={SHIPMENT_EXPORT_MCP_PROFILE}"
    mount = f"BindReadOnlyPaths={SHIPMENT_EXPORT_MCP_SOURCE}:{SHIPMENT_EXPORT_MCP_PROFILE}"
    mounts = [line for line in recipe.splitlines()
              if line.startswith("BindReadOnlyPaths=") and str(SHIPMENT_EXPORT_MCP_PROFILE) in line]
    if not mounts and SHIPMENT_EXPORT_PROFILE_KEY not in recipe and "--groups=" not in recipe:
        return None
    require(group is not None and mounts == [mount] and recipe.count(path + " ") == 1
            and recipe.count(f"--regid={app_gid} --groups={group} ") == 1
            and recipe.count("--groups=") == 1, "protected baseline MCP projection fingerprint is incomplete")
    return group


def _shipment_profile_mount(proc, environment, path, backing):
    """Bind each application role to its one read-only mount and exact source."""
    allowed = {str(SHIPMENT_EXPORT_WEB_PROFILE), str(SHIPMENT_EXPORT_MCP_PROFILE)}
    rows = [line.split() for line in (proc / "mountinfo").read_text().splitlines()]
    mounts = [row for row in rows if len(row) > 5 and row[4] in allowed]
    prefix = os.fsencode(SHIPMENT_EXPORT_PROFILE_KEY + "=")
    inputs = [field for field in environment if field.startswith(prefix)]
    require(not any(field.startswith((os.fsencode(SHIPMENT_EXPORT_MCP_KEY + "="),
                                      os.fsencode(SHIPMENT_EXPORT_MCP_GID_KEY + "=")))
                    for field in environment), "shipment control inputs reached an application process")
    if path is None:
        require(not inputs and not mounts, "unapproved shipment profile reached an application process")
        return
    require(inputs == [prefix + os.fsencode(path)] and len(mounts) == 1
            and mounts[0][4] == str(path) and "ro" in mounts[0][5].split(","),
            "runtime shipment profile mount differs")
    mounted = proc / "root" / path.relative_to("/")
    entry, source = mounted.lstat(), backing.lstat()
    require(stat.S_ISREG(entry.st_mode) and os.path.samestat(entry, source),
            "runtime shipment profile differs from its protected backing file")
    fd = os.open(mounted, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(os.path.samestat(os.fstat(fd), source) and os.fstatvfs(fd).f_flag & os.ST_RDONLY,
                "runtime shipment profile is not the approved read-only projection")
    finally:
        os.close(fd)


def live_route(server, role, *, v13_adapter=None, stable=False):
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
    v13 = getattr(server, "v13", False)
    if v13:
        from scripts.prod_agent.relay_v13 import V13
        adapter = v13_adapter or V13(server)
    if candidate:
        repo, release = policy.location("repo"), policy.location("release_root") / sha
        pinned_tree = expected["tree"]
    elif v13:
        repo, release, pinned_tree = adapter.baseline_location(color)
    else:
        repo, release, pinned_tree = server.seed, server.path("baseline_" + color), None
    protected_path(release, 0)
    tree, entries = literal_tree(repo, sha)
    require(pinned_tree is None or pinned_tree == tree, "live runtime tree changed")
    verify_literal_release(repo, sha, tree, release, entries)
    require(all(path.lstat().st_uid == 0 for path in (release, *release.rglob("*")))
            and not release.stat().st_mode & 0o222, "live release ownership or mode changed")
    policy.value = {**policy.value, "units": UNITS[color]}
    require(type(policy.value["app_uid"]) is int and policy.value["app_uid"] > 0
            and type(pipeline["app_gid"]) is int and pipeline["app_gid"] > 0,
            "nonroot runtime principal required")
    env_path = protected_path(Path(pipeline["app_environment_file"]), 0, private=True)
    app_env = parse_application_environment(env_path.read_bytes(), v13=v13)
    routing_key = _routing_proof_key(server.profile) if candidate or v13 else None
    web_unit = UNITS[color][0]
    web_gid = shipment_export_web_gid(app_env, pipeline["app_gid"])
    mcp_unit = UNITS[color][1]
    mcp_group = v13_mcp_group(app_env, pipeline["app_gid"]) if v13 else None
    observe_args = {"exact_unit": True, "expected_gids": {web_unit: web_gid}}
    if v13:
        current = server.state().get("worker_relay") or {}
        pins = current["v13_green_recipes"] if candidate else adapter.baseline_pins(color)
        adapter._units(color, pins, running=True)
        if not candidate and not adapter.dynamic:
            recipe = read_protected(Path(pipeline["unit_directory"]) / mcp_unit, 0, private=False)
            require(hashlib.sha256(recipe).hexdigest() == pins[mcp_unit], "live MCP recipe changed")
            mcp_group = _baseline_mcp_group(recipe, mcp_group, pipeline["app_gid"])
        from scripts.prod_agent.relay_v13_linux import inode, writer_record
        writer = writer_record(adapter.root, anchor=server.fixture)
        require(writer["phase"] in {"boot", "serving"} and writer["color"] == color
                and writer["master"] == inode(adapter.master)
                and writer["database"] == server.profile["source_db_identity"]
                and (not candidate or writer["attempt"] == server.expected["attempt"]),
                "runtime v13 writer record changed")
        observe_args["expected_groups"] = {mcp_unit: frozenset({mcp_group})} if mcp_group is not None else {}
    observer = SystemdObserver(**observe_args)
    processes = observer.observe(policy)
    require(len({row["pid"] for row in processes}) == 2
            and all(row["cwd"] == str(release) for row in processes),
            "serving processes are not the exact protected release")
    source_db = Path(pipeline["source_db"])
    require(source_db.is_absolute() and source_db.resolve() == source_db
            and not source_db.is_relative_to(release), "canonical external DB required")
    db_identity = policy.value["source_db_identity"]
    external = policy.value.get("external_warehouse_dbs")
    audit = admin_audit_path(server, web_gid) if candidate or v13 else None
    audit_id = _audit_inode(audit, policy.value["app_uid"], web_gid) if audit else None
    web_inputs = {key: app_env[key] for key in ("DAILYCHECK_ORDER_CHANGES",) if key in app_env}
    if v13 and not candidate and not adapter.dynamic:
        # Gen67 rendered its approved MCP switch literally in the protected unit.
        mcp_order = "true" if adapter.config["baseline_mcp_order_changes"] else None
    else:
        mcp_order = app_env.get("DAILYCHECK_ORDER_CHANGES") if v13 else None

    def verify_data():
        schema = None
        require(shipment_export_web_gid(app_env, pipeline["app_gid"]) == web_gid
                and (mcp_group is None or v13_mcp_group(app_env, pipeline["app_gid"]) == mcp_group),
                "protected shipment export inputs changed during observation")
        require(database_identity(source_db, external) == db_identity, "approved DB identity changed")
        if v13:
            schema = adapter.prove_database()
            if current.get("target") == server.expected and current.get("v13"):
                require(schema == current["v13"]["schema"], "v13 schema changed since admission")
        for row in processes:
            proc = Path("/proc") / str(row["pid"])
            environment = (proc / "environ").read_bytes().split(b"\0")
            options = {"DRY_RUN": "false", "DAILYCHECK_ENV": "production",
                       "DAILYCHECK_DB_DIR": str(source_db)}
            if row["unit"] == web_unit:
                options.update(web_inputs)
                path = SHIPMENT_EXPORT_WEB_PROFILE if SHIPMENT_EXPORT_PROFILE_KEY in app_env else None
                _shipment_profile_mount(proc, environment, path, SHIPMENT_EXPORT_PROFILE_SOURCE)
            else:
                path = SHIPMENT_EXPORT_MCP_PROFILE if mcp_group is not None else None
                _shipment_profile_mount(proc, environment, path, SHIPMENT_EXPORT_MCP_SOURCE)
                orders = [field for field in environment if field.startswith(b"DAILYCHECK_ORDER_CHANGES=")]
                require(orders == ([] if mcp_order is None else [os.fsencode("DAILYCHECK_ORDER_CHANGES=" + mcp_order)]),
                        "runtime MCP order-change input mismatch")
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
                _verify_routing_environment(environment, routing_key, row["unit"] == web_unit,
                                            port=8090 if v13 and color == "blue" else GREEN_WEB_PORT)
            require(database_identity(source_db, external, view=proc / "root") == db_identity,
                    "process mount DB identity changed")
        profile_digest = (hashlib.sha256(read_protected(SHIPMENT_EXPORT_PROFILE_SOURCE, 0, private=False)).hexdigest()
                          if SHIPMENT_EXPORT_PROFILE_KEY in app_env else None)
        return schema, profile_digest

    baseline_data = verify_data()
    app_port, mcp_port = (8090, 5100) if color == "blue" else (GREEN_WEB_PORT, 5101)
    token = app_env["DAILYCHECK_MCP_TOKEN"]
    for port, credential in ((app_port, None), (mcp_port, token)):
        code, body = _http(port, "/health", credential)
        require(code == 200 and len(body) <= 65536, "direct app/MCP health failed")
    require(_http(mcp_port, "/health")[0] == 401, "direct MCP auth exclusion failed")
    if routing_key is not None:
        _verify_routing_witness(source_db / "master.db", routing_key,
                                port=app_port if v13 else GREEN_WEB_PORT)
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
    schema, profile_digest = verify_data()
    require((schema, profile_digest) == baseline_data, "protected runtime inputs changed during observation")
    if v13:
        adapter._units(color, pins, running=True)
        require(adapter.route() == active and writer_record(adapter.root, anchor=server.fixture) == writer,
                "v13 route or writer changed during readback")
    identity = {"tree": tree, "processes": processes, "database": db_identity, "admin_audit": audit_id}
    if routing_key is not None:
        identity["routing_proof"] = True
    live = {"sha": sha, "route": color, "identity": digest(identity)}
    if not stable:
        return live
    require(v13, "stable identity requires v13 runtime")
    # An independently authorized successor can reuse the serving deployment
    # after a process restart. The writer's attempt is checked against the
    # frozen release chain; the route proof itself survives owner adoption.
    stable_identity = {
        **identity, "sha": sha, "route": color, "layout": adapter.config["nginx_layout"],
        "recipes": pins, "locks": adapter.config["locks"], "schema": schema,
        "master": writer["master"],
        "processes": [{k: v for k, v in process.items() if k not in {"pid", "start_ticks"}}
                      for process in processes],
    }
    return live, digest(stable_identity)
