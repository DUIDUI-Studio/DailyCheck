#!/usr/bin/env python3
"""同版合成验收：gene_source → gene_source_po 试点改绑（无成本）G01–G04。

默认真实无头 Playwright；ACCEPT_MODE=flask_client 仅 CI stem。
不写生产。公开输出不含凭据。
"""
from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TS = "2026-12-10 20:30:00"


def _git_head() -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return os.environ.get("ACCEPT_HEAD", "unknown")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=1.0)
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.2)
    raise RuntimeError(f"server_not_ready:{url}:{last}")


def seed_synth_db(db_dir: Path) -> dict:
    """Seed: admin + gene(gene_source×2) + gene_po + staff; supplier on pilot only."""
    sys.path.insert(0, str(ROOT))
    os.environ["DAILYCHECK_DB_DIR"] = str(db_dir)
    os.environ.setdefault("DAILYCHECK_SECRET_KEY", "accept-nocost")
    os.environ["DAILYCHECK_INBOUND_SOURCE_VERIFY"] = "synthetic"
    audit = db_dir / "admin-audit.jsonl"
    os.environ["DAILYCHECK_ADMIN_AUDIT_LOG"] = str(audit)

    from werkzeug.security import generate_password_hash

    import config as config_module
    import db as db_module
    from db import init_master_db, init_warehouse_db
    from warehouse_paths import warehouse_registration_path

    master = db_dir / "master.db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True, exist_ok=True)
    pilot = wh_dir / "wh_005.db"
    ctrl = wh_dir / "wh_ctrl.db"
    config_module.MASTER_DB = master
    config_module.WAREHOUSE_DB_DIR = wh_dir
    config_module.DB_DIR = db_dir
    db_module.MASTER_DB = master
    db_module.WAREHOUSE_DB_DIR = wh_dir
    init_master_db()
    init_warehouse_db(pilot)
    init_warehouse_db(ctrl)

    admin_pass = os.environ.get("ACCEPT_ADMIN_PASS", "admin-accept-x")
    gene_pass = os.environ.get("ACCEPT_GENE_PASS", "gene-accept-x")
    staff_pass = os.environ.get("ACCEPT_STAFF_PASS", "staff-accept-x")
    m = sqlite3.connect(str(master))
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('admin_accept', ?, 1, 1, 1, ?)",
        (generate_password_hash(admin_pass), TS),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('gene_accept', ?, 0, 1, 1, ?)",
        (generate_password_hash(gene_pass), TS),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('gene_po_accept', ?, 0, 1, 1, ?)",
        (generate_password_hash(gene_pass), TS),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('staff_accept', ?, 0, 1, 1, ?)",
        (generate_password_hash(staff_pass), TS),
    )
    pilot_reg = warehouse_registration_path(
        pilot, base_dir=config_module.BASE_DIR, db_dir=db_dir,
    )
    ctrl_reg = warehouse_registration_path(
        ctrl, base_dir=config_module.BASE_DIR, db_dir=db_dir,
    )
    m.execute(
        "INSERT INTO warehouses (code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES ('wh_005', '蓝天大厦', ?, 'distribution_center', 1, ?)",
        (pilot_reg, TS),
    )
    m.execute(
        "INSERT INTO warehouses (code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES ('wh_ctrl', '对照仓', ?, 'distribution_center', 1, ?)",
        (ctrl_reg, TS),
    )
    admin_id = m.execute("SELECT id FROM users WHERE username='admin_accept'").fetchone()[0]
    gene_id = m.execute("SELECT id FROM users WHERE username='gene_accept'").fetchone()[0]
    gene_po_id = m.execute(
        "SELECT id FROM users WHERE username='gene_po_accept'"
    ).fetchone()[0]
    staff_id = m.execute("SELECT id FROM users WHERE username='staff_accept'").fetchone()[0]
    pilot_id = m.execute("SELECT id FROM warehouses WHERE code='wh_005'").fetchone()[0]
    ctrl_id = m.execute("SELECT id FROM warehouses WHERE code='wh_ctrl'").fetchone()[0]
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES "
        "(?, ?, 'admin'), (?, ?, 'gene_source'), (?, ?, 'gene_source'), "
        "(?, ?, 'gene_po'), (?, ?, 'staff')",
        (admin_id, pilot_id, gene_id, pilot_id, gene_id, ctrl_id,
         gene_po_id, pilot_id, staff_id, pilot_id),
    )
    m.execute(
        "INSERT INTO suppliers "
        "(tenant_id, warehouse_code, code, name, source_ref, is_active, created_by, created_at) "
        "VALUES (1, 'wh_005', 'SUP-A', '核准甲', 'decision:242', 1, ?, ?)",
        (admin_id, TS),
    )
    supplier_id = m.execute("SELECT id FROM suppliers").fetchone()[0]
    m.commit()
    m.close()

    for path in (pilot, ctrl):
        wh = sqlite3.connect(str(path))
        cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
        wh.execute(
            "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
            "VALUES ('DC-A', '合成品', ?, 5, '件', ?)",
            (cat, TS),
        )
        wh.commit()
        wh.close()

    fixture = db_dir / "wms_fixture.json"
    fixture.write_text(json.dumps([{
        "doc_no": "WMS-NC-1", "line_no": "01", "goods_code": "DC-A",
        "qty": 6, "unit": "件", "warehouse_code": "wh_005",
        "source_ref": "synth:WMS-NC-1:01",
    }]), encoding="utf-8")
    os.environ["DAILYCHECK_INBOUND_SOURCE_FIXTURE"] = str(fixture)
    audit.write_text("", encoding="utf-8")
    os.chmod(audit, 0o600)

    return {
        "master": master,
        "pilot": pilot,
        "ctrl": ctrl,
        "pilot_id": pilot_id,
        "ctrl_id": ctrl_id,
        "admin_id": admin_id,
        "gene_id": gene_id,
        "gene_po_id": gene_po_id,
        "staff_id": staff_id,
        "item_id": 1,
        "supplier_id": supplier_id,
        "admin_user": "admin_accept",
        "admin_pass": admin_pass,
        "gene_user": "gene_accept",
        "gene_pass": gene_pass,
        "gene_po_user": "gene_po_accept",
        "staff_user": "staff_accept",
        "staff_pass": staff_pass,
        "fixture": str(fixture),
        "audit_log": audit,
    }


def _role(master: Path, user_id: int, warehouse_id: int) -> str | None:
    row = sqlite3.connect(str(master)).execute(
        "SELECT role FROM warehouse_users WHERE user_id=? AND warehouse_id=?",
        (user_id, warehouse_id),
    ).fetchone()
    return None if row is None else row[0]


def _run_flask_client(db_dir: Path) -> dict:
    seed = seed_synth_db(db_dir)
    from app import create_app
    import blueprints.audit_pure as audit_pure

    # ADMIN_AUDIT_LOG 在 import 时固化；验收库路径需显式回绑。
    audit_pure.ADMIN_AUDIT_LOG = seed["audit_log"]

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    def login(uid: int, wid: int):
        with client.session_transaction() as s:
            s["user_id"] = uid
            s["warehouse_id"] = wid

    # G01 bind + rollback audit
    login(seed["admin_id"], seed["pilot_id"])
    client.post("/users/%d/change-role" % seed["gene_id"], data={
        "warehouse_id": str(seed["pilot_id"]), "role": "gene_source_po",
    })
    assert _role(seed["master"], seed["gene_id"], seed["pilot_id"]) == "gene_source_po"
    assert _role(seed["master"], seed["gene_id"], seed["ctrl_id"]) == "gene_source"
    audit1 = seed["audit_log"].read_text(encoding="utf-8")
    assert "gene_source_po" in audit1 and "change-role" in audit1

    # G02/G03/G04 on pilot
    login(seed["gene_id"], seed["pilot_id"])
    assert client.get("/procurement/orders").status_code == 200
    form = client.get("/procurement/orders/new")
    assert b'name="unit_cost"' not in form.data
    created = client.post("/procurement/orders/new", data={
        "supplier_id": str(seed["supplier_id"]),
        "item_id": str(seed["item_id"]), "quantity": "2", "unit": "件",
        "factor": "1", "unit_cost": "9.9", "line_no": "01",
    }, follow_redirects=True)
    assert created.status_code == 200
    cost = sqlite3.connect(str(seed["master"])).execute(
        "SELECT unit_cost FROM purchase_order_lines ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert cost is None
    po_id = sqlite3.connect(str(seed["master"])).execute(
        "SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    client.post(f"/procurement/orders/{po_id}/submit", follow_redirects=True)

    login(seed["gene_id"], seed["ctrl_id"])
    assert client.get("/procurement/orders").status_code == 403

    login(seed["gene_po_id"], seed["pilot_id"])
    assert b'name="unit_cost"' in client.get("/procurement/orders/new").data

    login(seed["gene_id"], seed["pilot_id"])
    client.post("/procurement/sources/register", data={
        "source_kind": "external_mirror", "doc_no": "WMS-NC-1",
        "line_no": "01", "item_id": str(seed["item_id"]),
    }, follow_redirects=True)
    kinds = {
        r[0] for r in sqlite3.connect(str(seed["master"])).execute(
            "SELECT source_kind FROM inbound_source_lines"
        )
    }
    assert "external_mirror" in kinds
    qty_before = sqlite3.connect(str(seed["pilot"])).execute(
        "SELECT quantity FROM items WHERE id=?", (seed["item_id"],)
    ).fetchone()[0]
    client.post("/procurement/inbound", data={
        "doc_no": "WMS-NC-1", "line_no": "01", "item_id": str(seed["item_id"]),
        "quantity": "2", "factor": "1", "batch_code": "LOT-NC",
    }, follow_redirects=True)
    qty_after = sqlite3.connect(str(seed["pilot"])).execute(
        "SELECT quantity FROM items WHERE id=?", (seed["item_id"],)
    ).fetchone()[0]
    assert float(qty_after) == float(qty_before) + 2.0

    # rollback
    login(seed["admin_id"], seed["pilot_id"])
    client.post("/users/%d/change-role" % seed["gene_id"], data={
        "warehouse_id": str(seed["pilot_id"]), "role": "gene_source",
    })
    assert _role(seed["master"], seed["gene_id"], seed["pilot_id"]) == "gene_source"
    login(seed["gene_id"], seed["pilot_id"])
    assert client.get("/procurement/orders").status_code == 403
    assert client.get("/procurement/sources").status_code == 200

    return {
        "mode": "flask_test_client",
        "head": _git_head(),
        "po_id": po_id,
        "g01_bind_rollback": True,
        "g02_pilot_ok_ctrl_denied": True,
        "g03_no_cost": True,
        "g04_source_inbound": True,
        "note": "stem_only_not_formal_headless",
    }


def _login(page, base: str, username: str, password: str, warehouse_code: str) -> None:
    page.goto(f"{base}/login", wait_until="networkidle")
    page.fill('input[name="username"]', username)
    page.fill('input[name="password"]', password)
    page.click('button[type="submit"], input[type="submit"]')
    page.wait_for_load_state("networkidle")
    _switch_warehouse(page, base, warehouse_code)


def _switch_warehouse(page, base: str, warehouse_code: str) -> None:
    """登录后可能已恢复 last_warehouse；经正式 /select-warehouse 显式切换。"""
    page.goto(f"{base}/select-warehouse", wait_until="networkidle")
    label = "蓝天" if warehouse_code == "wh_005" else "对照"
    form = page.locator("form").filter(has_text=re.compile(label)).first
    if form.count():
        form.locator('button[type="submit"], input[type="submit"]').click()
    else:
        # 模板可能是链接/按钮带仓名
        page.locator("a,button").filter(has_text=re.compile(label)).first.click()
    page.wait_for_load_state("networkidle")


def run_playwright(base_url: str, seed: dict) -> dict:
    from playwright.sync_api import sync_playwright

    base = base_url.rstrip("/")
    observed: dict = {"checks": {}}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})

        # G01: admin 经 /users 抽屉正式 change-role 表单改绑试点仓
        _login(page, base, seed["admin_user"], seed["admin_pass"], "wh_005")
        page.goto(f"{base}/users", wait_until="networkidle")
        page.locator(f'tr.users-row[data-user-id="{seed["gene_id"]}"]').click()
        page.wait_for_selector(
            f'form[action="/users/{seed["gene_id"]}/change-role"] '
            f'input[name="warehouse_id"][value="{seed["pilot_id"]}"]',
            state="attached",
        )
        page.evaluate(
            """([uid, wid, role]) => {
              const input = document.querySelector(
                `form[action="/users/${uid}/change-role"] input[name="warehouse_id"][value="${wid}"]`
              );
              const form = input && input.closest('form');
              if (!form) throw new Error('change_role_form_missing');
              form.querySelector('select[name="role"]').value = role;
              if (form.requestSubmit) form.requestSubmit();
              else form.submit();
            }""",
            [seed["gene_id"], seed["pilot_id"], "gene_source_po"],
        )
        page.wait_for_function(
            """([uid, wid, role]) => {
              const row = document.querySelector(`tr.users-row[data-user-id="${uid}"]`);
              if (!row) return false;
              const tags = [...row.querySelectorAll('.users-roles [data-role]')];
              return tags.some(t => t.getAttribute('data-role') === role
                && t.getAttribute('data-warehouse-code') === 'wh_005');
            }""",
            arg=[seed["gene_id"], seed["pilot_id"], "gene_source_po"],
            timeout=15000,
        )
        assert _role(seed["master"], seed["gene_id"], seed["pilot_id"]) == "gene_source_po"
        assert _role(seed["master"], seed["gene_id"], seed["ctrl_id"]) == "gene_source"
        audit = seed["audit_log"].read_text(encoding="utf-8")
        assert "gene_source_po" in audit and "change-role" in audit
        observed["checks"]["g01_bind"] = True

        # G02/G03 pilot PO without cost
        _login(page, base, seed["gene_user"], seed["gene_pass"], "wh_005")
        resp = page.goto(f"{base}/procurement/orders/new", wait_until="networkidle")
        assert (resp.status if resp else 0) == 200
        assert page.locator('input[name="unit_cost"]').count() == 0
        assert "无 procurement.cost.view" in page.inner_text("body")
        page.select_option('select[name="supplier_id"]', str(seed["supplier_id"]))
        page.select_option('select[name="item_id"]', str(seed["item_id"]))
        page.fill('input[name="quantity"]', "2")
        page.fill('input[name="unit"]', "件")
        page.fill('input[name="factor"]', "1")
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        po_id = sqlite3.connect(str(seed["master"])).execute(
            "SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        cost = sqlite3.connect(str(seed["master"])).execute(
            "SELECT unit_cost FROM purchase_order_lines WHERE po_id=?", (po_id,)
        ).fetchone()[0]
        assert cost is None
        page.goto(f"{base}/procurement/orders/{po_id}", wait_until="networkidle")
        if page.locator('form[action*="/submit"]').count():
            page.locator('form[action*="/submit"] button[type="submit"]').click()
            page.wait_for_load_state("networkidle")
        observed["po_id"] = po_id
        observed["checks"]["g03_no_cost"] = True

        # ctrl denied
        _login(page, base, seed["gene_user"], seed["gene_pass"], "wh_ctrl")
        denied = page.goto(f"{base}/procurement/orders", wait_until="networkidle")
        assert (denied.status if denied else 0) == 403
        observed["checks"]["g02_ctrl_denied"] = True

        # cost role still sees field
        _login(page, base, seed["gene_po_user"], seed["gene_pass"], "wh_005")
        page.goto(f"{base}/procurement/orders/new", wait_until="networkidle")
        assert page.locator('input[name="unit_cost"]').count() == 1
        observed["checks"]["g03_cost_role"] = True

        # G04 source + inbound
        _login(page, base, seed["gene_user"], seed["gene_pass"], "wh_005")
        page.goto(f"{base}/procurement/sources", wait_until="networkidle")
        page.select_option('select[name="source_kind"]', "external_mirror")
        page.fill('input[name="doc_no"]', "WMS-NC-1")
        page.fill('input[name="line_no"]', "01")
        page.select_option('select[name="item_id"]', str(seed["item_id"]))
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        kinds = {
            r[0] for r in sqlite3.connect(str(seed["master"])).execute(
                "SELECT source_kind FROM inbound_source_lines"
            )
        }
        assert "external_mirror" in kinds, kinds
        qty_before = sqlite3.connect(str(seed["pilot"])).execute(
            "SELECT quantity FROM items WHERE id=?", (seed["item_id"],)
        ).fetchone()[0]
        page.goto(f"{base}/procurement/inbound", wait_until="networkidle")
        page.fill('input[name="doc_no"]', "WMS-NC-1")
        page.fill('input[name="line_no"]', "01")
        page.select_option('select[name="item_id"]', str(seed["item_id"]))
        page.fill('input[name="quantity"]', "2")
        page.fill('input[name="factor"]', "1")
        page.fill('input[name="batch_code"]', "LOT-NC")
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        qty_after = sqlite3.connect(str(seed["pilot"])).execute(
            "SELECT quantity FROM items WHERE id=?", (seed["item_id"],)
        ).fetchone()[0]
        assert float(qty_after) == float(qty_before) + 2.0, (qty_before, qty_after)
        observed["checks"]["g04_source_inbound"] = True
        observed["g04_qty"] = float(qty_after)

        # rollback（同一抽屉 change-role）
        _login(page, base, seed["admin_user"], seed["admin_pass"], "wh_005")
        page.goto(f"{base}/users", wait_until="networkidle")
        page.locator(f'tr.users-row[data-user-id="{seed["gene_id"]}"]').click()
        page.wait_for_selector(
            f'form[action="/users/{seed["gene_id"]}/change-role"] '
            f'input[name="warehouse_id"][value="{seed["pilot_id"]}"]',
            state="attached",
        )
        page.evaluate(
            """([uid, wid, role]) => {
              const input = document.querySelector(
                `form[action="/users/${uid}/change-role"] input[name="warehouse_id"][value="${wid}"]`
              );
              const form = input && input.closest('form');
              if (!form) throw new Error('change_role_form_missing');
              form.querySelector('select[name="role"]').value = role;
              if (form.requestSubmit) form.requestSubmit();
              else form.submit();
            }""",
            [seed["gene_id"], seed["pilot_id"], "gene_source"],
        )
        page.wait_for_function(
            """([uid, role]) => {
              const row = document.querySelector(`tr.users-row[data-user-id="${uid}"]`);
              if (!row) return false;
              const tags = [...row.querySelectorAll('.users-roles [data-role]')];
              return tags.some(t => t.getAttribute('data-role') === role
                && t.getAttribute('data-warehouse-code') === 'wh_005');
            }""",
            arg=[seed["gene_id"], "gene_source"],
            timeout=15000,
        )
        assert _role(seed["master"], seed["gene_id"], seed["pilot_id"]) == "gene_source"
        _login(page, base, seed["gene_user"], seed["gene_pass"], "wh_005")
        after = page.goto(f"{base}/procurement/orders", wait_until="networkidle")
        assert (after.status if after else 0) == 403
        sources = page.goto(f"{base}/procurement/sources", wait_until="networkidle")
        assert (sources.status if sources else 0) == 200
        observed["checks"]["g01_rollback"] = True

        browser.close()

    observed["mode"] = "playwright_chromium"
    observed["base_url"] = base
    observed["head"] = _git_head()
    return observed


def _spawn_local_flask(db_dir: Path, port: int, fixture: str) -> subprocess.Popen:
    env = os.environ.copy()
    env["DAILYCHECK_DB_DIR"] = str(db_dir)
    env["DAILYCHECK_SECRET_KEY"] = env.get("DAILYCHECK_SECRET_KEY", "accept-nocost")
    env["DAILYCHECK_INBOUND_SOURCE_VERIFY"] = "synthetic"
    env["DAILYCHECK_INBOUND_SOURCE_FIXTURE"] = fixture
    env["DAILYCHECK_ADMIN_AUDIT_LOG"] = str(db_dir / "admin-audit.jsonl")
    env["FLASK_APP"] = "app"
    env["PYTHONUNBUFFERED"] = "1"
    log = db_dir / "flask-accept.log"
    return subprocess.Popen(
        [
            sys.executable, "-m", "flask", "--app", "app",
            "run", "--host", "127.0.0.1", "--port", str(port), "--no-reload",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=log.open("w"),
        stderr=subprocess.STDOUT,
    )


def main() -> int:
    head = _git_head()
    mode = (os.environ.get("ACCEPT_MODE") or "playwright").strip().lower()
    base_url = (os.environ.get("ACCEPT_BASE_URL") or "").strip()

    if mode == "flask_client":
        with tempfile.TemporaryDirectory(prefix="gene-source-po-accept-") as tmp:
            result = _run_flask_client(Path(tmp) / "db")
        result["ok"] = True
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(f"ACCEPT_HEAD={head}", file=sys.stderr)
        return 0

    proc = None
    try:
        if base_url:
            # Docker / live: seed already on disk
            seed = {
                "master": Path(os.environ["ACCEPT_MASTER_DB"]),
                "pilot": Path(os.environ["ACCEPT_PILOT_DB"]),
                "pilot_id": int(os.environ["ACCEPT_PILOT_ID"]),
                "ctrl_id": int(os.environ["ACCEPT_CTRL_ID"]),
                "gene_id": int(os.environ["ACCEPT_GENE_ID"]),
                "item_id": int(os.environ["ACCEPT_ITEM_ID"]),
                "supplier_id": int(os.environ["ACCEPT_SUPPLIER_ID"]),
                "admin_user": os.environ["ACCEPT_ADMIN_USER"],
                "admin_pass": os.environ["ACCEPT_ADMIN_PASS"],
                "gene_user": os.environ["ACCEPT_GENE_USER"],
                "gene_pass": os.environ["ACCEPT_GENE_PASS"],
                "gene_po_user": os.environ.get("ACCEPT_GENE_PO_USER", "gene_po_accept"),
                "audit_log": Path(os.environ["ACCEPT_AUDIT_LOG"]),
            }
            result = run_playwright(base_url, seed)
        else:
            with tempfile.TemporaryDirectory(prefix="gene-source-po-accept-") as tmp:
                db_dir = Path(tmp) / "db"
                seed = seed_synth_db(db_dir)
                port = _free_port()
                proc = _spawn_local_flask(db_dir, port, seed["fixture"])
                url = f"http://127.0.0.1:{port}"
                _wait_http(f"{url}/login")
                result = run_playwright(url, seed)
                result["server"] = "ephemeral_flask"
        result["ok"] = True
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(f"ACCEPT_HEAD={head}", file=sys.stderr)
        return 0
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
