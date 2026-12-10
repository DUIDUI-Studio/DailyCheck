#!/usr/bin/env python3
"""同版合成验收：空供应商目录 → 管理员 UI 建档 → Gene 三步 + 越权/防重。

默认：真实无头 Playwright 对 live Web（本机 ephemeral Flask 或 ACCEPT_BASE_URL）。
ACCEPT_MODE=flask_client 仅供 CI stem 冒烟，不算正式无头回执。
不写生产、不碰真实订单。公开输出不含凭据。禁止虚构默认供应商。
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
    """Seed isolated DB: empty suppliers + admin + gene_procurement + gene_ops + staff."""
    sys.path.insert(0, str(ROOT))
    os.environ["DAILYCHECK_DB_DIR"] = str(db_dir)
    os.environ.setdefault("DAILYCHECK_SECRET_KEY", "accept-synth")
    os.environ["DAILYCHECK_INBOUND_SOURCE_VERIFY"] = "synthetic"

    from werkzeug.security import generate_password_hash

    import config as config_module
    import db as db_module
    from db import init_master_db, init_warehouse_db

    master = db_dir / "master.db"
    wh_dir = db_dir / "warehouses"
    wh_dir.mkdir(parents=True, exist_ok=True)
    dc = wh_dir / "dc_synth.db"
    config_module.MASTER_DB = master
    config_module.WAREHOUSE_DB_DIR = wh_dir
    config_module.DB_DIR = db_dir
    db_module.MASTER_DB = master
    db_module.WAREHOUSE_DB_DIR = wh_dir
    init_master_db()
    init_warehouse_db(dc)

    ts = "2026-12-09 12:00:00"
    gene_pass = os.environ.get("ACCEPT_GENE_PASS", "gene-accept-x")
    staff_pass = os.environ.get("ACCEPT_STAFF_PASS", "staff-accept-x")
    admin_pass = os.environ.get("ACCEPT_ADMIN_PASS", "admin-accept-x")
    m = sqlite3.connect(str(master))
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('admin_accept', ?, 1, 1, 1, ?)",
        (generate_password_hash(admin_pass), ts),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('gene_accept', ?, 0, 1, 1, ?)",
        (generate_password_hash(gene_pass), ts),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('gene_ops_only', ?, 0, 1, 1, ?)",
        (generate_password_hash(gene_pass), ts),
    )
    m.execute(
        "INSERT INTO users (username, password_hash, is_admin, is_active, tenant_id, created_at) "
        "VALUES ('staff_accept', ?, 0, 1, 1, ?)",
        (generate_password_hash(staff_pass), ts),
    )
    from warehouse_paths import warehouse_registration_path

    reg_path = warehouse_registration_path(
        dc, base_dir=config_module.BASE_DIR, db_dir=db_dir,
    )
    m.execute(
        "INSERT INTO warehouses (code, name, db_path, warehouse_type, tenant_id, created_at) "
        "VALUES ('dc_synth', '合成仓', ?, 'distribution_center', 1, ?)",
        (reg_path, ts),
    )
    admin_id = m.execute("SELECT id FROM users WHERE username='admin_accept'").fetchone()[0]
    gene_id = m.execute("SELECT id FROM users WHERE username='gene_accept'").fetchone()[0]
    gene_ops_id = m.execute("SELECT id FROM users WHERE username='gene_ops_only'").fetchone()[0]
    staff_id = m.execute("SELECT id FROM users WHERE username='staff_accept'").fetchone()[0]
    dc_id = m.execute("SELECT id FROM warehouses WHERE code='dc_synth'").fetchone()[0]
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'admin')",
        (admin_id, dc_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'gene_procurement')",
        (gene_id, dc_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'gene_ops')",
        (gene_ops_id, dc_id),
    )
    m.execute(
        "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, 'staff')",
        (staff_id, dc_id),
    )
    # 空目录：不预插供应商；验收必须经 /admin/suppliers 真实建档。
    empty = m.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0]
    assert empty == 0
    m.commit()
    m.close()

    wh = sqlite3.connect(str(dc))
    cat = wh.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    wh.execute(
        "INSERT INTO items (sku, name, category_id, quantity, unit, updated_at) "
        "VALUES ('DC-A', '合成品', ?, 1, '件', ?)",
        (cat, ts),
    )
    wh.commit()
    item_id = wh.execute("SELECT id FROM items").fetchone()[0]
    wh.close()

    fixture = db_dir / "wms_fixture.json"
    fixture.write_text(json.dumps([{
        "doc_no": "WMS-ACC-1", "line_no": "01", "goods_code": "DC-A",
        "qty": 6, "unit": "件", "warehouse_code": "dc_synth",
        "source_ref": "synth:WMS-ACC-1:01",
    }]), encoding="utf-8")
    os.environ["DAILYCHECK_INBOUND_SOURCE_FIXTURE"] = str(fixture)

    return {
        "master": master,
        "dc": dc,
        "dc_id": dc_id,
        "admin_id": admin_id,
        "gene_id": gene_id,
        "gene_ops_id": gene_ops_id,
        "staff_id": staff_id,
        "item_id": item_id,
        "supplier_id": None,
        "admin_user": "admin_accept",
        "admin_pass": admin_pass,
        "gene_user": "gene_accept",
        "gene_pass": gene_pass,
        "staff_user": "staff_accept",
        "staff_pass": staff_pass,
        "fixture": str(fixture),
    }


def _lookup_supplier(master: Path, code: str = "SUP-ACC") -> int:
    row = sqlite3.connect(str(master)).execute(
        "SELECT id FROM suppliers WHERE warehouse_code='dc_synth' AND code=?",
        (code,),
    ).fetchone()
    if row is None:
        raise RuntimeError("supplier_not_registered_via_admin_ui")
    return int(row[0])


def _run_flask_client(db_dir: Path) -> dict:
    """CI stem only — not a formal headless receipt."""
    seed = seed_synth_db(db_dir)
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    def login(uid: int):
        with client.session_transaction() as s:
            s["user_id"] = uid
            s["warehouse_id"] = seed["dc_id"]

    login(seed["staff_id"])
    assert client.get("/procurement/orders").status_code == 403
    assert client.get("/admin/suppliers").status_code == 403
    login(seed["gene_ops_id"])
    assert client.get("/procurement/orders").status_code == 403
    assert client.get("/procurement/inbound").status_code == 200

    # 空目录：Gene 建单页无可选供应商
    login(seed["gene_id"])
    empty_form = client.get("/procurement/orders/new")
    assert empty_form.status_code == 200
    assert "目录为空".encode() in empty_form.data

    # 管理员真实 UI 登记
    login(seed["admin_id"])
    admin_page = client.get("/admin/suppliers")
    assert admin_page.status_code == 200
    assert "暂无供应商".encode() in admin_page.data
    reg = client.post("/admin/suppliers/register", data={
        "warehouse_code": "dc_synth",
        "code": "SUP-ACC",
        "name": "验收核准供应商",
        "source_ref": "decision:242",
    }, follow_redirects=True)
    assert reg.status_code == 200
    supplier_id = _lookup_supplier(seed["master"])
    row = sqlite3.connect(str(seed["master"])).execute(
        "SELECT code, name, source_ref, is_active FROM suppliers WHERE id=?",
        (supplier_id,),
    ).fetchone()
    assert row == ("SUP-ACC", "验收核准供应商", "decision:242", 1)

    login(seed["gene_id"])
    land = client.get("/land")
    assert land.status_code == 200
    assert "/procurement/orders" in land.data.decode("utf-8")
    r = client.post("/procurement/orders/new", data={
        "supplier_id": str(supplier_id),
        "item_id": str(seed["item_id"]), "quantity": "4", "unit": "件",
        "factor": "1", "unit_cost": "1.2", "line_no": "01",
    }, follow_redirects=True)
    assert r.status_code == 200 and b"draft" in r.data
    po_id = sqlite3.connect(str(seed["master"])).execute(
        "SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    client.post(f"/procurement/orders/{po_id}/revise", data={
        "item_id": str(seed["item_id"]), "quantity": "5", "unit": "件",
        "factor": "1", "unit_cost": "1.2", "line_no": "01",
    }, follow_redirects=True)
    client.post(f"/procurement/orders/{po_id}/submit", follow_redirects=True)
    status = sqlite3.connect(str(seed["master"])).execute(
        "SELECT status FROM purchase_orders WHERE id=?", (po_id,)
    ).fetchone()[0]
    assert status == "submitted"

    client.post("/procurement/sources/register", data={
        "source_kind": "external_mirror", "doc_no": "WMS-ACC-1",
        "line_no": "01", "item_id": str(seed["item_id"]),
    }, follow_redirects=True)
    client.post("/procurement/sources/register", data={
        "source_kind": "paper_voucher", "doc_no": "PAPER-ACC-1",
        "line_no": "01", "item_id": str(seed["item_id"]), "expected_qty": "3",
    }, follow_redirects=True)
    kinds = {
        r[0] for r in sqlite3.connect(str(seed["master"])).execute(
            "SELECT source_kind FROM inbound_source_lines"
        )
    }
    assert kinds == {"external_mirror", "paper_voucher"}

    client.post("/procurement/inbound", data={
        "doc_no": "WMS-ACC-1", "line_no": "01", "item_id": str(seed["item_id"]),
        "quantity": "2", "factor": "1", "batch_code": "LOT-ACC",
    }, follow_redirects=True)
    qty1 = sqlite3.connect(str(seed["dc"])).execute(
        "SELECT quantity FROM items WHERE id=?", (seed["item_id"],)
    ).fetchone()[0]
    client.post("/procurement/inbound", data={
        "doc_no": "WMS-ACC-1", "line_no": "01", "item_id": str(seed["item_id"]),
        "quantity": "2", "factor": "1", "batch_code": "LOT-ACC",
    }, follow_redirects=True)
    qty2 = sqlite3.connect(str(seed["dc"])).execute(
        "SELECT quantity FROM items WHERE id=?", (seed["item_id"],)
    ).fetchone()[0]
    assert float(qty1) == float(qty2)
    moves = sqlite3.connect(str(seed["dc"])).execute(
        "SELECT COUNT(*) FROM stock_movements WHERE item_id=?", (seed["item_id"],)
    ).fetchone()[0]
    assert moves == 1

    return {
        "mode": "flask_test_client",
        "head": _git_head(),
        "po_id": po_id,
        "supplier_id": supplier_id,
        "empty_catalog_then_admin_ui": True,
        "item_qty": float(qty2),
        "movements": moves,
        "source_kinds": sorted(kinds),
        "note": "stem_only_not_formal_headless",
    }


def _login(page, base: str, username: str, password: str) -> None:
    page.goto(f"{base}/login", wait_until="networkidle")
    page.fill('input[name="username"]', username)
    page.fill('input[name="password"]', password)
    page.click('button[type="submit"], input[type="submit"]')
    page.wait_for_load_state("networkidle")
    if "/warehouses" in page.url or "选择仓库" in page.content():
        if page.locator('option[value="dc_synth"]').count():
            page.select_option("select", "dc_synth")
            page.click('button[type="submit"], input[type="submit"]')
        else:
            page.locator("a,button").filter(has_text=re.compile("合成")).first.click()
        page.wait_for_load_state("networkidle")


def run_playwright(base_url: str, *, admin_user: str, admin_pass: str,
                   gene_user: str, gene_pass: str,
                   staff_user: str, staff_pass: str,
                   item_id: int, master: Path, dc: Path) -> dict:
    from playwright.sync_api import sync_playwright

    base = base_url.rstrip("/")
    observed: dict = {"http_status": {}, "empty_catalog_then_admin_ui": True}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})

        # 越权 staff
        _login(page, base, staff_user, staff_pass)
        resp = page.goto(f"{base}/procurement/orders", wait_until="networkidle")
        status = resp.status if resp else page.evaluate("() => 0")
        observed["http_status"]["staff_po"] = status
        assert status == 403, f"staff_po_expected_403_got_{status}"
        resp_admin = page.goto(f"{base}/admin/suppliers", wait_until="networkidle")
        observed["http_status"]["staff_admin_suppliers"] = (
            resp_admin.status if resp_admin else None
        )
        assert (resp_admin.status if resp_admin else 0) == 403

        # 0) 空目录可见
        _login(page, base, gene_user, gene_pass)
        page.goto(f"{base}/procurement/orders/new", wait_until="networkidle")
        assert "目录为空" in page.inner_text("body")

        # 1) 管理员经真实 UI 建档
        _login(page, base, admin_user, admin_pass)
        page.goto(f"{base}/admin/suppliers", wait_until="networkidle")
        assert "暂无供应商" in page.inner_text("body") or "供应商登记" in page.inner_text("body")
        reg = page.locator('form[action*="/admin/suppliers/register"]')
        reg.locator('select[name="warehouse_code"]').select_option("dc_synth")
        reg.locator('input[name="code"]').fill("SUP-ACC")
        reg.locator('input[name="name"]').fill("验收核准供应商")
        reg.locator('input[name="source_ref"]').fill("decision:242")
        reg.locator('button[type="submit"]').click()
        page.wait_for_load_state("networkidle")
        body_admin = page.inner_text("body")
        assert "SUP-ACC" in body_admin
        assert "验收核准供应商" in body_admin
        assert "decision:242" in body_admin
        supplier_id = _lookup_supplier(master)
        row = sqlite3.connect(str(master)).execute(
            "SELECT code, name, source_ref, is_active FROM suppliers WHERE id=?",
            (supplier_id,),
        ).fetchone()
        assert row == ("SUP-ACC", "验收核准供应商", "decision:242", 1)
        observed["supplier_id"] = supplier_id
        observed["supplier_readback"] = {
            "code": row[0], "name": row[1], "source_ref": row[2], "is_active": row[3],
        }

        # Gene 全流程
        _login(page, base, gene_user, gene_pass)
        land = page.goto(f"{base}/land", wait_until="networkidle")
        observed["http_status"]["land"] = land.status if land else None
        body = page.inner_text("body")
        assert "供应商采购单" in body or "/procurement/orders" in page.content()

        page.goto(f"{base}/procurement/orders/new", wait_until="networkidle")
        page.select_option('select[name="supplier_id"]', str(supplier_id))
        page.select_option('select[name="item_id"]', str(item_id))
        page.fill('input[name="quantity"]', "4")
        page.fill('input[name="unit"]', "件")
        page.fill('input[name="factor"]', "1")
        if page.locator('input[name="unit_cost"]').count():
            page.fill('input[name="unit_cost"]', "1.2")
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        assert "draft" in page.inner_text("body").lower() or "PO-" in page.inner_text("body")
        po_id = sqlite3.connect(str(master)).execute(
            "SELECT id FROM purchase_orders ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        page.goto(f"{base}/procurement/orders/{po_id}", wait_until="networkidle")
        if page.locator('form[action*="/submit"]').count():
            page.locator('form[action*="/submit"] button[type="submit"]').click()
            page.wait_for_load_state("networkidle")
        status_po = sqlite3.connect(str(master)).execute(
            "SELECT status FROM purchase_orders WHERE id=?", (po_id,)
        ).fetchone()[0]
        assert status_po == "submitted", status_po
        observed["po_id"] = po_id

        page.goto(f"{base}/procurement/sources", wait_until="networkidle")
        page.select_option('select[name="source_kind"]', "external_mirror")
        page.fill('input[name="doc_no"]', "WMS-ACC-1")
        page.fill('input[name="line_no"]', "01")
        page.select_option('select[name="item_id"]', str(item_id))
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")

        page.select_option('select[name="source_kind"]', "paper_voucher")
        page.fill('input[name="doc_no"]', "PAPER-ACC-1")
        page.fill('input[name="line_no"]', "01")
        page.select_option('select[name="item_id"]', str(item_id))
        page.fill('input[name="expected_qty"]', "3")
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        kinds = {
            r[0] for r in sqlite3.connect(str(master)).execute(
                "SELECT source_kind FROM inbound_source_lines"
            )
        }
        assert kinds == {"external_mirror", "paper_voucher"}, kinds
        observed["source_kinds"] = sorted(kinds)

        page.goto(f"{base}/procurement/inbound", wait_until="networkidle")
        page.fill('input[name="doc_no"]', "WMS-ACC-1")
        page.fill('input[name="line_no"]', "01")
        page.select_option('select[name="item_id"]', str(item_id))
        page.fill('input[name="quantity"]', "2")
        page.fill('input[name="factor"]', "1")
        page.fill('input[name="batch_code"]', "LOT-ACC")
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        qty1 = sqlite3.connect(str(dc)).execute(
            "SELECT quantity FROM items WHERE id=?", (item_id,)
        ).fetchone()[0]
        page.fill('input[name="doc_no"]', "WMS-ACC-1")
        page.fill('input[name="line_no"]', "01")
        page.select_option('select[name="item_id"]', str(item_id))
        page.fill('input[name="quantity"]', "2")
        page.fill('input[name="factor"]', "1")
        page.fill('input[name="batch_code"]', "LOT-ACC")
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        assert "重复" in page.inner_text("body") or "原入库" in page.inner_text("body")
        qty2 = sqlite3.connect(str(dc)).execute(
            "SELECT quantity FROM items WHERE id=?", (item_id,)
        ).fetchone()[0]
        assert float(qty1) == float(qty2)
        moves = sqlite3.connect(str(dc)).execute(
            "SELECT COUNT(*) FROM stock_movements WHERE item_id=?", (item_id,)
        ).fetchone()[0]
        assert moves == 1
        observed["item_qty"] = float(qty2)
        observed["movements"] = moves

        browser.close()

    observed["mode"] = "playwright_chromium"
    observed["base_url"] = base
    observed["head"] = _git_head()
    return observed


def _spawn_local_flask(db_dir: Path, port: int, fixture: str) -> subprocess.Popen:
    env = os.environ.copy()
    env["DAILYCHECK_DB_DIR"] = str(db_dir)
    env["DAILYCHECK_SECRET_KEY"] = env.get("DAILYCHECK_SECRET_KEY", "accept-synth")
    env["DAILYCHECK_INBOUND_SOURCE_VERIFY"] = "synthetic"
    env["DAILYCHECK_INBOUND_SOURCE_FIXTURE"] = fixture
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
        with tempfile.TemporaryDirectory(prefix="gene-proc-accept-") as tmp:
            result = _run_flask_client(Path(tmp) / "db")
        result["ok"] = True
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(f"ACCEPT_HEAD={head}", file=sys.stderr)
        return 0

    proc = None
    try:
        if base_url:
            admin_user = os.environ["ACCEPT_ADMIN_USER"]
            admin_pass = os.environ["ACCEPT_ADMIN_PASS"]
            gene_user = os.environ["ACCEPT_GENE_USER"]
            gene_pass = os.environ["ACCEPT_GENE_PASS"]
            staff_user = os.environ["ACCEPT_STAFF_USER"]
            staff_pass = os.environ["ACCEPT_STAFF_PASS"]
            item_id = int(os.environ["ACCEPT_ITEM_ID"])
            master = Path(os.environ["ACCEPT_MASTER_DB"])
            dc = Path(os.environ["ACCEPT_DC_DB"])
            result = run_playwright(
                base_url,
                admin_user=admin_user,
                admin_pass=admin_pass,
                gene_user=gene_user,
                gene_pass=gene_pass,
                staff_user=staff_user,
                staff_pass=staff_pass,
                item_id=item_id,
                master=master,
                dc=dc,
            )
        else:
            with tempfile.TemporaryDirectory(prefix="gene-proc-accept-") as tmp:
                db_dir = Path(tmp) / "db"
                seed = seed_synth_db(db_dir)
                port = _free_port()
                proc = _spawn_local_flask(db_dir, port, seed["fixture"])
                url = f"http://127.0.0.1:{port}"
                _wait_http(f"{url}/login")
                result = run_playwright(
                    url,
                    admin_user=seed["admin_user"],
                    admin_pass=seed["admin_pass"],
                    gene_user=seed["gene_user"],
                    gene_pass=seed["gene_pass"],
                    staff_user=seed["staff_user"],
                    staff_pass=seed["staff_pass"],
                    item_id=seed["item_id"],
                    master=seed["master"],
                    dc=seed["dc"],
                )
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
