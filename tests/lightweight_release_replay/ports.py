"""The only Git/runtime/approval adapters used by every history replay case."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from contextlib import closing
from pathlib import Path

FIXTURE_DIR = Path(__file__).resolve().parent
LOCAL_GIT = "https://127.0.0.1/offline-object-fixture"
MCP_BEARER = "offline-replay-placeholder"


def read(path):
    return json.loads(path.read_text())


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")


def git_port():
    from scripts.prod_agent import relay_git

    make_store = relay_git.make_store

    def bounded_store(path, seed=None):
        repo = make_store(path, seed)
        if seed and (seed / "shallow").is_file():
            # Alternates do not carry the donor's shallow boundaries.
            shutil.copyfile(seed / "shallow", repo / "shallow")
        return repo

    def fetch(repo, target, *, url, fixture_root, ca, proxy=None):
        if url != LOCAL_GIT or fixture_root is None or not repo.is_relative_to(fixture_root):
            raise ValueError("release replay allows only the local object adapter")
        if proxy is not None or not Path(ca).is_relative_to(fixture_root):
            raise ValueError("release replay cannot use external Git transport")
        relay_git.check_objects(repo, target)
        for label in ("base", "head"):
            relay_git.git(repo, "update-ref", f"refs/relay/{label}", target[label])
        return True

    relay_git.make_store = bounded_store
    relay_git.fetch = fetch


def approval(case):
    query = json.load(sys.stdin)
    approvals = read(case / "approvals.json")
    active = approvals.get(query["attempt"]) == [query["ticket"], query["approval"], query["permit_sha256"]]
    print(json.dumps({**query, "active": active, "paused": False, "checked_at": int(time.time())}))


def stage(case, operation):
    expected = json.load(sys.stdin)
    route = case / "route.json"
    live = read(route)
    health = read(case.parent / "health.json")
    with (case / "stage-calls.jsonl").open("a") as stream:
        stream.write(json.dumps({"operation": operation, "route": live}) + "\n")

    def checked(label):
        sha = expected["head"] if label == "head" else expected["runtime_base"]
        return (health.get(label, {}).get("sha") == sha
                and all(health[label].get(port, {}).get("status_code") == 200 for port in ("web", "mcp")))

    if operation == "up":
        # Fixed admission must make the exact staged Git ref available before startup.
        head_ref = Path("direct.git/refs/relay/head")
        if not head_ref.is_file() or head_ref.read_text().strip() != expected["head"] or not checked("head"):
            raise SystemExit(21)
    elif operation in {"verify", "promote"}:
        if not checked("head"):
            raise SystemExit(22)
    elif operation == "switch":
        write(route, {"route": "green", "sha": expected["head"]})
    elif operation == "rollback":
        write(route, {"route": "blue", "sha": expected["runtime_base"]})
    elif operation == "green":
        # Return failure from the actual stage process after the switch completed.
        if read(case / "control.json")["fail_observation"] or not checked("head"):
            raise SystemExit(23)
    elif operation in {"previous", "standby", "blue"}:
        if not checked("base"):
            raise SystemExit(24)
    else:
        raise ValueError("unknown fixture operation " + operation)
    if operation in {"previous", "standby", "blue", "green"}:
        if operation == "standby":
            live = {"route": "blue", "sha": expected["runtime_base"]}
        identity = hashlib.sha256(json.dumps(live, sort_keys=True).encode()).hexdigest()
        print(json.dumps(dict(live, identity=identity)))


def database_readback(path):
    from permissions_manifest import ROLE_PACKAGES

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        version, = connection.execute("PRAGMA user_version").fetchone()
        rows = connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
        seeded = {code: [] for code, in connection.execute(
            "SELECT code FROM roles WHERE tenant_id=1 AND is_builtin=1 ORDER BY code"
        )}
        for role, permission in connection.execute(
            "SELECT r.code, p.permission_code FROM roles r JOIN role_permissions p ON p.role_id=r.id "
            "WHERE r.tenant_id=1 AND r.is_builtin=1 ORDER BY r.code, p.permission_code"
        ):
            seeded[role].append(permission)
    missing = {role: sorted(grants - set(seeded.get(role, []))) for role, grants in ROLE_PACKAGES.items()
               if role not in seeded or grants - set(seeded[role])}
    return {"user_version": version, "schema_sha256": hashlib.sha256(repr(rows).encode()).hexdigest(),
            "built_in_role_permissions": seeded, "declared_grants_missing_after_seed": missing}


def health_probe(checkout, database, report, sha):
    # Import only the actual checked-out candidate application.
    sys.path[:0] = [str(checkout), "/opt/app-deps", "/opt/fixture-deps"]
    from starlette.testclient import TestClient

    import app as web_module
    from app import app
    from mcp_server import main as mcp_module

    for module in (web_module, mcp_module):
        if not Path(module.__file__).resolve().is_relative_to(checkout):
            raise ValueError("health app import did not come from the candidate checkout")
    web = app.test_client().get("/health")
    with TestClient(mcp_module._build_app()) as client:
        mcp = client.get("/health", headers={"Authorization": "Bearer " + MCP_BEARER})
    write(report, {
        "sha": sha, "master_db": database_readback(database / "master.db"),
        "web": {"status_code": web.status_code, "body": web.get_json()},
        "mcp": {"status_code": mcp.status_code, "body": mcp.json()},
    })


def candidate_health(repo, directory, base, head):
    from scripts.prod_agent import relay_git

    results = {}
    baseline_db = directory / "base-db"
    for label, sha in (("base", base), ("head", head)):
        checkout = directory / (label + "-source")
        archive = directory / (label + ".tar")
        database = directory / (label + "-db")
        report = directory / (label + "-health.json")
        checkout.mkdir()
        try:
            relay_git.git(repo, "archive", "--format=tar", "--output=" + str(archive), sha)
            with tarfile.open(archive) as stream:
                stream.extractall(checkout, filter="data")
            if label == "head" and baseline_db.is_dir():
                shutil.copytree(baseline_db, database)
            audit = directory / (label + "-audit.jsonl")
            audit.touch(mode=0o600)
            env = {"PATH": os.defpath, "LANG": "C.UTF-8", "HOME": str(directory),
                   "DAILYCHECK_DB_DIR": str(database), "DAILYCHECK_MCP_TOKEN": MCP_BEARER,
                   "DAILYCHECK_ADMIN_AUDIT_LOG": str(audit)}
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(FIXTURE_DIR / "ports.py"),
                 "health", str(checkout), str(database), str(report), sha],
                env=env, cwd=checkout, capture_output=True, text=True, timeout=35,
            )
            results[label] = read(report) if proc.returncode == 0 else {
                "sha": sha, "exit": proc.returncode, "stderr": proc.stderr[-6000:],
            }
        except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
            results[label] = {"sha": sha, "error": str(exc)}
        finally:
            archive.unlink(missing_ok=True)
            shutil.rmtree(checkout)
    write(directory / "health.json", results)
    return results


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode == "health":
        checkout, database, report, sha = args
        health_probe(Path(checkout), Path(database), Path(report), sha)
    elif mode == "approval":
        approval(Path(args[0]))
    elif mode == "stage":
        stage(Path(args[0]), args[1])
    else:
        raise ValueError("unknown fixture entry")
