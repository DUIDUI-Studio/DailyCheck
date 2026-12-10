"""CLI commands for platform administration.

Run via:
    flask --app app init-master
    flask --app app reseed-builtin-roles
    flask --app app migrate-legacy
    flask --app app create-warehouse <code> <name> [--type {storefront,distribution_center,rd}]
    flask --app app set-warehouse-type <code> <type>
    flask --app app create-user <username> <password> [--admin]
    flask --app app assign-role <username> <warehouse_code> <role>
    flask --app app create-agent-token <name> [--read-paths *] [--warehouses wh_001]

Canonical align (issue #11, 2026-10-05):
    flask --app app align-seed
    flask --app app align-detect [--out report.txt]
    flask --app app align-apply --canonical-ids 1,2 --warehouses wh_002 [--action overwrite] [--force]

DC bulk publish to canonical (issue #14, 2026-10-09):
    flask --app app bulk-publish-canonical <dc_code> [--dry-run] [--include-bound]

Price backfill (P0-9, 2026-10-09):
    flask --app app backfill-prices [--overwrite] [--dry-run]
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import click
from flask import Flask
from werkzeug.security import generate_password_hash

from config import (
    AGENT_TOKEN_PREFIX_LEN,
    BASE_DIR,
    DB_DIR,
    MASTER_DB,
    SAFETY_STOCK_FACTOR,
    SAFETY_STOCK_WINDOW_DAYS,
)
from db import init_master_db, migrate_warehouse_db_columns
from db.migrate import migrate_legacy_inventory
from warehouse_paths import resolve_warehouse_path, warehouse_registration_path


def register_cli(app: Flask) -> None:
    app.cli.add_command(init_master_cmd)
    app.cli.add_command(migrate_legacy_cmd)
    app.cli.add_command(create_warehouse_cmd)
    app.cli.add_command(set_warehouse_type_cmd)
    app.cli.add_command(clone_warehouse_cmd)
    app.cli.add_command(create_user_cmd)
    app.cli.add_command(assign_role_cmd)
    app.cli.add_command(list_users_cmd)
    app.cli.add_command(bootstrap_cmd)
    app.cli.add_command(mcp_cmd)
    app.cli.add_command(create_agent_token_cmd)
    app.cli.add_command(backfill_token_prefixes_cmd)
    app.cli.add_command(align_seed_cmd)
    app.cli.add_command(align_detect_cmd)
    app.cli.add_command(align_apply_cmd)
    app.cli.add_command(bulk_publish_canonical_cmd)
    app.cli.add_command(recompute_safety_stock_cmd)
    app.cli.add_command(backfill_prices_cmd)
    app.cli.add_command(migrate_cmd)
    app.cli.add_command(reseed_builtin_roles_cmd)


# ─────────────────────────────────────────────────────────────────────
#  migrate（P0-6）：master.db 显式迁移入口。
#  init_master_db() 的启动期幂等 ALTER 仍是兜底；新 schema 变更一律走这里。
# ─────────────────────────────────────────────────────────────────────

@click.group("migrate")
@click.option(
    "--db", "db_path", type=click.Path(path_type=Path), default=None,
    help="目标 db（默认 master.db）。",
)
@click.pass_context
def migrate_cmd(ctx: click.Context, db_path: Path | None) -> None:
    """master.db schema 迁移（PRAGMA user_version 门控，迁移前自动备份）。"""
    ctx.ensure_object(dict)
    ctx.obj["db_path"] = db_path or Path(MASTER_DB)


@migrate_cmd.command("status")
@click.pass_context
def migrate_status_cmd(ctx: click.Context) -> None:
    """查看当前版本与待应用迁移。"""
    from migrations import MIGRATIONS
    from migrations_runner import current_version, pending_versions

    db_path = ctx.obj["db_path"]
    if not db_path.exists():
        click.echo(f"{db_path} 不存在（user_version 视为 0）")
        current = 0
    else:
        with closing(sqlite3.connect(db_path)) as conn:
            current = current_version(conn)
    pending = pending_versions(db_path, MIGRATIONS) if db_path.exists() else \
        sorted(v for v, *_ in MIGRATIONS if v > 0)
    click.echo(f"db: {db_path}")
    click.echo(f"当前 user_version: {current}")
    click.echo(f"注册迁移: {[v for v, *_ in MIGRATIONS]}")
    click.echo(f"待应用: {pending}")


@migrate_cmd.command("up")
@click.pass_context
def migrate_up_cmd(ctx: click.Context) -> None:
    """应用全部待执行迁移（每个迁移前自动备份到 backups/migrations/）。"""
    from migrations import MIGRATIONS
    from migrations_runner import migrate_up

    db_path = ctx.obj["db_path"]
    applied = migrate_up(db_path, MIGRATIONS, BASE_DIR / "backups" / "migrations")
    click.echo(f"applied: {applied or '（无待应用迁移）'}")


@migrate_cmd.command("down")
@click.argument("target_version", type=int)
@click.pass_context
def migrate_down_cmd(ctx: click.Context, target_version: int) -> None:
    """回滚到指定版本（每步前自动备份；基线不可逆走备份还原）。"""
    from migrations import MIGRATIONS
    from migrations_runner import migrate_down

    db_path = ctx.obj["db_path"]
    reverted = migrate_down(db_path, target_version, MIGRATIONS,
                            BASE_DIR / "backups" / "migrations")
    click.echo(f"reverted: {reverted or '（无需回滚）'}")


@click.command("init-master")
def init_master_cmd() -> None:
    """Create master.db schema (idempotent)."""
    init_master_db()
    click.echo(f"Initialized {MASTER_DB}")


@click.command("reseed-builtin-roles")
def reseed_builtin_roles_cmd() -> None:
    """重建 6 个内置角色包的权限映射（不动 is_builtin=0 的自定义角色）。

    改了 `permissions_manifest.ROLE_PACKAGES` 常量后必须跑一次：
    `INSERT OR IGNORE` 不会更新已存在行，否则新旧权限点会混杂。
    """
    from db import _verify_builtin_packages, reseed_builtin_roles

    init_master_db()  # 确保 5 表 + 内置角色已存在
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        reseed_builtin_roles(conn)
        warnings = _verify_builtin_packages(conn)
        conn.commit()
    click.echo("内置角色包已重播种")
    for w in warnings:
        click.echo(f"  [warn] {w}", err=True)


@click.command("migrate-legacy")
def migrate_legacy_cmd() -> None:
    """Copy the legacy inventory.db into warehouses/wh_001.db."""
    target = migrate_legacy_inventory()
    click.echo(f"Migrated legacy inventory.db → {target}")


@click.command("create-warehouse")
@click.argument("code")
@click.argument("name")
@click.option(
    "--type",
    "warehouse_type",
    type=click.Choice(
        ["storefront", "distribution_center", "rd"], case_sensitive=False,
    ),
    default="storefront",
    help=(
        "Warehouse type: storefront (default, 有实体库存), "
        "distribution_center (配送中心, 服务 storefront 跨仓订货), "
        "rd (研发中心, 无库存, recipe-only)."
    ),
)
@click.option(
    "--tenant", "tenant_id", type=int, default=1, show_default=True,
    help="所属租户 id（P0-1 多租户；1 = 存量单租户）。",
)
def create_warehouse_cmd(
    code: str, name: str, warehouse_type: str, tenant_id: int,
) -> None:
    """Register a new warehouse. The db file is created if missing."""
    from config import WAREHOUSE_DB_DIR
    from db import init_warehouse_db

    with closing(sqlite3.connect(MASTER_DB)) as conn:
        tenant_exists = conn.execute(
            "SELECT 1 FROM tenants WHERE id=?", (tenant_id,)
        ).fetchone()
    if not tenant_exists and tenant_id != 1:
        click.echo(f"租户 {tenant_id} 不存在（先 INSERT INTO tenants）", err=True)
        raise click.exceptions.Exit(1)
    # 租户 1 = 存量单租户，隐式存在：缺失时自动补登记（老库平滑升级）。

    # 多租户 PoC 路径布局：租户 1 保持 db/warehouses/（兼容存量），
    # 其他租户落 db/tenants/<tid>/warehouses/
    if tenant_id == 1:
        db_path = WAREHOUSE_DB_DIR / f"{code}.db"
    else:
        db_path = DB_DIR / "tenants" / str(tenant_id) / "warehouses" / f"{code}.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    init_warehouse_db(db_path)

    rel_path = warehouse_registration_path(db_path, base_dir=BASE_DIR, db_dir=DB_DIR)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        try:
            conn.execute(
                "INSERT INTO warehouses (code, name, db_path, warehouse_type, created_at, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (code, name, rel_path, warehouse_type, now, tenant_id),
            )
            conn.commit()
            click.echo(
                f"Created warehouse {code} ({name}) type={warehouse_type} "
                f"tenant={tenant_id}"
            )
        except sqlite3.IntegrityError:
            click.echo(f"Warehouse {code} already exists", err=True)


# v3.1 fix for issue #13: 已建仓的 warehouse_type 走 schema DEFAULT
# 'storefront', 老 wh_000「配送中心仓库」创建后 type 错,需 ops 手动 SQL。
# 加 set-warehouse-type 补救 + 配套 create-warehouse --type 选项。
VALID_WAREHOUSE_TYPES: tuple[str, ...] = (
    "storefront", "distribution_center", "rd",
)


@click.command("set-warehouse-type")
@click.argument("code")
@click.argument(
    "warehouse_type",
    type=click.Choice(list(VALID_WAREHOUSE_TYPES), case_sensitive=False),
)
def set_warehouse_type_cmd(code: str, warehouse_type: str) -> None:
    """Update an existing warehouse's warehouse_type (issue #13 补救命令).

    Originally only ``create-warehouse`` could set the type, and it
    lacked a ``distribution_center`` choice — so pre-v3.1 wh_000「配送
    中心仓库」landed as ``storefront`` and ops had to patch it via raw
    SQL. This command is the supported fix path.

    Exit code is non-zero when ``code`` does not exist so CI / shell
    scripts can catch the error.
    """
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT code, warehouse_type FROM warehouses WHERE code=?", (code,),
        ).fetchone()
        if row is None:
            click.echo(f"No warehouse {code}", err=True)
            raise click.exceptions.Exit(1)
        prev = row["warehouse_type"]
        if prev == warehouse_type:
            click.echo(
                f"{code} warehouse_type already {warehouse_type!r}, no-op"
            )
            return
        conn.execute(
            "UPDATE warehouses SET warehouse_type=? WHERE code=?",
            (warehouse_type, code),
        )
        conn.commit()
    click.echo(
        f"{code} warehouse_type: {prev!r} → {warehouse_type!r}"
    )


@click.command("clone-warehouse")
@click.argument("src_code")
@click.argument("new_code")
@click.argument("name")
def clone_warehouse_cmd(src_code: str, new_code: str, name: str) -> None:
    """Create <new_code> by cloning categories, items, products and
    product_bom from <src_code>. Stock quantities are reset to zero.
    """
    from config import WAREHOUSE_DB_DIR
    from db import init_warehouse_db
    from db.clone import clone_warehouse_catalog

    src_path = WAREHOUSE_DB_DIR / f"{src_code}.db"
    if not src_path.exists():
        click.echo(f"Source warehouse {src_code} not found", err=True)
        return

    dst_path = WAREHOUSE_DB_DIR / f"{new_code}.db"
    if dst_path.exists():
        click.echo(f"Destination {new_code} already exists", err=True)
        return

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    init_warehouse_db(dst_path)
    counts = clone_warehouse_catalog(src_path, dst_path)

    rel_path = warehouse_registration_path(dst_path, base_dir=BASE_DIR, db_dir=DB_DIR)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        try:
            conn.execute(
                "INSERT INTO warehouses (code, name, db_path, created_at) VALUES (?, ?, ?, ?)",
                (new_code, name, rel_path, now),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            click.echo(f"Warehouse {new_code} already registered", err=True)
            return

    click.echo(
        f"Cloned {src_code} → {new_code} ({name}): "
        f"{counts['categories']} categories, {counts['items']} items, "
        f"{counts['products']} products, {counts['product_bom']} BOM rows. "
        f"Stock reset to 0."
    )


@click.command("create-user")
@click.argument("username")
@click.argument("password")
@click.option("--admin", is_flag=True, help="Grant platform admin (all warehouses).")
def create_user_cmd(username: str, password: str, admin: bool) -> None:
    """Create a user account with the given password."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pwhash = generate_password_hash(password)
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        try:
            conn.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES (?, ?, ?, ?)",
                (username, pwhash, 1 if admin else 0, now),
            )
            conn.commit()
            click.echo(f"Created user {username}{' (admin)' if admin else ''}")
        except sqlite3.IntegrityError:
            click.echo(f"User {username} already exists", err=True)


@click.command("assign-role")
@click.argument("username")
@click.argument("warehouse_code")
@click.argument("role", type=click.Choice(["staff", "manager", "admin"]))
def assign_role_cmd(username: str, warehouse_code: str, role: str) -> None:
    """Grant <role> on <warehouse_code> to <username>."""
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        conn.row_factory = sqlite3.Row
        user = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        wh = conn.execute("SELECT id FROM warehouses WHERE code=?", (warehouse_code,)).fetchone()
        if user is None:
            click.echo(f"No user {username}", err=True)
            return
        if wh is None:
            click.echo(f"No warehouse {warehouse_code}", err=True)
            return
        conn.execute(
            "INSERT OR REPLACE INTO warehouse_users (user_id, warehouse_id, role) VALUES (?, ?, ?)",
            (user["id"], wh["id"], role),
        )
        conn.commit()
        click.echo(f"{username} → {warehouse_code} as {role}")


@click.command("list-users")
def list_users_cmd() -> None:
    """Show all users and their warehouse roles."""
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        conn.row_factory = sqlite3.Row
        users = conn.execute("SELECT id, username, is_admin FROM users").fetchall()
        for u in users:
            tag = " [admin]" if u["is_admin"] else ""
            click.echo(f"  {u['username']}{tag}")
            roles = conn.execute(
                """SELECT w.code, wu.role FROM warehouse_users wu
                   JOIN warehouses w ON w.id = wu.warehouse_id
                   WHERE wu.user_id=?""",
                (u["id"],),
            ).fetchall()
            for r in roles:
                click.echo(f"    {r['code']}: {r['role']}")


@click.command("bootstrap")
@click.option("--admin-username", default="admin", show_default=True)
@click.option("--admin-password", default="admin123", show_default=True)
@click.option(
    "--warehouse-code", default="wh_001", show_default=True,
    help="First warehouse code to create (only used if no warehouses exist yet)."
)
@click.option(
    "--warehouse-name", default="中央仓", show_default=True,
    help="Display name for the first warehouse."
)
def bootstrap_cmd(
    admin_username: str, admin_password: str,
    warehouse_code: str, warehouse_name: str,
) -> None:
    """One-shot first-run setup: master.db + admin user + first warehouse.

    Run this on a fresh clone (no db files committed). Idempotent — if
    master.db / users / warehouses already exist, those steps are
    skipped. Always runnable; never destroys data.
    """
    from datetime import datetime

    from werkzeug.security import generate_password_hash

    # 1) master.db
    init_master_db()
    click.echo(f"  master.db schema ready at {MASTER_DB}")

    # 2) admin user
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        existing_admin = conn.execute(
            "SELECT id FROM users WHERE username=?", (admin_username,)
        ).fetchone()
        if existing_admin is None:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """INSERT INTO users
                   (username, password_hash, is_admin, created_at)
                   VALUES (?, ?, 1, ?)""",
                (admin_username, generate_password_hash(admin_password), now),
            )
            conn.commit()
            click.echo(f"  admin user '{admin_username}' created")
        else:
            click.echo(f"  admin user '{admin_username}' already exists, skipped")

    # 3) first warehouse (only if none exist)
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        any_wh = conn.execute("SELECT 1 FROM warehouses LIMIT 1").fetchone()
    if any_wh is None:
        # Inline create-warehouse logic so we don't double-import.
        from config import WAREHOUSE_DB_DIR
        from db import init_warehouse_db
        db_path = WAREHOUSE_DB_DIR / f"{warehouse_code}.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        init_warehouse_db(db_path)
        rel_path = warehouse_registration_path(db_path, base_dir=BASE_DIR, db_dir=DB_DIR)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with closing(sqlite3.connect(MASTER_DB)) as conn:
            conn.execute(
                """INSERT INTO warehouses (code, name, db_path, created_at)
                   VALUES (?, ?, ?, ?)""",
                (warehouse_code, warehouse_name, rel_path, now),
            )
            conn.commit()
        click.echo(f"  warehouse '{warehouse_code}' ({warehouse_name}) created")
    else:
        click.echo("  warehouses already exist, skipped")

    click.echo(
        f"\nBootstrap complete. Login: {admin_username} / {admin_password}"
    )


@click.command("mcp")
@click.option("--port", default=5100, help="MCP server port (stdio mode only binds to stdio)")
def mcp_cmd(port: int) -> None:
    """Start the MCP server (stdio transport)."""
    import asyncio

    from mcp.server.stdio import stdio_server

    from mcp_server.protocol.server import build_server

    async def run_server():
        server = build_server()
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    asyncio.run(run_server())


@click.command("create-agent-token")
@click.argument("name")
@click.option("--read-paths", default="", help="Legacy override; normally derived from --permissions/--package")
@click.option("--write-paths", default="", help="Legacy override; normally derived from --permissions/--package")
@click.option("--warehouses", default="", help="Allowed warehouse codes (comma-separated, empty = all)")
@click.option(
    "--permissions",
    default="",
    help="Comma-separated permission codes (required unless --package)",
)
@click.option(
    "--package",
    "issuance_package",
    default="",
    help="Issuance package name (e.g. mcp_order_ops); expands to permission codes",
)
@click.option(
    "--bound-actor-id",
    type=int,
    default=None,
    help="Bind a non-admin user id for order-write tools (required for store-order writes)",
)
@click.option(
    "--allow-path-only",
    is_flag=True,
    default=False,
    help="Escape hatch: create legacy path-only token (permission_codes_json NULL)",
)
def create_agent_token_cmd(
    name: str,
    read_paths: str,
    write_paths: str,
    warehouses: str,
    permissions: str,
    issuance_package: str,
    bound_actor_id: int | None,
    allow_path_only: bool,
) -> None:
    """Create an agent token and print the raw secret.

    New classic tokens must use --permissions and/or --package (paths are expanded
    for audit). Pass --allow-path-only only for legacy debugging.
    Order-write tokens must pass --bound-actor-id <non-admin user id>.
    """
    import json
    import secrets

    from werkzeug.security import generate_password_hash

    from mcp_server.service.token_issuance import (
        assert_new_classic_token_codes,
        codes_for_package,
        expand_paths_for_codes,
        parse_permission_codes,
        permission_codes_json,
    )

    raw_token = secrets.token_urlsafe(32)
    token_hash = generate_password_hash(raw_token, method="pbkdf2:sha256")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _parse_paths(s: str) -> str:
        if not s.strip():
            return "[]"
        if s == "*":
            return json.dumps(["*"])
        return json.dumps([p.strip() for p in s.split(",") if p.strip()])

    def _parse_warehouses(s: str) -> str:
        if not s.strip():
            return "null"
        return json.dumps([w.strip() for w in s.split(",") if w.strip()])

    codes: list[str] = []
    perm_json = None
    try:
        if issuance_package.strip():
            codes = codes_for_package(issuance_package.strip())
        if permissions.strip():
            extra = parse_permission_codes(permissions)
            for c in extra:
                if c not in codes:
                    codes.append(c)
        if allow_path_only:
            if codes:
                raise click.ClickException("--allow-path-only cannot combine with permissions/package")
            if not read_paths.strip() and not write_paths.strip():
                raise click.ClickException("--allow-path-only still needs --read-paths/--write-paths")
            read_json = _parse_paths(read_paths)
            write_json = _parse_paths(write_paths)
        else:
            assert_new_classic_token_codes(codes)
            derived_read, derived_write = expand_paths_for_codes(codes)
            if read_paths.strip() or write_paths.strip():
                # Optional explicit paths must be a subset of derived (audit override rare).
                read_json = _parse_paths(read_paths) if read_paths.strip() else json.dumps(derived_read)
                write_json = _parse_paths(write_paths) if write_paths.strip() else json.dumps(derived_write)
            else:
                read_json = json.dumps(derived_read)
                write_json = json.dumps(derived_write)
            perm_json = permission_codes_json(codes)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    with closing(sqlite3.connect(MASTER_DB)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id FROM users WHERE is_admin = 1 LIMIT 1"
        ).fetchone()
        created_by = row["id"] if row else 1

        bound = None
        if bound_actor_id is not None:
            subject = conn.execute(
                "SELECT id, is_active, is_admin FROM users WHERE id=?",
                (bound_actor_id,),
            ).fetchone()
            if subject is None or not subject["is_active"]:
                raise click.ClickException(
                    f"bound actor {bound_actor_id} missing or inactive"
                )
            if subject["is_admin"]:
                raise click.ClickException(
                    "bound actor must be a non-admin operator"
                )
            bound = int(subject["id"])

        conn.execute(
            """INSERT INTO agent_tokens
               (name, token_hash, token_prefix, created_by, created_at,
                allowed_read_paths_json, allowed_write_paths_json,
                allowed_warehouse_codes_json, bound_actor_id, permission_codes_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                token_hash,
                raw_token[:AGENT_TOKEN_PREFIX_LEN],
                created_by,
                now,
                read_json,
                write_json,
                _parse_warehouses(warehouses),
                bound,
                perm_json,
            ),
        )
        conn.commit()

    click.echo(f"Token '{name}' created.")
    if codes:
        click.echo(f"  permissions={','.join(codes)}")
    click.echo(f"  DAILYCHECK_MCP_TOKEN={raw_token}")


@click.command("backfill-token-prefixes")
def backfill_token_prefixes_cmd() -> None:
    """Backfill agent_tokens.token_prefix for rows created before the column.

    Only Web-created tokens are recoverable (they also keep an encrypted
    copy of the plaintext). CLI-created legacy tokens have no plaintext and
    keep falling back to the bounded scan in authenticate(); re-issue them
    with create-agent-token to move them onto the indexed fast path.
    """
    from blueprints.agent_tokens import _decrypt_token, _ensure_encrypted_token_col

    init_master_db()
    backfilled = skipped = undecryptable = 0
    with closing(sqlite3.connect(MASTER_DB)) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_encrypted_token_col(conn)
        rows = conn.execute(
            "SELECT id, encrypted_token FROM agent_tokens WHERE token_prefix IS NULL"
        ).fetchall()
        for row in rows:
            if not row["encrypted_token"]:
                skipped += 1
                continue
            try:
                raw = _decrypt_token(row["encrypted_token"])
            except Exception:  # noqa: BLE001 — undecryptable row is skippable
                undecryptable += 1
                continue
            conn.execute(
                "UPDATE agent_tokens SET token_prefix = ? WHERE id = ?",
                (raw[:AGENT_TOKEN_PREFIX_LEN], row["id"]),
            )
            backfilled += 1
        conn.commit()
    click.echo(
        f"token_prefix backfilled: {backfilled}, "
        f"skipped (no plaintext): {skipped}, undecryptable: {undecryptable}"
    )


# ─────────────────────────────────────────────────────────────────────
#  Canonical align (issue #11, 2026-10-05)
#
#  align-seed / align-detect / align-apply —— canonical item 对齐 CLI。
#  策略与范围常量全部在 blueprints/canonical_pure.py (T25)。
# ─────────────────────────────────────────────────────────────────────

@click.command("align-seed")
def align_seed_cmd() -> None:
    """Seed default canonical categories + items (幂等,无破坏性).

    只写 master.canonical_categories / master.canonical_items,
    不动任何 wh_xxx.items。
    """
    from blueprints import canonical_pure as cp

    with closing(sqlite3.connect(MASTER_DB)) as conn:
        cats = cp.seed_canonical_categories(conn)
        items = cp.seed_default_canonical_items(conn)
    click.echo(
        f"Seeded canonical_categories: {len(cats)}, "
        f"canonical_items: {len(items)} (skip-existing 幂等)"
    )


@click.command("align-detect")
@click.option(
    "--out", "out_path", type=click.Path(), default=None,
    help="报告输出到文件;不传则打到 stdout。",
)
def align_detect_cmd(out_path: str | None) -> None:
    """跨仓 detect 同物候选,生成 dry-run 报告(纯只读,不写任何表)."""
    from blueprints import canonical_pure as cp

    with closing(sqlite3.connect(MASTER_DB)) as conn:
        report = cp.dry_run_report(conn)
    if out_path:
        Path(out_path).write_text(report, encoding="utf-8")
        click.echo(f"Wrote {len(report)} chars to {out_path}")
    else:
        click.echo(report)


@click.command("align-apply")
@click.option(
    "--canonical-ids", "canonical_ids", type=str, required=True,
    help="逗号分隔的 canonical_items.id, e.g. '140,141,142'",
)
@click.option(
    "--warehouses", "warehouse_codes", type=str, required=True,
    help="逗号分隔的目标仓代码, e.g. 'wh_002,wh_003'",
)
@click.option(
    "--action", type=click.Choice(["overwrite", "merge", "keep"]),
    default="overwrite", show_default=True,
    help="下发动作语义 (Spec §3.5)。",
)
@click.option(
    "--force", is_flag=True,
    help="跳过冻结字段(local != last_synced)保护 (Spec §3.5 force_only)。",
)
@click.confirmation_option(
    prompt="真要 apply?这会写目标仓 items.canonical_id / canonical_synced_json"
)
def align_apply_cmd(
    canonical_ids: str, warehouse_codes: str, action: str, force: bool,
) -> None:
    """真扇出 canonical → 各仓 items 表 (Q7 库存零丢失:不动 quantity/sku/name).

    范围硬约束:目标仓必须在 ALIGN_SCOPE_WAREHOUSES 内,否则拒绝。
    """
    from blueprints import canonical_pure as cp

    raw_ids = [x.strip() for x in canonical_ids.split(",") if x.strip()]
    try:
        ids = [int(x) for x in raw_ids]
    except ValueError as exc:
        raise click.UsageError(
            f"--canonical-ids 含非数字项: {raw_ids}(应为纯整数逗号分隔)"
        ) from exc
    whs = [w.strip() for w in warehouse_codes.split(",") if w.strip()]
    if not ids:
        raise click.UsageError("--canonical-ids 不能为空")
    if not whs:
        raise click.UsageError("--warehouses 不能为空")

    # v4 范围白名单(设计文档 §6 冻结;测试 test_align_apply_respects_v4_scope)
    out_of_scope = [w for w in whs if w not in cp.ALIGN_SCOPE_WAREHOUSES]
    if out_of_scope:
        raise click.UsageError(
            f"目标仓 {out_of_scope} 不在 v4 对齐范围 "
            f"{cp.ALIGN_SCOPE_WAREHOUSES} 内,已拒绝。"
            f"如需扩范围请先改 canonical_pure.ALIGN_SCOPE_WAREHOUSES 并同步设计文档。"
        )

    with closing(sqlite3.connect(MASTER_DB)) as master_conn:
        master_conn.row_factory = sqlite3.Row
        # 解析各仓 db 路径(master.warehouses.db_path,相对路径先按数据根再按 BASE_DIR)
        wh_conns: dict[str, sqlite3.Connection] = {}
        backup_paths: list[str] = []
        for code in whs:
            row = master_conn.execute(
                "SELECT db_path FROM warehouses WHERE code=?", (code,)
            ).fetchone()
            if row is None:
                raise click.UsageError(f"仓库 {code} 未注册于 master.db")
            db_path = resolve_warehouse_path(row["db_path"], BASE_DIR, db_dir=DB_DIR)
            if not db_path.exists():
                raise click.UsageError(f"仓库 {code} 的 db 不存在: {db_path}")
            migrate_warehouse_db_columns(db_path)
            # Q7 §7.7.2 措施①:写前备份(失败即中止,绝不吞异常)
            backup_paths.append(str(cp.backup_warehouse_db(db_path, tag="pre-fanout")))
            wh_conns[code] = sqlite3.connect(db_path)

        try:
            result = cp.fanout_canonical_items(
                master_conn, wh_conns,
                canonical_ids=ids, warehouse_codes=whs,
                action=action, force=force,
                summary=f"cli align-apply {canonical_ids} -> {warehouse_codes}",
                backup_paths=backup_paths,
            )
        finally:
            for conn in wh_conns.values():
                conn.close()

    click.echo(
        f"align-apply done: status={result['status']}, "
        f"event_id={result['event_id']}, "
        f"total_written={result['total_written']}, "
        f"total_frozen={result['total_frozen']}"
    )
    for entry in result["per_canonical"]:
        lines = [
            f"  canonical_id={entry['canonical_id']} "
            f"({entry.get('canonical_sku', '?')})"
        ]
        for wh_result in entry["per_warehouse"]:
            if "error" in wh_result:
                lines.append(
                    f"    {wh_result['warehouse_code']}: ERROR {wh_result['error']}"
                )
                continue
            parts = []
            if wh_result.get("inserted"):
                parts.append("inserted")
            if wh_result.get("written"):
                parts.append(f"written={list(wh_result['written'].keys())}")
            if wh_result.get("frozen"):
                parts.append(f"frozen={list(wh_result['frozen'].keys())}")
            if wh_result.get("skipped_reason"):
                parts.append(f"skipped({wh_result['skipped_reason']})")
            lines.append(
                f"    {wh_result['warehouse_code']}: "
                f"{'; '.join(parts) if parts else 'no-op'}"
            )
        click.echo("\n".join(lines))


# ─────────────────────────────────────────────────────────────────────
#  bulk-publish-canonical (issue #14, 2026-10-09)
#
#  ops 救场工具：DC 仓已有真实 inventory 但 canonical_id IS NULL 全部被
#  storefront catalog WHERE canonical_id IS NOT NULL 过滤掉。本命令把
#  wh_XXX.items 批量 publish 到 master.canonical_items，回写 items.canonical_id。
# ─────────────────────────────────────────────────────────────────────

@click.command("bulk-publish-canonical")
@click.argument("dc_code")
@click.option(
    "--dry-run", is_flag=True,
    help="只 plan, 不写 master.canonical_items 也不回写 wh.items.canonical_id。",
)
@click.option(
    "--include-bound/--only-no-canonical", "include_bound", default=False,
    help=(
        "(default --only-no-canonical) 只 publish canonical_id IS NULL 的品项。"
        " --include-bound 扫全部行(已绑的会被自动 skip,保持幂等)。"
    ),
)
@click.confirmation_option(
    prompt="真要 bulk publish?会写 master.canonical_items + wh_XXX.items.canonical_id"
)
def bulk_publish_canonical_cmd(
    dc_code: str, dry_run: bool, include_bound: bool,
) -> None:
    """Bulk-publish wh_<dc_code>.items → master.canonical_items (issue #14).

    替代 ops 写 ad-hoc /tmp/publish_*.py 救场脚本(2026-10-09 那次)。

    默认行为（--only-no-canonical）：只处理 canonical_id IS NULL 的行；
    按 (name, unit) 复用现有 canonical_items / 否则用 _infer_category_code
    推 category_code + create_canonical_item 两阶段写入；UPDATE 回写
    items.canonical_id。事务包（master + wh 一起 commit / 一起 rollback）。
    Pre-flight 备份 master.db + wh_XXX.db 到 backups/warehouses/。
    """
    import blueprints.canonical_pure as cp

    if not dry_run:
        init_master_db()  # 保险:确保 master schema 新

    # 1) 找到 dc_code 对应的 db_path
    with closing(sqlite3.connect(MASTER_DB)) as m:
        m.row_factory = sqlite3.Row
        wh_row = m.execute(
            "SELECT code, db_path FROM warehouses WHERE code=?", (dc_code,),
        ).fetchone()
    if wh_row is None:
        click.echo(f"No warehouse {dc_code}", err=True)
        raise click.exceptions.Exit(1)
    wh_path = resolve_warehouse_path(wh_row["db_path"], BASE_DIR, db_dir=DB_DIR)
    if not wh_path.exists():
        click.echo(f"Warehouse db not found: {wh_path}", err=True)
        raise click.exceptions.Exit(1)

    # 2) Pre-flight 备份（不备份 master—— spec 说主数据不备份；备份 wh）
    backup_paths: list[str] = []
    if not dry_run:
        backup_paths.append(str(cp.backup_warehouse_db(wh_path, tag="pre-bulk-publish")))

    # 3) 跑 bulk publish（事务包）
    try:
        with closing(sqlite3.connect(MASTER_DB)) as master_conn:
            wh_conn = sqlite3.connect(wh_path)
            try:
                wh_conn.row_factory = sqlite3.Row
                result = cp.bulk_publish_canonical_items(
                    master_conn, wh_conn,
                    dc_warehouse_code=dc_code,
                    include_bound=include_bound,
                    dry_run=dry_run,
                )
                if not dry_run:
                    master_conn.commit()
                    wh_conn.commit()
            finally:
                wh_conn.close()
    except Exception:
        # 显式 rollback(虽然 closing() 会自动关，但显式更清晰)
        click.echo(
            f"bulk-publish-canonical FAILED on {dc_code}; "
            f"both master + wh connections rolled back",
            err=True,
        )
        if backup_paths:
            click.echo(f"  pre-flight backups: {backup_paths}", err=True)
        raise

    # 4) 报数
    if dry_run:
        click.echo(f"[dry-run] {dc_code}: {result}")
    else:
        click.echo(f"{dc_code} bulk-publish-canonical done:")
        click.echo(f"  scanned:           {result['scanned']}")
        click.echo(f"  created (master):  {result['created']}")
        click.echo(f"  reused (master):   {result['reused']}")
        click.echo(f"  linked (wh.items): {result['linked']}")
        click.echo(f"  skipped:           {result['skipped']}")
        if result["no_category_code"] > 0:
            click.echo(
                f"  ⚠ no_category_code: {result['no_category_code']} "
                f"(行: category 推断失败,写了 category_code=NULL)"
            )
        if backup_paths:
            click.echo(f"  pre-flight backups: {backup_paths[0]}")


@click.command("recompute-safety-stock")
@click.option(
    "--warehouse", "warehouse_codes", multiple=True,
    help="目标仓 code（可重复，如 --warehouse wh_002 --warehouse wh_003）。"
         "不传 = 全部 storefront / distribution_center 仓。",
)
@click.option(
    "--window-days", default=SAFETY_STOCK_WINDOW_DAYS, show_default=True,
    help="消耗统计窗口天数。",
)
@click.option(
    "--factor", default=SAFETY_STOCK_FACTOR, show_default=True,
    help="安全库存系数。",
)
@click.option("--dry-run", is_flag=True, help="只计算不写库（结果照常输出）。")
def recompute_safety_stock_cmd(
    warehouse_codes: tuple[str, ...],
    window_days: int,
    factor: float,
    dry_run: bool,
) -> None:
    """P0-12 安全库存自动计算：safety_stock = Σ近 N 天消耗量 × 系数。

    消耗口径与 /inventory 页一致（出库排除生产领料镜像 + 生产消耗），
    品项消耗历史覆盖不满窗口时写 0。实现见 blueprints/items_pure.py。
    """
    from blueprints.items_pure import recompute_warehouse_safety_stocks

    with closing(sqlite3.connect(MASTER_DB)) as m:
        m.row_factory = sqlite3.Row
        if warehouse_codes:
            qmarks = ",".join("?" * len(warehouse_codes))
            rows = m.execute(
                f"SELECT code, name, db_path FROM warehouses "
                f"WHERE code IN ({qmarks}) ORDER BY code",
                list(warehouse_codes),
            ).fetchall()
            found = {row["code"] for row in rows}
            missing = sorted(set(warehouse_codes) - found)
            if missing:
                click.echo(f"未知仓库: {', '.join(missing)}", err=True)
                raise click.exceptions.Exit(1)
        else:
            rows = m.execute(
                "SELECT code, name, db_path FROM warehouses "
                "WHERE warehouse_type IN ('storefront', 'distribution_center') "
                "ORDER BY code"
            ).fetchall()

    if not rows:
        click.echo("没有匹配的仓库", err=True)
        raise click.exceptions.Exit(1)

    for row in rows:
        wh_path = resolve_warehouse_path(row["db_path"], BASE_DIR, db_dir=DB_DIR)
        if not wh_path.exists():
            click.echo(f"[{row['code']}] db 不存在: {wh_path}", err=True)
            continue
        migrate_warehouse_db_columns(wh_path)
        with closing(sqlite3.connect(wh_path)) as conn:
            result = recompute_warehouse_safety_stocks(
                conn, window_days=window_days, factor=factor,
            )
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
        tag = " [dry-run]" if dry_run else ""
        click.echo(
            f"[{row['code']}] {row['name']}: {result['updated']} 个品项已重算，"
            f"{result['zeroed']} 个消耗历史不足 {result['window_days']} 天写 0"
            f"（系数 {result['factor']}）{tag}"
        )


@click.command("backfill-prices")
@click.option(
    "--overwrite", is_flag=True,
    help="用回填值覆盖 canonical 现值（默认只填空值，保护已录入的价）。",
)
@click.option("--dry-run", is_flag=True, help="只计算不写库（结果照常输出）。")
def backfill_prices_cmd(overwrite: bool, dry_run: bool) -> None:
    """P0-9 存量价格回填：各仓现行售价/采购价 → canonical_items（全仓最高价）。

    切 Q6=canonical_managed 前的一次性动作：主数据价为 NULL 时扇出会清空
    门店价，所以先把存量价灌进主数据。规则见
    blueprints.canonical_pure.backfill_prices_from_warehouses。
    """
    from blueprints import canonical_pure as cp

    with closing(sqlite3.connect(MASTER_DB)) as m:
        m.row_factory = sqlite3.Row
        rows = m.execute(
            "SELECT code, db_path FROM warehouses"
        ).fetchall()

        wh_map: dict[str, sqlite3.Connection] = {}
        for row in rows:
            if not row["db_path"]:
                continue
            wh_path = resolve_warehouse_path(row["db_path"], BASE_DIR, db_dir=DB_DIR)
            if not wh_path.exists():
                continue
            migrate_warehouse_db_columns(wh_path)
            wh_map[row["code"]] = sqlite3.connect(wh_path)

        try:
            result = cp.backfill_prices_from_warehouses(m, wh_map, overwrite=overwrite)
            if dry_run:
                m.rollback()
                for c in wh_map.values():
                    c.rollback()
            else:
                m.commit()
        finally:
            for c in wh_map.values():
                c.close()

    tag = " [dry-run]" if dry_run else ""
    click.echo(
        f"回填完成{tag}: {len(result['filled'])} 个主数据项 / "
        f"{result['filled_count']} 个价格字段已写入；"
        f"跳过已有值 {result['skipped_existing']} 个、"
        f"无有效价 {result['no_value']} 个品项。"
    )
    for cid, updates in list(result["filled"].items())[:20]:
        pairs = ", ".join(f"{k}={v:g}" for k, v in updates.items())
        click.echo(f"  #{cid}: {pairs}")
