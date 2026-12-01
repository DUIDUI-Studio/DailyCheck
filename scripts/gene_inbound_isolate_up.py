#!/usr/bin/env python3
"""Stand up a same-commit isolated DailyCheck entry for Gene inbound acceptance.

Creates an isolated DAILYCHECK_DB_DIR, seeds synthetic purchase source + shipped
transfer, writes private credentials outside the public reply, and prints the
public URL / H / data-dir / private-delivery path (no secret values).
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORT = int(os.environ.get("GENE_INBOUND_ISOLATE_PORT", "5002"))
ISO_ROOT = Path(
    os.environ.get(
        "GENE_INBOUND_ISOLATE_ROOT",
        str(ROOT / ".orca-tmp" / "gene-inbound-isolate"),
    )
)
PRIVATE_DIR = Path(
    os.environ.get(
        "GENE_INBOUND_PRIVATE_DIR",
        str(
            Path.home()
            / "Library/Application Support/orca/chat-scratch"
            / "gene-inbound-isolate-private"
        ),
    )
)


def _git_head() -> str:
    return subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
    ).strip()


def _pw_hash(password: str) -> str:
    # Match app create-user hashing via werkzeug if available.
    try:
        from werkzeug.security import generate_password_hash
        return generate_password_hash(password)
    except Exception:
        return hashlib.sha256(password.encode()).hexdigest()


def _seed(db_dir: Path, *, admin_user: str, admin_pass: str,
          gene_user: str, gene_pass: str) -> dict:
    os.environ["DAILYCHECK_DB_DIR"] = str(db_dir)
    sys.path.insert(0, str(ROOT))
    from werkzeug.security import generate_password_hash as _gph

    import config as config_module
    import db as db_module
    from config import AGENT_TOKEN_PREFIX_LEN
    from db import init_master_db, init_warehouse_db

    master = db_dir / "master.db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True, exist_ok=True)
    dc_path = wh_dir / "dc_synth.db"
    store_path = wh_dir / "store_synth.db"

    config_module.MASTER_DB = master
    config_module.WAREHOUSE_DB_DIR = wh_dir
    db_module.MASTER_DB = master
    db_module.WAREHOUSE_DB_DIR = wh_dir

    init_master_db()
    init_warehouse_db(dc_path)
    init_warehouse_db(store_path)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    m = sqlite3.connect(str(master))
    m.row_factory = sqlite3.Row
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (?, ?, 1, 1, 1, ?)",
        (admin_user, _pw_hash(admin_pass), ts),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (?, ?, 0, 1, 1, ?)",
        (gene_user, _pw_hash(gene_pass), ts),
    )
    admin_id = m.execute(
        "SELECT id FROM users WHERE username=?", (admin_user,)
    ).fetchone()[0]
    gene_id = m.execute(
        "SELECT id FROM users WHERE username=?", (gene_user,)
    ).fetchone()[0]
    m.execute(
        "INSERT INTO warehouses (code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES ('dc_synth', '合成履约仓', ?, 'distribution_center', 1, ?)",
        (str(dc_path), ts),
    )
    m.execute(
        "INSERT INTO warehouses (code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES ('store_synth', '合成门店仓', ?, 'storefront', 1, ?)",
        (str(store_path), ts),
    )
    dc_id = m.execute("SELECT id FROM warehouses WHERE code='dc_synth'").fetchone()[0]
    store_id = m.execute(
        "SELECT id FROM warehouses WHERE code='store_synth'"
    ).fetchone()[0]
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'gene_ops')",
        (gene_id, dc_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'gene_ops')",
        (gene_id, store_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'admin')",
        (admin_id, dc_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'admin')",
        (admin_id, store_id),
    )
    m.execute(
        "INSERT INTO canonical_categories (code, name, description, created_at, updated_at) "
        "VALUES ('PACKAGING', '包材', '', ?, ?)",
        (ts, ts),
    )
    m.execute(
        """INSERT INTO canonical_items
           (id, canonical_sku, name, category_code, unit, gram_per_unit, aux_unit, aux_rate,
            status, created_from, created_at, updated_at)
           VALUES (501, 'IC-SYN-501', '合成包材', 'PACKAGING', '件', 0, NULL, 0,
                   'active', 'rd_manual', ?, ?)""",
        (ts, ts),
    )

    for path, sku, qty in ((dc_path, "DC-SYN-A", 50.0), (store_path, "ST-SYN-A", 0.0)):
        wh = sqlite3.connect(str(path))
        cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
        wh.execute(
            "INSERT INTO items (sku, name, category_id, quantity, unit, canonical_id, "
            "is_orderable, updated_at) VALUES (?, '合成包材', ?, ?, '件', 501, 1, ?)",
            (sku, cat, qty, ts),
        )
        wh.commit()
        wh.close()

    dc_item = sqlite3.connect(str(dc_path)).execute(
        "SELECT id FROM items WHERE sku='DC-SYN-A'"
    ).fetchone()[0]
    store_item = sqlite3.connect(str(store_path)).execute(
        "SELECT id FROM items WHERE sku='ST-SYN-A'"
    ).fetchone()[0]

    # 正式路径：不预置 inbound_source_lines。仅提供模拟外部 WMS 夹具，
    # 由平台管理员在 /admin/inbound-sources 核实后登记 external_mirror。
    fixture_path = db_dir.parent / "wms_inbound_fixture.json"
    fixture_path.write_text(
        json.dumps([
            {
                "doc_no": "WMS-IN-ISO-1",
                "line_no": "01",
                "goods_code": "DC-SYN-A",
                "qty": 20,
                "unit": "件",
                "warehouse_code": "dc_synth",
                "source_ref": "synth:WMS-IN-ISO-1:01",
            }
        ], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    m.execute(
        """INSERT INTO store_orders
           (id, order_no, store_warehouse_code, dc_warehouse_code, flow_type, status,
            requested_by, created_at, updated_at)
           VALUES (9001, 'TR-ISO-1', 'store_synth', 'dc_synth', 'dc_transfer', 'shipped',
                   ?, ?, ?)""",
        (gene_id, ts, ts),
    )
    m.execute(
        """INSERT INTO store_order_items
           (id, order_id, canonical_id, quantity, unit, source_warehouse_code,
            dc_item_id, shipped_quantity, fulfilled_quantity, status, created_at)
           VALUES (90011, 9001, 501, 4.0, '件', 'dc_synth', ?, 4.0, 0, 'shipped', ?)""",
        (dc_item, ts),
    )
    m.commit()

    # classic agent token for Gene MCP writes
    raw_token = "dc_iso_" + secrets.token_urlsafe(24)
    token_hash = _gph(raw_token, method="pbkdf2:sha256")
    m.execute(
        """INSERT INTO agent_tokens
           (name, token_hash, token_prefix, created_by, created_at,
            allowed_read_paths_json, allowed_write_paths_json,
            allowed_warehouse_codes_json, bound_actor_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "gene-inbound-isolate",
            token_hash,
            raw_token[:AGENT_TOKEN_PREFIX_LEN],
            admin_id,
            ts,
            json.dumps([
                "/api/v1/store-orders", "/api/v1/store-orders/*",
                "/api/v1/restock", "/api/v1/restock/*",
            ]),
            json.dumps([
                "/api/v1/store-orders", "/api/v1/store-orders/*",
                "/api/v1/restock/receive", "/api/v1/restock/receive/*",
            ]),
            json.dumps(["dc_synth", "store_synth"]),
            gene_id,
        ),
    )
    m.commit()
    m.close()
    return {
        "admin_user": admin_user,
        "admin_pass": admin_pass,
        "gene_user": gene_user,
        "gene_pass": gene_pass,
        "gene_user_id": gene_id,
        "mcp_token": raw_token,
        "dc_item_id": dc_item,
        "store_item_id": store_item,
        "purchase_doc": "WMS-IN-ISO-1",
        "purchase_line": "01",
        "transfer_order_id": 9001,
        "transfer_item_id": 90011,
        "wms_fixture": str(fixture_path),
        "admin_register_path": "/admin/inbound-sources",
    }


def main() -> int:
    head = _git_head()
    db_dir = ISO_ROOT / "db"
    if db_dir.exists():
        print(f"ERROR: isolate db already exists at {db_dir}; refuse overwrite", file=sys.stderr)
        return 2
    db_dir.mkdir(parents=True, exist_ok=False)
    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(PRIVATE_DIR, 0o700)

    admin_pass = secrets.token_urlsafe(12)
    gene_pass = secrets.token_urlsafe(12)
    secrets_blob = _seed(
        db_dir,
        admin_user="iso_admin",
        admin_pass=admin_pass,
        gene_user="iso_gene",
        gene_pass=gene_pass,
    )

    private_file = PRIVATE_DIR / f"secrets-{head[:12]}.json"
    private_file.write_text(
        json.dumps({"head": head, **secrets_blob}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(private_file, 0o600)

    meta = {
        "url": f"http://127.0.0.1:{DEFAULT_PORT}/",
        "head": head,
        "db_dir": str(db_dir),
        "private_delivery": str(private_file),
        "started_hint": (
            f"DAILYCHECK_DB_DIR={db_dir} DAILYCHECK_SECRET_KEY=iso-dev "
            f"flask --app app run --host 127.0.0.1 --port {DEFAULT_PORT}"
        ),
        "warehouses": ["dc_synth", "store_synth"],
        "purchase_doc": secrets_blob["purchase_doc"],
        "purchase_line": secrets_blob["purchase_line"],
        "transfer_order_id": secrets_blob["transfer_order_id"],
        "admin_register_path": secrets_blob["admin_register_path"],
        "wms_fixture": secrets_blob["wms_fixture"],
        "note": "credentials only in private_delivery; do not paste into chat/PR",
    }
    (ISO_ROOT / "public-meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(meta, ensure_ascii=False, indent=2))

    # launch flask if requested
    if os.environ.get("GENE_INBOUND_ISOLATE_LAUNCH", "1") == "1":
        env = os.environ.copy()
        env["DAILYCHECK_DB_DIR"] = str(db_dir)
        env["DAILYCHECK_SECRET_KEY"] = "iso-dev-key"
        env["DAILYCHECK_INBOUND_SOURCE_VERIFY"] = "synthetic"
        env["DAILYCHECK_INBOUND_SOURCE_FIXTURE"] = secrets_blob["wms_fixture"]
        env["FLASK_APP"] = "app"
        log = ISO_ROOT / "flask.log"
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "flask", "--app", "app",
                "run", "--host", "127.0.0.1", "--port", str(DEFAULT_PORT),
            ],
            cwd=str(ROOT),
            env=env,
            stdout=log.open("a"),
            stderr=subprocess.STDOUT,
        )
        (ISO_ROOT / "flask.pid").write_text(str(proc.pid))
        # brief readiness
        for _ in range(30):
            try:
                import urllib.request
                urllib.request.urlopen(f"http://127.0.0.1:{DEFAULT_PORT}/health", timeout=0.5)
                break
            except Exception:
                time.sleep(0.2)
        print(json.dumps({"pid": proc.pid, "log": str(log)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
