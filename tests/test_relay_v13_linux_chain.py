"""Air-gapped Linux stage chain with an actual Nginx upstream and writer processes."""

import hashlib
import json
import os
import pwd
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

import routing_writer_fence
from scripts.blue_green import deploy_state as ds
from scripts.ci.relay_exact import offline
from scripts.prod_agent import native_pipeline, relay_git, relay_pipeline, relay_v13
from scripts.prod_agent.lightweight_release_engine import LightweightReleaseEngine
from scripts.prod_agent.lightweight_release_handover_dependencies import LAUNCHER_AUTHORITY
from scripts.prod_agent.native_pipeline import (
    CONTROL_PATH,
    HELPERS,
    TOOL_NAMES,
    application_runtime,
    literal_tree,
    write_literal_release,
)
from scripts.prod_agent.relay_git import git
from scripts.prod_agent.relay_protocol import (
    LIGHTWEIGHT_STATE_PATH,
    SYSTEM_ENV,
    checked_file,
    digest,
    save_file,
)
from scripts.prod_agent.relay_v13 import UNITS
from scripts.prod_agent.relay_v13_linux import (
    FENCE_DIR,
    GLOBAL_LOCK,
    WRITER_FILE,
    WRITER_LOCK,
    inode,
    nginx_identity,
    save_writer,
)
from scripts.prod_agent.relay_vps import Server, observation
from tests.test_relay_integration import GITHUB_SOURCE_IDENTITY, SOURCE_KEYS, resolve_source_binding

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS, ATTEMPT = "a" * 32, "b" * 32
UID = 65534
TOKEN = "synthetic_mcp_token_do_not_use_0000000000000000"
CHALLENGE = "synthetic_routing_proof_for_test_only"

pytestmark = pytest.mark.skipif(
    os.environ.get("DAILYCHECK_RELAY_SSH_INTEGRATION") != "1"
    or os.environ.get("DAILYCHECK_RELAY_V13_LINUX_CHAIN") != "1",
    reason="requires a dedicated disconnected container with Nginx and curl",
)

APP = """
import hashlib, hmac, http.server, json, os, sqlite3, sys, time
from pathlib import Path

root, color, role, log = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[5])
master = Path(os.environ["DAILYCHECK_DB_DIR"]) / "master.db"
port = int(sys.argv[4])
class Application(http.server.BaseHTTPRequestHandler):
    def reply(self, code, payload=b"{}"):
        with log.open("ab") as stream:
            stream.write(self.path.encode() + b"\\n")
        self.send_response(code)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        assert role == "web" and (color, self.path) in {
            ("green", "/synthetic-write"), ("blue", "/synthetic-blue-write")}
        assert os.environ["DRY_RUN"] == "false"
        if self.path == "/synthetic-blue-write":
            assert (root / "routing.lock").read_text() == "enabled\\n"
        with sqlite3.connect(master) as db:
            db.execute("INSERT INTO business_rows VALUES (?)", ("committed while " + color,))
        if color == "green":
            (root / "green-wrote").touch()
        self.reply(200)

    def do_GET(self):
        if role == "mcp":
            if self.headers.get("Authorization") != "Bearer " + os.environ["DAILYCHECK_MCP_TOKEN"]:
                return self.reply(401)
            return self.reply(200)
        if (color == "green" and self.path.startswith("/health")
                and ((root / "fail-observation").exists() or (root / "wait-observation").exists())):
            row = json.loads((root / "state/state.json").read_text())["worker_relay"]
            if row["phase"] == "staging" and row.get("journal") and row["journal"][-1]["stage"] == "observe":
                for _ in range(300):
                    if (root / "green-wrote").exists():
                        if (root / "fail-observation").exists():
                            return self.reply(503)
                        break
                    time.sleep(0.01)
                else:
                    raise AssertionError("no green transaction reached the HTTP app")
        nonce = self.headers.get("X-DailyCheck-Routing-Nonce")
        if nonce is not None:
            key = os.environ["DAILYCHECK_ROUTING_PROBE_SECRET"].encode()
            assert hmac.digest(key, ("request:" + nonce + ":").encode(), "sha256").hex() == self.headers["X-DailyCheck-Routing-Proof"]
            identity = master.stat()
            db = hashlib.sha256(f"{identity.st_dev}:{identity.st_ino}".encode()).hexdigest()
            snapshot = json.dumps({"database": db, "multi_warehouse": True, "dry_run": False})
            signature = hmac.digest(key, f"response:{nonce}:{snapshot}".encode(), "sha256").hex()
            return self.reply(200, json.dumps({"snapshot": snapshot, "proof": signature}).encode())
        return self.reply(200, color.encode())

    def log_message(self, *args):
        pass

http.server.ThreadingHTTPServer(("127.0.0.1", port), Application).serve_forever()
"""


def wait_for(predicate, *, context=lambda: ""):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.025)
    pytest.fail(f"Linux stage did not reach the expected boundary\n{context()}")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def installed_authority():
    assert sys.platform == "linux" and os.geteuid() == 0 and offline() and Path("/.dockerenv").exists()
    assert ROOT == LAUNCHER_AUTHORITY and not LIGHTWEIGHT_STATE_PATH.exists()
    try:
        yield LAUNCHER_AUTHORITY
    finally:
        LIGHTWEIGHT_STATE_PATH.unlink(missing_ok=True)


def serve_fixture(root, monkeypatch, baseline_color, authority):
    root.chmod(0o711)
    state, source, fence, releases, seed, units, logs, backup, scratch, control, audit_dir = (
        root / name for name in ("state", "source", FENCE_DIR, "releases", "seed.git", "units", "logs",
                                 "backups", "scratch", "control", "audit"))
    for path in (state, source, fence, releases, units, logs, backup, scratch, control, audit_dir):
        path.mkdir(mode=0o700)
    (source / "warehouses").mkdir(mode=0o700)
    master = source / "master.db"
    with closing(sqlite3.connect(master)) as db, db:
        db.executescript("""
            PRAGMA user_version=13;
            CREATE TABLE item_routing_stockout_state(pause_id, tenant_id, canonical_id);
            CREATE TABLE item_routing_stockout_events(id, operation, pause_id, tenant_id, canonical_id, warehouse_code);
            CREATE TABLE business_rows(note TEXT NOT NULL);
            INSERT INTO business_rows VALUES ('before');
        """)
    os.chown(source, UID, UID)
    os.chown(source / "warehouses", UID, UID)
    checkout = root / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-b", "main")
    git(checkout, "config", "user.email", "synthetic@example.invalid")
    git(checkout, "config", "user.name", "Synthetic release")
    (checkout / "migrations").mkdir()
    (checkout / "migrations/routing_stockout.py").write_text("# schema already installed\n")
    (checkout / "README.md").write_text("B\n")
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "baseline")
    base = git(checkout, "rev-parse", "HEAD").decode().strip()
    subprocess.run(["git", "clone", "--bare", "--no-local", str(checkout), str(seed)], check=True)
    seed.chmod(0o700)
    git(checkout, "checkout", "-b", "synthetic")
    (checkout / "README.md").write_text("H\n")
    git(checkout, "commit", "-am", "candidate")
    head = git(checkout, "rev-parse", "HEAD").decode().strip()
    tree = git(checkout, "rev-parse", "HEAD^{tree}").decode().strip()
    fetch = state / "fetch"
    fetch.mkdir(mode=0o700)
    repo = fetch / "direct.git"
    subprocess.run(["git", "clone", "--bare", "--no-local", str(checkout), str(repo)], check=True)
    repo.chmod(0o700)
    base_tree, entries = literal_tree(seed, base)
    write_literal_release(seed, base, base_tree, releases / base, entries)
    binding = {"pr": 160, "public": ds.PUBLIC_CODE_HOSTING,
               "source": dict(zip(SOURCE_KEYS, ("github", *GITHUB_SOURCE_IDENTITY, "issue", 700001), strict=True)),
               "issue_identities": {"public": {"number": 160, "id": 700002}, "source": {"id": 700003}}}
    save_file(state / "bindings.json", {"version": 1, "bindings": [binding]})
    target = {"attempt": ATTEMPT, "generation": 2, "base": base, "head": head, "tree": tree,
              "ref": "refs/heads/synthetic", "pr": 160, "pr_id": 700002, "pr_node": "synthetic",
              "source": resolve_source_binding(state, 160).binding_sha256}
    original = ds._empty_state()
    original.update(generation=1, deployed={"sha": base, "generation": 1, "outcome_id": PREVIOUS})
    old_receipt = "10000000-0000-4000-8000-000000000000"
    if baseline_color == "green":
        original["worker_relay"] = {"phase": "settled", "fixture": False, "receipt": old_receipt,
                                    "target": {**target, "head": base, "attempt": PREVIOUS, "generation": 1}}
        original["publications"][PREVIOUS] = {"state": "linked", "comment_id": 1}
    ds.save_state(state, original)
    locks = {"attempt": state / ds.ATTEMPT_LOCK_FILENAME, "global": control / GLOBAL_LOCK,
             "writers": fence / WRITER_LOCK}
    for lock in locks.values():
        lock.touch(mode=0o600)
    routing = root / "routing.lock"
    routing.write_text("disabled\n")
    routing.chmod(0o644)
    monkeypatch.setattr(routing_writer_fence, "FENCE", routing)
    key = root / "routing-proof.env"
    key.write_text("DAILYCHECK_ROUTING_PROBE_SECRET=" + CHALLENGE + "\n")
    key.chmod(0o600)
    monkeypatch.setattr(relay_pipeline, "ROUTING_PROOF_FILE", key)
    source_db = relay_pipeline.database_identity(source)
    save_writer(fence, {"attempt": PREVIOUS, "phase": "serving", "color": baseline_color,
                        "master": inode(master), "database": source_db})
    preview = pwd.getpwnam("dc-relay-verify")
    audit = audit_dir / "admin_audit.log"
    audit.touch(mode=0o600)
    os.chown(audit, UID, preview.pw_gid)
    envfile = root / "app.env"
    envfile.write_text("DAILYCHECK_MCP_TOKEN=" + TOKEN + "\nDAILYCHECK_SECRET_KEY=synthetic_secret_not_for_use_000000000000000000\n"
                       "DAILYCHECK_MULTI_WAREHOUSE='true'\n")
    envfile.chmod(0o600)
    # Retain the exact upstream directives inspected and rewritten by switch.sh.
    nginx = root / "nginx.conf"
    nginx.write_text(f"""
user nobody nogroup;
pid {root}/nginx.pid;
error_log {logs}/nginx.error;
events {{}}
http {{
    access_log off;
    client_body_temp_path {logs}/client-body;
    proxy_temp_path {logs}/proxy;
    fastcgi_temp_path {logs}/fastcgi;
    uwsgi_temp_path {logs}/uwsgi;
    scgi_temp_path {logs}/scgi;
    upstream dailycheck {{
        server 127.0.0.1:8090 weight=100;
        server 127.0.0.1:8091 down;
    }}
    upstream dailycheck-mcp {{
        server 127.0.0.1:5100 weight=100;
        server 127.0.0.1:5101 down;
    }}
    server {{
        listen 127.0.0.1:8080;
        location / {{ proxy_pass http://dailycheck; }}
        location /api/mcp/ {{ proxy_pass http://dailycheck-mcp; }}
    }}
}}
""")
    if baseline_color == "green":
        text = nginx.read_text()
        import re
        nginx.write_text(re.sub(
            r"(127\.0\.0\.1:(?:8090|5100) )weight=100;", r"\1down;",
            re.sub(r"(127\.0\.0\.1:(?:8091|5101) )down;", r"\1weight=100;", text)))
    access = root / "access"
    access.mkdir(mode=0o700)
    for color, unit_names in UNITS.items():
        (access / f"{color}.web").touch()
        (logs / f"{color}.mcp").touch()
        for name in unit_names:
            (units / name).write_text("[Service]\n# preinstalled synthetic systemd recipe\n")
    control_python = Path(sys.executable).resolve()
    runtime = root / "runtime/bin/python3"
    runtime.parent.mkdir(parents=True)
    runtime.symlink_to(control_python)
    permits = root / "permits"
    permits.mkdir(mode=0o700)
    worker = root / "worker"
    worker.mkdir(mode=0o700)
    profile = {
        "release_permit_directory": str(permits), "release_workflow_id": 5, "release_actor_id": 9,
        "release_workflow_blob": "b" * 40, "report_actor_id": 25,
        "worker_state": str(worker), "worker_binding": str(state), "installation_id": 42,
        "state": str(state), "seed": str(seed), "authority": str(authority),
        "release_root": str(releases), "baseline_blue": str(releases / base),
        "control_python": str(control_python), "app_uid": UID, "verification_uid": preview.pw_uid,
        "admin_audit_log": str(audit), "routing_mode_proof": True, "hosted_verify": True,
        "source_db_identity": source_db,
        "pipeline": {"version": 1, "helpers": {name: sha(ROOT / name) for name in HELPERS},
                     "tools": {name: sha(Path(shutil.which(name, path=CONTROL_PATH))) for name in TOOL_NAMES},
                     "app_gid": preview.pw_gid, "app_python": str(runtime), "app_runtime": application_runtime(runtime),
                     "source_db": str(source), "green_db": str(root / "preview"), "scratch_root": str(scratch),
                     "log_directory": str(logs), "backup_directory": str(backup), "unit_directory": str(units),
                     "nginx_conf": str(nginx), "app_environment_file": str(envfile),
                     "blue_access_log": str(access / "blue.web"), "green_access_log": str(access / "green.web")},
        "v13_transition": {"baseline": base, "baseline_color": baseline_color,
                           "blue_recipes": {name: sha(units / name) for name in UNITS["blue"]},
                           "control_lock_dir": str(control), "locks": {k: inode(v) for k, v in locks.items()},
                           "nginx_layout": nginx_identity(nginx.read_bytes())[1], "baseline_mcp_order_changes": False},
    }
    if baseline_color == "green":
        profile["baseline_green"] = profile["baseline_blue"]
        web = access / "green.web"
        common = (f"WorkingDirectory={releases / base}\nEnvironment=DAILYCHECK_DB_DIR={source}\n"
                  "Environment=DRY_RUN=false\n")
        green_web, green_mcp = UNITS["green"]
        (units / green_web).write_text(common + f"StandardOutput=append:{web}\n"
                                      f"ExecStart=/usr/bin/python3 launch_v13_writer {fence} {master} green "
                                      f"gunicorn --bind 127.0.0.1:8091 --access-logfile {web} app\n")
        (units / green_mcp).write_text(common + f"StandardOutput=append:{web}\n"
                                      f"ExecStart=/usr/bin/python3 launch_v13_writer {fence} {master} green "
                                      "DAILYCHECK_ROUTING_WEB_PORT=8091 mcp --host 127.0.0.1 --port 5101\n")
        from types import SimpleNamespace
        recipe_context = SimpleNamespace(profile=profile, directory=state)
        section = profile["v13_transition"]
        section["green_baseline_recipes"] = {unit: sha(units / unit) for unit in UNITS["green"]}
        section["blue_recipes"] = {
            blue: hashlib.sha256(relay_v13.handover_recipe(recipe_context, (units / green).read_bytes(), green)).hexdigest()
            for blue, green in zip(UNITS["blue"], UNITS["green"], strict=True)
        }
    LIGHTWEIGHT_STATE_PATH.parent.mkdir(mode=0o700, exist_ok=True)
    assert not LIGHTWEIGHT_STATE_PATH.exists()
    save_file(LIGHTWEIGHT_STATE_PATH, profile)
    data = {"target": target, "runtime_base": base, "ci": "a" * 64, "permit_sha256": "b" * 64,
            "profile_sha256": sha(LIGHTWEIGHT_STATE_PATH), "verified_receipt_sha256": "a" * 64}
    return profile, data, repo


class ProcessManager:
    """Container systemd/journal shims. All sockets and writer descriptors are real."""

    def __init__(self, root, profile, monkeypatch):
        self.root, self.profile, self.paths = root, profile, profile["pipeline"]
        self.units = Path(self.paths["unit_directory"])
        self.state = Path(profile["state"])
        from scripts.prod_agent import lightweight_release_forge as forge
        from scripts.prod_agent.lightweight_release_forge_source import (
            FormalSource,
            register_reader,
        )

        self.permits = Path(profile["release_permit_directory"])
        source = FormalSource(self.permits, register_reader(self.state))
        monkeypatch.setattr(forge, "installed_source", lambda: (source, LIGHTWEIGHT_STATE_PATH.read_bytes))
        checker = root / "synthetic-approval"
        checker.write_text(
            f"#!{profile['control_python']} -I\n"
            "import json, sys, time\n"
            "from pathlib import Path\n"
            f"active = not Path({str(root / 'revoked')!r}).exists()\n"
            "print(json.dumps(dict(json.load(sys.stdin), active=active, paused=False, checked_at=int(time.time()))))\n"
        )
        checker.chmod(0o700)
        pin = sha(checker)
        def authority_program(_, key):
            assert key == "release_approval_checker"
            return checked_file(checker, pin=pin)
        monkeypatch.setattr(LightweightReleaseEngine, "authority_program", authority_program)
        self.logs = Path(self.paths["log_directory"])
        self.nginx = Path(self.paths["nginx_conf"])
        self.python = profile["control_python"]
        nginx_tool = shutil.which("nginx")
        self.nginx_process = subprocess.Popen([nginx_tool, "-c", str(self.nginx), "-g", "daemon off;"])
        tools = root / "manager"
        tools.mkdir()
        executable = tools / "nginx"
        executable.write_text(f'#!/bin/sh\nexec {nginx_tool} -c "{self.nginx}" "$@"\n')
        executable.chmod(0o755)
        executable = tools / "systemctl"
        executable.write_text(f"""#!/bin/sh
if [ "$1" = reload ] && [ "$2" = nginx ]; then exec {nginx_tool} -s reload -c "{self.nginx}"; fi
if [ "$1" = show ] && [ "$2" = -p ] && [ "$3" = MainPID ] && [ "$4" = --value ]; then
  cat "{self.logs}/$5.pid"
  exit
fi
exit 64
""")
        executable.chmod(0o755)
        self.tool_path = f"{tools}:{CONTROL_PATH}"
        monkeypatch.setattr(relay_v13, "_systemd", self.properties)
        monkeypatch.setattr(relay_v13.V13, "_command", self.command)
        monkeypatch.setattr(relay_pipeline, "SystemdObserver", lambda **kw: self)
        monkeypatch.setattr(relay_pipeline, "_journal", self.journal)
        def preview_stage(pipeline, name, candidate, *, global_fd):
            try:
                ProcessManager.preview_stage(pipeline, name, candidate, global_fd=global_fd)
            except BaseException:
                (self.root / "stage.error").write_text(traceback.format_exc())
                raise

        monkeypatch.setattr(relay_pipeline.RelayPipeline, "_run_stage", preview_stage)
        monkeypatch.setattr(native_pipeline, "subprocess", self)
        monkeypatch.setattr(relay_pipeline.RelayPipeline, "verify_preview_storage", self.preview_proof)
        monkeypatch.setattr(relay_pipeline.RelayPipeline, "_check_green_stopped", self.check_green)
        monkeypatch.setattr(relay_pipeline.RelayPipeline, "_stop_green", lambda pipeline: self.stop(*UNITS["green"]))

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, argv, **kwargs):
        if argv == ["/usr/bin/systemctl", "daemon-reload"]:
            return subprocess.CompletedProcess(argv, 0)
        if argv[0] == "/usr/bin/systemd-run":
            uid = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--uid="))
            gid = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--gid="))
            command = argv[argv.index("/usr/bin/env"):]
            argv = ["/usr/bin/setpriv", "--reuid", uid, "--regid", gid, "--clear-groups",
                    "--no-new-privs", *command]
        return subprocess.run(argv, **kwargs)

    def permit(self, data):
        candidate = data["target"]
        now = int(time.time())
        permit = {
            "version": 1, "ticket": "W2-000000-00000000", "approval": "A-" + "2" * 32,
            "target": candidate, "runtime_base": data["runtime_base"], "actor_id": 9,
            "ci_run": 10, "ci_attempt": 1, "approved_body_sha256": "b" * 64,
            "issued_at": now - 20, "expires_at": now + 300,
        }
        data["permit_sha256"] = digest(permit)
        save_file(self.permits / f"{candidate['attempt']}.json", permit)
        return permit

    def pid(self, unit):
        path = self.logs / (unit + ".pid")
        return int(path.read_text()) if path.exists() else 0

    def properties(self, unit, *fields):
        pid = self.pid(unit)
        data = {"Id": unit, "FragmentPath": str(self.units / unit), "DropInPaths": "",
                "NeedDaemonReload": "no", "MainPID": str(pid), "ActiveState": "active" if pid else "inactive",
                "ControlGroup": f"/system.slice/{unit}" if pid else "", "KillMode": "control-group",
                "SendSIGKILL": "no", "Job": "0", "Result": "success"}
        return {key: data[key] for key in fields}

    @staticmethod
    def role(unit):
        return "mcp" if "mcp" in unit else "web"

    def journal(self, unit, _since):
        color = "green" if "green" in unit else "blue"
        path = (Path(self.paths[color + "_access_log"]) if self.role(unit) == "web"
                else self.logs / f"{color}.mcp")
        return path.read_bytes()

    def observe(self, policy):
        result = []
        for unit in policy.value["units"]:
            pid = self.pid(unit)
            proc = Path("/proc") / str(pid)
            result.append({"unit": unit, "pid": pid, "cwd": os.readlink(proc / "cwd"),
                           "start_ticks": (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]})
        return result

    def start(self, unit, sha_value, *, preview=False, inputs=None, identity=None, mount=None):
        if self.pid(unit):
            return
        color = "green" if "green" in unit else "blue"
        role = self.role(unit)
        port = (8091 if color == "green" else 8090) if role == "web" else (5101 if color == "green" else 5100)
        db = self.paths["green_db" if preview else "source_db"]
        env = {**SYSTEM_ENV, "DAILYCHECK_DB_DIR": db, "DAILYCHECK_ENV": "production",
               "DRY_RUN": "true" if preview else "false", "DAILYCHECK_MCP_TOKEN": TOKEN,
               "DAILYCHECK_ROUTING_PROBE_SECRET": CHALLENGE, "DAILYCHECK_MULTI_WAREHOUSE": "true"}
        if role == "web":
            env["DAILYCHECK_ADMIN_AUDIT_LOG"] = self.profile["admin_audit_log"]
        else:
            env["DAILYCHECK_ROUTING_WEB_PORT"] = str(8091 if color == "green" else 8090)
        env.update(inputs or {})
        access = Path(self.paths[color + "_access_log"]) if role == "web" else self.logs / f"{color}.mcp"
        argv = [self.python, "-I", "-B", "-c", APP, str(self.root), color, role, str(port), str(access)]
        if identity:
            gid, groups = identity
            os.chown(access, UID, gid)
            argv = ["/usr/bin/setpriv", f"--reuid={UID}", f"--regid={gid}", groups, "--no-new-privs", *argv]
        if not preview:
            entry = ("from pathlib import Path; import sys; sys.path.insert(0,sys.argv[1]); "
                     "from scripts.prod_agent.relay_v13_linux import launch_v13_writer; "
                     "launch_v13_writer(Path(sys.argv[2]), Path(sys.argv[3]),sys.argv[4],sys.argv[5:])")
            argv = [self.python, "-I", "-B", "-c", entry, str(ROOT), str(self.root / FENCE_DIR),
                    str(Path(db) / "master.db"), color, *argv]
        if mount:
            source, mounted, mode = mount
            helper = 'mount --bind "$1" "$2"; mount -o "remount,bind,$3" "$2"; shift 3; exec "$@"'
            argv = ["/usr/bin/unshare", "--mount", "/bin/sh", "-ec", helper, "mount-role",
                    str(source), str(mounted), mode, *argv]
        with (self.logs / "process.log").open("ab") as output:
            proc = subprocess.Popen(argv, env=env, cwd=Path(self.profile["release_root"]) / sha_value,
                                    stdout=output, stderr=output)
        self.logs.joinpath(unit + ".pid").write_text(str(proc.pid))
        def ready():
            try:
                return relay_pipeline._http(port, "/")[0] == (401 if role == "mcp" else 200)
            except OSError:
                return False
        wait_for(ready, context=self.diagnostics)

    def stop(self, *units):
        for unit in units:
            pid = self.pid(unit)
            if not pid:
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            proc = Path("/proc") / str(pid)
            wait_for(lambda proc=proc: not proc.exists() or (proc / "stat").read_text().rsplit(")", 1)[1].startswith(" Z"))
            (self.logs / (unit + ".pid")).unlink()

    def command(self, args, fd, global_fd, *, env=SYSTEM_ENV, output=None, timeout=60):
        assert fd == ds.process_lock_fd()
        if args[0] == relay_v13.SYSTEMCTL:
            if args[1] == "stop":
                if self.state.joinpath(ds.STATE_FILENAME).is_file():
                    row = ds.load_state(self.state).get("worker_relay") or {}
                    if (row.get("phase") == "rollback_started" and row.get("failed_stage") == "observe"
                        and not self.root.joinpath("interrupted").exists()):
                        self.root.joinpath("interrupted").touch()
                        os.kill(os.getpid(), signal.SIGKILL)
                self.stop(*args[2:])
            if args[1] == "start":
                row = ds.load_state(self.state)["worker_relay"]
                for unit in args[2:]:
                    self.start(unit, row["target"]["head"] if "green" in unit else row["previous_deployed"]["sha"])
            return
        return subprocess.run(args, env={**env, "PATH": self.tool_path}, stdout=output,
                              stderr=subprocess.STDOUT, pass_fds=(fd, global_fd), check=True,
                              timeout=timeout)

    def check_green(self, _pipeline=None):
        assert all(self.pid(unit) == 0 for unit in UNITS["green"])

    def preview_stage(self, name, candidate, *, global_fd):
        """Represent preview namespace orchestration without changing the v13 route."""
        if name == "up":
            self.prepare_services()
            self.copy_db()
        else:
            assert name == "verify"
            self.verification_plan()
            self.verify_v13_baseline()

    def preview_proof(self):
        assert inode(Path(self.paths["green_db"]) / "master.db") != inode(Path(self.paths["source_db"]) / "master.db")

    def diagnostics(self):
        files = [self.logs / "process.log", self.root / "stage.error",
                 *self.state.glob("relay-*/v13-route-*.log")]
        row = ds.load_state(self.state).get("worker_relay") or {}
        return "\n".join([str({key: row.get(key) for key in ("phase", "failed_stage", "journal")}),
                          *(path.read_text(errors="replace") for path in files if path.exists())])

    def close(self):
        self.stop(*(UNITS["blue"] + UNITS["green"]))
        self.nginx_process.terminate()
        self.nginx_process.wait(timeout=8)


@pytest.mark.parametrize("case", ["missing-state-and-fds", "missing-profile", "malformed-profile", "changed-port", "changed-config"])
def test_fixed_switch_denies_before_any_mutating_helper(monkeypatch, installed_authority, case):
    with TemporaryDirectory(dir="/var/lib", prefix="v13-switch-guard-") as temp:
        root = Path(temp)
        profile, _, _ = serve_fixture(root, monkeypatch, "blue", installed_authority)
        state = Path(profile["state"])
        paths = profile["pipeline"]
        backup = Path(paths["backup_directory"])
        backup.rmdir()
        nginx = Path(paths["nginx_conf"])
        original = nginx.read_bytes()
        lock_file = root / "absent-extra-lock"
        env = {**SYSTEM_ENV, "DAILYCHECK_DEPLOY_STATE_DIR": str(state),
               "NGINX_DAILYCHECK_CONF": str(nginx), "BACKUP_DIR": str(backup),
               "BLUE_ACCESS_LOG": paths["blue_access_log"], "GREEN_ACCESS_LOG": paths["green_access_log"],
               "DAILYCHECK_BG_LOCK_FILE": str(lock_file), "DAILYCHECK_DEPLOY_UNLOCKED": "1",
               "DC_CONTROL_PYTHON": "/bin/true", "DC_NATIVE_AUTHORITY": str(root)}
        if case == "missing-state-and-fds":
            (state / ds.STATE_FILENAME).unlink()
            (root / FENCE_DIR / WRITER_FILE).unlink()
        elif case == "missing-profile":
            LIGHTWEIGHT_STATE_PATH.unlink()
        elif case == "malformed-profile":
            LIGHTWEIGHT_STATE_PATH.write_text("{ invalid profile")
        elif case == "changed-port":
            env["GREEN_PORT"] = "8191"
        else:
            env["NGINX_DAILYCHECK_CONF"] = str(root / "not-the-bound-nginx.conf")

        for color in ("blue", "green"):
            result = subprocess.run(
                ["/bin/bash", str(installed_authority / "scripts/blue_green/switch.sh"), color, "100"],
                env=env, capture_output=True, timeout=15, check=False,
            )
            assert result.returncode == 10, (result.stdout, result.stderr)
            assert b"fixed v13 route configuration differs" in result.stderr or b"protected v13 route guard refused" in result.stderr
            assert not backup.exists() and not lock_file.exists() and not (state / "audit.log").exists()
            assert nginx.read_bytes() == original


@pytest.mark.parametrize(("baseline_color", "failure"), [("blue", "http"), ("green", "http"), ("blue", "revoked")])
def test_linux_admission_switch_failure_and_rollback_restart(monkeypatch, baseline_color, failure, installed_authority):
    assert sys.platform == "linux" and os.geteuid() == 0 and offline() and Path("/.dockerenv").exists()
    with TemporaryDirectory(dir="/var/lib", prefix="v13-chain-") as path:
        root = Path(path)
        first, data, repo = serve_fixture(root, monkeypatch, baseline_color, installed_authority)
        (root / ("fail-observation" if failure == "http" else "wait-observation")).touch()
        manager = ProcessManager(root, first, monkeypatch)
        if baseline_color == "blue":
            facts = {"offline": "verified CI facts"}
            data.update(ci=digest(facts), verified_receipt_sha256=digest(facts))
            previous = ds.load_state(manager.state)
            previous["deployed"]["pr"] = data["target"]["pr"]
            previous["outcomes"][PREVIOUS] = {**previous["deployed"], "attempt_id": PREVIOUS, "result": "success"}
            previous["publications"][PREVIOUS] = {"state": "linked", "generation": 1, "comment_id": 1}
            ds.save_state(manager.state, previous)
        permit = manager.permit(data)
        preflight = Server.stage_preflight

        def checked_preflight(server, source_repo):
            try:
                return preflight(server, source_repo)
            except BaseException:
                (root / "stage.error").write_text(traceback.format_exc())
                raise

        monkeypatch.setattr(Server, "stage_preflight", checked_preflight)
        stage_pid = None

        def spawn(_server, fd, sealed):
            nonlocal stage_pid
            stage_pid = os.fork()
            if stage_pid == 0:
                try:
                    server = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=Server._read_release_data_fd(sealed))
                    os.close(sealed)
                    server.run_stages(fd)
                    os._exit(0)
                except BaseException:
                    (root / "stage.error").write_text(traceback.format_exc())
                    os._exit(70)

        try:
            monkeypatch.setattr(Server, "_spawn_stage", spawn)
            baseline = data["runtime_base"]
            server = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=data)
            master = Path(first["pipeline"]["source_db"]) / "master.db"
            physical = inode(master)
            snapshot = ds.load_state(manager.state)
            for unit in UNITS[baseline_color]:
                manager.start(unit, baseline)

            def competing_legacy_acquire():
                legacy = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "scripts/blue_green/deploy_state.py"),
                     "acquire", "--pr", "160", "--sha", data["target"]["head"]],
                    env={**SYSTEM_ENV, "DAILYCHECK_DEPLOY_STATE_DIR": first["state"]},
                    capture_output=True, check=False,
                )
                assert legacy.returncode == 10 and json.loads(legacy.stdout)["reason"] == "pipeline-process-busy"

            legacy_owner = (
                "from pathlib import Path; import sys; sys.path.insert(0, sys.argv[1]); "
                "from scripts.blue_green import deploy_state as ds; "
                "lock = ds._attempt_lock(Path(sys.argv[2])); lock.__enter__(); "
                "print('held', flush=True); sys.stdin.buffer.read()"
            )
            with subprocess.Popen([sys.executable, "-I", "-B", "-c", legacy_owner, str(ROOT), first["state"]],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as previous:
                try:
                    assert previous.stdout.readline() == b"held\n"
                    with pytest.raises(BlockingIOError):
                        server.admit_local(repo, authorize=lambda: pytest.fail("legacy held the attempt inode"))
                finally:
                    previous.stdin.close()
            assert previous.returncode == 0

            def authorize():
                competing_legacy_acquire()
                if baseline_color == "blue":
                    record_started_release(permit, data, facts, monkeypatch)

            assert server.admit_local(repo, authorize=authorize)["phase"] == "accepted"
            def observing():
                row = ds.load_state(manager.state).get("worker_relay") or {}
                journal = row.get("journal", [])
                if row.get("phase") in {"rejected", "rolled_back", "rollback_started"}:
                    pytest.fail(manager.diagnostics())
                return journal and journal[-1]["stage"] == "observe"

            wait_for(observing, context=manager.diagnostics)
            assert nginx_identity(manager.nginx.read_bytes())[0] == "green"
            if failure == "revoked":
                (root / "revoked").touch()
            write = subprocess.check_output(["curl", "-fsS", "-X", "POST", "http://127.0.0.1:8080/synthetic-write"])
            assert write == b"{}"
            wait_for(lambda: (root / "interrupted").exists(), context=manager.diagnostics)
            _, result = os.waitpid(stage_pid, 0)
            stage_pid = None
            assert os.WIFSIGNALED(result) and os.WTERMSIG(result) == signal.SIGKILL
            assert server.status()["phase"] == "rollback_started"

            recovered = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=data)
            try:
                recovered.recover_v13(lambda: pytest.fail("durable rollback cannot request fresh approval"))
            except Exception as exc:
                raise AssertionError(manager.diagnostics()) from exc
            terminal = recovered.status()
            assert terminal["phase"] == "rolled_back" and terminal["failed_stage"] == "observe"
            assert recovered.runtime("blue")["sha"] == baseline
            assert inode(master) == physical
            with closing(sqlite3.connect(master)) as db:
                assert db.execute("SELECT note FROM business_rows ORDER BY rowid").fetchall() == [
                    ("before",), ("committed while green",)]
                assert db.execute("PRAGMA user_version").fetchone() == (13,)
            assert len(list(server.work.glob("v13-route-*.log"))) == (2 if baseline_color == "blue" else 3)
            if baseline_color == "green":
                after = ds.load_state(manager.state)
                assert after["publications"][PREVIOUS] == snapshot["publications"][PREVIOUS]
                assert after["worker_relay_history"][PREVIOUS] == snapshot["worker_relay"]
            assert all("落点核验 OK" in log.read_text() for log in server.work.glob("v13-route-*.log"))
            assert Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=data).status()["receipt"] == terminal["receipt"]
            assert ds.load_state(manager.state)["generation"] == 2
            if baseline_color == "blue":
                reconcile_terminal_report(root, monkeypatch, permit, recovered,
                                          close="already-revoked" if failure == "revoked" else "lost-post")
        finally:
            if stage_pid:
                try:
                    os.kill(stage_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                os.waitpid(stage_pid, 0)
            for key in (ds.ATTEMPT_ENV, ds.ATTEMPT_FD_ENV, "DAILYCHECK_DEPLOY_STATE_DIR"):
                os.environ.pop(key, None)
            manager.close()
            LIGHTWEIGHT_STATE_PATH.unlink()

def record_started_release(permit, data, facts, monkeypatch):
    from scripts.prod_agent import lightweight_release_request as request
    from scripts.prod_agent.lightweight_release_engine import LocalWorker

    engine = LightweightReleaseEngine(LIGHTWEIGHT_STATE_PATH)
    worker = LocalWorker(engine, permit, 41, None)
    with monkeypatch.context() as offline, closing(engine._claims()) as connection:
        offline.setattr(request, "verify_request", lambda *_, **__: facts)
        request.claim(connection, permit, run_id=41)
        save_file(worker.file, {"target": permit["target"], "ci": data["ci"], "ci_evidence": facts,
                                "verified_facts": facts, "release_data": data})
        request.authorize_start(None, connection, permit, workflow_id=engine.workflow_id,
                                workflow_blob=engine.workflow_blob, actor_id=engine.release_actor_id,
                                recheck_approval=engine.start_approval, expected_evidence=facts)


def reconcile_terminal_report(root, monkeypatch, permit, server, *, close):
    from io import BytesIO
    from types import SimpleNamespace

    from scripts.hosting import AccessRole, HostingError, strict_json_loads
    from scripts.prod_agent import lightweight_release_bridge as bridge
    from scripts.prod_agent import lightweight_release_engine as fixed
    from scripts.prod_agent import lightweight_release_forge as forge
    from scripts.prod_agent import lightweight_release_request as request
    from scripts.prod_agent import relay_worker
    from scripts.prod_agent.relay_protocol import canonical
    from tests.test_lightweight_release_bridge import installation, link_session
    from tests.test_lightweight_release_forge import CONFIG, Shim
    from tests.test_lightweight_release_lucy import Fixture

    expected = permit["target"]
    settled = server.status()["phase"] == "settled"
    offset = 0

    clock = SimpleNamespace(time=lambda: time.time() + offset, monotonic=time.monotonic, sleep=time.sleep)
    issue = f"{request.API}/issues/{expected['pr']}"
    repo = {"id": request.REPOSITORY_ID, "full_name": request.REPO}
    main = {"ref": "refs/heads/main", "object": {"sha": expected["head"] if settled else expected["base"]}}
    pr = {"id": expected["pr_id"], "node_id": expected["pr_node"], "number": expected["pr"],
          "state": "closed" if settled else "open", "merged": settled, "draft": False,
          "merge_commit_sha": expected["head"] if settled else None,
          "merged_at": (server.status()["remote"] or {}).get("merged_at"),
          "head": {"sha": expected["head"], "ref": expected["ref"].removeprefix("refs/heads/"), "repo": repo},
          "base": {"sha": expected["base"], "ref": "main", "repo": repo}}
    comments = []
    visible = close == "expires-after-post"
    anonymous_reads = []

    class GitHub:
        config = SimpleNamespace(api_url="https://api.github.com")

        def verify_repository(self):
            return {**repo, "node_id": relay_worker.GITHUB_REPOSITORY_NODE,
                    "default_branch": "main", "private": False, "visibility": "public"}

        def get(self, path):
            return {request.API + "/git/ref/heads/main": main,
                    f"{request.API}/pulls/{expected['pr']}": pr,
                    f"{request.API}/issues/comments/50": comments[0] if visible and comments else None}[path]

        def pages(self, path):
            assert path == issue + "/comments"
            return comments if visible else []

        def request(self, method, path, payload, *, guard_fd):
            nonlocal offset
            assert method == "POST" and path == issue + "/comments" and not comments
            report = server.publication({"op": "report_status"}, reconcile=True)["publication"]
            assert report["state"] == "uncertain"
            with pytest.raises(ValueError, match="existing report send requires readback only"):
                site.check("report", expected)
            assert os.fstat(guard_fd).st_ino == (Path(server.profile["worker_state"]) / ".guard.lock").stat().st_ino
            comments.append({"id": 50, "user": {"id": server.profile["report_actor_id"]},
                             "issue_url": self.config.api_url + issue, "body": payload["body"]})
            if close == "expires-after-post":
                offset = permit["expires_at"] - int(time.time()) + 2
                assert not engine.current_approval(permit)
                return
            permit_file.unlink(missing_ok=True)
            raise HostingError("synthetic transport lost comment response")

    class AnonymousGitHub:
        config = GitHub.config

        def get(self, path):
            return github.get(path)

        def pages(self, path):
            anonymous_reads.append(path)
            return github.pages(path)

        def verify_repository(self):
            return github.verify_repository()

    github = GitHub()
    owner_dir = root / "owner"
    owner_dir.mkdir(mode=0o700)
    engine = LightweightReleaseEngine(LIGHTWEIGHT_STATE_PATH)
    permit_file = engine.permit_dir / f"{expected['attempt']}.json"
    if close == "already-revoked":
        permit_file.unlink()
    source, verify = forge.installed_source()
    site = forge.Site(engine, source, verify, clock=clock.time)
    scopes = []

    with monkeypatch.context() as ports:
        real_run = subprocess.run
        fixture = Fixture(owner_dir, ports)
        ports.setattr(subprocess, "run", real_run)
        fixture.permit, fixture.target = permit, expected
        fixture.wait.update(run_id="dailycheck-release:" + expected["attempt"], candidate=expected["head"])
        event = fixture.events[-1]
        event["payload_json"] = canonical({**strict_json_loads(event["payload_json"]), "result_wait": fixture.wait}).decode()
        if close == "already-revoked":
            fixture.event("human resolve", {"resolution": "synthetic release revocation"}, actor="human")

        def work_call(*args):
            assert args[0] in {"ticket", "resume", "result", "artifact"}
            reply = fixture.command([str(fixture.work.executable), "--state", str(fixture.work.state), *args])
            return strict_json_loads(reply.stdout)["data"]

        ports.setattr(fixture.work, "call", work_call)
        protected_path, checked_file = bridge.protected_path, bridge.checked_file
        installed = installation(fixture, ports, report_actor=server.profile["report_actor_id"])
        if close == "already-revoked":
            def revoked_approval(attempt):
                assert attempt == installed.attempt
                raise ValueError("synthetic release authority inactive")

            ports.setattr(installed.owner, "live_approval", revoked_approval)
        ports.setattr(bridge, "protected_path", lambda path, uid, **kwargs:
                      protected_path(path, uid, **({"anchor": root} | kwargs)))
        ports.setattr(bridge, "checked_file", lambda path, **kwargs:
                      checked_file(path, **(kwargs | {"anchor": kwargs.get("anchor") or root})))
        ports.setattr(engine, "authority_program", lambda key: f"/synthetic/{key}")
        ports.setattr(bridge, "PublicGitHubRead", AnonymousGitHub)
        ports.setattr(bridge, "time", clock)
        ports.setattr(fixed, "time", clock)
        owner_bridge = installed.owner.bridge

        def timed_bridge(evidence_reader=None):
            reader = owner_bridge(evidence_reader)
            reader.clock = clock.time
            reader.instruction_proof_reader = lambda _: None
            return reader

        ports.setattr(installed.owner, "bridge", timed_bridge)
        ports.setattr(relay_worker, "HostingClient", lambda config: github)

        ports.setattr(bridge, "relay_profile", lambda: installed.vps)
        ports.setattr(bridge, "local_callback",
                      lambda profile, kind, payload: engine.exchange.callback(kind, payload))

        def approval_call(argv, *, input, **kwargs):
            mode = {"release_result_receiver": "vps-result",
                    "release_approval_checker": "vps-approval"}[Path(argv[0]).name]
            response = BytesIO()
            bridge.serve([mode], BytesIO(input), response)
            return SimpleNamespace(stdout=response.getvalue())

        def signer_call(argv, *, input, **kwargs):
            assert argv == ["/synthetic/auth"] and not comments
            payload = strict_json_loads(input)
            shim = Shim()
            shim.override.update(token=f"synthetic-rollback-{len(scopes)}",
                                 expires_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 600)))
            grant = forge.issue(payload, {**CONFIG, "report_permission": "issues"}, site, lambda: shim)
            scopes.append(shim.minted["permissions"])
            return SimpleNamespace(stdout=canonical(grant))

        ports.setattr(fixed, "subprocess", SimpleNamespace(run=approval_call, PIPE=-1, DEVNULL=-3))
        ports.setattr(relay_worker, "subprocess", SimpleNamespace(run=signer_call, PIPE=-1, DEVNULL=-3))

        def evidence():
            projected = bridge.project_evidence(expected["attempt"], engine.terminal_evidence(expected["attempt"]))
            return {**projected, "forge": bridge.forge_evidence(projected, github)}

        link_session(installed, ports, engine, evidence=evidence)
        if close == "already-revoked":
            with pytest.raises(ValueError, match="inactive"):
                installed.owner.run(installed.attempt)
            fixture.paused = True
            with pytest.raises(ValueError, match="inactive"):
                installed.owner.run(installed.attempt, terminal_only=True)
            fixture.paused = False
            pr["merged"] = True
            assert installed.owner.run(installed.attempt, terminal_only=True) == {"status": "unknown"}
            assert server.status()["publication"] == {"state": "ready", "comment_id": 0}
            assert not scopes and not comments and fixture.record_calls == 0
            pr["merged"] = False
            assert not engine.current_approval(permit)

        if close == "expires-after-post":
            assert installed.owner.run(installed.attempt, terminal_only=True) == {"status": "unknown"}
            assert server.status()["publication"] == {"state": "ready", "comment_id": 0}
            assert not scopes and not comments
            link_session(installed, ports, engine, evidence=evidence, drop_reply=True)
            with pytest.raises(BrokenPipeError):
                installed.owner.run(installed.attempt)
            assert offset > 0 and clock.time() >= permit["expires_at"]
        else:
            check = fixed.LocalWorker.before_report_write
            failures = iter(("timeout", "pause"))
            preparations = []

            def interrupt_prepared(worker):
                report = server.publication({"op": "report_status"}, reconcile=True)["publication"]
                if report["state"] == "prepared":
                    preparations.append(report)
                    if next(failures) == "timeout":
                        raise TimeoutError("synthetic final approval check timeout")
                    fixture.paused = True
                return check(worker)

            terminal_only = close == "already-revoked"
            with ports.context() as interrupted:
                interrupted.setattr(fixed.LocalWorker, "before_report_write", interrupt_prepared)
                for _ in range(2):
                    assert installed.owner.run(installed.attempt, terminal_only=terminal_only) == {"status": "unknown"}
                    assert server.status()["publication"] == {"state": "prepared", "comment_id": 0}
                    assert not comments and fixture.record_calls == 0
            assert len(preparations) == 2 and preparations[0] == preparations[1]
            with pytest.raises(ValueError, match="inactive"):
                installed.owner.run(installed.attempt, terminal_only=terminal_only)
            fixture.paused = False

            assert installed.owner.run(installed.attempt, terminal_only=terminal_only) == {"status": "unknown"}
            report = server.publication({"op": "report_status"}, reconcile=True)["publication"]
            assert report["state"] == "uncertain" and report["intent"] == preparations[0]["intent"]
            assert not engine.current_approval(permit)
            assert installed.owner.run(installed.attempt, terminal_only=True) == {"status": "unknown"}
            # Historical one-step reports have the same uncertain boundary.
            with ds.state_transaction(server.directory):
                state = ds.load_state(server.directory, strict=True)
                state["publications"][expected["attempt"]].pop("prepared_at")
                ds.save_state(server.directory, state)
            assert installed.owner.run(installed.attempt, terminal_only=True) == {"status": "unknown"}
            assert anonymous_reads == [issue + "/comments"] * 2
            assert len(comments) == 1 and fixture.record_calls == 0
            visible = True
            fixture.paused = True
            with pytest.raises(ValueError, match="inactive"):
                installed.owner.run(installed.attempt, terminal_only=True)
            assert server.status()["publication"]["state"] == "uncertain"
            fixture.paused = False
            author = comments[0]["user"]
            comments[0]["user"] = {"id": author["id"] + 1}
            assert installed.owner.run(installed.attempt, terminal_only=True) == {"status": "unknown"}
            assert server.status()["publication"]["state"] == "uncertain" and fixture.record_calls == 0
            comments[0]["user"] = author
            link_session(installed, ports, engine, evidence=evidence, drop_reply=True)
            with pytest.raises(BrokenPipeError):
                installed.owner.run(installed.attempt, terminal_only=True)
        assert server.status()["publication"] == {"state": "linked", "comment_id": 50}
        assert len(comments) == fixture.record_calls == 1
        assert fixture.wait["outcome"] == ("success" if settled else "failure")
        if close == "already-revoked":
            assert not permit_file.exists() and not engine.current_approval(permit)
        assert scopes == [{**forge.NARROW, "issues": "write"}] * (1 if settled else 3)
        with closing(engine._claims(read_only=True)) as connection:
            assert engine._pending_delivery(connection) == permit

        next_target = {**expected, "generation": expected["generation"] + 1,
                       "attempt": "e" * 32, "head": "f" * 40}
        next_permit = {**permit, "target": next_target,
                       "runtime_base": main["object"]["sha"], "expires_at": int(clock.time()) + 300}
        save_file(engine.permit_dir / (next_target["attempt"] + ".json"), next_permit)
        with engine._engine_lock(), pytest.raises(ValueError, match="earlier release still requires"):
            engine._execute_locked(next_target["attempt"])

        fixture.paused = True
        link_session(installed, ports, engine, evidence=evidence)
        assert installed.owner.run(installed.attempt, receipt_only=True) == {"status": "delivered"}
        assert len(comments) == fixture.record_calls == 1
        with closing(engine._claims(read_only=True)) as connection:
            assert engine._pending_delivery(connection) is None

        class ReachedPreflight(Exception):
            pass

        def next_client(worker, phase, role):
            assert worker.expected == next_target and (phase, role) == ("preflight", AccessRole.READ)
            site.check(phase, next_target)
            raise ReachedPreflight

        ports.setattr(engine, "current_approval", lambda candidate: candidate == next_permit)
        ports.setattr(fixed.LocalWorker, "client", next_client)
        with engine._engine_lock(), pytest.raises(ReachedPreflight):
            engine._execute_locked(next_target["attempt"])
        (engine.permit_dir / (next_target["attempt"] + ".json")).unlink()

def link_result(server, *, success, comment_id):
    """Exercise the real relay arm/readback/link ports with a synthetic forge receipt."""
    if success:
        row = server.state()["worker_relay"]
        observed = observation(row)
        armed = server.action({"op": "arm", "ci": row["ci"], "observation": observed})
        remote = {key: server.expected[key] for key in ("pr_id", "pr_node", "head")}
        remote.update(main=remote["head"], merged_at="2026-12-14T16:00:00Z")
        common = {"observation": observed, "remote": remote, "intent": armed["intent"]}
        server.action({"op": "settle", **common})
        server.action({"op": "confirm", **common})
    if comment_id is not None:
        report = server.publication({"op": "report_status"})["publication"]
        result = server.publication({"op": "report_intent", "outcome": report["outcome"]})["publication"]
        server.publication({"op": "report_send", "outcome": result["outcome"], "intent": result["intent"]})
        server.publication({"op": "report_link", "outcome": report["outcome"], "intent": result["intent"],
                            "author": server.profile["report_actor_id"], "comment_id": comment_id})
    for key in (ds.ATTEMPT_ENV, ds.ATTEMPT_FD_ENV, "DAILYCHECK_DEPLOY_STATE_DIR"):
        os.environ.pop(key, None)
    return server.status()


@pytest.mark.parametrize(("baseline_color", "second_fails"), [("green", False), ("blue", True)])
def test_linux_consecutive_fixed_releases_use_the_settled_predecessor(
    monkeypatch, baseline_color, second_fails, installed_authority,
):
    assert sys.platform == "linux" and os.geteuid() == 0 and offline() and Path("/.dockerenv").exists()
    with TemporaryDirectory(dir="/var/lib", prefix="v13-repeat-") as path:
        root = Path(path)
        profile, approval, unused = serve_fixture(root, monkeypatch, baseline_color, installed_authority)
        # Only the actual engine's temporary store should be admitted.
        shutil.rmtree(unused.parent)
        manager = ProcessManager(root, profile, monkeypatch)
        child_pid = None

        def spawned(_server, fd, sealed):
            nonlocal child_pid
            child_pid = os.fork()
            if child_pid == 0:
                try:
                    server = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=Server._read_release_data_fd(sealed))
                    os.close(sealed)
                    server.minimum = 1
                    server.run_stages(fd)
                    os._exit(0)
                except BaseException:
                    (root / "stage.error").write_text(traceback.format_exc())
                    os._exit(70)

        def synthetic_fetch(store, expected, **settings):
            assert not settings
            subprocess.run(
                ["/usr/bin/git", "-C", str(store), "-c", "protocol.file.allow=always", "fetch",
                 "--no-tags", str(root / "checkout"), expected["base"] + ":refs/relay/base",
                 expected["head"] + ":refs/relay/head"], env=SYSTEM_ENV, check=True, capture_output=True)
            relay_git.check_objects(store, expected)
            return True

        def execute(data, *, failing=False, record=False):
            nonlocal child_pid
            facts = {"offline": "verified CI facts"}
            if record:
                data.update(ci=digest(facts), verified_receipt_sha256=digest(facts))
            permit = manager.permit(data)
            server = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=data)

            def authorize():
                if record:
                    record_started_release(permit, data, facts, monkeypatch)

            with engine._fetch(server.expected, data["runtime_base"]) as fetched:
                assert server.admit_local(fetched, authorize=authorize)["phase"] == "accepted"
                assert not fetched.exists()
            assert not list(manager.state.glob(".release-fetch-*"))
            if failing:
                def observing():
                    row = ds.load_state(manager.state)["worker_relay"]
                    assert row["phase"] not in {"rollback_started", "rolled_back", "rejected"}, manager.diagnostics()
                    return row["journal"] and row["journal"][-1]["stage"] == "observe"

                wait_for(observing, context=manager.diagnostics)
                subprocess.run(["curl", "-fsS", "-X", "POST", "http://127.0.0.1:8080/synthetic-write"],
                               check=True, capture_output=True)
                wait_for(lambda: (root / "interrupted").exists(), context=manager.diagnostics)
            else:
                def verified():
                    row = ds.load_state(manager.state)["worker_relay"]
                    assert row["phase"] not in {"rollback_started", "rolled_back", "rejected"}, manager.diagnostics()
                    return row["phase"] == "verified"

                wait_for(verified, context=manager.diagnostics)
            _, result = os.waitpid(child_pid, 0)
            child_pid = None
            fresh = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=data)
            if failing:
                assert os.WIFSIGNALED(result) and os.WTERMSIG(result) == signal.SIGKILL
                assert fresh.status()["phase"] == "rollback_started"
                fresh.recover_v13(lambda: pytest.fail("rollback cannot start a new release"))
            else:
                assert result == 0
            return (fresh, permit) if record else fresh

        try:
            monkeypatch.setattr(Server, "_spawn_stage", spawned)
            monkeypatch.setattr(relay_git, "fetch", synthetic_fetch)
            engine = LightweightReleaseEngine(LIGHTWEIGHT_STATE_PATH)
            master = Path(profile["pipeline"]["source_db"]) / "master.db"
            physical = inode(master)
            static_pin = sha(LIGHTWEIGHT_STATE_PATH)
            for unit in UNITS[baseline_color]:
                manager.start(unit, approval["runtime_base"])
            if baseline_color == "green" and not second_fails:
                first, permit = execute(approval, record=True)
                # Reuse the actual stage samples, with synthetic elapsed time for the production observation floor.
                with ds.state_transaction(first.directory):
                    observed = first.state()
                    observed["worker_relay"]["observation_seconds"] = 600
                    ds.save_state(first.directory, observed)
                first_receipt = link_result(first, success=True, comment_id=None)["receipt"]
                reconcile_terminal_report(root, monkeypatch, permit, first, close="expires-after-post")
            else:
                first = execute(approval)
                first_receipt = link_result(first, success=True, comment_id=11)["receipt"]
            h1 = first.expected["head"]
            green_before, green_stable = first.runtime("green", stable=True)
            manager.stop(*UNITS["green"])
            for unit in UNITS["green"]:
                manager.start(unit, h1)
            green_after, restarted_stable = first.runtime("green", stable=True)
            assert green_after["identity"] != green_before["identity"] and restarted_stable == green_stable
            with pytest.raises(ValueError, match="green readback could not corroborate observation"):
                first.status()
            with pytest.raises(subprocess.CalledProcessError):
                git(first.seed, "cat-file", "-e", h1 + "^{commit}")
            assert git(first.work / "direct.git", "cat-file", "-t", h1).strip() == b"commit"
            assert not (first.work / "direct.git/objects/info/alternates").exists()

            code = root / "checkout"
            (code / "README.md").write_text("second different H\n")
            git(code, "commit", "-am", "second candidate")
            next_target = {**first.expected, "attempt": "c" * 32, "generation": 3, "base": h1,
                           "head": git(code, "rev-parse", "HEAD").decode().strip(),
                           "tree": git(code, "rev-parse", "HEAD^{tree}").decode().strip()}
            assert next_target["head"] != h1
            next_data = {**approval, "target": next_target, "runtime_base": h1}
            manager.permit(next_data)
            snapshot = ds.load_state(manager.state)
            broken = ds.load_state(manager.state)
            broken["publications"][first.expected["attempt"]]["state"] = "uncertain"
            ds.save_state(manager.state, broken)
            with pytest.raises(ValueError, match="predecessor report is not linked"), engine._fetch(next_target, h1):
                pytest.fail("unlinked predecessor must not be used as a seed")
            ds.save_state(manager.state, snapshot)
            alternate = first.work / "direct.git/objects/info/alternates"
            alternate.write_text(str(first.seed / "objects") + "\n")
            try:
                with pytest.raises(ValueError, match="Git store is not independent"), engine._fetch(next_target, h1):
                    pytest.fail("a substituted seed alternate reached the release fetch")
            finally:
                alternate.unlink()
            with engine._fetch(next_target, approval["runtime_base"]) as fetched:
                with pytest.raises(ValueError, match="baseline/fence not ready"):
                    Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data={
                        **next_data, "runtime_base": approval["runtime_base"],
                    }).admit_local(fetched, authorize=lambda: pytest.fail("wrong predecessor reached authorization"))

            green = manager.units / UNITS["green"][0]
            recipe = green.read_bytes()
            green.write_bytes(recipe + b"# detached recipe drift\n")
            try:
                with engine._fetch(next_target, h1) as fetched:
                    with pytest.raises(ValueError, match="unit recipe changed"):
                        Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=next_data).admit_local(
                            fetched, authorize=lambda: pytest.fail("drift reached authorization"))
                assert ds.load_state(manager.state) == snapshot
            finally:
                green.write_bytes(recipe)

            audit = Path(profile["admin_audit_log"])
            original_audit = audit.with_suffix(".original")
            original_stat = audit.stat()
            audit.rename(original_audit)
            audit.touch(mode=0o600)
            os.chown(audit, original_stat.st_uid, original_stat.st_gid)
            try:
                with engine._fetch(next_target, h1) as fetched:
                    with pytest.raises(ValueError, match="live evidence drifted"):
                        Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=next_data).admit_local(
                            fetched, authorize=lambda: pytest.fail("wrong audit identity reached authorization"))
                assert ds.load_state(manager.state) == snapshot
            finally:
                os.replace(original_audit, audit)

            if second_fails:
                (root / "fail-observation").touch()
            second = execute(next_data, failing=second_fails)
            terminal = link_result(second, success=not second_fails, comment_id=12)
            assert terminal["phase"] == ("rolled_back" if second_fails else "settled")
            assert terminal["v13"]["baseline"]["receipt"] == first_receipt
            assert terminal["v13"]["baseline"]["settled_attempt"] == first.expected["attempt"]
            assert inode(master) == physical and sha(LIGHTWEIGHT_STATE_PATH) == static_pin
            history = ds.load_state(manager.state)
            assert history["worker_relay_history"][first.expected["attempt"]] == snapshot["worker_relay"]
            assert history["publications"][first.expected["attempt"]] == snapshot["publications"][first.expected["attempt"]]
            assert history["deployed"]["sha"] == (h1 if second_fails else next_target["head"])
            fresh = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=next_data)
            assert fresh.status()["receipt"] == terminal["receipt"]
            if second_fails:
                assert fresh.runtime("blue")["sha"] == h1
                with closing(sqlite3.connect(master)) as db:
                    assert db.execute("SELECT note FROM business_rows ORDER BY rowid").fetchall() == [
                        ("before",), ("committed while green",)]
                (root / "fail-observation").unlink()
                before, blue_stable = fresh.runtime("blue", stable=True)
                manager.stop(*UNITS["blue"])
                for unit in UNITS["blue"]:
                    manager.start(unit, h1)
                after, restarted_stable = fresh.runtime("blue", stable=True)
                assert after["identity"] != before["identity"] and restarted_stable == blue_stable

                git(code, "checkout", "-b", "after-rollback", h1)
                (code / "README.md").write_text("unstarted candidate over restored H1\n")
                git(code, "commit", "-am", "revoke before stage")
                revoked_target = {**next_target, "attempt": "d" * 32, "generation": 4,
                                  "head": git(code, "rev-parse", "HEAD").decode().strip(),
                                  "tree": git(code, "rev-parse", "HEAD^{tree}").decode().strip()}
                revoked_data = {**next_data, "target": revoked_target}
                manager.permit(revoked_data)
                revoked = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=revoked_data)
                with monkeypatch.context() as interrupted:
                    interrupted.setattr(Server, "_spawn_stage", lambda *args: None)
                    with engine._fetch(revoked_target, h1) as fetched:
                        assert revoked.admit_local(fetched, authorize=lambda: None)["phase"] == "accepted"
                revoked.recover_v13(lambda: False)
                rejected = revoked.status()
                assert rejected["phase"] == "rejected" and rejected["journal"] == []
                writer = relay_v13.linux.writer_record(root / FENCE_DIR)
                assert writer["attempt"] == next_target["attempt"] and writer["color"] == "blue"
                unchanged = ds.load_state(manager.state)

                git(code, "checkout", "-b", "after-empty-rejection", h1)
                (code / "README.md").write_text("later candidate over restored H1\n")
                git(code, "commit", "-am", "candidate after empty rejection")
                retry_target = {**revoked_target, "attempt": "e" * 32, "generation": 5,
                                "head": git(code, "rev-parse", "HEAD").decode().strip(),
                                "tree": git(code, "rev-parse", "HEAD^{tree}").decode().strip()}
                retry_data = {**next_data, "target": retry_target}
                manager.permit(retry_data)
                forged = ds.load_state(manager.state)
                forged["outcomes"][revoked_target["attempt"]]["public_receipt"] = "00000000-0000-4000-8000-000000000009"
                ds.save_state(manager.state, forged)
                try:
                    with engine._fetch(retry_target, h1) as fetched:
                        with pytest.raises(ValueError, match="empty rejection receipt changed"):
                            Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=retry_data).admit_local(
                                fetched, authorize=lambda: pytest.fail("forged rejection receipt reached authorization"))
                finally:
                    ds.save_state(manager.state, unchanged)
                retried = execute(retry_data)
                result = link_result(retried, success=True, comment_id=13)
                assert result["v13"]["baseline"]["color"] == "blue"
                assert result["v13"]["baseline"]["receipt"] == first_receipt
                final = ds.load_state(manager.state)
                assert final["deployed"]["sha"] == retry_target["head"]
                assert final["publications"][next_target["attempt"]] == history["publications"][next_target["attempt"]]
                assert final["worker_relay_history"][revoked_target["attempt"]]["receipt"] == rejected["receipt"]
                assert inode(master) == physical and sha(LIGHTWEIGHT_STATE_PATH) == static_pin
        finally:
            if child_pid:
                try:
                    os.kill(child_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                os.waitpid(child_pid, 0)
            for key in (ds.ATTEMPT_ENV, ds.ATTEMPT_FD_ENV, "DAILYCHECK_DEPLOY_STATE_DIR"):
                os.environ.pop(key, None)
            manager.close()
            LIGHTWEIGHT_STATE_PATH.unlink()


def linked_installed_baseline(profile, data):
    from scripts.prod_agent import relay_publication
    from tests.test_lightweight_release_handover import settlement

    state, original = settlement.__wrapped__()
    base = data["runtime_base"]
    previous = {**data["target"], "attempt": PREVIOUS, "generation": 1, "head": base,
                "base": original["base"], "tree": literal_tree(Path(profile["seed"]), base)[0]}
    outcome = state["outcomes"][original["attempt"]]
    outcome.update(attempt_id=PREVIOUS, generation=1, sha=base, pr=previous["pr"],
                   deployment={**outcome["deployment"], "pr": previous["pr"]})
    relay_publication.freeze(outcome)
    saved = state["publications"][original["attempt"]]
    row = state["worker_relay"]
    row.update(target=previous, observed={**row["observed"], "sha": base},
               remote={**row["remote"], **{key: previous[key] for key in ("head", "pr_id", "pr_node")}, "main": base})
    state.update(generation=1, deployed={"generation": 1, "sha": base, "pr": previous["pr"], "outcome_id": PREVIOUS},
                 outcomes={PREVIOUS: outcome}, publications={})
    projected = relay_publication.projection(state, previous, row)
    state["publications"][PREVIOUS] = {**saved, "generation": 1, "binding_sha256": previous["source"],
                                      "payload_sha256": outcome["payload_sha256"], "relay_outcome": projected["outcome"]}
    row["pr105_green_recipes"] = profile["v13_transition"]["green_baseline_recipes"]
    return state, previous


def test_gen67_shipment_profiles_on_first_fixed_handover(monkeypatch, installed_authority):
    import re

    from scripts.prod_agent import lightweight_release_handover as handover
    from tests.test_lightweight_release_handover import fixture_site

    with TemporaryDirectory(dir="/var/lib", prefix="v13-gen67-handover-") as name, ExitStack() as cleanup:
        root = Path(name)
        profile, data, _ = serve_fixture(root, monkeypatch, "green", installed_authority)
        cleanup.callback(LIGHTWEIGHT_STATE_PATH.unlink, missing_ok=True)
        pipeline = profile["pipeline"]
        gid, web_gid, mcp_gid = pipeline["app_gid"], 1985, 1984
        assert len({gid, web_gid, mcp_gid}) == 3

        source_dir = root / "shipment"
        source_dir.mkdir()
        os.chown(source_dir, 0, gid)
        source_dir.chmod(0o710)
        profile_paths = {}
        for role, role_gid, key in (("web", web_gid, "SHIPMENT_EXPORT_PROFILE_SOURCE"),
                                    ("mcp", mcp_gid, "SHIPMENT_EXPORT_MCP_SOURCE")):
            source = source_dir / (role + ".json")
            mounted = root / (role + "-profile.json")
            source.write_bytes(b'{"synthetic":true}\n')
            os.chown(source, 0, role_gid)
            source.chmod(0o440)
            mounted.touch()
            monkeypatch.setattr(native_pipeline, key, source)
            monkeypatch.setattr(relay_pipeline, key, source)
            mount_key = "SHIPMENT_EXPORT_" + role.upper() + "_PROFILE"
            monkeypatch.setattr(native_pipeline, mount_key, mounted)
            monkeypatch.setattr(relay_pipeline, mount_key, mounted)
            profile_paths[role] = (source, mounted)
        shipment = native_pipeline.SHIPMENT_EXPORT_PROFILE_KEY
        monkeypatch.setitem(native_pipeline._OPTIONAL_VALUE_FORMATS, shipment,
                            re.compile(re.escape(str(profile_paths["web"][1]))))
        with Path(pipeline["app_environment_file"]).open("a") as env:
            env.write(f"{shipment}='{profile_paths['web'][1]}'\n"
                      f"{native_pipeline.SHIPMENT_EXPORT_MCP_KEY}='true'\n"
                      f"{native_pipeline.SHIPMENT_EXPORT_MCP_GID_KEY}='{mcp_gid}'\n")
        # Gen67 enabled MCP order changes by the linked release, independently of the Web env.
        state, previous = linked_installed_baseline(profile, data)
        base = data["runtime_base"]
        row = state["worker_relay"]

        unit_dir = Path(pipeline["unit_directory"])
        greens = {}
        for role, unit in zip(("web", "mcp"), UNITS["green"], strict=True):
            source, mounted = profile_paths[role]
            content = (unit_dir / unit).read_text().replace("ExecStart=", f"BindReadOnlyPaths={source}:{mounted}\nExecStart=")
            if role == "mcp":
                content = content.replace("DAILYCHECK_ROUTING_WEB_PORT=8091 ", f"{shipment}={mounted} "
                                          f"DAILYCHECK_ORDER_CHANGES=true --regid={gid} --groups={mcp_gid} "
                                          "DAILYCHECK_ROUTING_WEB_PORT=8091 ")
            (unit_dir / unit).write_text(content)
            greens[unit] = content.encode()
        row["pr105_green_recipes"] = {unit: hashlib.sha256(raw).hexdigest() for unit, raw in greens.items()}
        ds.save_state(Path(profile["state"]), state)
        original_authority = root / "legacy-authority"
        original_authority.mkdir()
        original_transition = profile["v13_transition"]
        retired_blue = {unit: sha(unit_dir / unit) for unit in UNITS["blue"]}
        os.chown(pipeline["blue_access_log"], UID, web_gid)
        legacy = {**profile, "target": previous, "runtime_base": previous["base"], "authority": str(original_authority),
                  "mcp_order_changes_releases": [previous["head"]],
                  "pr105_transition": {"control_lock_dir": original_transition["control_lock_dir"],
                                       "blue_recipes": retired_blue, "green_recipes": row["pr105_green_recipes"]}}
        site = {**fixture_site(Path(profile["seed"])),
                **{key: profile[key] for key in handover.SITE_FIELDS if key in profile}}
        fixed = handover.draft_profile(
            legacy, previous, site, {"manifest": {"release_request_ci": {"request_workflow_blob_sha": "b" * 40}}},
            directory=Path(profile["state"]), locks=original_transition["locks"],
            layout=original_transition["nginx_layout"], green_recipes=greens, settled_green=row["pr105_green_recipes"],
        )
        save_file(LIGHTWEIGHT_STATE_PATH, fixed)
        os.chown(fixed["admin_audit_log"], UID, web_gid)
        manager = ProcessManager(root, fixed, monkeypatch)
        cleanup.callback(manager.close)
        manager.logs.chmod(0o711)
        Path(pipeline["green_access_log"]).parent.chmod(0o711)
        web, mcp = UNITS["green"]
        manager.start(web, base, inputs={shipment: str(profile_paths["web"][1])},
                      identity=(web_gid, "--clear-groups"), mount=(*profile_paths["web"], "ro"))
        mcp_inputs = {shipment: str(profile_paths["mcp"][1]), "DAILYCHECK_ORDER_CHANGES": "true"}
        mcp_identity = (gid, f"--groups={mcp_gid}")
        manager.start(mcp, base, inputs=mcp_inputs, identity=mcp_identity, mount=(*profile_paths["mcp"], "ro"))

        def observer(*, exact_unit, expected_gids, expected_groups):
            assert exact_unit and expected_gids == {web: web_gid} and expected_groups == {mcp: frozenset({mcp_gid})}
            for unit, group, supplementary in ((web, web_gid, []), (mcp, gid, [mcp_gid])):
                fields = dict(line.split(":", 1) for line in
                              (Path("/proc") / str(manager.pid(unit)) / "status").read_text().splitlines())
                assert set(map(int, fields["Uid"].split())) == {UID}
                assert set(map(int, fields["Gid"].split())) == {group}
                assert list(map(int, fields["Groups"].split())) == supplementary
                assert fields["NoNewPrivs"].strip() == "1"
            return manager

        monkeypatch.setattr(relay_pipeline, "SystemdObserver", observer)
        preflight = handover.Preflight(fixed, legacy, legacy["pr105_transition"]["blue_recipes"])
        with preflight.locked() as fds:
            evidence = preflight.prove(fds)
        assert evidence["baseline"] == base and evidence["settlement"]["comment_id"] == 17
        assert evidence["writer"]["master"] == inode(Path(pipeline["source_db"]) / "master.db")
        assert fixed["v13_transition"]["baseline_mcp_order_changes"] is True

        manager.stop(mcp)
        manager.start(mcp, base, inputs={shipment: str(profile_paths["mcp"][1])},
                      identity=mcp_identity, mount=(*profile_paths["mcp"], "ro"))
        with preflight.locked() as fds:
            with pytest.raises(ValueError, match="MCP order-change input mismatch"):
                preflight.prove(fds)

        manager.stop(mcp)
        manager.start(mcp, base, inputs=mcp_inputs, identity=mcp_identity, mount=(*profile_paths["mcp"], "rw"))
        with preflight.locked() as fds:
            with pytest.raises(ValueError, match="shipment profile mount differs"):
                preflight.prove(fds)


def test_first_installed_blue_survives_empty_rejection_and_releases_with_active_hold(
    monkeypatch, installed_authority,
):
    with TemporaryDirectory(dir="/var/lib", prefix="v13-empty-first-") as name, ExitStack() as cleanup:
        root = Path(name)
        profile, first, unused = serve_fixture(root, monkeypatch, "green", installed_authority)
        cleanup.callback(LIGHTWEIGHT_STATE_PATH.unlink, missing_ok=True)
        shutil.rmtree(unused.parent)
        installed, profile["target"] = linked_installed_baseline(profile, first)
        save_file(LIGHTWEIGHT_STATE_PATH, profile)
        first["profile_sha256"] = sha(LIGHTWEIGHT_STATE_PATH)
        manager = ProcessManager(root, profile, monkeypatch)
        cleanup.callback(manager.close)
        ds.save_state(manager.state, installed)
        routing = root / "routing.lock"
        routing.write_text("enabled\n")
        routing_pin = inode(routing)
        base = first["runtime_base"]
        master = Path(profile["pipeline"]["source_db"]) / "master.db"
        physical = inode(master)
        with closing(sqlite3.connect(master)) as db, db:
            db.execute("INSERT INTO item_routing_stockout_state VALUES (7, 1, 2)")
            db.execute("INSERT INTO item_routing_stockout_events VALUES (7, 'pause', 7, 1, 2, 'fixture')")
        for unit in UNITS["green"]:
            manager.start(unit, base)

        code = root / "checkout"
        engine = LightweightReleaseEngine(LIGHTWEIGHT_STATE_PATH)
        facts = {"offline": "verified CI facts"}
        original_prepare = relay_pipeline.RelayPipeline.prepare
        stage = None

        def spawn(_server, fd, sealed):
            nonlocal stage
            stage = os.fork()
            if stage == 0:
                try:
                    server = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=Server._read_release_data_fd(sealed))
                    os.close(sealed)
                    server.minimum = 1
                    server.run_stages(fd)
                    os._exit(0)
                except BaseException:
                    (root / "stage.error").write_text(traceback.format_exc())
                    os._exit(70)

        def fetch(store, expected, **settings):
            assert not settings
            subprocess.run(
                ["/usr/bin/git", "-C", str(store), "-c", "protocol.file.allow=always", "fetch",
                 "--no-tags", str(code), expected["base"] + ":refs/relay/base",
                 expected["head"] + ":refs/relay/head"], env=SYSTEM_ENV, check=True, capture_output=True)
            return True

        def select(number, attempt):
            git(code, "checkout", "-b", f"synthetic-{number}", base)
            (code / "README.md").write_text(f"distinct candidate {number}\n")
            git(code, "commit", "-am", f"candidate {number}")
            return {**first, "target": {
                **first["target"], "attempt": attempt * 32, "generation": number,
                "head": git(code, "rev-parse", "HEAD").decode().strip(),
                "tree": git(code, "rev-parse", "HEAD^{tree}").decode().strip(),
            }}

        def admit(data, *, claim=False):
            if claim:
                data.update(ci=digest(facts), verified_receipt_sha256=digest(facts))
            permit = manager.permit(data)
            server = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=data)
            with engine._fetch(server.expected, base) as fetched:
                authorize = (lambda: record_started_release(permit, data, facts, monkeypatch)) if claim else lambda: None
                assert server.admit_local(fetched, authorize=authorize)["phase"] == "accepted"
            return server, permit

        def reap():
            nonlocal stage
            _, status = os.waitpid(stage, 0)
            stage = None
            return status

        def cleanup_child():
            if stage is not None:
                os.kill(stage, signal.SIGTERM)
                reap()
            for key in (ds.ATTEMPT_ENV, ds.ATTEMPT_FD_ENV, "DAILYCHECK_DEPLOY_STATE_DIR"):
                os.environ.pop(key, None)

        cleanup.callback(cleanup_child)
        monkeypatch.setattr(relay_git, "fetch", fetch)
        monkeypatch.setattr(Server, "_spawn_stage", spawn)
        with monkeypatch.context() as old:
            def old_prepare(pipeline, _repo):
                with pipeline._routing_switch_guard("candidate"):
                    pytest.fail("obsolete fence accepted enabled writes")
            old.setattr(relay_pipeline.RelayPipeline, "prepare", old_prepare)
            rejected, permit = admit(first, claim=True)
            assert reap() == 0, manager.diagnostics()
        assert relay_pipeline.RelayPipeline.prepare is original_prepare
        assert rejected.status()["routing_block"]["reason"] == "writer_unfenced"
        saved = ds.load_state(manager.state)
        row = saved["worker_relay"]
        assert row["phase"] == "rejected" and row["failed_stage"] == "candidate" and row["journal"] == []
        assert row["v13_handover"] == "complete" and row["rollback_runtime"]["route"] == "blue"
        assert relay_v13.linux.writer_record(root / FENCE_DIR)["attempt"] == rejected.expected["attempt"]
        # The old installed build did not persist stable rollback evidence here.
        row.pop("v13_stable_rollback")
        ds.save_state(manager.state, saved)

        from types import SimpleNamespace

        from scripts.prod_agent.lightweight_release_engine import LocalWorker

        worker = LocalWorker(engine, permit, 41, None)
        public_pr = {"id": rejected.expected["pr_id"], "node_id": rejected.expected["pr_node"],
                     "head": {"sha": rejected.expected["head"]}, "merged": False}
        reader = SimpleNamespace(get=lambda path: public_pr if path == worker.pr else {"object": {"sha": base}})
        monkeypatch.setattr(LocalWorker, "client", lambda *args: (reader, None))
        monkeypatch.setattr(LocalWorker, "remote", lambda *args, **kwargs: {"main": base})
        notice = engine._publish_terminal(worker, permit, rejected, rejected.status())
        assert notice["outcome"] == "failure" and notice["phase"] == "rejected"
        assert notice["result"]["evidence"].startswith(f"rejected {base} {row['receipt']} ")
        save_file(engine._driver_record(ATTEMPT, "notice"), notice)
        ack = {**notice["result"], "ticket_id": permit["ticket"], "checkpoint_id": "synthetic-checkpoint",
               "duplicate": False, "made_due": True}
        save_file(engine._driver_record(ATTEMPT, "ack"), ack)
        with closing(engine._claims(read_only=True)) as con:
            assert engine._pending_delivery(con) is None

        assert subprocess.check_output(
            ["curl", "-fsS", "-X", "POST", "http://127.0.0.1:8080/synthetic-blue-write"]) == b"{}"
        unstarted = select(3, "c")
        with monkeypatch.context() as paused:
            paused.setattr(Server, "_spawn_stage", lambda *args: None)
            empty, _ = admit(unstarted)
        empty.recover_v13(lambda: False)
        assert empty.status()["journal"] == []
        assert relay_v13.linux.writer_record(root / FENCE_DIR)["attempt"] == rejected.expected["attempt"]

        following = select(4, "d")
        manager.permit(following)
        next_server = Server(LIGHTWEIGHT_STATE_PATH, local=True, release_data=following)
        snapshot = ds.load_state(manager.state)
        forged = ds.load_state(manager.state)
        forged["outcomes"][ATTEMPT]["public_receipt"] = "10000000-0000-4000-8000-000000000099"
        ds.save_state(manager.state, forged)
        with engine._fetch(next_server.expected, base) as fetched:
            with pytest.raises(ValueError, match="empty rejection receipt changed"):
                next_server.admit_local(fetched, authorize=lambda: pytest.fail("forged original receipt reached authority"))
        ds.save_state(manager.state, snapshot)
        blue = manager.units / UNITS["blue"][0]
        pinned_recipe = blue.read_bytes()
        blue.write_bytes(pinned_recipe + b"# unauthorized blue drift\n")
        try:
            with engine._fetch(next_server.expected, base) as fetched:
                with pytest.raises(ValueError, match="unit recipe changed"):
                    next_server.admit_local(fetched, authorize=lambda: pytest.fail("blue recipe drift reached authority"))
        finally:
            blue.write_bytes(pinned_recipe)
        with closing(sqlite3.connect(master)) as db, db:
            db.execute("DELETE FROM item_routing_stockout_events")
        with engine._fetch(next_server.expected, base) as fetched:
            with pytest.raises(ValueError, match="hold projection and audit disagree"):
                next_server.admit_local(fetched, authorize=lambda: pytest.fail("unreadable hold reached authority"))
        assert ds.load_state(manager.state) == snapshot
        with closing(sqlite3.connect(master)) as db, db:
            db.execute("INSERT INTO item_routing_stockout_events VALUES (7, 'pause', 7, 1, 2, 'fixture')")

        (root / "fail-observation").touch()
        failed, _ = admit(following)
        wait_for(lambda: ((ds.load_state(manager.state)["worker_relay"].get("journal") or [{}])[-1]
                          .get("stage") == "observe"), context=manager.diagnostics)
        subprocess.run(["curl", "-fsS", "-X", "POST", "http://127.0.0.1:8080/synthetic-write"], check=True)
        wait_for(lambda: (root / "interrupted").exists(), context=manager.diagnostics)
        assert os.WTERMSIG(reap()) == signal.SIGKILL
        failed.recover_v13(lambda: pytest.fail("rollback cannot restart the candidate"))
        rolled_back = link_result(failed, success=False, comment_id=18)
        assert rolled_back["phase"] == "rolled_back" and rolled_back["rollback_runtime"]["route"] == "blue"
        assert rolled_back["v13"]["installed_resume_color"] == "blue"
        assert failed.runtime("blue")["sha"] == base
        (root / "fail-observation").unlink()

        final, _ = admit(select(5, "e"))
        assert reap() == 0, manager.diagnostics()
        assert final.status()["phase"] == "verified"
        assert link_result(final, success=True, comment_id=19)["phase"] == "settled"
        state = ds.load_state(manager.state)
        assert state["publications"][PREVIOUS] == installed["publications"][PREVIOUS]
        assert state["worker_relay_history"][ATTEMPT] == row
        assert engine._read_delivery_file(engine._driver_record(ATTEMPT, "ack")) == ack
        assert sha(LIGHTWEIGHT_STATE_PATH) == first["profile_sha256"] and inode(master) == physical
        assert routing.read_text() == "enabled\n" and inode(routing) == routing_pin
        with closing(sqlite3.connect(master)) as db:
            assert db.execute("SELECT * FROM item_routing_stockout_state").fetchall() == [(7, 1, 2)]
            assert db.execute("SELECT * FROM item_routing_stockout_events").fetchall() == [(7, "pause", 7, 1, 2, "fixture")]
            assert db.execute("SELECT note FROM business_rows ORDER BY rowid").fetchall() == [
                ("before",), ("committed while blue",), ("committed while green",)]
