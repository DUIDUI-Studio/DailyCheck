"""Shared helpers used by business blueprints.

Each blueprint assumes g.user / g.warehouse / g.role are populated by
blueprints/auth.py's before_app_request hook.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation

from flask import (
    g,
    jsonify,
    render_template,
    request,
    session,
)

from db import get_warehouse_db


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_db():
    """Backward-compat shim: the legacy code called get_db() inside views."""
    return get_warehouse_db()


def fixed_category_ids() -> list[int]:
    """Return the ids of every category in this warehouse.

    NOTE: despite the historical name this returns ALL rows of the
    warehouse's `categories` table, including store-local custom
    categories — not only the fixed seed set.
    """
    db = get_warehouse_db()
    rows = db.execute(
        "SELECT id, name FROM categories ORDER BY id"
    ).fetchall()
    return [r["id"] for r in rows]


def warehouse_categories_in_clause() -> tuple[str, list[str]]:
    """按当前仓库自身的 categories 表生成 IN 子句。

    让每家店用自己的品类集合。极端情况(仓库无 categories)
    返回 ("1", [0]) 防御性 0 行。
    """
    db = get_warehouse_db()
    names = [r["name"] for r in db.execute(
        "SELECT name FROM categories ORDER BY id"
    ).fetchall()]
    if not names:
        return "1", [0]
    return ",".join("?" for _ in names), names


# 向后兼容别名:旧 fixed_categories_in_clause 已废弃,统一改读仓库自身 categories。
# Deprecated: use warehouse_categories_in_clause directly.
fixed_categories_in_clause = warehouse_categories_in_clause


def gen_sku() -> str:
    return f"AUTO-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"


# Quantities are decimal with 2 dp. Float would be lossy
# (e.g. 0.1 + 0.2 = 0.30000000000000004); Decimal preserves precision.
def parse_qty(raw) -> float:
    """Parse a quantity value (str | int | float | None) as float with 2 dp.

    Uses Decimal internally to avoid float-string rounding traps
    (0.1 + 0.2 = 0.30000000000000004) and emits float() so sqlite3
    accepts the value as a parameter binding. The 2-dp quantize keeps
    "1.55" from becoming 1.5500000000000003.

    Returns 0.0 on empty / None / invalid input — callers decide
    whether to treat 0 as a no-op (skip) or an explicit value.
    Negative numbers are preserved — the caller is expected to
    validate non-negativity (or not) before/after calling.
    """
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        try:
            return float(Decimal(str(raw)).quantize(Decimal('0.01')))
        except InvalidOperation:
            return 0.0
    s = str(raw).strip()
    if not s:
        return 0.0
    try:
        v = Decimal(s).quantize(Decimal('0.01'))
    except InvalidOperation:
        return 0.0
    return float(v)


def grams_to_stock(grams: float, gram_per_unit: float) -> float:
    """克 → 库存单位。

    gram_per_unit<=0 表示该物品未启用克换算，原样返回入参
    （此时调用方传入的本就是库存单位量）。否则做 grams/gram_per_unit
    的除法并量化到 2 位小数（与系统其余数量精度一致）。
    """
    if gram_per_unit <= 0:
        return float(Decimal(str(grams)).quantize(Decimal('0.01')))
    return float(
        (Decimal(str(grams)) / Decimal(str(gram_per_unit)))
        .quantize(Decimal('0.01'))
    )


def aux_to_base(aux_qty: float, aux_rate: float) -> float:
    """辅单位 → 基础单位。aux_rate<=0 表示无辅单位，原样返回（防御）。"""
    if aux_rate <= 0:
        return float(Decimal(str(aux_qty)).quantize(Decimal('0.01')))
    return float(
        (Decimal(str(aux_qty)) / Decimal(str(aux_rate)))
        .quantize(Decimal('0.01'))
    )


def base_to_aux(base_qty: float, aux_rate: float) -> float:
    """基础单位 → 辅单位（仅用于显示换算预览）。aux_rate<=0 返回原值。"""
    if aux_rate <= 0:
        return float(Decimal(str(base_qty)).quantize(Decimal('0.01')))
    return float(
        (Decimal(str(base_qty)) * Decimal(str(aux_rate)))
        .quantize(Decimal('0.01'))
    )


def qty_to_stock_units(qty, item: dict):
    """配方用量 (克 或 库存单位) → 库存单位（Decimal, 2dp）。

    item 必须含 gram_per_unit / aux_rate / unit。复用 grams_to_stock 的口径：
    gram_per_unit > 0 → qty 视为克，除以 gram_per_unit；否则 qty 即库存单位。
    返回 Decimal（不转 float，保持下游 cost 计算精度）。
    """
    qty_d = Decimal(str(qty)).quantize(Decimal("0.01"))
    gpu = float(item.get("gram_per_unit") or 0)
    if gpu > 0:
        return (qty_d / Decimal(str(gpu))).quantize(Decimal("0.01"))
    return qty_d


# 向后兼容：grams_to_stock 是 aux_to_base 的特例
# （但生产代码目前直接定义 grams_to_stock，这里保留兼容别名给测试与未来使用）


def fmt_qty(value) -> str:
    """Format a quantity for display: trim trailing zeros but keep
    up to 2 decimal places. Decimal('1.50') → '1.5' (but display
    as '1.50' if we wanted). Returns '0' for None / zero."""
    if value is None:
        return '0'
    d = Decimal(str(value)).quantize(Decimal('0.01'))
    s = str(d)
    # '1.50' -> '1.5'; '1.00' -> '1'
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return s or '0'


def render(template: str, **context):
    """Pass common context (current warehouse / user / role) implicitly."""
    ctx = dict(context)
    if "warehouse" not in ctx and g.get("warehouse") is not None:
        ctx["warehouse"] = g.warehouse
    if "user" not in ctx and g.get("user") is not None:
        ctx["user"] = g.user
    return render_template(template, **ctx)


def register_jinja_filters(app) -> None:
    """Expose fmt_qty and fmt_money to Jinja templates."""
    app.jinja_env.filters["fmt_qty"] = fmt_qty
    app.jinja_env.filters["fmt_money"] = fmt_money
    # Issue #122：订货单页面仓库显示 "name (code)"，便于审批人识别门店。
    # 注意：注册走 globals 而非 filters——因为 fmt_warehouse 是双参数函数，模板
    # 端用 `{{ fmt_warehouse(a, b) }}` 直接调用。Jinja filter pipe 形式
    # `{{ a | fmt_warehouse(b) }}` 在某些 Flask 版本下需 filter 单参数 + pipe 形式
    # 才生效；双参函数更直接走 globals 通道，避免 `UndefinedError` 误报。
    app.jinja_env.globals["fmt_warehouse"] = fmt_warehouse


def fmt_warehouse(name: str | None, code: str | None) -> str:
    """Issue #122：仓库显示 "name (code)"，name 缺失或与 code 等同时降级为 code。

    模板里直接 `{{ fmt_warehouse(order.store_warehouse_name, order.store_warehouse_code) }}`
    即可。空 code 返空字符串（防御）。
    """
    if not code:
        return ""
    if not name or name == code:
        return code
    return f"{name} ({code})"


def wants_ajax() -> bool:
    """True for AJAX requests sent by static/ajax-form.js.

    We accept both `X-Requested-With: fetch` (set by our interceptor) and
    `Accept: application/json` (forward-compatible for tools / tests).
    """
    h = request.headers
    if h.get("X-Requested-With", "").lower() == "fetch":
        return True
    accept = h.get("Accept", "")
    return "application/json" in accept


def _redirect_kind(location: str | None, endpoint: str | None) -> str:
    """Classify a 3xx Location into an auth/warehouse/business outcome.

    Why this exists (2026-10-18 假成功事故根修):
      auth.py 的 before_app_request 在会话过期时直接 ``redirect(/login)``
      短路返回——此时 request.endpoint 仍是原目标视图（如 items.delete），
      而 **不是** auth.login。旧版 hook 无条件把任何 3xx 改写成
      ``200 {ok:true}``，于是「登录过期」被前端当成「操作成功」：弹已提交、
      清空输入、实际一条没写。

    分类只认「重定向去哪」，不认「谁触发的」，因此对新增端点天然成立：
      - → 登录页 且 endpoint 不是 logout      ⇒ "auth"      (会话过期)
      - → 选仓页                              ⇒ "warehouse" (未选仓库)
      - 其它 PRG（含 logout 成功回登录页）    ⇒ "business"  (真成功)

    用 url_for 解析路径而非硬编码 "/login"，路由改名不会静默失效。
    """
    if not location:
        return "business"
    # 去掉 query string（?next=...）再比路径
    path = location.split("?", 1)[0]
    try:
        from flask import url_for

        login_path = url_for("auth.login").split("?", 1)[0]
        picker_path = url_for("auth.warehouse_picker").split("?", 1)[0]
    except Exception:  # noqa: BLE001 — 端点缺失时退回保守判定（当业务成功）
        return "business"
    if path == picker_path:
        return "warehouse"
    if path == login_path:
        # logout 成功也回登录页，但那是真成功，不能误判成会话过期
        if endpoint == "auth.logout":
            return "business"
        return "auth"
    return "business"


def register_ajax_handlers(app) -> None:
    """after_request hook: convert 3xx redirects into JSON for AJAX callers.

    When a row-level action (delete / rollback / toggle / ...) is submitted
    via the ajax-form.js interceptor, the view still does its PRG
    `redirect(...)` as normal. This hook catches the resulting 3xx and
    rewrites it into a JSON envelope so the client can decide what to do
    locally (default: remove the row from the DOM). The original redirect
    target is preserved in `location`, and any pending flash message is
    drained into `message`.

    ⚠️ 不再无条件 ok:true。3xx 有三种语义（见 _redirect_kind）：
      - business  → 200 {ok:true,  location, message}   真 PRG 成功
      - auth      → 401 {ok:false, reason:auth_required,      location, message}
      - warehouse → 409 {ok:false, reason:warehouse_required, location, message}
    401/409 让 fetch 的 res.ok=false 走失败分支，杜绝「登录过期弹已提交」。

    Non-AJAX requests (full-page POST, browser navigation, MCP, ...)
    keep the existing redirect behaviour byte-for-byte — zero observable
    change for everyone who doesn't use the interceptor.
    """

    @app.after_request
    def _ajax_redirect_to_json(response):
        if not wants_ajax():
            return response
        # Only intercept the success-path PRG redirects.
        if not (300 <= response.status_code < 400):
            return response
        # Build JSON envelope. after_request MUST return a Response (not a
        # tuple) — Flask later calls response.vary.add("Cookie") and other
        # attrs on it, which tuples don't support.
        location = response.headers.get("Location")
        # Drain pending flash messages so the AJAX client can surface them.
        # For AJAX callers there is no next full-page render to consume them,
        # so popping is the right thing. Non-AJAX callers never reach here.
        flashes = session.pop("_flashes", []) if "_flashes" in session else []
        message = "\n".join(str(m) for _, m in flashes) if flashes else ""
        # category="error" 的 flash 表示「业务规则拒绝了这次操作」——视图
        # 仍然是 redirect(PRG)，但结果不是成功。不区分就会重演「有生产记录
        # 的产品删不掉，前端却把卡片移除了」的假成功（本次生产配方事故）。
        has_error = any(cat == "error" for cat, _ in flashes)

        kind = _redirect_kind(location, request.endpoint)
        if kind == "auth":
            payload = {
                "ok": False,
                "reason": "auth_required",
                "message": message or "登录已过期，请重新登录后再试。",
            }
            status = 401
        elif kind == "warehouse":
            payload = {
                "ok": False,
                "reason": "warehouse_required",
                "message": message or "请先选择仓库。",
            }
            status = 409
        elif has_error:
            payload = {
                "ok": False,
                "reason": "business_rule",
                "message": message or "操作未生效，请检查后重试。",
            }
            status = 409
        else:
            payload = {"ok": True}
            if message:
                payload["message"] = message
            status = 200
        if location:
            payload["location"] = location

        envelope = jsonify(payload)
        envelope.status_code = status
        return envelope


def register_template_context(app) -> None:
    """Expose current_role and g.user/is_admin to every template.

    Also injects `unread_notifications_count` for the currently logged-in
    user, so the sidebar / ctx-bar can render a notification badge
    (PRD §1.1 A6). Computed lazily — only one COUNT query per request.
    """
    @app.context_processor
    def _inject():
        role = g.get("role")
        unread = 0
        feedback_open = 0
        user = g.get("user")
        is_admin_flag = bool(user["is_admin"]) if user is not None else False
        if user is not None:
            try:
                # Use a direct sqlite3 connection (not get_master_db) to
                # avoid pulling g.state into a context that may not be
                # available (e.g. CLI / error handlers). The read is
                # idempotent; no row mutation.
                import sqlite3 as _sq

                from config import MASTER_DB
                with _sq.connect(MASTER_DB) as m:
                    row = m.execute(
                        "SELECT COUNT(*) AS c FROM notifications "
                        "WHERE user_id=? AND read_at IS NULL",
                        (user["id"],),
                    ).fetchone()
                    unread = int(row[0]) if row else 0
                    # 反馈收件箱角标只对平台超管查：普通用户看到「有 3 条待处理」
                    # 却点不进去，是纯噪音。一次 COUNT 换一个可用的待办提醒。
                    if is_admin_flag:
                        frow = m.execute(
                            "SELECT COUNT(*) AS c FROM feedback_tickets "
                            "WHERE status='open'"
                        ).fetchone()
                        feedback_open = int(frow[0]) if frow else 0
            except Exception:  # noqa: BLE001
                # Never break template rendering over a count failure —
                # fall back to 0 (no badge).
                unread = 0
                feedback_open = 0
        wh_type = g.warehouse["warehouse_type"] if g.get("warehouse") is not None else None
        # v2 账号管理（feat/user-admin-v2）：把当前用户的 tenant_id 注入模板，
        # 让账号管理 UI 显示「当前租户」并在筛选器里默认选中。
        # 兼容两种 user 来源：sqlite3.Row from master.db（有 tenant_id 列），
        # 以及测试 fixture 手搓的 dict（可能没 tenant_id）—— 后者用 try/except
        # 兜底而不是 KeyError，避免破坏已有测试。
        current_tenant_id = None
        if user is not None:
            try:
                current_tenant_id = user["tenant_id"]
            except (KeyError, IndexError):
                current_tenant_id = None
        from permissions import has_permission as _has_permission

        return {
            "current_role": role["role"] if role else None,
            "unread_notifications_count": unread,
            "feedback_open_count": feedback_open,
            # Mirror g.user["is_admin"] into the template namespace. base.html
            # gates several nav links on `is_admin or is_storefront`, but the
            # bare `is_admin` name was never injected — so admins lost those
            # links in non-storefront warehouses (e.g. the R&D center). This
            # restores the documented "admin not limited by warehouse type"
            # behaviour. See base.html lines 27/35.
            "is_admin": is_admin_flag,
            # Warehouse type flags. Hoisted here from `{% set %}` in base.html's
            # sidebar block — Jinja2 block scope doesn't propagate to child
            # template blocks, so items.html / edit_item.html couldn't see
            # `is_rd` and silently hid the 进货单价 (unit_cost) field in the
            # R&D center. Inject globally so all templates can use them.
            "is_rd": wh_type == "rd",
            "is_storefront": wh_type == "storefront",
            "is_distribution_center": wh_type == "distribution_center",
            "current_tenant_id": current_tenant_id,
            # 按权限点启停导航（Gene 采购动作不绑死 gene_ops 角色名）。
            "has_permission": _has_permission,
        }


def fmt_money(value) -> str:
    """Render a money value with thousands separator and 2 dp."""
    if value is None:
        return "0.00"
    try:
        d = Decimal(str(value)).quantize(Decimal('0.01'))
    except InvalidOperation:
        return "0.00"
    return f"{d:,.2f}"
