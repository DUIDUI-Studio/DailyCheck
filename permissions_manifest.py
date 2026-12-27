"""权限矩阵单一事实来源（Single Source of Truth）。

本模块**只放数据**（无 Flask / 无 DB 依赖），供三方共用：
  1. 运行时守卫 `permissions.py`（权限点 code、角色包）
  2. 管理 UI（角色权限矩阵视图；阶段 2）
  3. 测试（`tests/test_route_permission_matrix.py` 的 deny/allow 矩阵与覆盖校验）

依据：docs/2026-10-12-permission-spec.md（附录 A/B，2026-10-13 Eric 终裁锁定）。

约定：
  - `ROUTE_MATRIX` 覆盖全部已注册路由（含 static/health）；新增路由未登记 → Test A 失败。
  - 意图（intent）取值见下方常量；兼容层意图用 `ROLE_PREFIX` 前缀表达（不迁移的旧 require_role）。
"""
from __future__ import annotations

# ---------------------------------------------------------------------------
# 权限点目录（存量、MCP 与独立字段权限；内置角色包保持不变）
#   category  : 分组（UI 矩阵分域）
#   risk      : 'normal' | 'sensitive' | 'critical'（UI 高亮 + 测试断言）
#   description: 中文可读
# ---------------------------------------------------------------------------
PERMISSION_CATALOG: dict[str, dict[str, str]] = {
    "order.view":              {"category": "order",  "risk": "normal",    "description": "门店订单 list/detail/变更方案只读（MCP token）"},
    "order.change":            {"category": "order",  "risk": "sensitive", "description": "订单变更预览/提交/撤回（MCP token；操作者仍要 order.approve）"},
    "stock.outbound.view":     {"category": "stock",  "risk": "normal",    "description": "出库记录只读（MCP）"},
    "stock.restock.view":      {"category": "stock",  "risk": "normal",    "description": "入库记录只读（MCP）"},
    "item.lifecycle.view":     {"category": "item",   "risk": "normal",    "description": "品项生命周期 list/detail（MCP）"},
    "inventory.view":          {"category": "inventory", "risk": "normal", "description": "MCP/库存只读：仓列表、品项、流水"},
    "consumption.view":        {"category": "consumption", "risk": "normal", "description": "消耗统计只读（MCP）"},
    "forecast.view":           {"category": "forecast", "risk": "normal", "description": "需求预测只读（MCP）"},
    "procurement.view":        {"category": "procurement", "risk": "normal", "description": "采购建议只读（MCP）"},
    "canonical.view":          {"category": "canonical", "risk": "normal", "description": "主数据只读（MCP）"},
    "canonical.create":        {"category": "canonical", "risk": "critical", "description": "新建主数据（MCP）"},
    "canonical.update":        {"category": "canonical", "risk": "critical", "description": "更新主数据字段（MCP）"},
    "canonical.claim":         {"category": "canonical", "risk": "sensitive", "description": "仓内品项认领到主数据（MCP）"},
    "canonical.unclaim":       {"category": "canonical", "risk": "sensitive", "description": "解绑仓内品项与主数据（MCP）"},
    "canonical.fanout":        {"category": "canonical", "risk": "critical", "description": "主数据扇出到多仓（MCP）"},
    "canonical.resolve_conflict": {"category": "canonical", "risk": "critical", "description": "裁决主数据冲突（MCP）"},
    "canonical.set_binding_active": {"category": "canonical", "risk": "sensitive", "description": "启停仓内绑定（MCP）"},
    "wms.view":                {"category": "wms", "risk": "normal", "description": "外仓库存/单据只读（不含 document_lines）"},
    "routing.view":            {"category": "routing", "risk": "normal", "description": "停订路由状态（策略通道对齐）"},
    "routing.pause":           {"category": "routing", "risk": "critical", "description": "暂停原仓新订货"},
    "routing.restore":         {"category": "routing", "risk": "critical", "description": "恢复原仓订货"},
    "production.consumption.view": {"category": "production", "risk": "sensitive", "description": "生产耗料只读（策略通道对齐）"},
    # order.*
    "order.create":            {"category": "order",  "risk": "normal",    "description": "创建订货单（含购物车增删改）"},
    "order.approve":           {"category": "order",  "risk": "critical",  "description": "审批订货单（DC 侧 review）"},
    "order.ship":              {"category": "order",  "risk": "sensitive", "description": "DC 发货 / 门店整单交付确认"},
    "order.receive":           {"category": "order",  "risk": "sensitive", "description": "门店收货确认"},
    "transfer.create":         {"category": "order",  "risk": "sensitive", "description": "总仓发起调货（创建发往分仓的调货单）"},
    "order.cancel.any":        {"category": "order",  "risk": "critical",  "description": "取消任意订货单（越权撤单，非 owner 场景）"},
    # stock.*
    "stock.outbound":          {"category": "stock",  "risk": "sensitive", "description": "出库执行（扣账）"},
    "stock.outbound.rollback": {"category": "stock",  "risk": "critical",  "description": "出库回退（冲销扣账）"},
    "stock.stocktake":         {"category": "stock",  "risk": "normal",    "description": "盘点录入 / 提交 / 修正 / 回滚"},
    "stock.stocktake.approve": {"category": "stock",  "risk": "critical",  "description": "盘点审批（生成盘亏出库）"},
    "stock.adjust":            {"category": "stock",  "risk": "sensitive", "description": "库存调整单提交 / 回滚 / 删除"},
    "stock.restock":           {"category": "stock",  "risk": "sensitive", "description": "补货申请提交 / 状态跃迁 / 删除"},
    "stock.purchase_receive":  {"category": "stock",  "risk": "sensitive", "description": "采购到货专属入账（MCP/Web 日常入库；不含通用补货）"},
    "stock.internal_receive":  {"category": "stock",  "risk": "sensitive", "description": "按仓按渠道的内部普通入库提交（不含采购/调拨/盘点/通用补货）"},
    # procurement.* —— Gene 供应商采购单与来源登记（不含审批/支付）
    "procurement.po.manage":       {"category": "procurement", "risk": "sensitive", "description": "供应商采购单：创建/修订草稿/提交/作废"},
    "procurement.source.register": {"category": "procurement", "risk": "sensitive", "description": "采购来源登记（WMS 镜像与纸质凭证；不含更正/跳过核验）"},
    "procurement.cost.view":       {"category": "procurement", "risk": "sensitive", "description": "查看/填报采购单成本（不含单品售价 item.price.view）"},
    # item.*
    "item.view":               {"category": "item",   "risk": "normal",    "description": "查看品项信息"},
    "item.edit":               {"category": "item",   "risk": "sensitive", "description": "编辑品项"},
    "item.create":             {"category": "item",   "risk": "sensitive", "description": "新建品项"},
    "item.delete":             {"category": "item",   "risk": "critical",  "description": "删除品项（历史倒挂点；维持平台级）"},
    "item.price.view":         {"category": "item",   "risk": "sensitive", "description": "查看售价 / 成本字段（单品上下文）"},
    "item.price.edit":         {"category": "item",   "risk": "critical",  "description": "编辑售价 / 采购价（Q6 canonical_managed）"},
    # item.lifecycle.* —— Gene 品项上线旁支专用；不含价格 / 库存 / 平台主数据总闸
    "item.lifecycle.create":   {"category": "item",   "risk": "sensitive", "description": "品项生命周期：新建主数据（无价格）"},
    "item.lifecycle.update":   {"category": "item",   "risk": "sensitive", "description": "品项生命周期：更新白名单字段，并可在授权仓同步已绑定分类与受限定价"},
    "item.lifecycle.publish":  {"category": "item",   "risk": "sensitive", "description": "品项生命周期：来源仓映射与目标门店发布"},
    "item.lifecycle.orderable":{"category": "item",   "risk": "sensitive", "description": "品项生命周期：可订开关与门店下架（不改 is_active）"},
    # report.*
    "report.view":             {"category": "report", "risk": "normal",    "description": "查看非成本报表"},
    "report.export":           {"category": "report", "risk": "sensitive", "description": "导出报表（CSV）"},
    "report.cost.view":        {"category": "report", "risk": "sensitive", "description": "查看报表 / 导出中的成本金额列"},
    # recipe.rd.* (source warehouse grants)
    "recipe.rd.edit":           {"category": "recipe", "risk": "normal", "description": "编辑研发配方草稿、提交审批及预览"},
    "recipe.rd.approve":        {"category": "recipe", "risk": "critical", "description": "独立批准并冻结研发配方"},

    "recipe.rd.scoped.edit":    {"category": "recipe", "risk": "normal", "description": "编辑指定研发配方或提交指定版本"},
    "recipe.rd.scoped.approve": {"category": "recipe", "risk": "critical", "description": "独立批准指定研发配方或版本"},
    "item.lifecycle.cost.view": {"category": "item", "risk": "sensitive", "description": "查看品项采购成本"},
    "item.lifecycle.cost.edit": {"category": "item", "risk": "critical", "description": "修改品项采购成本"},
    "item.lifecycle.store_supply.view": {"category": "item", "risk": "sensitive", "description": "查看供店价"},
    "item.lifecycle.store_supply.edit": {"category": "item", "risk": "critical", "description": "修改供店价"},
    "wms.document.lines": {"category": "wms", "risk": "sensitive", "description": "按策略查看外仓单据行"},

    # admin.*（不进任何仓库角色包，仅平台超管）
    "admin.user.manage":       {"category": "admin",  "risk": "critical",  "description": "用户与绑定管理"},
    "admin.token.manage":      {"category": "admin",  "risk": "critical",  "description": "Agent Token 管理"},
    "admin.warehouse.manage":  {"category": "admin",  "risk": "critical",  "description": "仓库管理"},
    "admin.canonical.manage":  {"category": "admin",  "risk": "critical",  "description": "主数据管理"},
    "admin.role.manage":       {"category": "admin",  "risk": "critical",  "description": "角色 / 权限矩阵管理（阶段 2 UI）"},
}

# Gene 订单+专属收货/采购到货基线（既有 gene_ops；不含采购单/来源/成本）
_GENE_ORDER_INBOUND: frozenset[str] = frozenset({
    "order.create", "order.approve", "order.ship", "transfer.create",
    "order.receive", "stock.purchase_receive",
})

# ---------------------------------------------------------------------------
# 14 个内置角色包（Spec 附录 A + order_ops / gene_* / item_ops / RD 旁支）
#   阶梯包 staff ⊆ manager ⊆ admin；viewer / finance / order_ops / gene_* / item_ops / rd_* 为旁支（rank=None）
#   同仓只能绑一个 builtin 包；新采购动作按独立旁支启用，不写入既有 gene_ops。
# ---------------------------------------------------------------------------
ROLE_PACKAGES: dict[str, frozenset[str]] = {
    "staff": frozenset({
        "order.create", "order.receive", "stock.outbound", "stock.outbound.rollback",
        "stock.stocktake", "stock.adjust", "stock.restock",
        "item.view", "report.view", "report.export",
    }),
    "manager": frozenset({
        "order.create", "order.receive", "stock.outbound", "stock.outbound.rollback",
        "stock.stocktake", "stock.adjust", "stock.restock",
        "item.view", "report.view", "report.export",
        "order.approve", "order.ship", "item.edit", "item.create",
        "item.price.view", "report.cost.view",
        "stock.stocktake.approve",  # 终裁①：由 admin 上移至 manager
        "transfer.create",          # 总仓调货发起（manager 起，见 2026-10-19 设计）
    }),
    "admin": frozenset({
        "order.create", "order.receive", "stock.outbound", "stock.outbound.rollback",
        "stock.stocktake", "stock.adjust", "stock.restock",
        "item.view", "report.view", "report.export",
        "order.approve", "order.ship", "item.edit", "item.create",
        "item.price.view", "report.cost.view",
        "stock.stocktake.approve",
        "item.price.edit",  # 终裁②：item.delete 已移出，不含
        "transfer.create",
    }),
    "rd_research": frozenset({"recipe.rd.edit"}),
    "rd_approver": frozenset({"recipe.rd.approve"}),
    "viewer": frozenset({"item.view", "report.view", "report.export"}),
    "finance": frozenset({"item.view", "report.view", "report.export", "report.cost.view"}),
    # 订单专属旁支：仅订单读写操作点，不含库存调整 / 通用补货 / 主数据 / 平台管理。
    # 既有仅订单主体保持此包，不因入库交付被整包扩权。
    "order_ops": frozenset({
        "order.create", "order.approve", "order.ship", "transfer.create",
    }),
    # Gene 既有入库主体：订单 4 点 + 专属收货 + 采购到货。
    # 刻意不含 procurement.* / item.price.view / stock.restock；新动作按下方旁支按仓启用。
    "gene_ops": _GENE_ORDER_INBOUND,
    # 采购单经办：基线 + 采购单管理 + 采购成本（不含售价 item.price.view、不含来源登记）。
    "gene_po": _GENE_ORDER_INBOUND | frozenset({
        "procurement.po.manage", "procurement.cost.view",
    }),
    # 来源登记经办：基线 + 来源登记（不含采购单与成本）。
    "gene_source": _GENE_ORDER_INBOUND | frozenset({
        "procurement.source.register",
    }),
    # 来源 + 采购单经办（无成本）：= gene_source ∪ {procurement.po.manage}。
    # 供已有 gene_source 试点仓改绑；不自动扩写既有 gene_source / gene_po 包。
    "gene_source_po": _GENE_ORDER_INBOUND | frozenset({
        "procurement.source.register", "procurement.po.manage",
    }),
    # 采购全流程经办：基线 + 采购单 + 来源 + 采购成本（仍不含 stock.restock / 售价）。
    "gene_procurement": _GENE_ORDER_INBOUND | frozenset({
        "procurement.po.manage", "procurement.source.register", "procurement.cost.view",
    }),
    # 品项生命周期旁支：建档/更新白名单字段（含受限仓内分类同步与定价）/发布/可订下架。
    # 不含全局 item.price.edit、库存调整、全局 canonical 管理或平台权；缺货停订仍走 routing_*。
    "item_ops": frozenset({
        "item.lifecycle.create",
        "item.lifecycle.update",
        "item.lifecycle.publish",
        "item.lifecycle.orderable",
    }),
}

# 内置包 code（14 个：阶梯 3 + 旁支 11）
BUILTIN_ROLE_CODES: tuple[str, ...] = (
    "staff", "manager", "admin", "viewer", "finance", "order_ops",
    "gene_ops", "gene_po", "gene_source", "gene_source_po", "gene_procurement",
    "item_ops", "rd_research", "rd_approver",
)
# 阶梯三包（只此三者参与包含关系断言）
LADDER_ROLE_CODES: tuple[str, ...] = ("staff", "manager", "admin")

# 权限数契约（播种断言 / 测试核对基准）
BUILTIN_PACKAGE_SIZES: dict[str, int] = {
    "staff": 10, "manager": 18, "admin": 19, "viewer": 3, "finance": 4,
    "order_ops": 4, "gene_ops": 6, "gene_po": 8, "gene_source": 7,
    "gene_source_po": 8, "gene_procurement": 9, "item_ops": 4,
    "rd_research": 1, "rd_approver": 1,
}

# 角色显示名 + rank（rank=None 表示旁支，不参与阶梯）
ROLE_META: dict[str, tuple[str, int | None]] = {
    "rd_research": ("研发配方编辑", None),
    "rd_approver": ("研发配方审批", None),
    "staff":   ("基础作业", 1),
    "manager": ("管理审批", 2),
    "admin":   ("仓管理", 3),
    "viewer":  ("只读/审计", None),
    "finance": ("财务", None),
    "order_ops": ("订单作业", None),
    "gene_ops": ("Gene入库作业", None),
    "gene_po": ("Gene采购单", None),
    "gene_source": ("Gene来源登记", None),
    "gene_source_po": ("Gene来源+采购单", None),
    "gene_procurement": ("Gene采购全流程", None),
    "item_ops": ("品项作业", None),
}

# 平台级点（不进任何角色包）：admin.* 5 + item.delete + order.cancel.any
PLATFORM_ONLY_PERMS: frozenset[str] = frozenset({
    "admin.user.manage", "admin.token.manage", "admin.warehouse.manage",
    "admin.canonical.manage", "admin.role.manage",
    "item.delete", "order.cancel.any",
})

# MCP token / 策略对齐点：进 catalog 与 agent_tokens.permission_codes_json，
# 默认不进仓库角色包（角色包尺寸契约不变）。人侧写仍用既有 order.* / item.lifecycle.* 等。
TOKEN_SCOPED_PERMS: frozenset[str] = frozenset({
    "order.view", "order.change",
    "stock.restock.view", "stock.outbound.view",
    "inventory.view", "consumption.view", "forecast.view", "procurement.view",
    "canonical.view", "canonical.create", "canonical.update", "canonical.claim",
    "canonical.unclaim", "canonical.fanout", "canonical.resolve_conflict",
    "canonical.set_binding_active",
    "item.lifecycle.view", "wms.view",
    "routing.view", "routing.pause", "routing.restore",
    "production.consumption.view",
})

# ---------------------------------------------------------------------------
# 路由意图 DSL
# ---------------------------------------------------------------------------
PUBLIC = "public"        # 无需登录
LOGIN = "login"          # 仅登录（+ 选仓）
PLATFORM = "platform"    # 仅平台超管（@require_platform_admin 语义）
AGENT = "agent"          # Bearer 共享令牌（机器调用：无 session、无 CSRF）
PERM_PREFIX = "perm:"     # perm:<code>
ANY_PREFIX = "any:"       # any:<code1>|<code2>
ROLE_PREFIX = "role:"     # role:<code>（兼容层：保留 require_role，不迁移）
DC_PREFIX = "dc>"         # 前缀：需 distribution_center 仓类型


def perm(code: str) -> str:
    return f"{PERM_PREFIX}{code}"


def anyperm(*codes: str) -> str:
    return f"{ANY_PREFIX}{'|'.join(codes)}"


# ---------------------------------------------------------------------------
# ROUTE_MATRIX：endpoint -> intent（覆盖全部已注册路由）
# ---------------------------------------------------------------------------
ROUTE_MATRIX: dict[str, str] = {
    # ---- agent_tokens（平台超管；admin.token.manage 名义）----
    "agent_tokens.list_tokens": PLATFORM,
    "access_admin.index": PLATFORM,
    "access_admin.preview": PLATFORM,
    "access_admin.change": PLATFORM,
    "agent_tokens.create_token": PLATFORM,
    "agent_tokens.revoke_token": PLATFORM,
    "inbound_sources.index": PLATFORM,
    "inbound_sources.register": PLATFORM,
    "admin_suppliers.index": PLATFORM,
    "admin_suppliers.register": PLATFORM,
    "admin_suppliers.set_active": PLATFORM,
    # ---- gene procurement（供应商采购单 / 来源 / 普通入库）----
    "gene_procurement.po_list": perm("procurement.po.manage"),
    "gene_procurement.po_new": perm("procurement.po.manage"),
    "gene_procurement.po_create": perm("procurement.po.manage"),
    "gene_procurement.po_detail": perm("procurement.po.manage"),
    "gene_procurement.po_revise": perm("procurement.po.manage"),
    "gene_procurement.po_submit": perm("procurement.po.manage"),
    "gene_procurement.po_void": perm("procurement.po.manage"),
    "gene_procurement.source_list": perm("procurement.source.register"),
    "gene_procurement.source_register": perm("procurement.source.register"),
    "gene_procurement.inbound_form": perm("stock.purchase_receive"),
    "gene_procurement.inbound_submit": perm("stock.purchase_receive"),
    # ---- bot admin（企微 Bot 管理配置台；Issue #79 PR1）----
    "bot_admin.index": PLATFORM,
    "bot_admin.save_config": PLATFORM,
    # ---- auth / pwa ----
    "auth.login": PUBLIC,
    "auth.logout": PUBLIC,
    "auth.warehouse_picker": LOGIN,
    "auth.warehouse_select": LOGIN,
    "pwa.service_worker": PUBLIC,
    "pwa.webmanifest": PUBLIC,
    # ---- canonical ----
    "canonical.canonical_list": LOGIN,
    "canonical.canonical_detail": LOGIN,
    "canonical.canonical_edit": PLATFORM,       # 清除死装饰器（终裁③类）
    "canonical.canonical_binding_active": PLATFORM,
    "canonical.canonical_batch_edit": PLATFORM,
    "canonical.canonical_backfill_prices": PLATFORM,
    "canonical.canonical_diff": LOGIN,
    "canonical.canonical_conflicts": LOGIN,
    "canonical.canonical_resolve_conflict": f"{ROLE_PREFIX}manager",
    "canonical.canonical_unbound": LOGIN,
    "canonical.canonical_claim": f"{ROLE_PREFIX}manager",
    "canonical.canonical_unclaim": f"{ROLE_PREFIX}manager",
    "canonical.canonical_claim_requests": LOGIN,
    "canonical.canonical_submit_claim_request": LOGIN,
    "canonical.canonical_review_claim_request": f"{ROLE_PREFIX}manager",
    "canonical.canonical_bulk_import": f"{ROLE_PREFIX}admin",
    "canonical.canonical_fanout": f"{ROLE_PREFIX}admin",
    "canonical.canonical_fanout_event": LOGIN,
    # ---- core ----
    "core.dashboard": LOGIN,
    "core.land": LOGIN,
    "core.summary": LOGIN,                      # 终裁④：不脱敏
    "core.categories": LOGIN,
    "core.delete_category": f"{ROLE_PREFIX}staff",
    # ---- ops（运维交付看板：托管 dc-dashboard-refresh.timer 的渲染产物）----
    # 内容含部署阶段耗时 / 会话 token 用量，属内部运维信息 → 仅平台超管。
    "ops.ops_dashboard": PLATFORM,
    "item_routing.admin": PLATFORM,
    "item_routing.batch": PLATFORM,
    "item_routing.set_route": PLATFORM,
    "item_routing.delete_route": PLATFORM,
    # ---- owner_approvals（待拍板队列：Prod Agent 登记红线 PR，owner 一键批）----
    # 页面与按钮同档：能看队列的人就是能拍板的人，不拆两级。
    # 三个 /api/ops/approvals* 端点不走本矩阵 —— 它们用 Bearer 共享令牌，
    # 见 blueprints/owner_approvals.py:_agent_authorized。
    "owner_approvals.list_approvals": PLATFORM,
    "owner_approvals.decide": PLATFORM,
    # 机器侧三个端点：Bearer 共享令牌（config.OPS_AGENT_TOKEN）。
    # AGENT 是独立意图 —— 它们既不是 public（有鉴权），也不是 platform
    # （没有 session），混进任何一边都会让矩阵读起来是错的。
    "owner_approvals.api_register": AGENT,
    "owner_approvals.api_list": AGENT,
    "owner_approvals.api_consume": AGENT,
    # ---- feedback（用户问题提单 → 管理员判定 → 派发开发闭环）----
    # 用户侧：任意登录用户可提交/看自己的单子（含被忽略的，让他知道被处理过）。
    "feedback.my_feedback": LOGIN,
    "feedback.new_feedback": LOGIN,
    "feedback.submit_feedback": LOGIN,
    # 悬浮窗用的 JSON 提交端点（Issue #108）：与 submit_feedback 同一档权限，
    # 只差响应形态（JSON vs PRG 重定向）。
    "feedback.submit_feedback_api": LOGIN,
    "feedback.ticket_detail": LOGIN,            # 函数体内再收一次：非本人且非超管 404
    # 管理员侧：收件箱、判定、评论、派发 —— 平台超管专属。
    # 不开权限点：反馈处理涉及「对外建 Issue / 触发部署」，属于平台级动作，
    # 与 admin.user.manage 同一档，不进任何仓库角色包。
    "feedback.admin_inbox": PLATFORM,
    "feedback.admin_feedback_detail": PLATFORM,
    "feedback.ignore_feedback": PLATFORM,
    "feedback.save_comment": PLATFORM,
    # 一审（触发 LLM 预分析）。与派发同档：分析会读仓库源码并调外部模型。
    "feedback.analyze_feedback": PLATFORM,
    "feedback.dispatch_feedback": PLATFORM,
    # ---- forecast ----
    "forecast.forecast_index": PLATFORM,        # 清除死装饰器
    "forecast.forecast_board_json": PLATFORM,   # 与页面同源，同一守卫
    # 周度采购建议邮件（Issue #145）：预览 = 全量采购数据 + 成本金额，
    # 手动发送 = 对外发信（不可撤回），两者都是平台级动作，不进仓库角色包。
    "forecast.forecast_digest_preview": PLATFORM,
    "forecast.forecast_digest_send": PLATFORM,
    "forecast.forecast_item": f"{ROLE_PREFIX}manager",
    "forecast.forecast_product": f"{ROLE_PREFIX}manager",
    "forecast.forecast_recompute": f"{ROLE_PREFIX}manager",
    # ---- health ----
    "health": PUBLIC,
    # ---- import_items ----
    "import_items.upload_form": f"{ROLE_PREFIX}admin",
    "import_items.upload_parse": f"{ROLE_PREFIX}admin",
    "import_items.preview": f"{ROLE_PREFIX}admin",
    "import_items.commit": f"{ROLE_PREFIX}admin",
    # ---- items ----
    "items.items_list": PLATFORM,               # 终裁③：维持平台级
    "items.edit_item": PLATFORM,                # 终裁③
    "items.delete_item": PLATFORM,              # 终裁②
    "items.toggle_item_active": PLATFORM,
    "items.recompute_safety_stock": PLATFORM,
    "items.inventory_view": LOGIN,              # 终裁④：不脱敏
    "wms.detail": f"{DC_PREFIX}{LOGIN}",          # 同列表范围的外仓单据详情
    "wms.index": f"{DC_PREFIX}{LOGIN}",           # 外仓只读：配送中心 / 平台管理员
    "items.items_publish": PLATFORM,
    "items.items_publish_history": LOGIN,
    "items.new_item_redirect": perm("item.create"),
    "items.new_item_redirect_submit": perm("item.create"),
    # ---- notifications ----
    "notifications.notifications_feed": LOGIN,
    "notifications.mark_notification_read": LOGIN,
    "notifications.test_emit": PLATFORM,
    # ---- outbound ----
    "outbound.outbound_list": LOGIN,
    "outbound.outbound_start": LOGIN,
    "outbound.outbound_session": LOGIN,
    "outbound.outbound_submit": perm("stock.outbound"),          # 终裁：显式化
    "outbound.rollback": perm("stock.outbound.rollback"),
    "outbound.delete": f"{ROLE_PREFIX}staff",
    # ---- procurement ----
    "procurement.procurement_store": PLATFORM,  # 清除死装饰器
    "procurement.procurement_hub": f"{ROLE_PREFIX}manager",
    "procurement.procurement_accept": f"{ROLE_PREFIX}staff",
    "procurement.procurement_accept_download": f"{ROLE_PREFIX}staff",
    # ---- production ----
    "production.products_list": LOGIN,
    "production.product_new": PLATFORM,
    "production.product_edit": PLATFORM,
    "production.product_delete": PLATFORM,
    "production.product_toggle_hidden": PLATFORM,
    "production.bom_row_delete": PLATFORM,
    "production.session": LOGIN,
    "production.submit": LOGIN,                 # 终裁⑤：残留 LOGIN + OPEN
    "production.runs_list": LOGIN,
    "production.rollback": f"{ROLE_PREFIX}staff",
    "production.delete_run": f"{ROLE_PREFIX}staff",
    "production.runs_csv": LOGIN,
    # ---- recipe_cost ----
    "recipe_cost.landing": LOGIN,
    "recipe_cost.ic_recipes_list": LOGIN,
    "recipe_cost.ic_recipe_new": perm("recipe.rd.edit"),
    "recipe_cost.ic_recipe_edit": perm("recipe.rd.edit"),
    "recipe_cost.ic_recipe_delete": PLATFORM,
    "recipe_cost.ic_recipe_bom_row_delete": perm("recipe.rd.edit"),
    "recipe_cost.recipes_list": LOGIN,
    "recipe_cost.recipe_new": perm("recipe.rd.edit"),
    "recipe_cost.recipe_edit": perm("recipe.rd.edit"),
    "recipe_cost.recipe_delete": PLATFORM,
    "recipe_cost.recipe_bom_row_delete": perm("recipe.rd.edit"),
    "recipe_cost.update_selling_price": PLATFORM,
    # R1 终裁（2026-10-13，验证报告 R1）：配方成本读接口收紧至 report.cost.view
    # （staff/viewer 403；manager/finance/admin 放行）。
    "recipe_cost.api_cost": perm("report.cost.view"),
    "recipe_cost.ic_recipes_export_csv": perm("report.cost.view"),
    "recipe_cost.recipes_export_csv": perm("report.cost.view"),
    "recipe_cost.ic_recipe_bom_export_csv": perm("report.cost.view"),
    "recipe_cost.recipe_bom_export_csv": perm("report.cost.view"),
    "recipe_cost.ic_recipe_publish": PLATFORM,
    "recipe_cost.recipe_publish": PLATFORM,
    "recipe_cost.recipe_capture_draft": perm("recipe.rd.edit"),
    "recipe_cost.recipe_submit": perm("recipe.rd.edit"),
    "recipe_cost.recipe_approve": perm("recipe.rd.approve"),
    "recipe_cost.recipe_publish_preview": perm("recipe.rd.edit"),
    "recipe_cost.recipe_store_versions": perm("recipe.rd.edit"),
    "recipe_cost.recipe_publish_event_action": PLATFORM,
    "recipe_cost.recipe_versions_history": LOGIN,
    # P1 RD adoption / trials / inspection (synth + scoped grants)
    # GET: edit OR approve (approver opens same page to food-safety sign); POST bind gated in-view to edit.
    "recipe_cost.recipe_sop_bind": LOGIN,
    "recipe_cost.recipe_food_safety_sign": perm("recipe.rd.approve"),
    "recipe_cost.recipe_store_adoptions": LOGIN,
    "recipe_cost.recipe_trial_batches": perm("recipe.rd.edit"),
    "recipe_cost.recipe_inspections": LOGIN,
    "recipe_cost.recipe_history_packet": LOGIN,
    "recipe_cost.recipe_gene_handoff": LOGIN,
    # F1 全品牌成本总览（2026-10-16）：读挂 report.cost.view（与 CSV 导出同口径）
    "recipe_cost.overview": perm("report.cost.view"),
    "recipe_cost.overview_export_csv": perm("report.cost.view"),
    # F2 门店存量配方导入（2026-10-16）：写操作，与配方编辑同权限
    "recipe_cost.import_index": PLATFORM,
    "recipe_cost.import_preview": PLATFORM,
    "recipe_cost.import_execute": PLATFORM,
    # ---- reports ----
    "reports.outbound": perm("report.view"),
    "reports.inbound": perm("report.view"),
    "reports.export_consumption": perm("report.export"),
    "reports.export_summary": perm("report.export"),
    "reports.api_upload_revenue": f"{ROLE_PREFIX}manager",
    # 库存健康仪表盘（PR #35 并入）：manager+ 单仓只读，兼容层保留
    # require_role 守卫（比 report.view 严 —— staff 无份，不迁移到权限点）。
    "reports.health": f"{ROLE_PREFIX}manager",
    "reports.health_export": f"{ROLE_PREFIX}manager",
    # ---- internal_receive（按仓按渠道的内部普通入库，默认关闭；独立于采购/通用补货）----
    "internal_receive.form": perm("stock.internal_receive"),
    "internal_receive.preview": perm("stock.internal_receive"),
    "internal_receive.submit": perm("stock.internal_receive"),
    # ---- restock ----
    "restock.restock_list": LOGIN,
    "restock.restock_start": LOGIN,
    "restock.restock_session": LOGIN,
    "restock.restock_submit": perm("stock.restock"),
    "restock.update_status": perm("stock.restock"),
    "restock.delete": perm("stock.restock"),
    # ---- static ----
    "static": PUBLIC,
    # ---- stocktake ----
    "stocktake.stocktake_csv_form": f"{ROLE_PREFIX}admin",
    "stocktake.stocktake_csv_parse": f"{ROLE_PREFIX}admin",
    "stocktake.stocktake_csv_preview_view": f"{ROLE_PREFIX}admin",
    "stocktake.stocktake_csv_commit": f"{ROLE_PREFIX}admin",
    "stocktake.stocktake_list": LOGIN,
    "stocktake.stocktake_start": LOGIN,
    "stocktake.stocktake_session": LOGIN,
    "stocktake.stocktake_submit": perm("stock.stocktake"),
    "stocktake.rollback": perm("stock.stocktake"),
    "stocktake.edit": perm("stock.stocktake"),
    "stocktake.submit_edit": perm("stock.stocktake"),
    "stocktake.approve": perm("stock.stocktake.approve"),  # 终裁①：收紧 manager+
    # ---- dc_transfer（总仓调货，2026-10-19）----
    # 列表对总仓（发送单）与分仓（接收单）都开放，仓库类型由装饰器限定。
    "dc_transfer.transfer_list": LOGIN,
    "dc_transfer.transfer_new": f"{DC_PREFIX}{perm('transfer.create')}",
    # ---- store_ordering ----
    "store_ordering.catalog": LOGIN,
    "store_ordering.add_to_cart": perm("order.create"),
    "store_ordering.cart_add_batch": perm("order.create"),
    "store_ordering.cart_view": LOGIN,
    "store_ordering.update_cart_item": perm("order.create"),
    "store_ordering.remove_cart_item_route": perm("order.create"),
    "store_ordering.clear_cart_route": perm("order.create"),
    "store_ordering.submit_order_route": perm("order.create"),
    "store_ordering.store_orders_list": LOGIN,
    "store_ordering.order_detail": LOGIN,
    "store_ordering.correct_inulin_fulfillment": PLATFORM,
    "store_ordering.release_inulin_receipt": PLATFORM,
    "store_ordering.new_order_change": LOGIN,  # fresh union endorsement in domain
    "store_ordering.create_order_change": LOGIN,
    "store_ordering.accept_order_change": LOGIN,  # fresh target-store decision policy
    "store_ordering.reject_order_change": LOGIN,
    "store_ordering.order_change_detail": LOGIN,
    "store_ordering.withdraw_order_change": LOGIN,  # fresh domain policy in master tx

    # 付款凭证：可见性与订单详情一致，视图内部再走 _order_viewable 校验。
    "store_ordering.payment_proof_download": LOGIN,
    # Issue #19（2026-10-24）：订单管理（admin_orders）与订货审批（review_list）
    # 合并为同一页面实现，两条 URL 只是同一页面的别名，故意图一致。
    # admin_orders 原为 role:admin；合并后 DC staff 也能访问该 URL，但视图
    # 把数据范围硬锁在当前配送中心（忽略 ?dc= / ?store=），可见数据集不扩大
    # ——tests/test_store_ordering_board.py 锁死「DC 看不到别家 DC 的单」。
    "store_ordering.review_list": f"{DC_PREFIX}{ROLE_PREFIX}staff",
    "store_ordering.admin_orders": f"{DC_PREFIX}{ROLE_PREFIX}staff",
    "store_ordering.review_order_route": f"{DC_PREFIX}{perm('order.approve')}",
    "store_ordering.shipment_list": f"{DC_PREFIX}{ROLE_PREFIX}staff",
    "store_ordering.manage_dc_items": f"{DC_PREFIX}{ROLE_PREFIX}manager",
    # 起订倍数（2026-10-18）：与「可订开关」同页同级，同一道 DC manager 门槛。
    "store_ordering.set_dc_item_multiple": f"{DC_PREFIX}{ROLE_PREFIX}manager",
    "store_ordering.cancel_order_route": anyperm("order.create", "order.cancel.any"),
    # 兼容层：DC staff 发货是既有行为（order.ship 归 manager 包，迁移会让 DC
    # staff 失去发货能力 → 非白名单行为变化）。施工图 §1.2-E 修正说明。
    "store_ordering.ship_order_route": f"{DC_PREFIX}{ROLE_PREFIX}staff",
    # Issue #87：下载守卫改为登录 + DC 仓类型；域内复用 assert_ship_permission
    #（staff 阶梯或显式 order.ship，含 order_ops）。矩阵登记为 dc>login。
    "store_ordering.shipment_export_download": f"{DC_PREFIX}{LOGIN}",
    "store_ordering.deliver_order_route": perm("order.ship"),
    # 守卫层记录为 perm:order.receive；但函数体 inline `role not in ("manager","admin")`
    # 使实际放行 manager+（偏严、非漏洞，行为与 main 一致）——留阶段 2 统一。见施工图 §7 R2。
    "store_ordering.receive_order_route": perm("order.receive"),
    "store_ordering.manage_shipping_rule": f"{ROLE_PREFIX}admin",
    "store_ordering.admin_report": f"{ROLE_PREFIX}admin",
    # ---- users（全平台超管）----
    "users.list_users": PLATFORM,
    "users.create_user": PLATFORM,
    "users.bind_role": PLATFORM,
    "users.unbind_role": PLATFORM,
    "users.change_role": PLATFORM,
    "users.reset_password": PLATFORM,
    "users.toggle_admin": PLATFORM,
    # v2 并入的路由（PR #17）：停用/启用 + 批量绑定，均 @require_platform_admin。
    "users.toggle_active": PLATFORM,
    "users.bulk_bind": PLATFORM,
    "users.delete_user": PLATFORM,
    "users.create_warehouse": PLATFORM,
    "users.init_warehouse": PLATFORM,
}


def required_permissions(intent: str) -> frozenset[str]:
    """从 intent 解析出所需权限点集合（供测试推导期望放行）。

    - perm:X           -> {X}
    - any:a|b          -> {a, b}（OR，测试侧按"任一命中即允许"处理）
    - dc>perm:X        -> {X}
    - 其余（public/login/platform/role:x）-> 空集（不按权限点判定）
    """
    core = intent.split(">", 1)[1] if intent.startswith(DC_PREFIX) else intent
    if core.startswith(PERM_PREFIX):
        return frozenset({core[len(PERM_PREFIX):]})
    if core.startswith(ANY_PREFIX):
        return frozenset(core[len(ANY_PREFIX):].split("|"))
    return frozenset()


def is_any(intent: str) -> bool:
    core = intent.split(">", 1)[1] if intent.startswith(DC_PREFIX) else intent
    return core.startswith(ANY_PREFIX)


def is_dc_scoped(intent: str) -> bool:
    return intent.startswith(DC_PREFIX)
