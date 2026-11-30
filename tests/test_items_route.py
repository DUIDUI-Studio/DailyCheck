"""物品路由测试:权限收紧 + gram_per_unit / unit_cost 校验。"""
import sqlite3
from datetime import datetime


def _seed_master_user(master_path, *, is_admin=True, role="manager", wh_db_path=None):
    """在临时 master.db 插入用户 + 仓库绑定。is_admin=True 时跳过 role 检查。

    wh_db_path 为 None 时用一个不会自动创建的占位路径,避免在项目根
    留下 unused.db 之类的测试产物。staff 测试走这个分支,在到达业务
    代码前就被 403 拦截。
    """
    if wh_db_path is None:
        # 用一个绝对路径下不存在的占位符,sqlite3.connect() 会在迁移
        # 路径检查之前不会触碰这个路径。test_staff 只需 403,不走业务
        # 代码,这样不会在 cwd 留下 'unused' 之类的临时文件。
        wh_db_path = "/dev/null/this_path_will_never_exist_for_staff_test.db"
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    m = sqlite3.connect(master_path)
    m.execute(
        "INSERT INTO users (id, username, password_hash, is_admin, created_at) "
        "VALUES (1, 'admin', 'x', ?, ?)", (1 if is_admin else 0, ts))
    if not is_admin:
        m.execute(
            "INSERT INTO warehouses (id, code, name, db_path, created_at) "
            "VALUES (1, 'wh_t', 'T', ?, ?)", (wh_db_path, ts))
        m.execute(
            "INSERT INTO warehouse_users (user_id, warehouse_id, role) "
            "VALUES (1, 1, ?)", (role,))
    m.commit()
    m.close()


def _patch_temp_dbs(monkeypatch, master_path, wh_dir):
    """Patch db + config DB paths so create_app/scheduler use the temp master."""
    import config as config_module
    import db as db_module

    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)


def test_staff_gets_403_on_items(tmp_path, monkeypatch):
    from db import init_master_db, init_warehouse_db
    master_path = tmp_path / "master.db"
    wh_path = tmp_path / "wh.db"
    _patch_temp_dbs(monkeypatch, master_path, tmp_path)
    init_master_db()
    init_warehouse_db(wh_path)
    _seed_master_user(master_path, is_admin=False, role="staff", wh_db_path=str(wh_path))

    from app import create_app
    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["warehouse_id"] = 1

    resp = client.get("/items")
    assert resp.status_code == 403


def test_manager_can_view_items(tmp_path, monkeypatch):
    """GET /items 现为平台级；仓库 manager 应 403（不放宽权限）。

    库存只读另有 /inventory（LOGIN）；本断言钉住品项管理页的平台级边界。
    """
    from db import init_master_db, init_warehouse_db
    master_path = tmp_path / "master.db"
    wh_path = tmp_path / "wh.db"
    _patch_temp_dbs(monkeypatch, master_path, tmp_path)
    init_master_db()
    init_warehouse_db(wh_path)
    _seed_master_user(master_path, is_admin=False, role="manager", wh_db_path=str(wh_path))

    from app import create_app
    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["warehouse_id"] = 1

    resp = client.get("/items")
    assert resp.status_code == 403


def test_negative_gram_per_unit_rejected(tmp_path, monkeypatch):
    """负辅单位换算率经现行编辑入口拒绝，不写入 gram_per_unit。

    POST /items 建品已退役；gram_per_unit 由 aux_unit='克' + aux_rate 推导，
    负值校验落在 aux_rate < 0。
    """
    from db import init_master_db, init_warehouse_db
    master_path = tmp_path / "master.db"
    wh_path = tmp_path / "wh.db"
    _patch_temp_dbs(monkeypatch, master_path, tmp_path)
    init_master_db()
    init_warehouse_db(wh_path)
    # _seed_master_user(is_admin=True) 不写 warehouses；编辑路由仍需绑定仓。
    _seed_master_user(master_path, is_admin=True, role="admin", wh_db_path=str(wh_path))
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    m = sqlite3.connect(master_path)
    m.execute(
        "INSERT INTO warehouses (id, code, name, db_path, created_at) "
        "VALUES (1, 'wh_t', 'T', ?, ?)", (str(wh_path), ts))
    m.commit()
    m.close()

    from app import create_app
    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["warehouse_id"] = 1

    conn = sqlite3.connect(wh_path)
    conn.row_factory = sqlite3.Row
    cat_id = conn.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
    cur = conn.execute(
        "INSERT INTO items (sku, name, category_id, quantity, safety_stock, unit_cost, unit, "
        "gram_per_unit, updated_at) VALUES (?, ?, ?, 0, 0, 0, '件', 0, ?)",
        ("T-test", "test", cat_id, ts),
    )
    item_id = cur.lastrowid
    conn.commit()
    conn.close()

    resp = client.post(f"/items/{item_id}/edit", data={
        "name": "test",
        "category_id": str(cat_id),
        "safety_stock": "0",
        "unit_cost": "0",
        "unit": "件",
        "aux_unit": "克",
        "aux_rate": "-5",
    }, follow_redirects=False)
    assert resp.status_code in (302, 303)

    conn = sqlite3.connect(wh_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT aux_unit, aux_rate, gram_per_unit FROM items WHERE id=?",
        (item_id,),
    ).fetchone()
    conn.close()
    assert row["aux_unit"] is None or row["aux_unit"] == ""
    assert float(row["aux_rate"] or 0) == 0
    assert float(row["gram_per_unit"] or 0) == 0
