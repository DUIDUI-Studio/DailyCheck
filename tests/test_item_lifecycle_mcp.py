"""Gene 品项生命周期合成矩阵（隔离环境，无生产副作用）。

覆盖：item_ops 包边界、bound_actor、来源映射后不可订、显式门店发布、
目录三入口一致、下架只改 is_orderable、越权字段/仓拒绝、审计归属。
"""
from __future__ import annotations

import sqlite3

import pytest

from blueprints import store_ordering_pure as sop
from db import init_master_db, init_warehouse_db
from mcp_server.infra.errors import ForbiddenError, ValidationError
from mcp_server.protocol.tools.item_lifecycle import (
    item_lifecycle_create_impl,
    item_lifecycle_delist_impl,
    item_lifecycle_publish_impl,
    item_lifecycle_set_orderable_impl,
    item_lifecycle_set_source_impl,
    item_lifecycle_update_impl,
)
from mcp_server.service.auth import AuthContext, set_current_auth
from permissions_manifest import BUILTIN_PACKAGE_SIZES, ROLE_PACKAGES

TS = "2026-12-01 08:00:00"
DC = "dc_test"
STORE = "store_test"
STORE2 = "store_other"
OTHER_DC = "other_dc"

READS = ["/api/v1/item-lifecycle", "/api/v1/item-lifecycle/*"]
WRITES = [
    "/api/v1/item-lifecycle",
    "/api/v1/item-lifecycle/*",
]


@pytest.fixture
def life_env(tmp_path, monkeypatch):
    import config as config_module
    import db as db_module
    import mcp_server.data.unit_of_work as uow

    master_path = tmp_path / "master.db"
    wh_dir = tmp_path / "warehouses"
    wh_dir.mkdir()
    paths = {
        DC: wh_dir / "dc_test.db",
        STORE: wh_dir / "store_test.db",
        STORE2: wh_dir / "store_other.db",
        OTHER_DC: wh_dir / "other_dc.db",
    }

    monkeypatch.setattr(db_module, "MASTER_DB", master_path)
    monkeypatch.setattr(db_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "MASTER_DB", master_path)
    monkeypatch.setattr(config_module, "WAREHOUSE_DB_DIR", wh_dir)
    monkeypatch.setattr(config_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config_module, "DB_DIR", tmp_path / "db")
    monkeypatch.setattr(uow, "MASTER_DB", str(master_path))
    monkeypatch.setattr(sop, "multi_warehouse_enabled", lambda: True)
    (tmp_path / "db").mkdir(exist_ok=True)

    init_master_db()
    for path in paths.values():
        init_warehouse_db(path)

    m = sqlite3.connect(str(master_path))
    m.row_factory = sqlite3.Row
    for uid, name, admin in (
        (1, "admin", 1),
        (6, "gene_item", 0),
        (7, "outsider", 0),
    ):
        m.execute(
            "INSERT INTO users (id, username, password_hash, is_admin, is_active, tenant_id, created_at) "
            "VALUES (?, ?, 'x', ?, 1, 1, ?)",
            (uid, name, admin, TS),
        )
    for wid, code, name, wtype, path in (
        (1, DC, "DC", "distribution_center", paths[DC]),
        (2, STORE, "Store", "storefront", paths[STORE]),
        (3, STORE2, "Store2", "storefront", paths[STORE2]),
        (4, OTHER_DC, "OtherDC", "distribution_center", paths[OTHER_DC]),
    ):
        m.execute(
            "INSERT INTO warehouses (id, code, name, db_path, warehouse_type, tenant_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?)",
            (wid, code, name, str(path), wtype, TS),
        )
    for wh_id in (1, 2, 3):
        m.execute(
            "INSERT INTO warehouse_users (user_id, warehouse_id, role) VALUES (6, ?, 'item_ops')",
            (wh_id,),
        )
    m.execute(
        "INSERT INTO canonical_categories (code, name, description, created_at, updated_at) "
        "VALUES ('PACKAGING', '包材', '', ?, ?)",
        (TS, TS),
    )
    # Align warehouse category names with canonical category for fanout mapping.
    for path in paths.values():
        wh = sqlite3.connect(str(path))
        wh.execute(
            "UPDATE categories SET canonical_code='PACKAGING' WHERE name='包材'"
        )
        wh.commit()
        wh.close()
    m.commit()
    yield {"master": m, "paths": paths}
    m.close()
    set_current_auth(None)


def _ctx(warehouses, *, bound_actor_id=6, writes=None, reads=None, read_only=False):
    return AuthContext(
        token_id=42,
        allowed_read_paths=list(reads or READS),
        allowed_write_paths=list(writes or WRITES),
        allowed_warehouses=warehouses,
        read_only=read_only,
        bound_actor_id=bound_actor_id,
    )


def test_item_ops_package_excludes_stock_price_and_admin():
    perms = ROLE_PACKAGES["item_ops"]
    assert perms == frozenset({
        "item.lifecycle.create",
        "item.lifecycle.update",
        "item.lifecycle.publish",
        "item.lifecycle.orderable",
    })
    assert BUILTIN_PACKAGE_SIZES["item_ops"] == 4
    assert not (perms & {
        "stock.adjust", "item.price.edit", "item.create", "item.edit",
        "admin.canonical.manage", "order.create",
    })


def test_create_set_source_publish_catalog_and_delist(life_env):
    set_current_auth(_ctx([DC, STORE, STORE2]))
    created = item_lifecycle_create_impl({
        "actor_id": 6,
        "name": "合成蜜可诗杯",
        "unit": "件",
        "category_code": "PACKAGING",
    })
    cid = int(created["canonical"]["id"])

    # 未发布：目录对门店不可见
    items = sop.list_available_dc_items(
        life_env["master"], DC, store_warehouse_code=STORE,
    )
    assert cid not in {int(i["canonical_id"]) for i in items}

    sourced = item_lifecycle_set_source_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "source_warehouse_code": DC,
    })
    assert sourced["is_orderable"] is False
    dc = sqlite3.connect(str(life_env["paths"][DC]))
    row = dc.execute(
        "SELECT is_orderable, is_active FROM items WHERE canonical_id=?", (cid,),
    ).fetchone()
    dc.close()
    assert row[0] == 0
    assert row[1] == 1

    published = item_lifecycle_publish_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "store_warehouse_codes": [STORE],
    })
    assert published["is_orderable"] is True

    visible = sop.list_available_dc_items(
        life_env["master"], DC, store_warehouse_code=STORE,
    )
    assert cid in {int(i["canonical_id"]) for i in visible}
    hidden = sop.list_available_dc_items(
        life_env["master"], DC, store_warehouse_code=STORE2,
    )
    assert cid not in {int(i["canonical_id"]) for i in hidden}

    delisted = item_lifecycle_delist_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "store_warehouse_code": STORE,
    })
    assert delisted["is_orderable"] is False
    assert delisted["is_active"] == 1
    store = sqlite3.connect(str(life_env["paths"][STORE]))
    srow = store.execute(
        "SELECT is_orderable, is_active, quantity FROM items WHERE canonical_id=?",
        (cid,),
    ).fetchone()
    store.close()
    assert srow[0] == 0
    assert srow[1] == 1

    after = sop.list_available_dc_items(
        life_env["master"], DC, store_warehouse_code=STORE,
    )
    assert cid not in {int(i["canonical_id"]) for i in after}
    blocked = sop.list_store_blocked_cart_canonicals(
        life_env["master"], STORE, [cid],
    )
    assert len(blocked) == 1

    audits = life_env["master"].execute(
        "SELECT action FROM item_lifecycle_audit WHERE canonical_id=? ORDER BY id",
        (cid,),
    ).fetchall()
    assert [a[0] for a in audits] == [
        "item_lifecycle.create",
        "item_lifecycle.set_source",
        "item_lifecycle.publish",
        "item_lifecycle.delist",
    ]


def test_rejects_unbound_readonly_price_and_out_of_scope(life_env):
    set_current_auth(_ctx([DC, STORE], bound_actor_id=None))
    with pytest.raises(ForbiddenError):
        item_lifecycle_create_impl({
            "actor_id": 6, "name": "x", "unit": "件", "category_code": "PACKAGING",
        })

    set_current_auth(_ctx([DC, STORE], read_only=True))
    with pytest.raises(ForbiddenError):
        item_lifecycle_create_impl({
            "actor_id": 6, "name": "x", "unit": "件", "category_code": "PACKAGING",
        })

    set_current_auth(_ctx([DC, STORE]))
    created = item_lifecycle_create_impl({
        "actor_id": 6, "name": "拒价", "unit": "件", "category_code": "PACKAGING",
    })
    cid = int(created["canonical"]["id"])
    with pytest.raises(ForbiddenError):
        item_lifecycle_update_impl({
            "actor_id": 6, "canonical_id": cid, "selling_price": 9.9,
        })
    with pytest.raises(ForbiddenError):
        item_lifecycle_set_source_impl({
            "actor_id": 6, "canonical_id": cid, "source_warehouse_code": OTHER_DC,
        })


def test_publish_requires_non_empty_stores_and_source(life_env):
    set_current_auth(_ctx([DC, STORE]))
    created = item_lifecycle_create_impl({
        "actor_id": 6, "name": "待发布", "unit": "件", "category_code": "PACKAGING",
    })
    cid = int(created["canonical"]["id"])
    with pytest.raises(ValidationError):
        item_lifecycle_publish_impl({
            "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [],
        })
    with pytest.raises(ValidationError):
        item_lifecycle_publish_impl({
            "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [STORE],
        })


def test_set_orderable_on_source_after_publish(life_env):
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "可订切换", "unit": "件", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    item_lifecycle_publish_impl({
        "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [STORE],
    })
    item_lifecycle_set_orderable_impl({
        "actor_id": 6, "canonical_id": cid, "warehouse_code": DC, "is_orderable": False,
    })
    items = sop.list_available_dc_items(
        life_env["master"], DC, store_warehouse_code=STORE,
    )
    assert cid not in {int(i["canonical_id"]) for i in items}


def test_audit_receipt_fields_for_non_admin_actor(life_env):
    """脱敏审计回执字段：操作者/动作/品项/门店，不依赖扩权读接口。"""
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "审计样例", "unit": "件", "category_code": "PACKAGING",
        "aux_unit": "盒", "aux_rate": 12,
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    item_lifecycle_publish_impl({
        "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [STORE],
    })
    rows = life_env["master"].execute(
        """SELECT actor_id, username, action, canonical_id, warehouse_codes_json
           FROM item_lifecycle_audit WHERE canonical_id=? ORDER BY id""",
        (cid,),
    ).fetchall()
    assert rows
    assert all(int(r["actor_id"]) == 6 for r in rows)
    assert all(r["username"] for r in rows)
    assert {r["action"] for r in rows} >= {
        "item_lifecycle.create", "item_lifecycle.set_source", "item_lifecycle.publish",
    }
    assert all(int(r["canonical_id"]) == cid for r in rows)
    publish = [r for r in rows if r["action"] == "item_lifecycle.publish"][0]
    assert STORE in publish["warehouse_codes_json"]


def test_delist_keeps_stock_movements_traceable(life_env):
    """有入出库流水的合成品：下架后 is_active/流水仍可追溯。"""
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "可追溯下架", "unit": "件", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    item_lifecycle_publish_impl({
        "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [STORE],
    })
    store = sqlite3.connect(str(life_env["paths"][STORE]))
    item_id = store.execute(
        "SELECT id FROM items WHERE canonical_id=?", (cid,),
    ).fetchone()[0]
    store.execute(
        "UPDATE items SET quantity=? WHERE id=?", (20.0, item_id),
    )
    store.execute(
        "INSERT INTO stock_movements (item_id, action, delta, note, created_at) "
        "VALUES (?, '入库', 20, 'synth-in', ?)",
        (item_id, TS),
    )
    store.execute(
        "INSERT INTO stock_movements (item_id, action, delta, note, created_at) "
        "VALUES (?, '出库', -3, 'synth-out', ?)",
        (item_id, TS),
    )
    store.commit()
    before = store.execute(
        "SELECT action, delta, note FROM stock_movements WHERE item_id=? ORDER BY id",
        (item_id,),
    ).fetchall()
    store.close()
    assert len(before) == 2

    delisted = item_lifecycle_delist_impl({
        "actor_id": 6, "canonical_id": cid, "store_warehouse_code": STORE,
    })
    assert delisted["is_orderable"] is False
    assert delisted["is_active"] == 1

    store = sqlite3.connect(str(life_env["paths"][STORE]))
    row = store.execute(
        "SELECT is_orderable, is_active, quantity FROM items WHERE id=?", (item_id,),
    ).fetchone()
    after = store.execute(
        "SELECT action, delta, note FROM stock_movements WHERE item_id=? ORDER BY id",
        (item_id,),
    ).fetchall()
    store.close()
    assert row[0] == 0 and row[1] == 1 and float(row[2]) == 20.0
    assert after == before
