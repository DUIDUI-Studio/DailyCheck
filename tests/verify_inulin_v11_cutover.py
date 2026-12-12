"""Run inside a disposable root container with both exact source trees mounted read-only."""
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time


SEED = """
from pathlib import Path
from pytest import MonkeyPatch
from migrations import MIGRATIONS
from migrations_runner import migrate_up
from tests.multi_warehouse_env import build
import os
from contextlib import closing
import sqlite3

root = Path(os.environ["DAILYCHECK_DB_DIR"])
with MonkeyPatch.context() as patch:
    env = build(root, patch)
    path = env["master_path"]
    assert migrate_up(path, MIGRATIONS, root / "backups")[-1] == 10
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO agent_tokens (id,name,token_hash,created_by,created_at) VALUES (87,'fixture','fixture-only',2,'fixture')")
        conn.execute('''INSERT INTO item_routing_stockout_events
          (id,tenant_id,canonical_id,warehouse_code,token_id,actor_id,idempotency_key,operation,
           pause_id,before_version,decided_at,evidence_kind,evidence_ref,evidence_at,evidence_qty,evidence_unit,request_json)
          VALUES ('fixture-pause',1,201,'dc_alpha',87,2,'fixture-key','pause',NULL,'before',
                  'fixture','inventory','fixture','fixture','0','件','{}')''')
        conn.execute('''INSERT INTO item_routing_stockout_state(tenant_id,canonical_id,version,pause_id)
          VALUES(1,201,'fixture-version','fixture-pause') ON CONFLICT(tenant_id,canonical_id)
          DO UPDATE SET version=excluded.version,pause_id=excluded.pause_id''')
        assert not conn.execute("SELECT name FROM sqlite_schema WHERE name='store_order_fulfillment_corrections'").fetchall()
"""

MIGRATE = """
from config import MASTER_DB
from migrations import MIGRATIONS
from migrations_runner import migrate_up
assert migrate_up(MASTER_DB, MIGRATIONS, MASTER_DB.parent / "backups") == [11]
"""

WEB = """
from app import app
from werkzeug.serving import make_server
import sys
make_server("127.0.0.1", 0, app, fd=int(sys.argv[1])).serve_forever()
"""

OBSERVE = """
import json, sqlite3, sys
from contextlib import closing
from config import MASTER_DB
from routing_mode import routing_modes
from scripts.check_routing_web_rollback import active_holds
with closing(sqlite3.connect(MASTER_DB)) as conn:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
print(json.dumps({"schema": version, "routes": routing_modes(MASTER_DB, schema_version=version),
                  "active_holds": active_holds(MASTER_DB)}, sort_keys=True))
"""


def run(tree, env, code):
    return subprocess.check_output([sys.executable, "-B", "-c", code], cwd=tree, env=env, text=True)


@contextmanager
def web(tree, env):
    with closing(socket.socket()) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
        reservation.listen()
        fd = reservation.fileno()
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", WEB, str(fd)], cwd=tree, env=env, pass_fds=(fd,),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    try:
        for _ in range(150):
            assert process.poll() is None
            try:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                with closing(connection):
                    connection.request("GET", "/health")
                    if connection.getresponse().status == 200:
                        break
            except OSError:
                time.sleep(.03)
        else:
            raise RuntimeError("synthetic Web did not start")
        yield str(port)
    finally:
        process.terminate()
        process.wait(timeout=10)


def observe(tree, env, port, label, version, enabled):
    receipt = json.loads(run(tree, {**env, "DAILYCHECK_ROUTING_WEB_PORT": port}, OBSERVE).splitlines()[-1])
    assert receipt["schema"] == version and receipt["active_holds"] == 1, receipt
    assert receipt["routes"] == {
        "mcp_multi_warehouse": True, "web_multi_warehouse": True, "writes_enabled": enabled,
    }, receipt
    print(f"{label}: {json.dumps(receipt, sort_keys=True)}", flush=True)


def main(compatibility, feature):
    # Refuse to touch a real host fence or reuse an existing container installation.
    assert Path("/.dockerenv").is_file() and os.geteuid() == 0
    fence = Path("/etc/dailycheck-application/routing-writes.lock")
    fence.parent.mkdir(mode=0o755)
    with fence.open("x") as file:
        file.write("enabled\n")
    fence.chmod(0o644)
    with tempfile.TemporaryDirectory(prefix="inulin-cutover-") as database:
        env = {
            "PATH": os.defpath,
            "DAILYCHECK_ENV": "production",
            "DAILYCHECK_DB_DIR": database,
            "DAILYCHECK_SECRET_KEY": secrets.token_urlsafe(48),
            "DAILYCHECK_ROUTING_PROBE_SECRET": secrets.token_urlsafe(48),
            "DAILYCHECK_MULTI_WAREHOUSE": "1",
        }
        run(compatibility, env, SEED)
        master = Path(database) / "master.db"
        identity = master.stat().st_ino
        with web(compatibility, env) as old_port:
            observe(compatibility, env, old_port, "compatibility Web and reader before migration", 10, True)
            run(feature, env, MIGRATE)
            assert master.stat().st_ino == identity
            observe(compatibility, env, old_port, "compatibility Web and reader during migration overlap", 11, True)
            with web(feature, env) as new_port:
                observe(feature, env, old_port, "feature reader with compatibility Web", 11, True)
                observe(compatibility, env, new_port, "compatibility reader with feature Web", 11, True)
                observe(feature, env, new_port, "feature Web and reader after switch", 11, True)
                fence.write_text("disabled\n")
                try:
                    observe(feature, env, new_port, "intentional switch fence remains effective", 11, False)
                finally:
                    fence.write_text("enabled\n")
            observe(compatibility, env, old_port, "compatibility Web and reader after feature stopped", 11, True)
        with web(compatibility, env) as rollback_port:
            observe(compatibility, env, rollback_port, "fresh compatibility restart on persisted v11", 11, True)


if __name__ == "__main__":
    main(*(Path(p).resolve(strict=True) for p in sys.argv[1:]))
