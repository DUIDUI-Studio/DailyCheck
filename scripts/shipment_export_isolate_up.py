#!/usr/bin/env python3
"""Stand up a same-commit isolated DailyCheck entry for Issue #87 shipment export.

Seeds two DCs with committed shipment batches, binds order_ops to one DC only,
writes private credentials outside the public reply, and prints the public URL /
H / data-dir / private-delivery path (no secret values).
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
DEFAULT_PORT = int(os.environ.get("SHIPMENT_EXPORT_ISOLATE_PORT", "5003"))
ISO_ROOT = Path(
    os.environ.get(
        "SHIPMENT_EXPORT_ISOLATE_ROOT",
        str(ROOT / ".orca-tmp" / "shipment-export-isolate"),
    )
)
PRIVATE_DIR = Path(
    os.environ.get(
        "SHIPMENT_EXPORT_PRIVATE_DIR",
        str(
            Path.home()
            / "Library/Application Support/orca/chat-scratch"
            / "shipment-export-isolate-private"
        ),
    )
)


def _git_head() -> str:
    return subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
    ).strip()


def _pw_hash(password: str) -> str:
    try:
        from werkzeug.security import generate_password_hash
        return generate_password_hash(password)
    except Exception:
        return hashlib.sha256(password.encode()).hexdigest()


def _seed(db_dir: Path, *, admin_user: str, admin_pass: str,
          ops_user: str, ops_pass: str, staff_user: str, staff_pass: str) -> dict:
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
    dc_a = wh_dir / "dc_a.db"
    dc_b = wh_dir / "dc_b.db"
    store = wh_dir / "store_synth.db"

    config_module.MASTER_DB = master
    config_module.WAREHOUSE_DB_DIR = wh_dir
    db_module.MASTER_DB = master
    db_module.WAREHOUSE_DB_DIR = wh_dir

    profile = db_dir / "shipment_export_profile.json"
    profile.write_text(json.dumps({
        "dc_a": {
            "stores": {
                "store_synth": {
                    "code": "STORE-ISO", "brand": "合成品牌",
                    "recipient": "合成收货人", "phone": "13800000000",
                    "address": "合成地址",
                },
            },
            "items": {
                "IC-ISO-101": {
                    "code": "EXT-101", "spec": "2 件/箱", "unit": "箱",
                    "base_unit": "件", "base_units_per_order_unit": "2",
                },
            },
        },
    }, ensure_ascii=False), encoding="utf-8")
    config_module.SHIPMENT_EXPORT_PROFILE_PATH = str(profile)

    init_master_db()
    for path in (dc_a, dc_b, store):
        init_warehouse_db(path)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    m = sqlite3.connect(str(master))
    m.row_factory = sqlite3.Row
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (?, ?, 1, 1, 1, ?)",
        (admin_user, _gph(admin_pass), ts),
    )
    admin_id = m.execute("SELECT id FROM users WHERE username=?", (admin_user,)).fetchone()[0]
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (?, ?, 0, 1, 1, ?)",
        (ops_user, _gph(ops_pass), ts),
    )
    ops_id = m.execute("SELECT id FROM users WHERE username=?", (ops_user,)).fetchone()[0]
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES (?, ?, 0, 1, 1, ?)",
        (staff_user, _gph(staff_pass), ts),
    )
    staff_id = m.execute("SELECT id FROM users WHERE username=?", (staff_user,)).fetchone()[0]

    for wid, code, name, path, wtype in (
        (1, "dc_a", "合成配送中心A", dc_a, "distribution_center"),
        (2, "dc_b", "合成配送中心B", dc_b, "distribution_center"),
        (3, "store_synth", "合成门店", store, "storefront"),
    ):
        m.execute(
            "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?)",
            (wid, code, name, str(path), wtype, ts),
        )
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, 1, 'order_ops')", (ops_id,))
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, 1, 'staff')", (staff_id,))
    m.execute("INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, 2, 'staff')", (staff_id,))
    m.execute(
        "INSERT INTO canonical_categories (code, name, description, created_at, updated_at) "
        "VALUES ('PACKAGING', '包材', '', ?, ?)",
        (ts, ts),
    )
    m.execute(
        """INSERT INTO canonical_items
           (id, canonical_sku, name, category_code, unit, gram_per_unit, aux_unit, aux_rate,
            status, created_from, created_at, updated_at)
           VALUES (201, 'IC-ISO-101', '合成包材', 'PACKAGING', '件', 0, NULL, 0, 'active', 'rd_manual', ?, ?)""",
        (ts, ts),
    )
    m.commit()

    for path, sku in ((dc_a, "DC-A"), (dc_b, "DC-B"), (store, "ST-A")):
        wh = sqlite3.connect(str(path))
        cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
        wh.execute(
            "INSERT INTO items (sku, name, category_id, quantity, unit, canonical_id, is_orderable, updated_at) "
            "VALUES (?, '合成包材', ?, 100, '件', 201, 1, ?)",
            (sku, cat, ts),
        )
        wh.commit()
        wh.close()

    # Two approved+shipped store orders, one per DC.
    batches = {}
    for oid, dc_code, order_no, delivery_no, item_id in (
        (9001, "dc_a", "SO-ISO-A", "DL-ISO-A", 90011),
        (9002, "dc_b", "SO-ISO-B", "DL-ISO-B", 90021),
    ):
        m.execute(
            """INSERT INTO store_orders
               (id, order_no, store_warehouse_code, dc_warehouse_code, flow_type, status,
                requested_by, approved_by, approved_at, created_at, updated_at)
               VALUES (?, ?, 'store_synth', ?, 'store_order', 'shipped', ?, ?, ?, ?, ?)""",
            (oid, order_no, dc_code, ops_id, staff_id, ts, ts, ts),
        )
        m.execute(
            """INSERT INTO store_order_items
               (id, order_id, canonical_id, quantity, unit, source_warehouse_code,
                dc_item_id, shipped_quantity, fulfilled_quantity, status, created_at)
               VALUES (?, ?, 201, 4.0, '件', ?, 1, 4.0, 0, 'shipped', ?)""",
            (item_id, oid, dc_code, ts),
        )
        m.execute(
            """INSERT INTO store_order_deliveries
               (id, order_id, delivery_no, warehouse_code, shipped_by, shipped_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (oid, oid, delivery_no, dc_code, staff_id, ts, ts),
        )
        m.execute(
            """INSERT INTO store_order_delivery_items
               (delivery_id, order_item_id, warehouse_code, item_id, quantity, op_no, created_at)
               VALUES (?, ?, ?, 1, 4.0, ?, ?)""",
            (oid, item_id, dc_code, f"iso-op-{oid}", ts),
        )
        batches[dc_code] = {"order_id": oid, "batch_id": oid, "delivery_no": delivery_no}
    m.commit()

    raw_token = "iso_" + secrets.token_urlsafe(24)
    token_hash = _gph(raw_token)
    m.execute(
        """INSERT INTO agent_tokens
           (name, token_hash, token_prefix, created_by, created_at,
            allowed_read_paths_json, allowed_write_paths_json,
            allowed_warehouse_codes_json, bound_actor_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "shipment-export-isolate",
            token_hash,
            raw_token[:AGENT_TOKEN_PREFIX_LEN],
            admin_id,
            ts,
            json.dumps(["/api/v1/store-orders", "/api/v1/store-orders/*"]),
            json.dumps(["/api/v1/store-orders", "/api/v1/store-orders/*"]),
            json.dumps(["dc_a", "store_synth"]),
            ops_id,
        ),
    )
    m.commit()
    m.close()

    return {
        "admin_user": admin_user,
        "admin_pass": admin_pass,
        "ops_user": ops_user,
        "ops_pass": ops_pass,
        "staff_user": staff_user,
        "staff_pass": staff_pass,
        "ops_user_id": ops_id,
        "mcp_token": raw_token,
        "profile_path": str(profile),
        "batches": batches,
        "web_paths": {
            "dc_a_detail": f"/store-ordering/orders/{batches['dc_a']['order_id']}",
            "dc_a_export": (
                f"/store-ordering/orders/{batches['dc_a']['order_id']}"
                f"/deliveries/{batches['dc_a']['batch_id']}/export.xlsx"
            ),
            "dc_b_export": (
                f"/store-ordering/orders/{batches['dc_b']['order_id']}"
                f"/deliveries/{batches['dc_b']['batch_id']}/export.xlsx"
            ),
        },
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

    secrets_blob = _seed(
        db_dir,
        admin_user="iso_admin",
        admin_pass=secrets.token_urlsafe(12),
        ops_user="iso_order_ops",
        ops_pass=secrets.token_urlsafe(12),
        staff_user="iso_staff",
        staff_pass=secrets.token_urlsafe(12),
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
            f"DAILYCHECK_DB_DIR={db_dir} "
            f"DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH={db_dir}/shipment_export_profile.json "
            f"DAILYCHECK_SECRET_KEY=iso-dev "
            f"flask --app app run --host 127.0.0.1 --port {DEFAULT_PORT}"
        ),
        "mcp_hint": (
            f"DAILYCHECK_DB_DIR={db_dir} "
            f"DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH={db_dir}/shipment_export_profile.json "
            f"python3 -m mcp_server --transport http --port 5103"
        ),
        "warehouses": ["dc_a", "dc_b", "store_synth"],
        "batches": secrets_blob["batches"],
        "web_paths": secrets_blob["web_paths"],
        "client_steps": [
            "login as iso_order_ops (creds in private_delivery), select dc_a",
            "open web_paths.dc_a_detail → 发货历史 → 下载订货单 Excel",
            "confirm filename/openable xlsx; cross-check dc_b_export is denied",
            "MCP store_order_shipment_export with same batch on dc_a using private token",
        ],
        "note": "credentials only in private_delivery; do not paste into chat/PR",
    }
    (ISO_ROOT / "public-meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(meta, ensure_ascii=False, indent=2))

    if os.environ.get("SHIPMENT_EXPORT_ISOLATE_LAUNCH", "1") == "1":
        env = os.environ.copy()
        env["DAILYCHECK_DB_DIR"] = str(db_dir)
        env["DAILYCHECK_SECRET_KEY"] = "iso-dev-key"
        env["DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH"] = str(
            db_dir / "shipment_export_profile.json"
        )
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
