"""Gene 品项生命周期合成矩阵（隔离环境，无生产副作用）。

覆盖：item_ops 包边界、bound_actor、来源映射后不可订、显式门店发布、
目录三入口一致、下架只改 is_orderable、越权字段/仓拒绝、审计归属；
Issue #75：已绑定分类同步、受限定价、无部分写入与越权拒绝。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from itertools import count

import pytest

import access_packages as access
from blueprints import store_ordering_pure as sop
from blueprints.canonical_pure import create_canonical_item
from db import init_master_db, init_warehouse_db
from mcp_server.infra.errors import ForbiddenError, NotFoundError, ValidationError
from mcp_server.protocol.tools.item_lifecycle import (
    item_lifecycle_create_impl,
    item_lifecycle_delist_impl,
    item_lifecycle_detail_impl,
    item_lifecycle_list_impl,
    item_lifecycle_publish_impl,
    item_lifecycle_set_orderable_impl,
    item_lifecycle_set_source_impl,
    item_lifecycle_update_impl,
)
from mcp_server.service.auth import AuthContext, authenticate, set_current_auth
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
    for code, name in (
        ("PACKAGING", "包材"),
        ("PRODUCE_TOOL", "生产工具"),
    ):
        m.execute(
            "INSERT INTO canonical_categories (code, name, description, created_at, updated_at) "
            "VALUES (?, ?, '', ?, ?)",
            (code, name, TS, TS),
        )
    # Align warehouse category names with canonical category for fanout mapping.
    for path in paths.values():
        wh = sqlite3.connect(str(path))
        wh.execute(
            "UPDATE categories SET canonical_code='PACKAGING' WHERE name='包材'"
        )
        wh.execute(
            "UPDATE categories SET canonical_code='PRODUCE_TOOL' WHERE name='生产工具'"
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


def test_item_ops_package_excludes_stock_global_price_and_admin():
    """item_ops 不含全局 item.price.edit；受限定价走 lifecycle.update + 仓白名单。"""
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


def test_rejects_unbound_readonly_admin_fields_and_out_of_scope(life_env):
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
        "actor_id": 6, "name": "拒越权字段", "unit": "件", "category_code": "PACKAGING",
    })
    cid = int(created["canonical"]["id"])
    with pytest.raises(ForbiddenError):
        item_lifecycle_update_impl({
            "actor_id": 6, "canonical_id": cid, "status": "disabled",
        })
    with pytest.raises(ForbiddenError):
        item_lifecycle_update_impl({
            "actor_id": 6, "canonical_id": cid, "is_active": 0,
        })
    with pytest.raises(ValidationError):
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


def _category_id(path, name: str) -> int:
    wh = sqlite3.connect(str(path))
    row = wh.execute("SELECT id FROM categories WHERE name=?", (name,)).fetchone()
    wh.close()
    assert row is not None
    return int(row[0])


def test_sync_existing_binding_category_and_scoped_prices(life_env):
    """Issue #75：已绑定仓改类 + 受限定价；他仓不动；目录取履约仓正售价。"""
    set_current_auth(_ctx([DC, STORE, STORE2]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6,
        "name": "合成盒装领带",
        "unit": "箱",
        "category_code": "PRODUCE_TOOL",
        "aux_unit": "个",
        "aux_rate": 0.002,
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })

    tool_id = _category_id(life_env["paths"][DC], "生产工具")
    pack_id = _category_id(life_env["paths"][DC], "包材")
    dc = sqlite3.connect(str(life_env["paths"][DC]))
    dc.execute(
        "UPDATE items SET category_id=?, quantity=17 WHERE canonical_id=?",
        (tool_id, cid),
    )
    dc.commit()
    before = dc.execute(
        """SELECT id, sku, category_id, quantity, is_active, is_orderable,
                  unit_cost, selling_price FROM items WHERE canonical_id=?""",
        (cid,),
    ).fetchone()
    dc.close()
    assert int(before[2]) == tool_id
    assert float(before[3]) == 17.0

    updated = item_lifecycle_update_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "category_code": "PACKAGING",
        "unit_cost": 200,
        "selling_price": 300,
        "warehouse_codes": [DC],
    })
    assert updated["applied"] is True
    assert updated["canonical"]["category_code"] == "PACKAGING"
    assert float(updated["canonical"]["unit_cost"]) == 200
    assert float(updated["canonical"]["selling_price"]) == 300
    assert len(updated["bindings"]) == 1
    assert updated["bindings"][0]["warehouse_code"] == DC
    assert int(updated["bindings"][0]["after"]["category_id"]) == pack_id

    dc = sqlite3.connect(str(life_env["paths"][DC]))
    after = dc.execute(
        """SELECT id, sku, category_id, quantity, is_active, is_orderable,
                  unit_cost, selling_price FROM items WHERE canonical_id=?""",
        (cid,),
    ).fetchone()
    dc.close()
    assert after[0] == before[0] and after[1] == before[1]
    assert int(after[2]) == pack_id
    assert float(after[3]) == 17.0
    assert int(after[4]) == int(before[4])
    assert int(after[5]) == int(before[5])
    assert float(after[6]) == 200
    assert float(after[7]) == 300

    # STORE2 仍无绑定；仅发布 STORE 后目录价=300
    item_lifecycle_publish_impl({
        "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [STORE],
    })
    visible = sop.list_available_dc_items(
        life_env["master"], DC, store_warehouse_code=STORE,
    )
    hit = next(i for i in visible if int(i["canonical_id"]) == cid)
    assert float(hit["unit_price"]) == 300
    hidden = sop.list_available_dc_items(
        life_env["master"], DC, store_warehouse_code=STORE2,
    )
    assert cid not in {int(i["canonical_id"]) for i in hidden}

    cart = sop.get_or_create_cart(
        life_env["master"], user_id=6, store_warehouse_code=STORE, dc_warehouse_code=DC,
    )
    sop.add_cart_item(life_env["master"], cart["id"], cid, 1.0, "箱")
    lines = sop.list_cart_items(life_env["master"], cart["id"])
    assert len(lines) == 1
    assert float(lines[0]["unit_price"]) == 300


def test_category_sync_rejects_missing_mapping_without_partial_write(life_env):
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "缺映射", "unit": "件", "category_code": "PRODUCE_TOOL",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    life_env["master"].execute(
        "INSERT INTO canonical_categories (code, name, description, created_at, updated_at) "
        "VALUES ('NO_MAP', '不存在的品类', '', ?, ?)",
        (TS, TS),
    )
    life_env["master"].commit()
    dc = sqlite3.connect(str(life_env["paths"][DC]))
    before = dc.execute(
        "SELECT category_id, unit_cost, selling_price FROM items WHERE canonical_id=?",
        (cid,),
    ).fetchone()
    dc.close()
    master_before = life_env["master"].execute(
        "SELECT category_code, unit_cost, selling_price FROM canonical_items WHERE id=?",
        (cid,),
    ).fetchone()

    with pytest.raises(ValidationError, match="category_mapping_missing"):
        item_lifecycle_update_impl({
            "actor_id": 6,
            "canonical_id": cid,
            "category_code": "NO_MAP",
            "unit_cost": 11,
            "selling_price": 22,
            "warehouse_codes": [DC],
        })

    dc = sqlite3.connect(str(life_env["paths"][DC]))
    after = dc.execute(
        "SELECT category_id, unit_cost, selling_price FROM items WHERE canonical_id=?",
        (cid,),
    ).fetchone()
    dc.close()
    master_after = life_env["master"].execute(
        "SELECT category_code, unit_cost, selling_price FROM canonical_items WHERE id=?",
        (cid,),
    ).fetchone()
    assert after == before
    assert master_after == master_before


def test_sync_rejects_unauthorized_warehouse_and_unbound_target(life_env):
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "越权仓", "unit": "件", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    with pytest.raises(ForbiddenError):
        item_lifecycle_update_impl({
            "actor_id": 6,
            "canonical_id": cid,
            "selling_price": 12,
            "unit_cost": 8,
            "warehouse_codes": [OTHER_DC],
        })
    with pytest.raises(ValidationError, match="binding_not_found"):
        item_lifecycle_update_impl({
            "actor_id": 6,
            "canonical_id": cid,
            "sync_binding_category": True,
            "warehouse_codes": [STORE],
        })


def test_rejects_category_mapping_conflict(life_env):
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "冲突映射", "unit": "件", "category_code": "PRODUCE_TOOL",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    dc = sqlite3.connect(str(life_env["paths"][DC]))
    dc.execute(
        "INSERT INTO categories (name, canonical_code, created_at) VALUES (?, ?, ?)",
        ("包材重复映射", "PACKAGING", TS),
    )
    before = dc.execute(
        "SELECT category_id, unit_cost, selling_price FROM items WHERE canonical_id=?",
        (cid,),
    ).fetchone()
    dc.commit()
    dc.close()
    with pytest.raises(ValidationError, match="category_mapping_conflict"):
        item_lifecycle_update_impl({
            "actor_id": 6,
            "canonical_id": cid,
            "category_code": "PACKAGING",
            "warehouse_codes": [DC],
        })
    dc = sqlite3.connect(str(life_env["paths"][DC]))
    after = dc.execute(
        "SELECT category_id, unit_cost, selling_price FROM items WHERE canonical_id=?",
        (cid,),
    ).fetchone()
    dc.close()
    assert after == before


def test_rejects_name_fallback_when_local_category_mapped_elsewhere(life_env):
    """同名「包材」若已映射到其他 code，不得被 PACKAGING 同步静默命中。"""
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "同名错映", "unit": "件", "category_code": "PRODUCE_TOOL",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    dc = sqlite3.connect(str(life_env["paths"][DC]))
    # 无 PACKAGING code；同名「包材」已挂到 PRODUCE_TOOL，不得被 PACKAGING 兜底命中。
    dc.execute("UPDATE categories SET canonical_code=NULL WHERE name='生产工具'")
    dc.execute("UPDATE categories SET canonical_code='PRODUCE_TOOL' WHERE name='包材'")
    before = dc.execute(
        "SELECT category_id FROM items WHERE canonical_id=?", (cid,),
    ).fetchone()
    dc.commit()
    dc.close()
    with pytest.raises(ValidationError, match="category_mapping_conflict"):
        item_lifecycle_update_impl({
            "actor_id": 6,
            "canonical_id": cid,
            "category_code": "PACKAGING",
            "warehouse_codes": [DC],
        })
    dc = sqlite3.connect(str(life_env["paths"][DC]))
    after = dc.execute(
        "SELECT category_id FROM items WHERE canonical_id=?", (cid,),
    ).fetchone()
    master = life_env["master"].execute(
        "SELECT category_code FROM canonical_items WHERE id=?", (cid,),
    ).fetchone()
    dc.close()
    assert after == before
    assert master["category_code"] == "PRODUCE_TOOL"


def test_price_guard_includes_alias_only_store_bindings(life_env):
    set_current_auth(_ctx([DC, STORE, STORE2]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "别名门店", "unit": "箱", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    item_lifecycle_update_impl({
        "actor_id": 6, "canonical_id": cid,
        "unit_cost": 10, "selling_price": 20, "warehouse_codes": [DC],
    })
    # STORE2 仅别名绑定：目录仍可见，改价必须显式覆盖。
    store2 = sqlite3.connect(str(life_env["paths"][STORE2]))
    pack_id = store2.execute("SELECT id FROM categories WHERE name='包材'").fetchone()[0]
    store2.execute(
        """INSERT INTO items
           (sku, name, category_id, quantity, safety_stock, unit, selling_price, unit_cost,
            canonical_id, is_alias, is_active, is_orderable, updated_at)
           VALUES (?, ?, ?, 0, 0, '箱', 0, 0, ?, 1, 1, 1, ?)""",
        ("ALIAS-1", "别名门店", pack_id, cid, TS),
    )
    store2.commit()
    store2.close()
    set_current_auth(_ctx([DC, STORE]))
    with pytest.raises(ForbiddenError, match="forbidden_price_affects_store"):
        item_lifecycle_update_impl({
            "actor_id": 6, "canonical_id": cid,
            "unit_cost": 11, "selling_price": 30, "warehouse_codes": [DC, STORE],
        })
    # 凭据覆盖别名门店且显式列入后，改价应成功（门店仅确认影响面）。
    set_current_auth(_ctx([DC, STORE2]))
    updated = item_lifecycle_update_impl({
        "actor_id": 6, "canonical_id": cid,
        "unit_cost": 11, "selling_price": 30, "warehouse_codes": [DC, STORE2],
    })
    assert float(updated["canonical"]["selling_price"]) == 30
    dc = sqlite3.connect(str(life_env["paths"][DC]))
    price = dc.execute(
        "SELECT selling_price FROM items WHERE canonical_id=?", (cid,),
    ).fetchone()[0]
    dc.close()
    assert float(price) == 30


def test_rejects_smuggled_admin_field_with_valid_price(life_env):
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "夹带字段", "unit": "件", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    with pytest.raises(ForbiddenError, match="forbidden_field"):
        item_lifecycle_update_impl({
            "actor_id": 6,
            "canonical_id": cid,
            "canonical_sku": "HACK",
            "unit_cost": 10,
            "selling_price": 20,
            "warehouse_codes": [DC],
        })
    row = life_env["master"].execute(
        "SELECT unit_cost, selling_price FROM canonical_items WHERE id=?", (cid,),
    ).fetchone()
    assert row["unit_cost"] in (None, 0) or float(row["unit_cost"] or 0) == 0
    assert row["selling_price"] in (None, 0) or float(row["selling_price"] or 0) == 0


def test_rejects_non_finite_prices(life_env):
    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "有限价", "unit": "件", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    before = life_env["master"].execute(
        "SELECT unit_cost, selling_price FROM canonical_items WHERE id=?", (cid,),
    ).fetchone()
    with pytest.raises(ValidationError, match="finite"):
        item_lifecycle_update_impl({
            "actor_id": 6, "canonical_id": cid,
            "unit_cost": 10, "selling_price": 1e309, "warehouse_codes": [DC],
        })
    with pytest.raises(ValidationError, match="finite"):
        item_lifecycle_update_impl({
            "actor_id": 6, "canonical_id": cid,
            "unit_cost": float("nan"), "selling_price": 12, "warehouse_codes": [DC],
        })
    after = life_env["master"].execute(
        "SELECT unit_cost, selling_price FROM canonical_items WHERE id=?", (cid,),
    ).fetchone()
    assert after == before


def test_price_requires_all_bound_stores_in_explicit_scope(life_env):
    set_current_auth(_ctx([DC, STORE, STORE2]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "共享履约价", "unit": "箱", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    item_lifecycle_update_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "unit_cost": 10,
        "selling_price": 20,
        "warehouse_codes": [DC],
    })
    item_lifecycle_publish_impl({
        "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [STORE, STORE2],
    })
    # 缩窄凭据后改价应拒绝：STORE2 已绑定但不在白名单
    set_current_auth(_ctx([DC, STORE]))
    with pytest.raises(ForbiddenError, match="forbidden_price_affects_store"):
        item_lifecycle_update_impl({
            "actor_id": 6,
            "canonical_id": cid,
            "unit_cost": 11,
            "selling_price": 30,
            "warehouse_codes": [DC, STORE],
        })
    # 凭据够大但未显式列出 STORE2 也拒绝
    set_current_auth(_ctx([DC, STORE, STORE2]))
    with pytest.raises(ValidationError, match="price_requires_explicit_store"):
        item_lifecycle_update_impl({
            "actor_id": 6,
            "canonical_id": cid,
            "unit_cost": 11,
            "selling_price": 30,
            "warehouse_codes": [DC, STORE],
        })
    # 显式覆盖全部已绑定门店后可改
    updated = item_lifecycle_update_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "unit_cost": 11,
        "selling_price": 30,
        "warehouse_codes": [DC, STORE, STORE2],
    })
    assert float(updated["canonical"]["selling_price"]) == 30
    for store in (STORE, STORE2):
        items = sop.list_available_dc_items(
            life_env["master"], DC, store_warehouse_code=store,
        )
        hit = next(i for i in items if int(i["canonical_id"]) == cid)
        assert float(hit["unit_price"]) == 30


def test_aux_unit_change_clears_gram_per_unit(life_env):
    """§1.8.2：克↔袋切换时 gram_per_unit = aux_rate if aux_unit=='克' else 0。"""
    set_current_auth(_ctx([DC, STORE]))
    created = item_lifecycle_create_impl({
        "actor_id": 6,
        "name": "克重辅单位",
        "unit": "袋",
        "category_code": "PACKAGING",
        "aux_unit": "克",
        "aux_rate": 100,
        "gram_per_unit": 100,
    })
    cid = int(created["canonical"]["id"])
    assert float(created["canonical"]["gram_per_unit"] or 0) == 100
    updated = item_lifecycle_update_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "aux_unit": "袋",
        "aux_rate": 12,
    })
    assert updated["canonical"]["aux_unit"] == "袋"
    assert float(updated["canonical"]["gram_per_unit"] or 0) == 0
    back = item_lifecycle_update_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "aux_unit": "克",
        "aux_rate": 100,
    })
    assert back["canonical"]["aux_unit"] == "克"
    assert float(back["canonical"]["gram_per_unit"] or 0) == 100
    rate_only = item_lifecycle_update_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "aux_rate": 200,
    })
    assert float(rate_only["canonical"]["gram_per_unit"] or 0) == 200


def test_restore_binding_preserves_null_updated_at(tmp_path):
    """补偿必须原样写回 NULL updated_at（兼容旧库可空列），不得填当前时间。"""
    from mcp_server.service import item_lifecycle as life_svc

    db_path = tmp_path / "restore_null.db"
    init_warehouse_db(db_path)
    conn = sqlite3.connect(str(db_path))
    # 模拟旧库允许 updated_at NULL：重建同结构但去掉 NOT NULL。
    cols = conn.execute("PRAGMA table_info(items)").fetchall()
    col_defs = []
    for _cid, name, ctype, notnull, dflt, pk in cols:
        piece = f"{name} {ctype or 'TEXT'}"
        if pk:
            piece += " PRIMARY KEY"
        elif name != "updated_at" and notnull:
            piece += " NOT NULL"
        if dflt is not None:
            piece += f" DEFAULT {dflt}"
        col_defs.append(piece)
    conn.execute("ALTER TABLE items RENAME TO items_old")
    conn.execute(f"CREATE TABLE items ({', '.join(col_defs)})")
    old_cols = [c[1] for c in cols]
    conn.execute(
        f"INSERT INTO items ({', '.join(old_cols)}) "
        f"SELECT {', '.join(old_cols)} FROM items_old"
    )
    conn.execute("DROP TABLE items_old")
    cat_id = conn.execute(
        "SELECT id FROM categories WHERE name='包材'"
    ).fetchone()[0]
    conn.execute(
        """INSERT INTO items
           (sku, name, category_id, quantity, safety_stock, unit,
            selling_price, unit_cost, updated_at)
           VALUES ('R1', '补偿', ?, 0, 0, '件', 99, 88, ?)""",
        (cat_id, "2026-12-01 12:00:00"),
    )
    item_id = conn.execute("SELECT id FROM items WHERE sku='R1'").fetchone()[0]
    conn.commit()
    conn.close()

    life_svc._restore_binding(
        str(db_path),
        item_id,
        {
            "category_id": cat_id,
            "unit_cost": 5,
            "selling_price": 9,
            "updated_at": None,
        },
    )
    check = sqlite3.connect(str(db_path))
    row = check.execute(
        "SELECT unit_cost, selling_price, updated_at FROM items WHERE id=?",
        (item_id,),
    ).fetchone()
    check.close()
    assert float(row[0]) == 5
    assert float(row[1]) == 9
    assert row[2] is None


def test_price_freeze_holds_until_master_commit(life_env, monkeypatch):
    """门店冻结锁须保持到主库 commit 之后，阻断窗口内并发 publish。"""
    import mcp_server.service.item_lifecycle as life_svc

    set_current_auth(_ctx([DC, STORE, STORE2]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "冻结窗口", "unit": "箱", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    item_lifecycle_update_impl({
        "actor_id": 6, "canonical_id": cid,
        "unit_cost": 10, "selling_price": 20, "warehouse_codes": [DC],
    })
    item_lifecycle_publish_impl({
        "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [STORE],
    })

    observed = {
        "store2": False,
        "written_store": False,
        "store_commit_before_master": False,
        "master_done": False,
    }

    def _probe(path: str) -> bool:
        probe = sqlite3.connect(str(path), timeout=0.05)
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
            return False
        except sqlite3.OperationalError:
            return True
        finally:
            probe.close()

    class _ConnProxy:
        def __init__(self, real):
            object.__setattr__(self, "_real", real)

        def commit(self):
            # 主库提交瞬间：未写入门店与待写入门店都仍应被冻结。
            observed["store2"] = _probe(life_env["paths"][STORE2])
            observed["written_store"] = _probe(life_env["paths"][STORE])
            result = self._real.commit()
            observed["master_done"] = True
            return result

        def __getattr__(self, name):
            return getattr(self._real, name)

    real_open = life_svc._open_warehouse

    def _open_tracked(db_path: str):
        conn = real_open(db_path)
        if str(db_path) != str(life_env["paths"][STORE]):
            return conn

        class _StoreProxy:
            def __init__(self, real):
                object.__setattr__(self, "_real", real)

            def commit(self):
                if not observed["master_done"]:
                    observed["store_commit_before_master"] = True
                return self._real.commit()

            def __getattr__(self, name):
                return getattr(self._real, name)

        return _StoreProxy(conn)

    def _wrapping_master_connection():
        from contextlib import contextmanager

        from mcp_server.data.unit_of_work import master_connection as real_mc

        @contextmanager
        def _cm():
            with real_mc() as conn:
                yield _ConnProxy(conn)

        return _cm()

    monkeypatch.setattr(life_svc, "_open_warehouse", _open_tracked)
    monkeypatch.setattr(life_svc, "master_connection", _wrapping_master_connection)
    # 组合请求：改价 + 同步已发布门店分类；门店写入不得早于主库 commit。
    updated = item_lifecycle_update_impl({
        "actor_id": 6, "canonical_id": cid,
        "category_code": "PACKAGING",
        "unit_cost": 11, "selling_price": 30,
        "warehouse_codes": [DC, STORE],
        "sync_binding_category": True,
    })
    assert float(updated["canonical"]["selling_price"]) == 30
    assert observed["store2"] is True
    assert observed["written_store"] is True
    assert observed["store_commit_before_master"] is False
    assert observed["master_done"] is True


def test_category_only_store_write_waits_for_master(life_env, monkeypatch):
    """仅分类同步时，门店写入也必须晚于主库 commit。"""
    import mcp_server.service.item_lifecycle as life_svc

    set_current_auth(_ctx([DC, STORE]))
    cid = int(item_lifecycle_create_impl({
        "actor_id": 6, "name": "仅分类", "unit": "箱", "category_code": "PACKAGING",
    })["canonical"]["id"])
    item_lifecycle_set_source_impl({
        "actor_id": 6, "canonical_id": cid, "source_warehouse_code": DC,
    })
    item_lifecycle_publish_impl({
        "actor_id": 6, "canonical_id": cid, "store_warehouse_codes": [STORE],
    })

    observed = {"store_commit_before_master": False, "master_done": False}
    real_open = life_svc._open_warehouse

    def _open_tracked(db_path: str):
        conn = real_open(db_path)
        if str(db_path) != str(life_env["paths"][STORE]):
            return conn

        class _StoreProxy:
            def __init__(self, real):
                object.__setattr__(self, "_real", real)

            def commit(self):
                if not observed["master_done"]:
                    observed["store_commit_before_master"] = True
                return self._real.commit()

            def __getattr__(self, name):
                return getattr(self._real, name)

        return _StoreProxy(conn)

    class _ConnProxy:
        def __init__(self, real):
            object.__setattr__(self, "_real", real)

        def commit(self):
            result = self._real.commit()
            observed["master_done"] = True
            return result

        def __getattr__(self, name):
            return getattr(self._real, name)

    def _wrapping_master_connection():
        from contextlib import contextmanager

        from mcp_server.data.unit_of_work import master_connection as real_mc

        @contextmanager
        def _cm():
            with real_mc() as conn:
                yield _ConnProxy(conn)

        return _cm()

    monkeypatch.setattr(life_svc, "_open_warehouse", _open_tracked)
    monkeypatch.setattr(life_svc, "master_connection", _wrapping_master_connection)
    updated = item_lifecycle_update_impl({
        "actor_id": 6,
        "canonical_id": cid,
        "category_code": "PRODUCE_TOOL",
        "warehouse_codes": [DC, STORE],
        "sync_binding_category": True,
    })
    assert updated["canonical"]["category_code"] == "PRODUCE_TOOL"
    assert observed["master_done"] is True
    assert observed["store_commit_before_master"] is False


@pytest.fixture
def managed_price_grants(life_env):
    master = life_env["master"]
    requests = count()

    def change(action, payload):
        result = access.change(
            master, issuer=1, request_id=f"managed-price-{next(requests)}",
            action=action, payload=payload, expected=access.preview(master, 1, action, payload),
        )
        assert result[0]["status"] == "applied"
        return result

    def bind(kind, subject_id, warehouse_id, field_codes, *, additional=()):
        role, _ = change("create", {
            "code": f"custom_price_{next(requests)}", "name": "Managed lifecycle price",
            "tenant_id": 1, "codes": ["item.lifecycle.view", "item.lifecycle.update", *field_codes],
        })
        receipt, _ = change("bind", {
            "role_id": role["role_id"], "version": 1, "kind": kind, "subject_id": subject_id,
            "warehouse_id": warehouse_id, "channel": "actor" if kind == "user" else "mcp",
            "starts_at": "2025-01-01T00:00:00Z", "expires_at": "2039-01-01T00:00:00Z",
            "additional_warehouses": list(additional),
        })
        return receipt["binding_id"]

    def actor(warehouse_id, *field_codes):
        return bind("user", 6, warehouse_id, field_codes)

    def token(*field_codes, additional=(2,)):
        receipt, raw = change("issue", {"actor_id": 6, "name": "Managed lifecycle price"})
        assert raw and authenticate(f"Bearer {raw}") is None
        bind("agent", receipt["token_id"], 1, field_codes, additional=additional)
        ctx = authenticate(f"Bearer {raw}")
        assert ctx is not None and ctx.managed_access and ctx.bound_actor_id == 6
        return ctx

    def withdraw(binding_id):
        change("withdraw", {"binding_id": binding_id, "version": 1})

    actor(1)
    actor(2)
    return actor, token, withdraw


@pytest.fixture
def managed_price_items(life_env):
    master = life_env["master"]
    local, foreign = [
        create_canonical_item(
            master, name=f"Price fixture {name}", unit="件", category_code="PACKAGING",
            unit_cost=5.5, selling_price=9.5,
        )["id"]
        for name in ("local", "foreign")
    ]
    with master:
        master.executemany(
            """INSERT INTO item_routing(tenant_id,canonical_id,fulfillment_warehouse_code,updated_at)
               VALUES (1,?,?,?)""", [(local, DC, TS), (foreign, OTHER_DC, TS)],
        )
    for warehouse in (DC, STORE):
        with closing(sqlite3.connect(life_env["paths"][warehouse])) as conn, conn:
            conn.execute(
                """INSERT INTO items(sku,name,unit,canonical_id,category_id,
                                     unit_cost,selling_price,updated_at)
                   VALUES ('PRICE-1','Price fixture','件',?,
                           (SELECT id FROM categories WHERE canonical_code='PACKAGING'),5.5,9.5,?)""",
                (local, TS),
            )
    return local, foreign


@pytest.fixture(params=["unit_cost", "selling_price"])
def managed_price_field(request):
    if request.param == "unit_cost":
        return "unit_cost", "selling_price", "item.lifecycle.cost", 5.5
    return "selling_price", "unit_cost", "item.lifecycle.store_supply", 9.5


def _managed_price_read(tool, ctx, local, foreign):
    if tool == "list":
        result = item_lifecycle_list_impl({}, ctx=ctx)
        assert result["total"] == 1
        assert [row["id"] for row in result["items"]] == [local]
        return result["items"][0]
    result = item_lifecycle_detail_impl({"canonical_id": local}, ctx=ctx)
    assert result["source_warehouse_code"] == DC
    assert {row["warehouse_code"] for row in result["bindings"]} == {DC, STORE}
    with pytest.raises(NotFoundError, match="canonical_not_found"):
        item_lifecycle_detail_impl({"canonical_id": foreign}, ctx=ctx)
    return result["canonical"]


@pytest.mark.parametrize("tool", ["list", "detail"])
def test_managed_price_read_allows_field(tool, managed_price_items, managed_price_grants, managed_price_field):
    actor, token, _ = managed_price_grants
    field, other, code, original = managed_price_field
    actor(1, code + ".view")
    row = _managed_price_read(tool, token(code + ".view"), *managed_price_items)
    assert row[field] == original
    assert other not in row


@pytest.mark.parametrize("tool", ["list", "detail"])
def test_managed_price_read_redacts_field(tool, managed_price_items, managed_price_grants, managed_price_field):
    actor, token, withdraw = managed_price_grants
    field, other, code, _ = managed_price_field
    source_grant = actor(1, code + ".view")
    actor(2, code + ".view")
    token_without_read = token()
    token_with_read = token(code + ".view")

    row = _managed_price_read(tool, token_without_read, *managed_price_items)
    assert {field, other}.isdisjoint(row)
    withdraw(source_grant)
    row = _managed_price_read(tool, token_with_read, *managed_price_items)
    assert {field, other}.isdisjoint(row)


def _managed_price_update(ctx, cid, field, value, *, warehouses=(DC, STORE)):
    return item_lifecycle_update_impl({
        "canonical_id": cid, "warehouse_codes": list(warehouses), field: value,
    }, ctx=ctx)


def _managed_price_binding(receipt):
    assert receipt["applied"]
    binding, = receipt["bindings"]
    assert binding["warehouse_code"] == DC
    return binding


def _assert_managed_price_redacted(receipt, field, other):
    binding = _managed_price_binding(receipt)
    for row in (receipt["canonical"], binding["before"], binding["after"], binding["changed"]):
        assert {field, other}.isdisjoint(row)


def test_managed_price_update_receipt_allows_read(managed_price_items, managed_price_grants, managed_price_field):
    actor, token, _ = managed_price_grants
    cid, _ = managed_price_items
    field, other, code, original = managed_price_field
    read, write = code + ".view", code + ".edit"
    actor(1, read, write)
    actor(2, write)

    receipt = _managed_price_update(token(read, write), cid, field, original + 1)
    binding = _managed_price_binding(receipt)
    assert receipt["canonical"][field] == original + 1
    assert binding["before"][field] == original
    assert binding["after"][field] == binding["changed"][field] == original + 1
    for row in (receipt["canonical"], binding["before"], binding["after"], binding["changed"]):
        assert other not in row


def test_managed_price_update_receipt_redacts_read(managed_price_items, managed_price_grants, managed_price_field):
    actor, token, withdraw = managed_price_grants
    cid, _ = managed_price_items
    field, other, code, original = managed_price_field
    read, write = code + ".view", code + ".edit"
    actor(1, write)
    actor(2, read, write)
    source_read = actor(1, read)

    receipt = _managed_price_update(token(write), cid, field, original + 1)
    _assert_managed_price_redacted(receipt, field, other)
    token_with_read = token(read, write)
    withdraw(source_read)
    receipt = _managed_price_update(token_with_read, cid, field, original + 2)
    _assert_managed_price_redacted(receipt, field, other)


def _managed_price_state(life_env, cid):
    master = life_env["master"]
    canonical = master.execute("SELECT * FROM canonical_items WHERE id=?", (cid,)).fetchone()
    bindings = []
    for warehouse in (DC, STORE):
        with closing(sqlite3.connect(life_env["paths"][warehouse])) as conn:
            conn.row_factory = sqlite3.Row
            bindings.append(dict(conn.execute("SELECT * FROM items WHERE canonical_id=?", (cid,)).fetchone()))
    # The first lifecycle mutation creates the audit table.
    audit_table = master.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='item_lifecycle_audit'",
    ).fetchone()
    audits = master.execute("SELECT count(*) FROM item_lifecycle_audit").fetchone()[0] if audit_table else 0
    return dict(canonical), *bindings, audits


def test_managed_price_update_allows_write(life_env, managed_price_items, managed_price_grants, managed_price_field):
    actor, token, _ = managed_price_grants
    cid, _ = managed_price_items
    field, other, code, original = managed_price_field
    write = code + ".edit"
    actor(1, write)
    actor(2, write)
    before_master, before_source, before_store, before_audits = _managed_price_state(life_env, cid)

    receipt = _managed_price_update(token(write), cid, field, original + 1)
    after_master, after_source, after_store, after_audits = _managed_price_state(life_env, cid)
    assert after_master[field] == after_source[field] == original + 1
    assert after_master[other] == before_master[other] and after_source[other] == before_source[other]
    assert after_store == before_store and after_audits == before_audits + 1
    _assert_managed_price_redacted(receipt, field, other)


def test_managed_price_update_rejects_write(life_env, managed_price_items, managed_price_grants, managed_price_field):
    actor, token, withdraw = managed_price_grants
    cid, _ = managed_price_items
    field, _, code, original = managed_price_field
    read, write = code + ".view", code + ".edit"
    source_grant = actor(1, write)
    store_grant = actor(2, write)
    before = _managed_price_state(life_env, cid)

    def deny(ctx, error, *, warehouses=(DC, STORE)):
        # The explicitly supplied field requires write authority even at its current value.
        for value in (original, original + 1):
            with pytest.raises(ForbiddenError, match=error):
                _managed_price_update(ctx, cid, field, value, warehouses=warehouses)
            assert _managed_price_state(life_env, cid) == before

    deny(token(read), f"^forbidden_field:{field}$")
    deny(token(write, additional=()), "^forbidden_warehouse$", warehouses=(DC,))
    token_with_write = token(write)
    withdraw(source_grant)
    deny(token_with_write, f"^forbidden_actor_field:{field}$")
    actor(1, write)
    withdraw(store_grant)
    deny(token_with_write, f"^forbidden_actor_field:{field}$")


def test_managed_read_requires_authoritative_source_and_projects_fields(life_env):
    from dataclasses import replace

    from mcp_server.protocol.tools.canonical import canonical_list_impl

    m = life_env["master"]

    def change(operation, payload, *, suffix=""):
        return access.change(
            m, issuer=1, request_id=f"managed-life-{operation}{suffix}", reference="synthetic",
            action=operation, payload=payload, expected=access.preview(m, 1, operation, payload),
        )

    local, foreign, origin, rehomed, unknown = [
        create_canonical_item(m, name=f"Fixture {name}", unit="件", unit_cost=123.45,
                              selling_price=234.56)["id"]
        for name in ("local", "foreign", "origin", "rehomed", "unknown")
    ]
    with m:
        m.executemany(
            "INSERT INTO item_routing (tenant_id,canonical_id,fulfillment_warehouse_code,updated_at) VALUES (1,?,?,?)",
            [(local, DC, TS), (foreign, OTHER_DC, TS), (rehomed, OTHER_DC, TS)],
        )
        m.executemany("INSERT INTO access_canonical_origins VALUES (?,?)", [(origin, DC), (rehomed, DC)])
        m.execute("UPDATE warehouses SET db_path='/nonexistent/scoped-test.db' WHERE code=?", (OTHER_DC,))
        m.executemany(
            """INSERT INTO canonical_item_aliases(canonical_id,alias,warehouse_code,created_at)
               VALUES (?,?,?,?)""",
            [(local, "global alias", None, TS), (local, "visible store alias", STORE, TS),
             (local, "foreign alias", OTHER_DC, TS)],
        )
    with sqlite3.connect(life_env["paths"][STORE]) as conn:
        conn.execute(
            """INSERT INTO items(sku,name,unit,canonical_id,category_id,updated_at)
               VALUES ('Scoped-Binding','Fixture binding','件',?,(SELECT MIN(id) FROM categories),?)""",
            (local, TS),
        )
    package, _ = change("create", {
        "code": "custom_lifecycle_read", "name": "Scoped lifecycle read", "tenant_id": 1,
        "codes": ["item.lifecycle.view"],
    })
    issue, token = change("issue", {"actor_id": 6, "name": "Managed reader"})
    bind, _ = change("bind", {
        "kind": "agent", "subject_id": issue["token_id"], "warehouse_id": 1, "channel": "mcp",
        "role_id": package["role_id"], "version": 1, "additional_warehouses": [2, 4],
        "starts_at": "2025-01-01T00:00:00Z", "expires_at": "2039-01-01T00:00:00Z",
    })
    assert bind["status"] == "applied"
    ctx = authenticate(f"Bearer {token}")
    assert ctx.managed_access
    with pytest.raises(ForbiddenError, match="forbidden_canonical_scope"):
        item_lifecycle_list_impl({}, ctx=ctx)

    def bind_actor(warehouse_id):
        receipt, _ = change("bind", {
            "kind": "user", "subject_id": 6, "warehouse_id": warehouse_id, "channel": "actor",
            "role_id": package["role_id"], "version": 1,
            "starts_at": "2025-01-01T00:00:00Z", "expires_at": "2039-01-01T00:00:00Z",
        }, suffix=f"-actor-{warehouse_id}")
        return receipt["binding_id"]

    def withdraw(binding_id, suffix):
        change("withdraw", {"binding_id": binding_id, "version": 1}, suffix=suffix)

    actor_dc = bind_actor(1)
    result = item_lifecycle_list_impl({"q": "Fixture", "limit": 1}, ctx=ctx)
    assert result["total"] == 2 and result["truncated"] and result["items"][0]["id"] == local
    assert item_lifecycle_list_impl({"q": "Fixture", "offset": 1}, ctx=ctx)["items"][0]["id"] == origin
    detail = item_lifecycle_detail_impl({"canonical_id": local}, ctx=ctx)
    assert detail["source_warehouse_code"] == DC
    assert detail["bindings"] == []
    assert {alias["alias"] for alias in detail["canonical"]["aliases"]} == {"global alias"}
    bind_actor(2)
    detail = item_lifecycle_detail_impl({"canonical_id": local}, ctx=ctx)
    assert [row["warehouse_code"] for row in detail["bindings"]] == [STORE]
    assert {alias["alias"] for alias in detail["canonical"]["aliases"]} == {"global alias", "visible store alias"}
    assert "unit_cost" not in detail["canonical"] and "selling_price" not in detail["canonical"]
    actor_other = bind_actor(4)
    assert item_lifecycle_list_impl({}, ctx=ctx)["total"] == 4
    withdraw(actor_other, "-other-source")
    for item_id in (foreign, rehomed, unknown, 987654):
        with pytest.raises(NotFoundError, match="canonical_not_found"):
            item_lifecycle_detail_impl({"canonical_id": item_id}, ctx=ctx)
    for warehouses in (None, [], [STORE], [DC, "not-registered"]):
        with pytest.raises(ForbiddenError, match="forbidden_canonical_scope"):
            item_lifecycle_list_impl({}, ctx=replace(ctx, allowed_warehouses=warehouses))
    with pytest.raises(ForbiddenError, match="forbidden_path"):
        canonical_list_impl({}, ctx=ctx)

    legacy = item_lifecycle_list_impl({"q": "Fixture"}, ctx=_ctx([DC]))
    assert legacy["total"] == 5 and legacy["items"][0]["unit_cost"] == 123.45
    withdraw(actor_dc, "-source")
    with pytest.raises(ForbiddenError, match="forbidden_canonical_scope"):
        item_lifecycle_list_impl({}, ctx=authenticate(f"Bearer {token}"))
    withdraw(bind["binding_id"], "-token")
    assert authenticate(f"Bearer {token}") is None
