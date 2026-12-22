"""Database wiring for the multi-warehouse model.

master.db stores users, warehouses, and per-warehouse role bindings.
Each warehouse has its own SQLite file under db/warehouses/<code>.db
that holds the full business schema (categories, items, movements, ...).

get_warehouse_db() routes to the db bound to g.warehouse_db_path, which
is set by the before_request hook in auth.py based on session.
"""
from __future__ import annotations

import fcntl
import logging
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import g

from config import MASTER_DB, WAREHOUSE_DB_DIR
from migrations.multi_warehouse_fulfillment import DELIVERY_ITEMS_DDL, ITEM_ROUTING_DDL
from migrations.routing_stockout import ROUTING_DDL
from permissions_manifest import (
    BUILTIN_PACKAGE_SIZES,
    BUILTIN_ROLE_CODES,
    LADDER_ROLE_CODES,
    PERMISSION_CATALOG,
    PLATFORM_ONLY_PERMS,
    ROLE_META,
    ROLE_PACKAGES,
)


def get_master_db() -> sqlite3.Connection:
    """Get a connection to the platform-level master.db."""
    if "master_db" not in g:
        conn = sqlite3.connect(MASTER_DB)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.master_db = _wrap_dry_run(conn)
    return g.master_db


def get_warehouse_db() -> sqlite3.Connection:
    """Get a connection to the currently selected warehouse db.

    Raises RuntimeError if no warehouse is selected (caller is responsible
    for redirecting to /login or /select-warehouse before this fires).
    """
    if "wh_db" not in g:
        path = g.get("warehouse_db_path")
        if not path:
            raise RuntimeError("No warehouse selected")
        # Version-gated column migrations for legacy dbs. When the db is
        # already stamped this is a single PRAGMA read.
        migrate_warehouse_db_columns(Path(path))
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.wh_db = _wrap_dry_run(conn)
    return g.wh_db


def _wrap_dry_run(conn):
    """If app.config["DRY_RUN"]=True, wrap conn in DryRunConnection.

    单独抽函数（而非 inline 在 get_*_db 里）便于：
    - 单元测试 mock current_app
    - 后续 dryrun 模块演化时只改这一处

    DB 模块不依赖 flask.current_app 的运行时值——在没 app context 时
    （CLI 脚本）正常返回原 conn。
    """
    from db.dryrun import wrap_if_dry_run
    return wrap_if_dry_run(conn)


def close_dbs(_: Any) -> None:
    """Tear down both per-request connections."""
    for key in ("wh_db", "master_db"):
        db = g.pop(key, None)
        if db is not None:
            db.close()


# ---------------------------------------------------------------------------
# Schema management
# ---------------------------------------------------------------------------

MASTER_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_login_at TEXT,
    tenant_id INTEGER NOT NULL DEFAULT 1,
    -- 上次进入的仓库：登录后自动恢复，避免每次点通知深链都要重选一遍。
    -- 可空 = 从未选过（或存量用户）。恢复前必须重跑绑定/租户校验，
    -- 见 blueprints/auth.py::_warehouse_visible_to。
    last_warehouse_id INTEGER
);

-- 多租户注册表（P0-1 轻方案 PoC）。tenant 1 = 存量单租户（默认）。
CREATE TABLE IF NOT EXISTS tenants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',   -- active | disabled
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warehouses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    db_path TEXT NOT NULL,
    warehouse_type TEXT NOT NULL DEFAULT 'storefront',
    created_at TEXT NOT NULL,
    tenant_id INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS warehouse_users (
    user_id INTEGER NOT NULL,
    warehouse_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    PRIMARY KEY (user_id, warehouse_id),
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (warehouse_id) REFERENCES warehouses(id)
);

CREATE TABLE IF NOT EXISTS forecast_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    items_processed INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_forecast_runs_status ON forecast_runs(status, started_at);

CREATE TABLE IF NOT EXISTS procurement_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cover_days INTEGER NOT NULL DEFAULT 14,
    min_absolute REAL NOT NULL DEFAULT 0
);

-- 补货看板（/forecast）策略参数。单行表，列名与
-- blueprints/replenishment_pure.PolicyParams 字段一一对应，
-- load_params() 按 dataclass 字段名反射读取。
-- 默认值口径：门店每周订货 1 次（review=7）、DC 到货 2-3 天（lead=3）。
CREATE TABLE IF NOT EXISTS replenishment_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    window_days INTEGER NOT NULL DEFAULT 56,
    continuous_min_ratio REAL NOT NULL DEFAULT 0.30,
    recent_weight REAL NOT NULL DEFAULT 2.0,
    stale_after_days INTEGER NOT NULL DEFAULT 21,
    store_review_days INTEGER NOT NULL DEFAULT 7,
    store_lead_days INTEGER NOT NULL DEFAULT 1,
    dc_review_days INTEGER NOT NULL DEFAULT 7,
    dc_lead_days INTEGER NOT NULL DEFAULT 3,
    service_a REAL NOT NULL DEFAULT 0.95,
    service_b REAL NOT NULL DEFAULT 0.90,
    service_c REAL NOT NULL DEFAULT 0.85,
    abc_a_cum REAL NOT NULL DEFAULT 0.80,
    abc_b_cum REAL NOT NULL DEFAULT 0.95,
    overstock_days REAL NOT NULL DEFAULT 45.0,
    order_cost REAL NOT NULL DEFAULT 80.0,
    holding_rate REAL NOT NULL DEFAULT 0.22
);

CREATE TABLE IF NOT EXISTS procurement_cache (
    item_id INTEGER NOT NULL,
    warehouse_code TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    daily_avg REAL NOT NULL,
    current_qty REAL NOT NULL,
    in_transit_qty REAL NOT NULL,
    safety_stock REAL NOT NULL,
    suggested_qty INTEGER NOT NULL,
    invalid INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (item_id, warehouse_code)
);

CREATE INDEX IF NOT EXISTS idx_procurement_cache_invalid ON procurement_cache(invalid);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    target_url TEXT,
    created_at TEXT NOT NULL,
    read_at TEXT,
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_notif_user_created ON notifications(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notif_user_unread ON notifications(user_id, read_at);

CREATE TABLE IF NOT EXISTS notification_prefs (
    user_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    channel TEXT NOT NULL,
    muted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, event_type, channel),
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS agent_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    token_prefix TEXT,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    allowed_read_paths_json TEXT NOT NULL DEFAULT '[]',
    allowed_write_paths_json TEXT NOT NULL DEFAULT '[]',
    allowed_warehouse_codes_json TEXT NOT NULL DEFAULT '[]',
    rate_limit INTEGER,
    bound_actor_id INTEGER REFERENCES users(id)
);

-- 企微 Bot 管理配置台（Issue #79 PR1）：键值对，UI 只写配置值。
-- 键：tool.<name> / llm.reasoning_effort / write.allowed_userids。
CREATE TABLE IF NOT EXISTS bot_agent_config (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT,
    updated_by TEXT
);

-- 登录爆破锁定（P0-4）：按 (ip, username) 记失败计数与锁定到期时间。
-- 时间一律 UTC naive（rate_limit_pure 约定），与进程时区无关。
CREATE TABLE IF NOT EXISTS login_throttle (
    ip TEXT NOT NULL,
    username TEXT NOT NULL,
    failed_count INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ip, username)
);

-- Cross-warehouse recipe publishing (R&D → storefronts).
-- Versioned with draft → published lifecycle.
CREATE TABLE IF NOT EXISTS recipe_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_type TEXT NOT NULL,            -- 'ic_recipe' | 'recipe'
    recipe_id INTEGER NOT NULL,           -- id in source warehouse
    source_warehouse_code TEXT NOT NULL,
    version INTEGER NOT NULL,             -- 1, 2, 3...
    status TEXT NOT NULL DEFAULT 'draft', -- 'draft' | 'published' | 'superseded'
    snapshot_json TEXT NOT NULL,           -- frozen copy of recipe + BOM + items
    notes TEXT,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    published_at TEXT,
    -- One version number per recipe (within a source warehouse). Without
    -- recipe_id this constraint blocks every other recipe from reaching
    -- the same version number, even though they live in different rows.
    UNIQUE(recipe_type, recipe_id, version)
);
CREATE INDEX IF NOT EXISTS idx_recipe_versions_lookup
    ON recipe_versions(recipe_type, recipe_id, status);

CREATE TABLE IF NOT EXISTS recipe_publish_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_version_id INTEGER NOT NULL,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'pending',  -- 'pending'|'partial'|'complete'|'failed'
    started_by INTEGER,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    target_warehouse_codes_json TEXT NOT NULL,
    FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
);

CREATE TABLE IF NOT EXISTS recipe_publish_event_warehouses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publish_event_id INTEGER NOT NULL,
    warehouse_code TEXT NOT NULL,
    status TEXT NOT NULL,                  -- 'success'|'failed'
    error_message TEXT,
    applied_at TEXT,
    FOREIGN KEY (publish_event_id) REFERENCES recipe_publish_events(id),
    UNIQUE(publish_event_id, warehouse_code)
);

-- Cross-warehouse item / category publishing (R&D → storefronts).
CREATE TABLE IF NOT EXISTS item_publish_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    started_by INTEGER,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    target_warehouse_codes_json TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS item_publish_event_warehouses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publish_event_id INTEGER NOT NULL,
    warehouse_code TEXT NOT NULL,
    status TEXT NOT NULL,
    error_message TEXT,
    applied_at TEXT,
    FOREIGN KEY (publish_event_id) REFERENCES item_publish_events(id)
);

CREATE TABLE IF NOT EXISTS item_publish_event_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publish_event_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    source_warehouse_code TEXT NOT NULL,
    target_warehouse_code TEXT NOT NULL,
    status TEXT NOT NULL,                  -- 'success'|'failed'|'skipped'
    error_message TEXT,
    action TEXT NOT NULL DEFAULT 'overwrite',  -- 'overwrite'|'keep'|'merge'
    FOREIGN KEY (publish_event_id) REFERENCES item_publish_events(id)
);

-- ─────────────────────────────────────────────────────────────────────
-- Canonical items (master-data) — Spec docs/2026-10-03-canonical-item-design.md
-- Q1=deny / Q2=open / Q3=deactivate_only / Q4=freeze / Q7=strict
-- ─────────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS canonical_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,             -- 跨仓稳定键（如 PRODUCE_CONSUMABLE）
    name TEXT NOT NULL,                    -- 标准名（如 生产消耗品）
    description TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_canonical_categories_code
    ON canonical_categories(code);

CREATE TABLE IF NOT EXISTS canonical_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER NOT NULL DEFAULT 1,
    canonical_sku TEXT NOT NULL UNIQUE,    -- IC-000001，业务上只读（两阶段写入）
    name TEXT NOT NULL,                    -- 标准名
    category_code TEXT,                    -- 指向 canonical_categories.code（不存 id）
    unit TEXT NOT NULL,                    -- 锁死
    gram_per_unit REAL NOT NULL DEFAULT 0, -- 锁死
    aux_unit TEXT,                         -- 锁死
    aux_rate REAL NOT NULL DEFAULT 0,      -- 锁死
    selling_price REAL,                    -- Q6=canonical_managed 时使用
    unit_cost REAL,                        -- Q6=canonical_managed 时使用
    barcode TEXT,                          -- P0 不下发，留在主数据侧
    status TEXT NOT NULL DEFAULT 'active', -- 'active'|'inactive' (Q3)
    created_from TEXT NOT NULL DEFAULT 'rd_manual', -- 'rd_manual'|'rd_publish'|'claim_merge'
    created_by INTEGER,                    -- users.id
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_canonical_items_status
    ON canonical_items(status);
CREATE INDEX IF NOT EXISTS idx_canonical_items_category
    ON canonical_items(category_code);

CREATE TABLE IF NOT EXISTS canonical_item_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_id INTEGER NOT NULL,
    alias TEXT NOT NULL,                   -- 归一化前的原始写法
    normalized_alias TEXT,                 -- 归一化后，用于查重
    warehouse_code TEXT,                   -- 空=全局别名；非空=某仓独有
    source TEXT NOT NULL DEFAULT 'system_suggested', -- 'rd_manual'|'storefront_claim'|'system_suggested'
    created_at TEXT NOT NULL,
    FOREIGN KEY (canonical_id) REFERENCES canonical_items(id)
);
CREATE INDEX IF NOT EXISTS idx_canonical_item_aliases_canon
    ON canonical_item_aliases(canonical_id);

CREATE TABLE IF NOT EXISTS canonical_claim_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    warehouse_code TEXT NOT NULL,          -- 申请方
    local_item_id INTEGER,                 -- 申请方仓内 items.id（new_item 时为 NULL）
    local_sku TEXT,                        -- 申请方仓内 sku
    local_name TEXT,                       -- 申请方拟建或拟认领的品项名
    canonical_id INTEGER,                  -- 目标主数据（new_item 时为 NULL）
    local_keep_name TEXT,                  -- 申请方想保留的叫法，空=跟随主数据
    proposed_category_code TEXT,           -- new_item 时建议的品类 code
    proposed_unit TEXT,                    -- new_item 时建议的单位
    request_type TEXT NOT NULL DEFAULT 'claim',  -- 'claim'|'new_item'|'exempt'
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'pending',-- 'pending'|'approved'|'rejected'|'cancelled'
    submitted_by INTEGER,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    review_note TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (canonical_id) REFERENCES canonical_items(id)
);
CREATE INDEX IF NOT EXISTS idx_canonical_claim_requests_status
    ON canonical_claim_requests(status);

CREATE TABLE IF NOT EXISTS canonical_conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_id INTEGER NOT NULL,
    warehouse_code TEXT NOT NULL,
    local_item_id INTEGER NOT NULL,
    publish_event_id INTEGER,
    field TEXT NOT NULL,                   -- 冲突字段名
    conflict_type TEXT NOT NULL,           -- 'value'|'unit_conversion'|'double_bind'
    canonical_value TEXT,                  -- 下发值
    local_value TEXT,                      -- 门店本地值
    last_synced_value TEXT,                -- 上次下发值
    status TEXT NOT NULL DEFAULT 'open',   -- 'open'|'resolved_keep_local'|'resolved_accept_canonical'|'waived'
    resolution_note TEXT,
    resolved_by INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY (canonical_id) REFERENCES canonical_items(id)
);
CREATE INDEX IF NOT EXISTS idx_canonical_conflicts_status
    ON canonical_conflicts(status, warehouse_code);

CREATE TABLE IF NOT EXISTS canonical_publish_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'pending', -- 'pending'|'partial'|'complete'|'failed'
    started_by INTEGER,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    target_warehouse_codes_json TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    backup_paths_json TEXT                -- 措施①：记录本事件触发的备份路径
);
CREATE INDEX IF NOT EXISTS idx_canonical_publish_events_status
    ON canonical_publish_events(status, started_at);

CREATE TABLE IF NOT EXISTS canonical_publish_event_warehouses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publish_event_id INTEGER NOT NULL,
    warehouse_code TEXT NOT NULL,
    status TEXT NOT NULL,                  -- 'success'|'failed'|'partial_conflict'
    error_message TEXT,
    applied_at TEXT,
    FOREIGN KEY (publish_event_id) REFERENCES canonical_publish_events(id),
    UNIQUE(publish_event_id, warehouse_code)
);

CREATE TABLE IF NOT EXISTS canonical_publish_event_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publish_event_id INTEGER NOT NULL,
    canonical_id INTEGER NOT NULL,
    target_warehouse_code TEXT NOT NULL,
    local_item_id INTEGER,                 -- 命中/新建的仓内 items.id
    status TEXT NOT NULL,                  -- 'success'|'failed'|'conflict'|'skipped'
    applied_fields_json TEXT,              -- 实际写入的字段
    skipped_fields_json TEXT,              -- 因冲突冻结的字段
    error_message TEXT,
    FOREIGN KEY (publish_event_id) REFERENCES canonical_publish_events(id)
);
CREATE INDEX IF NOT EXISTS idx_canonical_publish_event_items_event
    ON canonical_publish_event_items(publish_event_id);

-- ============================================================
-- 门店订货（Store Ordering）跨仓数据模型
-- ============================================================

-- 购物车：每个门店用户在同一门店下只有一个购物车
CREATE TABLE IF NOT EXISTS store_order_carts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    store_warehouse_code TEXT NOT NULL,
    dc_warehouse_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (user_id, store_warehouse_code),
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (store_warehouse_code) REFERENCES warehouses(code),
    FOREIGN KEY (dc_warehouse_code) REFERENCES warehouses(code)
);

CREATE INDEX IF NOT EXISTS idx_store_order_carts_user
    ON store_order_carts(user_id, store_warehouse_code);

-- 购物车明细：以 canonical_id 为跨仓统一键
CREATE TABLE IF NOT EXISTS store_order_cart_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cart_id INTEGER NOT NULL,
    canonical_id INTEGER NOT NULL,
    quantity REAL NOT NULL,
    unit TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (cart_id) REFERENCES store_order_carts(id) ON DELETE CASCADE,
    FOREIGN KEY (canonical_id) REFERENCES canonical_items(id)
);

CREATE INDEX IF NOT EXISTS idx_store_order_cart_items_cart
    ON store_order_cart_items(cart_id);

-- 订单主表
CREATE TABLE IF NOT EXISTS store_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT NOT NULL UNIQUE,
    store_warehouse_code TEXT NOT NULL,
    dc_warehouse_code TEXT NOT NULL,
    -- 单据流向：store_order = 门店发起订货（默认）；dc_transfer = 总仓发起调货。
    -- 调货单复用同一套明细 / 发货批次 / 收货流水 / 状态历史，仅流向与审批
    -- 环节不同（调货无 pending 审批，创建即 approved）。见 docs/2026-10-19-dc-transfer-design.md
    flow_type TEXT NOT NULL DEFAULT 'store_order',
    status TEXT NOT NULL DEFAULT 'pending',
    requested_by INTEGER NOT NULL,
    expected_delivery_date TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_by INTEGER,
    approved_at TEXT,
    approved_note TEXT,
    shipped_by INTEGER,
    shipped_at TEXT,
    delivered_at TEXT,
    cancelled_by INTEGER,
    cancelled_at TEXT,
    cancel_reason TEXT,
    FOREIGN KEY (store_warehouse_code) REFERENCES warehouses(code),
    FOREIGN KEY (dc_warehouse_code) REFERENCES warehouses(code),
    FOREIGN KEY (requested_by) REFERENCES users(id),
    FOREIGN KEY (approved_by) REFERENCES users(id),
    FOREIGN KEY (shipped_by) REFERENCES users(id),
    FOREIGN KEY (cancelled_by) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_store_orders_store
    ON store_orders(store_warehouse_code, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_store_orders_dc
    ON store_orders(dc_warehouse_code, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_store_orders_created
    ON store_orders(created_at DESC);

-- 订单明细
CREATE TABLE IF NOT EXISTS store_order_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    canonical_id INTEGER NOT NULL,
    dc_item_id INTEGER,                 -- 配送中心仓内 items.id（出库时回填）
    store_item_id INTEGER,              -- 门店仓内 items.id（用于收货/入库，P0 仅记录）
    source_warehouse_code TEXT,          -- 提交时固化的行来源仓
    ship_op_no TEXT,                     -- 最近一次发货操作号（幂等守卫）
    quantity REAL NOT NULL,             -- 订货数量（基础单位）
    unit TEXT NOT NULL,
    fulfilled_quantity REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending', -- pending / fulfilled / partial / cancelled
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES store_orders(id) ON DELETE CASCADE,
    FOREIGN KEY (canonical_id) REFERENCES canonical_items(id)
);

CREATE INDEX IF NOT EXISTS idx_store_order_items_order
    ON store_order_items(order_id);

-- 订单状态历史
CREATE TABLE IF NOT EXISTS store_order_status_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    actor_id INTEGER,
    note TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES store_orders(id) ON DELETE CASCADE,
    FOREIGN KEY (actor_id) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_store_order_status_history_order
    ON store_order_status_history(order_id, created_at DESC);

-- 配送记录
CREATE TABLE IF NOT EXISTS store_order_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    delivery_no TEXT NOT NULL UNIQUE,
    warehouse_code TEXT,                -- 本批次实际发货仓
    shipped_by INTEGER,
    shipped_at TEXT NOT NULL,
    delivered_at TEXT,
    tracking_note TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES store_orders(id) ON DELETE CASCADE,
    FOREIGN KEY (shipped_by) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_store_order_deliveries_order
    ON store_order_deliveries(order_id);

-- ============================================================
-- 门店订货收货（Store Order Receiving）—— v2 P0
-- 多次部分收货：fulfilled_quantity 累计；全部收齐 → delivered
-- ============================================================
CREATE TABLE IF NOT EXISTS store_order_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    order_item_id INTEGER NOT NULL,
    quantity REAL NOT NULL,
    received_by INTEGER NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    -- 收货幂等键 = f'{op_no}:{order_item_id}'（多仓履约 Task 6，§7 勘误约定）
    op_no TEXT UNIQUE,
    -- 0 = master 已落 receipt、门店库加库未回写；1 = 已入库完成
    applied INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (order_id) REFERENCES store_orders(id) ON DELETE CASCADE,
    FOREIGN KEY (order_item_id) REFERENCES store_order_items(id) ON DELETE CASCADE,
    FOREIGN KEY (received_by) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_store_order_receipts_order
    ON store_order_receipts(order_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_store_order_receipts_item
    ON store_order_receipts(order_item_id, created_at DESC);

-- ============================================================
-- 付款凭证（Issue #135）
-- 门店提交订单时随单上传，财务/DC 审批时查看。
-- 文件落 config.PAYMENT_PROOF_DIR/<order_id>/<uuid>.<ext>，表里只存文件名，
-- 不存绝对路径 —— 蓝绿两实例共用 BASE_DIR，换机器/换目录不影响已有记录。
-- ============================================================
CREATE TABLE IF NOT EXISTS store_order_payment_proofs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    stored_name TEXT NOT NULL,          -- 磁盘文件名（uuid.ext），杜绝路径穿越
    original_name TEXT NOT NULL,        -- 上传时的原始文件名，仅用于展示
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    uploaded_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES store_orders(id) ON DELETE CASCADE,
    FOREIGN KEY (uploaded_by) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_store_order_payment_proofs_order
    ON store_order_payment_proofs(order_id, created_at);

-- ============================================================
-- 权限精细化（Permission Granularity）—— Phase 3
-- 5 张表：permissions / roles / role_permissions / permission_routes /
--         approval_policies。全部 CREATE TABLE IF NOT EXISTS：对存量
-- master.db 是 no-op 追加（不触发旧列迁移分支）。
-- 播种（幂等）由 init_master_db()::_seed_permissions_and_roles 完成。
-- 依据：docs/2026-10-12-permission-architecture.md §3.2（ADR-002/004/005）。
-- ============================================================

-- 权限点词汇表。code 是跨 Web/MCP 的稳定键；risk 供 UI 分级高亮与测试断言。
CREATE TABLE IF NOT EXISTS permissions (
    code        TEXT PRIMARY KEY,                -- 'order.approve' / 'report.cost.view'
    category    TEXT NOT NULL,                   -- order|stock|item|report|admin
    description TEXT NOT NULL,                   -- 中文可读（UI 矩阵展示）
    risk        TEXT NOT NULL DEFAULT 'normal',  -- normal|sensitive|critical
    created_at  TEXT NOT NULL
);

-- 角色。内置 5 个（staff/manager/admin/viewer/finance）is_builtin=1；
-- 未来自定义角色 is_builtin=0 且 tenant 级。rank 仅为 require_role 兼容层
-- 服务（映射 config.ROLE_RANK）；旁支角色（viewer/finance）rank 为 NULL。
CREATE TABLE IF NOT EXISTS roles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL,                -- 'staff'|'manager'|'admin'|'viewer'|'finance'
    tenant_id  INTEGER NOT NULL DEFAULT 1,
    name       TEXT NOT NULL,                -- 中文显示名
    is_builtin INTEGER NOT NULL DEFAULT 0,
    rank       INTEGER,                      -- 1/2/3（仅阶梯三包）；旁支为 NULL
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, code)
);

-- 角色 = 权限点集合。内置包由 permissions_manifest.ROLE_PACKAGES 幂等播种。
CREATE TABLE IF NOT EXISTS role_permissions (
    role_id         INTEGER NOT NULL,
    permission_code TEXT NOT NULL,
    PRIMARY KEY (role_id, permission_code),
    FOREIGN KEY (role_id) REFERENCES roles(id),
    FOREIGN KEY (permission_code) REFERENCES permissions(code)
);

-- 权限点 → HTTP 路由映射（Web 守卫与 MCP path ACL 共用词汇表）。见 ADR-004。
-- Phase 3 仅建表，Phase B 由路由覆盖测试驱动填充（避免在此凭空造 pattern 漂移）。
CREATE TABLE IF NOT EXISTS permission_routes (
    permission_code TEXT NOT NULL,
    method          TEXT NOT NULL,           -- 'GET'|'POST'|'PATCH'|'DELETE'|'*'
    path_pattern    TEXT NOT NULL,           -- '/store-ordering/orders/*'（glob，复用 path_matches）
    PRIMARY KEY (permission_code, method, path_pattern)
);

-- Phase 3 扩展点（本期空表，未接线 —— 见 ADR-005）。
CREATE TABLE IF NOT EXISTS approval_policies (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id             INTEGER NOT NULL DEFAULT 1,
    scope                 TEXT NOT NULL,      -- 动作标识，如 'order.submit'
    warehouse_code        TEXT,               -- NULL = 全租户
    min_amount            REAL,               -- 区间下界（含），NULL = 无下界
    max_amount            REAL,               -- 区间上界，NULL = 无上界
    required_permission   TEXT NOT NULL,      -- 命中后所需权限点
    step                  INTEGER NOT NULL DEFAULT 1,  -- 多级审批次序
    segregation_of_duties INTEGER NOT NULL DEFAULT 0,  -- 1 = 提交人≠审批人
    created_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approval_policies_lookup
    ON approval_policies(tenant_id, scope, warehouse_code);

-- 采购到货来源核对登记（非采购审批流程）。
-- 行内容是外部可读源（如 WMS 入库单行）、纸质内部凭证或隔离合成源的核对镜像；
-- purchase_receive 入账前必须命中且仓/品项一致，否则拒写。
CREATE TABLE IF NOT EXISTS inbound_source_lines (
    doc_no          TEXT NOT NULL,
    line_no         TEXT NOT NULL,
    warehouse_code  TEXT NOT NULL,
    item_id         INTEGER NOT NULL,
    source_kind     TEXT NOT NULL,           -- external_mirror | paper_voucher | synthetic
    expected_qty    REAL,                   -- 基位最大可收量；NULL = 不设上限
    source_qty      REAL,                   -- 外部原单数量（审计）
    source_unit     TEXT,                   -- 外部原单单位（审计）
    source_ref      TEXT,                   -- 外部原单回查标识（如 WMS doc）
    note            TEXT,
    created_by      INTEGER,                -- 核对登记人 users.id
    created_at      TEXT NOT NULL,
    updated_by      INTEGER,
    updated_at      TEXT,
    PRIMARY KEY (doc_no, line_no)
);
CREATE INDEX IF NOT EXISTS idx_inbound_source_lines_wh
    ON inbound_source_lines(warehouse_code, doc_no);

-- 供应商与采购单（Gene 日常商业单据；不含审批/支付授权）。
-- 供应商按仓登记启用：UNIQUE(tenant_id, warehouse_code, code)；禁止虚构默认供应商。
CREATE TABLE IF NOT EXISTS suppliers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id       INTEGER NOT NULL DEFAULT 1,
    warehouse_code  TEXT NOT NULL,
    code            TEXT NOT NULL,
    name            TEXT NOT NULL,
    source_ref      TEXT NOT NULL,           -- 核准来源引用（咨询/决定号等；禁止空）
    is_active       INTEGER NOT NULL DEFAULT 1,
    created_by      INTEGER,
    created_at      TEXT NOT NULL,
    updated_by      INTEGER,
    updated_at      TEXT,
    UNIQUE (tenant_id, warehouse_code, code)
);
-- idx_suppliers_wh_active 在 init_master_db 迁移段创建：存量无 warehouse_code
-- 的旧表上，MASTER_SCHEMA 里立刻建索引会在重建前炸（CREATE TABLE IF NOT EXISTS 是空操作）。
CREATE TABLE IF NOT EXISTS purchase_orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    po_no           TEXT NOT NULL UNIQUE,
    supplier_id     INTEGER NOT NULL,
    warehouse_code  TEXT NOT NULL,
    status          TEXT NOT NULL,          -- draft | submitted | void
    note            TEXT,
    created_by      INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    updated_by      INTEGER,
    updated_at      TEXT,
    submitted_at    TEXT,
    voided_at       TEXT,
    FOREIGN KEY (supplier_id) REFERENCES suppliers(id)
);
CREATE INDEX IF NOT EXISTS idx_purchase_orders_wh_status
    ON purchase_orders(warehouse_code, status, created_at);
CREATE TABLE IF NOT EXISTS purchase_order_lines (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    po_id       INTEGER NOT NULL,
    line_no     TEXT NOT NULL,
    item_id     INTEGER NOT NULL,
    quantity    REAL NOT NULL,
    unit        TEXT NOT NULL,
    factor      REAL NOT NULL DEFAULT 1,
    unit_cost   REAL,
    note        TEXT,
    UNIQUE (po_id, line_no),
    FOREIGN KEY (po_id) REFERENCES purchase_orders(id)
);

-- ---------------------------------------------------------------------------
-- 用户反馈 / 问题提单（2026-10-17）
-- 系统级数据 → master.db：反馈描述的是「这套系统用起来哪里不对」，
-- 与具体仓库的业务数据无关，跨仓可见才符合运维语义。
-- status 生命周期（2026-10-25 起为二审制）：
--   open ─（一审通过）→ analyzing ─（分析完成）→ analyzed ─（二审确认）→ dispatched
--            │                      └─（分析失败）→ open（可重试 / 模板兜底）
--            └─（管理员判定不重要）→ ignored
--   两个终态：ignored / dispatched。真解决了以 Gitea Issue closed 为准，不设「已解决」态。
-- 详见 docs/ARCHITECTURE.md §3.10（反馈闭环）。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS feedback_tickets (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_no      TEXT NOT NULL UNIQUE,           -- FB-YYYYMMDD-NNNN
    user_id        INTEGER NOT NULL,
    warehouse_code TEXT,                           -- 提交时所在仓（可空）
    page_path      TEXT,                           -- 出问题的页面路径（可空）
    category       TEXT NOT NULL DEFAULT 'other',  -- bug|usability|data|other
    title          TEXT NOT NULL,
    body           TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'open',   -- open|analyzing|analyzed|ignored|dispatched
    issue_number   INTEGER,                        -- Gitea Issue 编号（派发后写入）
    issue_url      TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    handled_by     INTEGER,                        -- 处理人 user_id
    handled_at     TEXT,
    -- 二审制（2026-10-25）：一审通过后的 LLM 预分析结果与 Issue 草稿。
    analysis_text      TEXT,   -- 分析 JSON（结构见 feedback_analysis_pure 文档）
    analysis_error     TEXT,   -- 最近一次分析失败原因（退回 open 时写入，供重试判断）
    analysis_model     TEXT,   -- 产出该分析的模型；'template' = 未调模型的兜底
    analysis_at        TEXT,
    analysis_page_path TEXT,   -- 本次分析依据的页面（管理员纠正过的实际页面）
    draft_title        TEXT,   -- 二审编辑器初值（管理员改过的版本优先）
    draft_body         TEXT,
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (handled_by) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_feedback_status_created
    ON feedback_tickets(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_feedback_user_created
    ON feedback_tickets(user_id, created_at DESC);

-- 管理员对反馈的处理评论。dispatched_at 非空 = 该评论是触发派发的那一条
-- （只记时点，Issue 号在 feedback_tickets.issue_number，一票一单不重复派发）。
CREATE TABLE IF NOT EXISTS feedback_comments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    body          TEXT NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    dispatched_at TEXT,
    created_at    TEXT NOT NULL,
    FOREIGN KEY (ticket_id) REFERENCES feedback_tickets(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_feedback_comments_ticket
    ON feedback_comments(ticket_id, id);

-- Narrow private delivery receipt; no business rows or legacy links are rewritten.
-- The DDL is FEEDBACK_DELIVERY_RECEIPTS_DDL below; the master v8 migration
-- imports the same constant, so startup initialization cannot diverge.

-- Owner 拍板队列（2026-10-21）。
-- 闭环：Prod Agent 命中红线 → 登记一行 pending → 企微推反馈通知群 →
-- owner 在 /ops/approvals 点批准/拒绝 → Prod Agent 下次巡检读到 approved 并 merge
-- → 回写 consumed_at / consume_result。
-- 一个 PR 只留一行：返工后重新登记走 ON CONFLICT 重置回 pending，
-- 历史决定由 admin_audit.log 留痕，不在这张表里堆多版本。
CREATE TABLE IF NOT EXISTS owner_approvals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    pr_number      INTEGER NOT NULL,
    pr_title       TEXT    NOT NULL DEFAULT '',
    pr_url         TEXT    NOT NULL DEFAULT '',
    risk_kind      TEXT    NOT NULL DEFAULT '',
    reason         TEXT    NOT NULL DEFAULT '',
    status         TEXT    NOT NULL DEFAULT 'pending',
    decided_by     TEXT,
    decided_at     TEXT,
    decision_note  TEXT,
    consumed_at    TEXT,
    consume_result TEXT,
    notified_at    TEXT,
    created_at     TEXT    NOT NULL,
    UNIQUE (pr_number)
);
CREATE INDEX IF NOT EXISTS idx_owner_approvals_status
    ON owner_approvals(status, id DESC);
"""

# v3 P0 增量：ALTER 必须在 MASTER_SCHEMA 之外，否则 executescript 在已迁移的
# master.db 上会因列已存在而崩溃。沿用 warehouses.warehouse_type 的迁移模式：
# 由 init_master_db() 的 PRAGMA 守卫负责幂等 ALTER。

# 私有反馈送达回执（Issue #162）。注册迁移 master v8 直接导入这份 DDL，
# 启动期建表与显式迁移不会各写一份。
FEEDBACK_DELIVERY_RECEIPTS_DDL = """
CREATE TABLE IF NOT EXISTS feedback_delivery_receipts (
    ticket_id       INTEGER PRIMARY KEY REFERENCES feedback_tickets(id),
    provider        TEXT NOT NULL CHECK(provider = 'github'),
    host            TEXT NOT NULL CHECK(host = 'github.com'),
    repository_id   INTEGER NOT NULL CHECK(repository_id = 1449125557),
    repository      TEXT NOT NULL CHECK(repository = 'DUIDUI-Studio/DailyCheck-ops'),
    kind            TEXT NOT NULL CHECK(kind = 'issue'),
    request_id      TEXT NOT NULL UNIQUE,
    draft_sha256    TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    payload_sha256  TEXT NOT NULL,
    admin_id        INTEGER NOT NULL REFERENCES users(id),
    comment_id      INTEGER REFERENCES feedback_comments(id),
    state           TEXT NOT NULL CHECK(state IN ('ready','sending','uncertain','blocked','linked')),
    owner           TEXT,
    generation      INTEGER NOT NULL DEFAULT 0,
    lease_until     REAL NOT NULL DEFAULT 0,
    remote_id       INTEGER,
    remote_number   INTEGER,
    remote_url      TEXT,
    updated_at      TEXT NOT NULL
)
"""

MCP_POLICY_DDL = (
    """
    CREATE TABLE IF NOT EXISTS mcp_policy_presets (
        name TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version > 0),
        grants_json TEXT NOT NULL,
        created_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        disabled_by INTEGER REFERENCES users(id),
        disabled_at TEXT,
        CHECK ((disabled_by IS NULL) = (disabled_at IS NULL)),
        PRIMARY KEY (name, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mcp_policy_bindings (
        token_id INTEGER PRIMARY KEY REFERENCES agent_tokens(id),
        preset_name TEXT NOT NULL,
        preset_version INTEGER NOT NULL CHECK (typeof(preset_version) = 'integer' AND preset_version > 0),
        grants_json TEXT NOT NULL,
        warehouse_codes_json TEXT NOT NULL,
        confirmation_id TEXT NOT NULL UNIQUE,
        created_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        revoked_by INTEGER REFERENCES users(id),
        revoked_at TEXT,
        CHECK ((revoked_by IS NULL) = (revoked_at IS NULL)),
        FOREIGN KEY (preset_name, preset_version) REFERENCES mcp_policy_presets(name, version)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS mcp_policy_preset_version_immutable
    BEFORE UPDATE OF name, version, grants_json, created_by, created_at ON mcp_policy_presets
    BEGIN
        SELECT RAISE(ABORT, 'MCP preset versions are immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS mcp_policy_binding_immutable
    BEFORE UPDATE OF token_id, preset_name, preset_version, grants_json,
                     warehouse_codes_json, confirmation_id, created_by, created_at ON mcp_policy_bindings
    BEGIN
        SELECT RAISE(ABORT, 'MCP policy bindings are immutable');
    END
    """,
)

MASTER_SCHEMA += DELIVERY_ITEMS_DDL + ";\n" + ITEM_ROUTING_DDL + ";\n"
MASTER_SCHEMA += FEEDBACK_DELIVERY_RECEIPTS_DDL + ";\n"
MASTER_SCHEMA += ";\n".join(MCP_POLICY_DDL + ROUTING_DDL) + ";\n"

# P1 RD center: SOP/allergen/food-safety, per-store adoption, trials, inspection.
RD_P1_DDL = """
CREATE TABLE IF NOT EXISTS recipe_sop_bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_version_id INTEGER NOT NULL UNIQUE,
    sop_code TEXT NOT NULL,
    sop_version INTEGER NOT NULL,
    content_summary TEXT,
    allergens_json TEXT NOT NULL DEFAULT '[]',
    food_safety_signed_by INTEGER,
    food_safety_signed_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
);

CREATE TABLE IF NOT EXISTS store_recipe_adoptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_version_id INTEGER NOT NULL,
    warehouse_code TEXT NOT NULL,
    config_status TEXT NOT NULL DEFAULT 'configured',
    configured_at TEXT NOT NULL,
    configured_by INTEGER,
    ack_status TEXT NOT NULL DEFAULT 'pending',
    ack_by INTEGER,
    ack_at TEXT,
    training_completed_at TEXT,
    pending_reasons_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE(recipe_version_id, warehouse_code),
    FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
);

CREATE TABLE IF NOT EXISTS recipe_trial_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_version_id INTEGER NOT NULL,
    batch_code TEXT NOT NULL,
    ingredients_json TEXT NOT NULL,
    target_yield_kg REAL,
    actual_yield_kg REAL,
    blind_score REAL,
    deviation_note TEXT,
    disposition TEXT,
    change_reason TEXT,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
);

CREATE TABLE IF NOT EXISTS store_inspection_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_version_id INTEGER NOT NULL,
    warehouse_code TEXT NOT NULL,
    finding TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    resulting_version_id INTEGER,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (recipe_version_id) REFERENCES recipe_versions(id)
);
"""
MASTER_SCHEMA += RD_P1_DDL + ";\n"

# Mirrors the schema that app.py shipped pre-refactor. Audit_log is new.
WAREHOUSE_SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    category_id INTEGER NOT NULL,
    quantity REAL NOT NULL DEFAULT 0,
    safety_stock REAL NOT NULL DEFAULT 0,
    unit TEXT NOT NULL DEFAULT '件',
    unit_cost REAL NOT NULL DEFAULT 0,
    gram_per_unit REAL NOT NULL DEFAULT 0,
    aux_unit TEXT,
    aux_rate REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (category_id) REFERENCES categories(id)
);

CREATE TABLE IF NOT EXISTS stock_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    delta REAL NOT NULL,
    note TEXT,
    op_no TEXT,                         -- 外部发货/收货操作号
    created_at TEXT NOT NULL,
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE TABLE IF NOT EXISTS stocktakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    previous_quantity REAL NOT NULL,
    actual_quantity REAL NOT NULL,
    diff REAL NOT NULL,
    batch_id INTEGER,
    created_at TEXT NOT NULL,
    note TEXT,
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE TABLE IF NOT EXISTS stocktake_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    rolled_back INTEGER NOT NULL DEFAULT 0,
    loss_req_ids TEXT
);

CREATE TABLE IF NOT EXISTS restock_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    requested_quantity REAL NOT NULL,
    reason TEXT,
    status TEXT NOT NULL DEFAULT '提交',
    created_at TEXT NOT NULL,
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE TABLE IF NOT EXISTS outbound_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    requested_quantity REAL NOT NULL,
    reason TEXT,
    status TEXT NOT NULL DEFAULT '提交',
    rolled_back INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE TABLE IF NOT EXISTS adjustment_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    adjusted_quantity REAL NOT NULL,
    reason TEXT,
    rolled_back INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE TABLE IF NOT EXISTS daily_revenue (
    date TEXT NOT NULL PRIMARY KEY,
    amount REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    username TEXT,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id INTEGER,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    unit TEXT NOT NULL DEFAULT '件',
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS product_bom (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    qty_per_unit REAL NOT NULL,
    UNIQUE(product_id, item_id),
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE TABLE IF NOT EXISTS production_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    output_qty REAL NOT NULL,
    note TEXT,
    rolled_back INTEGER NOT NULL DEFAULT 0,
    created_by TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (product_id) REFERENCES products(id)
);

CREATE TABLE IF NOT EXISTS production_run_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    planned_qty REAL NOT NULL,
    actual_qty REAL NOT NULL,
    FOREIGN KEY (run_id) REFERENCES production_runs(id) ON DELETE CASCADE,
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE INDEX IF NOT EXISTS idx_prun_created ON production_runs(created_at);
CREATE INDEX IF NOT EXISTS idx_pruni_run ON production_run_items(run_id);

CREATE TABLE IF NOT EXISTS ic_recipes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    note TEXT,
    output_unit TEXT NOT NULL DEFAULT 'g',
    output_qty REAL NOT NULL DEFAULT 100,
    sale_price REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ic_recipe_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ic_recipe_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    qty_per_unit REAL NOT NULL,
    UNIQUE(ic_recipe_id, item_id),
    FOREIGN KEY (ic_recipe_id) REFERENCES ic_recipes(id) ON DELETE CASCADE,
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE TABLE IF NOT EXISTS recipes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    note TEXT,
    output_unit TEXT NOT NULL DEFAULT '件',
    output_qty REAL NOT NULL DEFAULT 1,
    sale_price REAL NOT NULL DEFAULT 0,
    sale_price_updated_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recipe_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_id INTEGER NOT NULL,
    source_type TEXT NOT NULL,
    item_id INTEGER,
    ic_recipe_id INTEGER,
    qty_per_unit REAL NOT NULL,
    CHECK (source_type IN ('item', 'ic_recipe')),
    CHECK (
        (source_type = 'item' AND item_id IS NOT NULL AND ic_recipe_id IS NULL)
     OR (source_type = 'ic_recipe' AND ic_recipe_id IS NOT NULL AND item_id IS NULL)
    ),
    FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_recipe_items_recipe ON recipe_items(recipe_id);
CREATE INDEX IF NOT EXISTS idx_ic_recipe_items_ic_recipe ON ic_recipe_items(ic_recipe_id);

-- ─────────────────────────────────────────────────────────────────────
-- 品项级误差台账（v4，2026-10-20）
-- 设计：docs/2026-10-20-production-loss-design.md §9
--
-- 一行 = 一个品项在某一层（L0~L3）的一次误差事件 + 一条归因判定。
-- `item_sku` 而非 `item_id` 是刻意的：db/clone.py / db/import_items.py 重建
-- 库时 items.id 会变，历史误差条目会整体错位；sku 是 UNIQUE NOT NULL 的
-- 业务长期键（5 仓实测 516 行、0 空、0 重复）。
-- 名称/单位/成本一律快照，不实时 join —— 品项改名或调价后判定理由仍可复现。
-- `value_state` 区分「金额已核算」与「该品项无成本、仅计量」，
-- 后者绝不能以 0 元混进金额合计。
-- ─────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS item_loss_ledger (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    warehouse_code    TEXT NOT NULL,
    item_sku          TEXT NOT NULL,
    canonical_sku     TEXT,
    item_name         TEXT NOT NULL,
    category_name     TEXT,
    unit              TEXT NOT NULL DEFAULT '',
    unit_cost         REAL NOT NULL DEFAULT 0,

    layer             TEXT NOT NULL,
    source_table      TEXT NOT NULL,
    source_id         INTEGER NOT NULL,
    run_id            INTEGER,
    batch_id          INTEGER,
    event_at          TEXT NOT NULL,

    err_qty           REAL NOT NULL,
    err_value         REAL NOT NULL,
    delta_sign        INTEGER NOT NULL DEFAULT -1,

    cause_primary     TEXT NOT NULL,
    cause_secondary   TEXT,
    cause_code        TEXT NOT NULL,
    confidence        REAL NOT NULL DEFAULT 0,
    evidence_json     TEXT NOT NULL DEFAULT '{}',
    reason_text       TEXT NOT NULL DEFAULT '',

    self_reversed     INTEGER NOT NULL DEFAULT 0,
    value_state       TEXT NOT NULL DEFAULT 'deployed',
    resolved          INTEGER NOT NULL DEFAULT 0,
    resolved_by       TEXT,
    resolved_at       TEXT,
    detected_at       TEXT NOT NULL,

    UNIQUE (warehouse_code, layer, source_table, source_id, cause_code)
);
CREATE INDEX IF NOT EXISTS idx_ledger_sku
    ON item_loss_ledger(warehouse_code, item_sku);
CREATE INDEX IF NOT EXISTS idx_ledger_event
    ON item_loss_ledger(event_at);
CREATE INDEX IF NOT EXISTS idx_ledger_cause
    ON item_loss_ledger(cause_primary);
"""


def init_master_db() -> None:
    """Create the master.db schema if it does not exist yet.

    Also runs idempotent column-add migrations on pre-existing tables
    (CREATE TABLE IF NOT EXISTS is a no-op for an existing table, so
    any columns added in newer releases must be ALTERed here).
    Safe to call on every app startup — every check is gated by a
    PRAGMA table_info lookup so the ALTER only runs when needed.

    The whole body is serialized behind an advisory file lock (fcntl
    flock). gunicorn boots multiple workers concurrently, each of which
    calls this from create_app(); without the lock, two workers can both
    pass the PRAGMA table_info check and then both issue the same
    ALTER TABLE ADD COLUMN, crashing the loser with
    "duplicate column name" (issue #9). The lock is held only for the
    milliseconds it takes to run the migration, so it has no impact on
    steady-state runtime.
    """
    WAREHOUSE_DB_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = Path(tempfile.gettempdir()) / "dailycheck-init-master.lock"
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            with closing(sqlite3.connect(MASTER_DB)) as conn:
                conn.executescript(MASTER_SCHEMA)
                # Idempotent column migrations for tables that pre-date these columns.
                wh_cols = {r[1] for r in conn.execute("PRAGMA table_info(warehouses)").fetchall()}
                if "warehouse_type" not in wh_cols:
                    conn.execute(
                        "ALTER TABLE warehouses ADD COLUMN warehouse_type TEXT "
                        "NOT NULL DEFAULT 'storefront'"
                    )

                # 登录后恢复上次仓库（深链体验）：存量 master.db 补列。
                # 无默认值 —— NULL 自然表示「没选过」，无需回填。
                user_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(users)"
                    ).fetchall()
                }
                if "last_warehouse_id" not in user_cols:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN last_warehouse_id INTEGER"
                    )

                # v3 P0: store_order_items.shipped_quantity (partial-ship accumulator).
                # SQLite 没有 ADD COLUMN IF NOT EXISTS，用 PRAGMA 守卫做幂等迁移。
                soi_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(store_order_items)"
                    ).fetchall()
                }
                if "shipped_quantity" not in soi_cols:
                    conn.execute(
                        "ALTER TABLE store_order_items ADD COLUMN "
                        "shipped_quantity REAL NOT NULL DEFAULT 0"
                    )

                # v3.1: store_orders.shipping_fee（运费，submit 时锁定）。
                so_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(store_orders)"
                    ).fetchall()
                }
                if "shipping_fee" not in so_cols:
                    conn.execute(
                        "ALTER TABLE store_orders ADD COLUMN "
                        "shipping_fee REAL NOT NULL DEFAULT 0"
                    )

                # 2026-10-19: store_orders.flow_type（单据流向）。
                # 老库一律按门店订货单回填；调货单为新写入，无需数据迁移。
                if "flow_type" not in so_cols:
                    conn.execute(
                        "ALTER TABLE store_orders ADD COLUMN "
                        "flow_type TEXT NOT NULL DEFAULT 'store_order'"
                    )

                # 索引必须建在 ALTER 之后：legacy master 的 store_orders 没有
                # flow_type 列，若把该 CREATE INDEX 写进 MASTER_SCHEMA，
                # executescript 会在补列之前执行并直接报 no such column。
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_store_orders_flow "
                    "ON store_orders(flow_type, status, created_at DESC)"
                )

                # v3.1: shipping_rules 表（全局运费规则，admin 配置）。
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS shipping_rules (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        base_fee REAL NOT NULL DEFAULT 0,
                        pct_fee REAL NOT NULL DEFAULT 0,
                        active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )"""
                )

                # P0-4: agent_tokens.rate_limit（per-token MCP 配额/分钟，
                # NULL = 用 rate_limit_pure.MCP_DEFAULT_RATE_LIMIT）。
                at_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(agent_tokens)"
                    ).fetchall()
                }
                if "rate_limit" not in at_cols:
                    conn.execute(
                        "ALTER TABLE agent_tokens ADD COLUMN rate_limit INTEGER"
                    )

                # Phase 3: agent_tokens.permission_codes_json（Bearer token 的
                # 权限点绑定，Phase B 让 MCP 校验与 Web 共用词汇表）。
                # 可空：NULL = legacy 路径 ACL（allowed_*_paths_json 老行为）。
                at_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(agent_tokens)"
                    ).fetchall()
                }
                if "permission_codes_json" not in at_cols:
                    conn.execute(
                        "ALTER TABLE agent_tokens ADD COLUMN permission_codes_json TEXT"
                    )

                # Gene order-ops：经典写 token 绑定非管理员操作者（缺绑/吊销/不一致拒写）。
                at_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(agent_tokens)"
                    ).fetchall()
                }
                if "bound_actor_id" not in at_cols:
                    conn.execute(
                        "ALTER TABLE agent_tokens ADD COLUMN bound_actor_id INTEGER "
                        "REFERENCES users(id)"
                    )

                # P0-4: login_throttle 表（登录爆破锁定，见 MASTER_SCHEMA 注释）。
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS login_throttle (
                        ip TEXT NOT NULL,
                        username TEXT NOT NULL,
                        failed_count INTEGER NOT NULL DEFAULT 0,
                        locked_until TEXT,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (ip, username)
                    )"""
                )

                # P0-1 多租户 PoC：存量表补 tenant_id（默认 1 = 存量单租户）。
                for table in ("users", "warehouses", "canonical_items"):
                    cols = {
                        r[1] for r in conn.execute(
                            f"PRAGMA table_info({table})"
                        ).fetchall()
                    }
                    if cols and "tenant_id" not in cols:
                        conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN "
                            "tenant_id INTEGER NOT NULL DEFAULT 1"
                        )

                # v2 账号管理（feat/user-admin-v2）：users.is_active 启停开关。
                # 与 items.is_active 同语义：停用行从登录/选择点排除，历史记录全保留。
                # 索引：列表筛选常用 (tenant_id, is_active) 组合，加复合索引加速。
                u_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()
                }
                if u_cols and "is_active" not in u_cols:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN "
                        "is_active INTEGER NOT NULL DEFAULT 1"
                    )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_users_tenant_active "
                    "ON users(tenant_id, is_active)"
                )

                # recipe_versions UNIQUE constraint fix.
                # The original schema had UNIQUE(recipe_type,
                # source_warehouse_code, version) — missing recipe_id — so
                # two recipes in the same source warehouse could never share a
                # version number, which blocked creating a draft for any
                # recipe after the first. The correct constraint is
                # (recipe_type, recipe_id, version). SQLite can't DROP a
                # UNIQUE in-place, so we rebuild the table when the wrong
                # auto-index exists.
                rv_indexes = [
                    r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='index' AND tbl_name='recipe_versions'"
                    ).fetchall()
                ]
                if "sqlite_autoindex_recipe_versions_1" in rv_indexes:
                    # Find which columns the auto-index covers. sql is None
                    # for auto-indexes (defined by UNIQUE clause); query the
                    # columns directly via pragma_index_info.
                    auto_cols = [
                        r[2] for r in conn.execute(
                            "PRAGMA index_info('sqlite_autoindex_recipe_versions_1')"
                        ).fetchall()
                    ]
                    needs_rebuild = auto_cols != ["recipe_type", "recipe_id", "version"]
                    if needs_rebuild:
                        # Backup → rebuild → swap. Safe because the new
                        # table is the same shape; we just change the UNIQUE.
                        conn.executescript("""
                            CREATE TABLE IF NOT EXISTS recipe_versions_new (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                recipe_type TEXT NOT NULL,
                                recipe_id INTEGER NOT NULL,
                                source_warehouse_code TEXT NOT NULL,
                                version INTEGER NOT NULL,
                                status TEXT NOT NULL DEFAULT 'draft',
                                snapshot_json TEXT NOT NULL,
                                notes TEXT,
                                created_by INTEGER,
                                created_at TEXT NOT NULL,
                                published_at TEXT,
                                UNIQUE(recipe_type, recipe_id, version)
                            );
                            INSERT INTO recipe_versions_new
                                SELECT * FROM recipe_versions;
                            DROP TABLE recipe_versions;
                            ALTER TABLE recipe_versions_new RENAME TO recipe_versions;
                            CREATE INDEX IF NOT EXISTS idx_recipe_versions_lookup
                                ON recipe_versions(recipe_type, recipe_id, status);
                        """)

                # agent_tokens.token_prefix (indexed lookup): added after the
                # initial release. Legacy rows keep NULL and fall back to a
                # bounded scan in mcp_server.service.auth.authenticate().
                at_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(agent_tokens)"
                    ).fetchall()
                }
                if "token_prefix" not in at_cols:
                    conn.execute("ALTER TABLE agent_tokens ADD COLUMN token_prefix TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_tokens_prefix "
                    "ON agent_tokens(token_prefix)"
                )

                # Gene 采购来源登记：存量 inbound_source_lines 补审计/原单列。
                isl_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(inbound_source_lines)"
                    ).fetchall()
                }
                if isl_cols:
                    for col, decl in (
                        ("source_qty", "REAL"),
                        ("source_unit", "TEXT"),
                        ("source_ref", "TEXT"),
                        ("created_by", "INTEGER"),
                        ("updated_by", "INTEGER"),
                        ("updated_at", "TEXT"),
                    ):
                        if col not in isl_cols:
                            conn.execute(
                                f"ALTER TABLE inbound_source_lines ADD COLUMN {col} {decl}"
                            )

                # Gene 采购：suppliers 按仓登记（warehouse_code + 审计列）。
                # 旧 UNIQUE(tenant_id, code) 无仓列时重建表；空表可直接迁。
                # 索引不得放进 MASTER_SCHEMA 首段：旧表尚无列时 CREATE INDEX 会失败。
                sup_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(suppliers)").fetchall()
                }
                if "id" in sup_cols and "warehouse_code" not in sup_cols:
                    conn.executescript(
                        """
                        CREATE TABLE suppliers__wh (
                            id              INTEGER PRIMARY KEY AUTOINCREMENT,
                            tenant_id       INTEGER NOT NULL DEFAULT 1,
                            warehouse_code  TEXT NOT NULL,
                            code            TEXT NOT NULL,
                            name            TEXT NOT NULL,
                            source_ref      TEXT NOT NULL,
                            is_active       INTEGER NOT NULL DEFAULT 1,
                            created_by      INTEGER,
                            created_at      TEXT NOT NULL,
                            updated_by      INTEGER,
                            updated_at      TEXT,
                            UNIQUE (tenant_id, warehouse_code, code)
                        );
                        INSERT INTO suppliers__wh
                            (id, tenant_id, warehouse_code, code, name, source_ref,
                             is_active, created_by, created_at, updated_by, updated_at)
                        SELECT id, tenant_id, '', code, name,
                               'legacy:pre-wh-migrate',
                               is_active, NULL, created_at, NULL, NULL
                          FROM suppliers;
                        DROP TABLE suppliers;
                        ALTER TABLE suppliers__wh RENAME TO suppliers;
                        """
                    )
                    sup_cols = {
                        r[1] for r in conn.execute(
                            "PRAGMA table_info(suppliers)"
                        ).fetchall()
                    }
                if "id" in sup_cols:
                    for col, decl in (
                        ("created_by", "INTEGER"),
                        ("updated_by", "INTEGER"),
                        ("updated_at", "TEXT"),
                        ("source_ref", "TEXT"),
                    ):
                        if col not in {
                            r[1] for r in conn.execute(
                                "PRAGMA table_info(suppliers)"
                            ).fetchall()
                        }:
                            conn.execute(
                                f"ALTER TABLE suppliers ADD COLUMN {col} {decl}"
                            )
                    # source_ref 存量空值填占位，满足 NOT NULL 语义（新登记仍强制显式引用）。
                    if "source_ref" in {
                        r[1] for r in conn.execute(
                            "PRAGMA table_info(suppliers)"
                        ).fetchall()
                    }:
                        conn.execute(
                            "UPDATE suppliers SET source_ref='legacy:missing-source-ref' "
                            "WHERE source_ref IS NULL OR TRIM(source_ref)=''"
                        )
                if "warehouse_code" in {
                    r[1] for r in conn.execute("PRAGMA table_info(suppliers)").fetchall()
                }:
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_suppliers_wh_active "
                        "ON suppliers(warehouse_code, is_active, code)"
                    )

                # 2026-10-25 反馈二审制：feedback_tickets 补分析 / 草稿列。
                # 全部可空且无默认值 —— 存量单子自然处于「没分析过」，
                # 不需要回填（`NOT NULL` + 默认值会让老单看起来像分析失败）。
                fb_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(feedback_tickets)"
                    ).fetchall()
                }
                for col in (
                    "analysis_text",
                    "analysis_error",
                    "analysis_model",
                    "analysis_at",
                    "analysis_page_path",
                    "draft_title",
                    "draft_body",
                ):
                    if fb_cols and col not in fb_cols:
                        conn.execute(
                            f"ALTER TABLE feedback_tickets ADD COLUMN {col} TEXT"
                        )

                # Seed single-row procurement_config if missing (id=1 is the only row).
                row = conn.execute("SELECT 1 FROM procurement_config WHERE id=1").fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO procurement_config (id, cover_days, min_absolute) VALUES (1, 14, 0)"
                    )

                # Seed single-row replenishment_config (补货看板策略参数).
                # 只在缺行时插入：已有参数不覆盖，避免升级时静默重置用户调过的值。
                row = conn.execute("SELECT 1 FROM replenishment_config WHERE id=1").fetchone()
                if row is None:
                    conn.execute("INSERT INTO replenishment_config (id) VALUES (1)")

                # Phase 3: 权限点目录 + 8 内置角色 + 角色-权限包（幂等播种）。
                # 必须在 flock 块内——gunicorn 多 worker 并发启动时防重复播种竞态。
                # 显式路由 FK 依赖默认租户；新安装与存量库启动均幂等物化。
                conn.execute(
                    "INSERT OR IGNORE INTO tenants (id, name, status, created_at) "
                    "VALUES (1, '默认租户', 'active', ?)",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),),
                )
                from migrations.access_packages import registered_up as access_packages_up
                from migrations.access_recipe_scopes import registered_up as recipe_scopes_up

                access_packages_up(conn)
                recipe_scopes_up(conn)
                _seed_permissions_and_roles(conn)

                from migrations.order_changes import registered_up as order_changes_up
                order_changes_up(conn)
                from migrations.inulin_fulfillment_correction import (
                    registered_up as inulin_correction_up,
                )
                inulin_correction_up(conn)

                # 启动断言（防空包全站 403 的沉默失败）：告警而非 raise，
                # 避免单点数据问题让 gunicorn 拒绝启动、放大故障面。
                for w in _verify_builtin_packages(conn):
                    logging.getLogger("db").warning("[permissions] %s", w)

                conn.commit()
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _seed_permissions_and_roles(conn: sqlite3.Connection) -> None:
    """幂等播种：权限点目录 + 内置角色 + 角色-权限包。

    - permissions:      INSERT OR IGNORE（来源 PERMISSION_CATALOG，36 点）
    - roles:            INSERT OR IGNORE（14 内置，is_builtin=1，tenant_id=1）
    - role_permissions: INSERT OR IGNORE（来源 ROLE_PACKAGES）
    - permission_routes: Phase 3 不播种（Phase B 由路由覆盖测试填充，见 ADR-004）

    重复调用无副作用；不删除、不更新既有行（改包需 `reseed_builtin_roles`）。
    """
    from datetime import datetime

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for code, meta in PERMISSION_CATALOG.items():
        conn.execute(
            "INSERT OR IGNORE INTO permissions "
            "(code, category, description, risk, created_at) VALUES (?, ?, ?, ?, ?)",
            (code, meta["category"], meta["description"], meta["risk"], now),
        )

    for code in BUILTIN_ROLE_CODES:
        name, rank = ROLE_META[code]
        conn.execute(
            "INSERT OR IGNORE INTO roles "
            "(code, tenant_id, name, is_builtin, rank, created_at) "
            "VALUES (?, 1, ?, 1, ?, ?)",
            (code, name, rank, now),
        )

    role_ids = {
        r[1]: r[0]
        for r in conn.execute(
            "SELECT id, code FROM roles WHERE is_builtin = 1"
        ).fetchall()
    }
    for code, perms in ROLE_PACKAGES.items():
        rid = role_ids.get(code)
        if rid is None:
            continue
        for permission_code in sorted(perms):
            conn.execute(
                "INSERT OR IGNORE INTO role_permissions "
                "(role_id, permission_code) VALUES (?, ?)",
                (rid, permission_code),
            )


def reseed_builtin_roles(conn: sqlite3.Connection) -> None:
    """显式重播种内置角色包（`INSERT OR IGNORE` 不会更新已存在行）。

    步骤：① 删内置角色（is_builtin=1）的 role_permissions；
          ② 重新 INSERT 全部内置包；③ **不动** is_builtin=0 的自定义角色。
    由 CLI `flask reseed-builtin-roles` 调用（改了 ROLE_PACKAGES 常量后必跑）。
    """
    role_ids = {
        r[1]: r[0]
        for r in conn.execute(
            "SELECT id, code FROM roles WHERE is_builtin = 1"
        ).fetchall()
    }
    for code in BUILTIN_ROLE_CODES:
        rid = role_ids.get(code)
        if rid is None:
            continue
        conn.execute("DELETE FROM role_permissions WHERE role_id = ?", (rid,))
        for permission_code in sorted(ROLE_PACKAGES[code]):
            conn.execute(
                "INSERT OR IGNORE INTO role_permissions "
                "(role_id, permission_code) VALUES (?, ?)",
                (rid, permission_code),
            )


def _verify_builtin_packages(conn: sqlite3.Connection) -> list[str]:
    """启动断言，返回告警文本列表（空 = 正常）；**不 raise**（调用方写日志）。

    检查项：
      - 角色缺失 / 空包（覆盖全部 5 包）
      - 阶梯破坏（**仅阶梯三包** staff ⊆ manager ⊆ admin）
      - 旁支角色（viewer/finance）的 rank 必须为 NULL
      - 权限数契约（== BUILTIN_PACKAGE_SIZES）
      - 平台级点（PLATFORM_ONLY_PERMS）不得出现在任何内置包
      - 孤儿权限点（包内 code 不在 PERMISSION_CATALOG）
    """
    rows = conn.execute(
        "SELECT r.code, r.rank, rp.permission_code "
        "FROM roles r LEFT JOIN role_permissions rp ON rp.role_id = r.id "
        "WHERE r.is_builtin = 1"
    ).fetchall()

    packages: dict[str, set[str]] = {}
    ranks: dict[str, int | None] = {}
    for code, rank, permission_code in rows:
        packages.setdefault(code, set())
        ranks[code] = rank
        if permission_code is not None:
            packages[code].add(permission_code)

    warnings: list[str] = []

    for code in BUILTIN_ROLE_CODES:
        if code not in ranks:
            warnings.append(f"内置角色缺失：{code}")
        elif len(packages[code]) == 0:
            warnings.append(f"空权限包：{code} 权限点数为 0，该角色将全站 403")

    ladder = [c for c in LADDER_ROLE_CODES if c in packages]
    for lower, upper in zip(ladder, ladder[1:], strict=False):
        if not packages[lower] <= packages[upper]:
            missing = sorted(packages[lower] - packages[upper])
            warnings.append(f"阶梯破坏：{lower} ⊄ {upper}（缺 {missing}）")

    for code in BUILTIN_ROLE_CODES:
        if code in LADDER_ROLE_CODES or code not in ranks:
            continue
        if ranks[code] is not None:
            warnings.append(f"旁支角色 {code} 的 rank 应为 NULL，实为 {ranks[code]}")

    for code, expected in BUILTIN_PACKAGE_SIZES.items():
        actual = len(packages.get(code, ()))
        if actual != expected:
            warnings.append(f"权限数漂移：{code} 期望 {expected} 实为 {actual}")

    catalog = set(PERMISSION_CATALOG)
    for code in BUILTIN_ROLE_CODES:
        held = packages.get(code, set())
        leaked = sorted(held & PLATFORM_ONLY_PERMS)
        if leaked:
            warnings.append(f"越界点：{code} 含平台级权限 {leaked}")
        orphan = sorted(held - catalog)
        if orphan:
            warnings.append(f"孤儿权限点：{code} 含未登记 code {orphan}")

    return warnings


def init_warehouse_db(db_path: Path, seed_categories=None) -> None:
    """Create the schema for one warehouse db if missing, and seed fixed categories.

    seed_categories=None 时退回 config.FIXED_CATEGORIES(默认行为不变)。
    传入自定义 tuple 可让新建仓库用别的品类集合(本次 spec 不调用,留作未来)。

    Also runs idempotent column-add migrations for tables that pre-date
    some columns (CREATE TABLE IF NOT EXISTS is a no-op for existing
    tables, so missing columns must be added separately).
    """
    from datetime import datetime
    if seed_categories is None:
        from config import FIXED_CATEGORIES
        seed_categories = FIXED_CATEGORIES

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(WAREHOUSE_SCHEMA)
        # Defensive column-add migrations for legacy warehouse dbs that
        # were created before the column was introduced.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(stocktake_batches)").fetchall()}
        if "status" not in cols:
            conn.execute(
                "ALTER TABLE stocktake_batches ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'"
            )
        existing = {r[0] for r in conn.execute("SELECT name FROM categories").fetchall()}
        for name in seed_categories:
            if name not in existing:
                conn.execute(
                    "INSERT INTO categories (name, description, created_at) VALUES (?, ?, ?)",
                    (name, "系统固定品类", ts),
                )
        conn.commit()
    # 新建仓也跑一遍幂等列迁移(含 canonical_id / canonical_code 等),
    # 否则下游(CLI align 命令 / canonical 扇出)会撞 `no such column: canonical_id`。
    migrate_warehouse_db_columns(db_path)
# Bump this whenever WAREHOUSE_SCHEMA or the ALTER block inside
# migrate_warehouse_db_columns() changes. A db whose PRAGMA user_version
# already equals it skips the whole migration, so the per-request call
# degrades to a single PRAGMA read (previously every request replayed the
# full executescript AND ran an unconditional UPDATE over items).
#   v1 → canonical 列（canonical_id / is_alias / canonical_status / ...）
#   v2 → items.is_active（方案 P0-10 单仓品项启停，2026-10-09）
#   v3 → items.order_multiple（门店订货起订倍数，2026-10-18）
#   v4 → 生产损耗归因：production_run_items.planned_default / outbound_req_id、
#        outbound_requests.source_type（+ 存量回填）、item_loss_ledger 表
#        （docs/2026-10-20-production-loss-design.md，2026-10-20）
#   v5 → products.is_hidden（配方归档：有生产记录的产品不可删，改隐藏；
#        列表默认隐藏、管理员可切换，2026-10-25）
#   v6 → stock_movements.op_no（多仓履约发货/收货回链）
#   v7 → document line identity/conversion and permanent write journal (#87)
#   v8 → production run and ingredient measurement snapshots (#53)
#   v9 → restock receipt operator/batch for Gene purchase receive (#71)
#   v10 → isolated internal ordinary receive table and journal direction (issue #109)
WAREHOUSE_SCHEMA_VERSION = 10


def migrate_warehouse_db_columns(db_path: Path) -> None:
    """Upgrade a validated warehouse, with per-stage backups and process locking."""
    from db.warehouse_migrate import upgrade

    upgrade(db_path)


def _migrate_warehouse_baseline(db_path: Path) -> None:
    """Run idempotent column-add migrations on an EXISTING warehouse db.

    Version-gated: the first call on a db runs the full script and stamps
    PRAGMA user_version; subsequent calls return after one PRAGMA read.
    Bump WAREHOUSE_SCHEMA_VERSION when the schema or ALTER block changes,
    otherwise already-stamped dbs would silently miss the new migration.

    Called from get_warehouse_db() and the auth before_request hook so
    legacy dbs get patched on the fly without a separate init step.
    """
    if not db_path.exists():
        return
    with closing(sqlite3.connect(db_path)) as conn:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= 6:
            return
        conn.executescript(WAREHOUSE_SCHEMA)
        movement_cols = {r[1] for r in conn.execute("PRAGMA table_info(stock_movements)")}
        if "op_no" not in movement_cols:
            conn.execute("ALTER TABLE stock_movements ADD COLUMN op_no TEXT")
        # v5: 配方归档位。有生产记录的产品不允许物理删除（历史成本口径要留），
        # 管理员改为隐藏；新建库由 DDL 直接带列，老库在这里补。
        product_cols = {r[1] for r in conn.execute("PRAGMA table_info(products)").fetchall()}
        if "is_hidden" not in product_cols:
            conn.execute(
                "ALTER TABLE products ADD COLUMN is_hidden INTEGER NOT NULL DEFAULT 0"
            )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(stocktake_batches)").fetchall()}
        if "status" not in cols:
            conn.execute(
                "ALTER TABLE stocktake_batches ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'"
            )
        if "loss_req_ids" not in cols:
            conn.execute(
                "ALTER TABLE stocktake_batches ADD COLUMN loss_req_ids TEXT"
            )
        item_cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
        if "gram_per_unit" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN gram_per_unit REAL NOT NULL DEFAULT 0"
            )
        if "aux_unit" not in item_cols:
            conn.execute("ALTER TABLE items ADD COLUMN aux_unit TEXT")
        if "aux_rate" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN aux_rate REAL NOT NULL DEFAULT 0"
            )
        # 一次性把旧启用克的行同步到 aux_unit/aux_rate（幂等：仅当 aux_rate=0
        # 且 gram_per_unit>0 且 aux_unit IS NULL 时执行）
        conn.execute(
            """UPDATE items SET aux_rate = gram_per_unit, aux_unit = '克'
               WHERE aux_rate = 0
                 AND gram_per_unit > 0
                 AND aux_unit IS NULL"""
        )
        if "selling_price" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN selling_price REAL NOT NULL DEFAULT 0"
            )
        if "selling_price_updated_at" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN selling_price_updated_at TEXT"
            )
        # v3.1: DC 品项可订开关 (PRD P2-Q7)。默认 1（可订），老仓自动满足。
        if "is_orderable" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN is_orderable INTEGER NOT NULL DEFAULT 1"
            )
        # v3（2026-10-18）：门店订货「起订倍数」。1 = 不限；N>1 时门店下单
        # 数量必须是 N 的整数倍（DC 品项管理页逐品项配置）。
        # 属「本仓字段」——与 is_orderable 同级，主数据扇出不覆盖。
        if "order_multiple" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN order_multiple REAL NOT NULL DEFAULT 1"
            )
        # ─────────────────────────────────────────────────────────────────
        # Canonical-item columns (Spec §2.2). All idempotent via PRAGMA.
        # Safe with SQLite weak typing: NOT NULL DEFAULT 0 for booleans,
        # nullable for foreign keys and JSON snapshots.
        # ─────────────────────────────────────────────────────────────────
        if "canonical_id" not in item_cols:
            conn.execute("ALTER TABLE items ADD COLUMN canonical_id INTEGER")
        if "is_alias" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN is_alias INTEGER NOT NULL DEFAULT 0"
            )
        if "canonical_status" not in item_cols:
            conn.execute("ALTER TABLE items ADD COLUMN canonical_status TEXT")
        if "canonical_synced_json" not in item_cols:
            conn.execute("ALTER TABLE items ADD COLUMN canonical_synced_json TEXT")
        if "is_store_exclusive" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN is_store_exclusive INTEGER NOT NULL DEFAULT 0"
            )
        # Spec §2.2: future-proofing for Q6=canonical_managed (M1 keeps default 0)
        if "price_follow_canonical" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN price_follow_canonical INTEGER NOT NULL DEFAULT 0"
            )
        # v2（方案 P0-10，2026-10-09）：单仓品项启停开关。
        # 属「本仓字段」—— 扇出永不覆盖；停用行从出库/入库/生产/盘点/调整/
        # 订货等选择点排除，历史记录与库存全保留。
        if "is_active" not in item_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1"
            )
        # Index for canonical_id lookups (used by fanout engine + claim verification)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_canonical_id "
            "ON items(canonical_id)"
        )
        # categories.canonical_code (Spec §2.3): nullable — empty means "纯本仓自定义"
        cat_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(categories)").fetchall()
        }
        if "canonical_code" not in cat_cols:
            conn.execute("ALTER TABLE categories ADD COLUMN canonical_code TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_categories_canonical_code "
            "ON categories(canonical_code)"
        )
        # ─────────────────────────────────────────────────────────────────
        # v4（2026-10-20）：生产损耗品项级归因所需的两列。
        # 设计见 docs/2026-10-20-production-loss-design.md §2.2 / §2.3。
        #
        # planned_default：区分「操作员真填了实际用量」和「系统拿计划量兜底」。
        # production.py 原来 raw == "" 时直接 actual = planned，导致
        # production_run_items 里 98.99%（wh_003 881/890）的行 planned == actual，
        # L1 配方偏差指标因此完全失真。**历史行回填 1（保守）**——旧数据无法
        # 区分，一律按「不可判」处理，宁可少算也不虚报超耗。
        #
        # outbound_req_id：显式外键到双写的出库行，替代 reason 字符串解析
        # （'生产领料(run=#N)'）。历史行**不在此回填**：该函数每个请求都会跑，
        # 塞大表 UPDATE 风险过高；查询侧用 reason 解析兜底（见
        # reports_loss_pure._load_run_items 的说明）。
        # ─────────────────────────────────────────────────────────────────
        pri_cols = {
            r[1] for r in conn.execute(
                "PRAGMA table_info(production_run_items)").fetchall()
        }
        if "planned_default" not in pri_cols:
            conn.execute(
                "ALTER TABLE production_run_items "
                "ADD COLUMN planned_default INTEGER NOT NULL DEFAULT 1"
            )
        if "outbound_req_id" not in pri_cols:
            conn.execute(
                "ALTER TABLE production_run_items ADD COLUMN outbound_req_id INTEGER"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pruni_outbound "
            "ON production_run_items(outbound_req_id)"
        )
        # outbound_requests.source_type：结构化出库来源，替代 reason LIKE 猜测。
        # 回填三条 UPDATE 全部带 `WHERE source_type IS NULL`，可重复执行。
        # 顺序敏感：先匹生产领料，再匹盘点盘亏，其余才归 manual。
        ob_cols = {
            r[1] for r in conn.execute(
                "PRAGMA table_info(outbound_requests)").fetchall()
        }
        if "source_type" not in ob_cols:
            conn.execute("ALTER TABLE outbound_requests ADD COLUMN source_type TEXT")
        conn.execute(
            "UPDATE outbound_requests SET source_type = 'production' "
            "WHERE source_type IS NULL AND reason LIKE '生产领料(run=#%'"
        )
        conn.execute(
            "UPDATE outbound_requests SET source_type = 'stocktake_loss' "
            "WHERE source_type IS NULL AND reason LIKE '盘点审核%盘亏'"
        )
        conn.execute(
            "UPDATE outbound_requests SET source_type = 'manual' "
            "WHERE source_type IS NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_outbound_source "
            "ON outbound_requests(source_type)"
        )
        conn.commit()
        # Stamp the db so future calls short-circuit on the version read.
        conn.execute("PRAGMA user_version = 6")
        conn.commit()



def migrate_warehouse_restock_receipt_columns(conn: sqlite3.Connection) -> None:
    """Registered v9 helper; caller owns transaction and version stamp."""
    columns = {
        "created_by": "INTEGER DEFAULT NULL",
        "batch_code": "TEXT DEFAULT NULL",
    }
    existing = {r[1]: r for r in conn.execute("PRAGMA table_info(restock_requests)")}
    for name, definition in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE restock_requests ADD COLUMN {name} {definition}")
    actual = {r[1]: r for r in conn.execute("PRAGMA table_info(restock_requests)")}
    for name, definition in columns.items():
        col = actual[name]
        kind = definition.split()[0].upper()
        if col[2].upper() != kind or col[3] != 0:
            raise RuntimeError(f"incompatible restock receipt column: restock_requests.{name}")


_DOCUMENT_WRITE_KEYS_SQL_V7 = """CREATE TABLE document_write_keys (
    direction TEXT NOT NULL CHECK(direction IN ('outbound','restock')),
    doc_no TEXT COLLATE BINARY NOT NULL,
    line_no TEXT COLLATE BINARY NOT NULL,
    request_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    input_quantity TEXT NOT NULL,
    factor TEXT NOT NULL,
    effective_quantity TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(direction,doc_no,line_no),
    UNIQUE(direction,request_id)
)"""
_DOCUMENT_WRITE_KEYS_SQL_V10 = """CREATE TABLE document_write_keys (
    direction TEXT NOT NULL CHECK(direction IN ('outbound','restock','internal_receive')),
    doc_no TEXT COLLATE BINARY NOT NULL,
    line_no TEXT COLLATE BINARY NOT NULL,
    request_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    input_quantity TEXT NOT NULL,
    factor TEXT NOT NULL,
    effective_quantity TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(direction,doc_no,line_no),
    UNIQUE(direction,request_id)
)"""


def _schema_tokens(value: str) -> list[str]:
    """Split SQL into tokens without altering quoted literals or identifiers."""
    tokens = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char.isspace():
            index += 1
            continue
        if char in ("'", '"', "`"):
            quote = char
            end = index + 1
            while end < length:
                if value[end] == quote:
                    if end + 1 < length and value[end + 1] == quote:
                        end += 2
                        continue
                    end += 1
                    break
                end += 1
            tokens.append(value[index:end])
            index = end
            continue
        if char == "[":
            end = value.find("]", index + 1)
            if end == -1:
                tokens.append(value[index:])
                break
            tokens.append(value[index:end + 1])
            index = end + 1
            continue
        if char.isalnum() or char in "_$":
            end = index + 1
            while end < length and (value[end].isalnum() or value[end] in "_$"):
                end += 1
            tokens.append(value[index:end])
            index = end
            continue
        tokens.append(char)
        index += 1
    return tokens


def _normalize_document_schema_sql(value: str) -> tuple[str, ...]:
    tokens = _schema_tokens(value)
    if tokens[:5] == ["CREATE", "TABLE", "IF", "NOT", "EXISTS"]:
        tokens = tokens[:2] + tokens[5:]
    if tokens[:3] == ["CREATE", "TABLE", '"document_write_keys"']:
        tokens[2] = "document_write_keys"
    return tuple(tokens)


def migrate_warehouse_document_columns(conn: sqlite3.Connection) -> None:
    """Registered v7 helper; caller owns transaction and version stamp."""
    columns = {
        "doc_no": "TEXT DEFAULT NULL",
        "line_no": "TEXT DEFAULT NULL",
        "input_quantity": "TEXT DEFAULT NULL",
        "factor": "TEXT NOT NULL DEFAULT '1'",
    }
    for table, index in (("restock_requests", "uq_restock_document_line"),
                         ("outbound_requests", "uq_outbound_document_line")):
        existing = {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        actual = {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}
        for name in columns:
            col = actual[name]
            if (col[2].upper() != "TEXT" or col[3] != int(name == "factor")
                    or col[4] not in (("'1'",) if name == "factor" else (None, "NULL"))):
                raise RuntimeError(f"incompatible document column: {table}.{name}")
        sql = (f"CREATE UNIQUE INDEX {index} ON {table} "
               "(doc_no COLLATE BINARY,line_no COLLATE BINARY) "
               "WHERE doc_no IS NOT NULL AND line_no IS NOT NULL")
        conn.execute(sql.replace("CREATE UNIQUE INDEX", "CREATE UNIQUE INDEX IF NOT EXISTS"))
        found = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (index,)).fetchone()
        def normalize(value):
            return "".join(value.split()).replace("IFNOTEXISTS", "")
        if not found or normalize(found[0]) != normalize(sql):
            raise RuntimeError(f"incompatible document index: {index}")
    conn.execute(_DOCUMENT_WRITE_KEYS_SQL_V7.replace(
        "CREATE TABLE", "CREATE TABLE IF NOT EXISTS"
    ))
    found = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='document_write_keys'"
    ).fetchone()
    accepted = {
        _normalize_document_schema_sql(_DOCUMENT_WRITE_KEYS_SQL_V7),
        _normalize_document_schema_sql(_DOCUMENT_WRITE_KEYS_SQL_V10),
    }
    if found is None or _normalize_document_schema_sql(found[0]) not in accepted:
        raise RuntimeError("incompatible document journal")


def migrate_warehouse_internal_receive_columns(conn: sqlite3.Connection) -> None:
    """Registered v10 helper; caller owns transaction and version stamp.

    Rebuilds the journal only to widen its direction CHECK, preserving every
    v7/v8/v9 row, BINARY collation, primary key and request uniqueness guard.
    """
    def normalize(value):
        return _normalize_document_schema_sql(value)

    journal_sql = _DOCUMENT_WRITE_KEYS_SQL_V10
    found = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='document_write_keys'"
    ).fetchone()
    if found is None:
        raise RuntimeError("incompatible document journal")
    if normalize(found[0]) != normalize(journal_sql):
        if normalize(found[0]) != normalize(_DOCUMENT_WRITE_KEYS_SQL_V7):
            raise RuntimeError("incompatible document journal")
        occupied = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='document_write_keys_v10' "
            "UNION ALL SELECT 1 FROM sqlite_temp_master WHERE name='document_write_keys_v10' "
            "LIMIT 1"
        ).fetchone()
        if occupied is not None:
            raise RuntimeError("incompatible document journal")
        conn.execute(journal_sql.replace("document_write_keys (", "document_write_keys_v10 ("))
        conn.execute(
            """INSERT INTO document_write_keys_v10
               (direction,doc_no,line_no,request_id,item_id,input_quantity,factor,
                effective_quantity,reason,created_at)
               SELECT direction,doc_no,line_no,request_id,item_id,input_quantity,factor,
                      effective_quantity,reason,created_at FROM document_write_keys"""
        )
        conn.execute("DROP TABLE document_write_keys")
        conn.execute("ALTER TABLE document_write_keys_v10 RENAME TO document_write_keys")
    after = conn.execute(
        "SELECT sql FROM sqlite_schema WHERE type='table' AND name='document_write_keys'"
    ).fetchone()
    if after is None or normalize(after[0]) != normalize(journal_sql):
        raise RuntimeError("incompatible document journal")

    table_sql = """CREATE TABLE internal_receive_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id INTEGER NOT NULL,
        requested_quantity REAL NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT '入库',
        created_at TEXT NOT NULL,
        doc_no TEXT COLLATE BINARY NOT NULL,
        line_no TEXT COLLATE BINARY NOT NULL,
        input_quantity TEXT NOT NULL,
        factor TEXT NOT NULL DEFAULT '1',
        batch_code TEXT NOT NULL,
        manufacturer_lot TEXT NOT NULL,
        created_by INTEGER NOT NULL,
        channel TEXT NOT NULL CHECK(channel IN ('web','mcp')),
        unit TEXT NOT NULL,
        base_unit TEXT NOT NULL,
        movement_id INTEGER NOT NULL,
        before_quantity REAL NOT NULL,
        after_quantity REAL NOT NULL,
        FOREIGN KEY (item_id) REFERENCES items(id)
    )"""
    table = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='internal_receive_requests'"
    ).fetchone()
    if table is None:
        conn.execute(table_sql)
    elif normalize(table[0]) != normalize(table_sql):
        raise RuntimeError("incompatible internal receive table")
    index_sql = (
        "CREATE UNIQUE INDEX uq_internal_receive_document_line "
        "ON internal_receive_requests (doc_no COLLATE BINARY,line_no COLLATE BINARY)"
    )
    index = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_internal_receive_document_line'"
    ).fetchone()
    if index is None:
        conn.execute(index_sql)
    elif normalize(index[0]) != normalize(index_sql):
        raise RuntimeError("incompatible internal receive index")
    found = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_internal_receive_document_line'"
    ).fetchone()
    if normalize(found[0]) != normalize(index_sql):
        raise RuntimeError("incompatible internal receive index")
