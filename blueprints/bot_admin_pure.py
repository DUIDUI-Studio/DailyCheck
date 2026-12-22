"""`/admin/bot-agent` 的纯逻辑（Issue #79 PR1 / #80 PR2）。

行集合来自运行时 ``get_tools()`` 与 bot 自有 5 项；
四个旧名作为已接入的兼容子条目挂在对应 MCP 行下（D1=A）。
这里只提供**展示元数据**，不复制/替代注册清单 —— 新增注册项没有元数据也会
出现在页面上，标成「待确认」，且不会因此获得执行能力。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from bot.agent_config import REASONING_EFFORTS, BotAgentConfig
from bot.tool_contract import EXTRA_READS, MCP_NAMES

# 显示层：name -> (中文用途, 是否写操作)。覆盖当前 get_tools() 注册项；
# 缺失条目走 fallback，页面仍然显示（证明行集合不是这张表）。
MCP_TOOL_META: dict[str, tuple[str, bool]] = {
    "warehouse_list": ("列出此令牌可见的仓库编码与名称。", False),
    "items_list": ("列出单个仓库的全部品项（MCP 口径）。", False),
    "items_detail": ("按 item_id + 仓库查单品详情（MCP 口径，不是旧名跨仓查询）。", False),
    "movements_list": ("列出近期库存变动流水（出库单 + 盘点调整）。", False),
    "restock_create": ("创建入库记录并增加库存。", True),
    "restock_list": ("列出入库流水。", False),
    "item_forecast": ("按单品输出消耗预测。", False),
    "procurement_store": ("单仓采购建议（旧采购口径）。", False),
    "procurement_hub": ("跨仓聚合采购建议。", False),
    "outbound_create": ("创建出库申请并扣减库存。", True),
    "outbound_list": ("列出门店出库申请。", False),
    "outbound_rollback": ("回滚出库申请并恢复库存。", True),
    "warehouse_consumption": ("单仓逐品项消耗与周转（MCP 口径）。", False),
    "item_consumption": ("单品固定窗口消耗，可选周转（MCP 口径）。", False),
    "canonical_list": ("列出主数据（全局跨仓）。", False),
    "canonical_detail": ("主数据详情 + 别名 + 跨仓绑定。", False),
    "canonical_categories": ("主数据品类清单。", False),
    "canonical_fanout_targets": ("可扇出的目标仓候选。", False),
    "canonical_conflicts": ("未裁决的主数据冲突。", False),
    "canonical_fanout_event": ("扇出事件及逐仓逐品项结果。", False),
    "canonical_create": ("新建主数据。", True),
    "canonical_update": ("更新主数据字段 / 状态 / 价格。", True),
    "canonical_claim": ("仓内品项认领到主数据。", True),
    "canonical_unclaim": ("解除品项与主数据绑定。", True),
    "canonical_fanout": ("主数据字段跨仓扇出（force 可绕冻结）。", True),
    "canonical_resolve_conflict": ("裁决主数据冲突。", True),
    "canonical_set_binding_active": ("启停仓内品项绑定行。", True),
    "store_order_list": ("列门店订单（只读；门店仓或总仓任一命中可见）。", False),
    "store_order_detail": ("单张门店订单五段详情（只读）。", False),
    "store_order_shipment_export": ("已发批次订货单 Excel 原件（只读；order.ship；base64）。", False),
    "store_order_review": ("审核批准/拒绝门店订单或调拨（写；需真实 actor 与全参与仓权）。", True),
    "store_order_ship": ("按行发货（写；assert_ship_permission / order.ship）。", True),
    "store_order_receive": ("门店订单/调拨收货入账（写；order.receive；Gene 入库）。", True),
    "store_order_create": ("创建门店订单或 DC 调拨（写；order.create / transfer.create）。", True),
    "store_order_change_submit": ("提交订单变更申请（写；不自动接受）。", True),
    "store_order_change_preview": ("预览订单变更的逐行差异、金额和运费（只读）。", False),
    "store_order_change_detail": ("读取订单变更方案状态与逐行操作（只读）。", False),
    "store_order_change_withdraw": ("撤回尚未决定的订单变更方案（写）。", True),
    "purchase_receive": ("采购到货专属入账（写；stock.purchase_receive；核对 inbound_source）。", True),
    "internal_receive": (
        "内部普通入库（写；独立 stock.internal_receive；按仓/渠道与绑定非管理员操作者；同键同内容重放不重复入账）。",
        True,
    ),
    "item_lifecycle_list": ("品项生命周期列表（Gene 专属；只读）。", False),
    "item_lifecycle_detail": ("品项生命周期详情与范围内绑定（只读）。", False),
    "item_lifecycle_create": ("品项生命周期新建主数据（无价格；写）。", True),
    "item_lifecycle_update": ("品项生命周期更新白名单字段（写）。", True),
    "item_lifecycle_set_source": ("品项生命周期设置唯一来源仓（写）。", True),
    "item_lifecycle_publish": ("品项生命周期发布到目标门店（写）。", True),
    "item_lifecycle_set_orderable": ("品项生命周期切换可订（写；不改 is_active）。", True),
    "item_lifecycle_delist": ("品项生命周期门店下架（写；仅 is_orderable）。", True),
    "wms_stock_list": ("外部 WMS（租仓方）本货主库存明细，只读。", False),
    "wms_stock_summary": ("外部 WMS 本货主分仓汇总，只读。", False),
    "wms_documents_list": ("外部 WMS 本货主出入库单据，只读。", False),
}

OWN_TOOLS: tuple[tuple[str, str], ...] = (
    ("search_items", "按名称 / SKU 模糊搜索品项（跨仓候选）。"),
    ("list_low_stock", "按安全库存缺口列出缺货品项。"),
    ("list_store_overview", "一次返回全部仓库 / 门店库存概览。"),
    ("list_orders", "查近 N 天门店订单，返回状态与可点链接（保留五自有口径）。"),
    ("get_project_help", "返回固定帮助文案。"),
)

# 旧名兼容子条目：name -> (父 MCP 名称, 中文用途)。均为已接入的 bot 实现。
LEGACY_TOOLS: dict[str, tuple[str, str]] = {
    "list_warehouses": (
        "warehouse_list",
        "旧名兼容：列出当前发送者获授权的仓库编码 / 名称。",
    ),
    "list_warehouse_items": (
        "items_list",
        "旧名兼容：按仓名列品项（保留分类概览 / 截断 / 仓名解析）。",
    ),
    "get_item_detail": (
        "items_detail",
        "旧名兼容：按 SKU / 名称跨仓查库存、售价、成本（保留价格未维护语义）。",
    ),
    "get_item_consumption": (
        "item_consumption",
        "旧名兼容：按动作流水统计消耗（旧口径；不等于 MCP 未回滚单据口径）。",
    ),
}

GET_PRICE_DIAGNOSTIC = (
    "get_price 只在 bot dispatch 中存在，不是 LLM schema 工具；"
    "D6 决定价格继续由 get_item_detail 承接，保持隐藏。"
)

EFFORT_LABELS = {
    "low": "低",
    "medium": "中（默认）",
    "high": "高",
    "xhigh": "超高",
    "max": "最高",
}

assert set(EFFORT_LABELS) == set(REASONING_EFFORTS)


@dataclass(frozen=True)
class ToolRow:
    name: str
    purpose: str
    write: bool | None
    executable: bool
    connected: bool
    status: str
    status_code: str
    enabled: bool | None
    call_count: int
    maps_to: str | None = None
    children: tuple[ToolRow, ...] = field(default_factory=tuple)


def _legacy_row(
    name: str,
    parent: str,
    effective: BotAgentConfig,
    counts: dict[str, int],
) -> ToolRow:
    _parent, purpose = LEGACY_TOOLS[name]
    return ToolRow(
        name=name,
        purpose=purpose,
        write=False,
        executable=True,
        connected=True,
        status="旧名兼容（已接入）",
        status_code="legacy",
        enabled=name in (effective.configured_tools if effective.configured_tools is not None else effective.enabled_tools),
        call_count=counts.get(name, 0),
        maps_to=parent,
    )


def build_tool_rows(
    mcp_tools: list[Any],
    effective: BotAgentConfig,
    counts: dict[str, int],
) -> list[ToolRow]:
    """主行为实时 MCP 注册项与 bot 五自有，旧名作为子条目。"""
    rows: list[ToolRow] = []

    for tool in mcp_tools:
        name = getattr(tool, "name", "")
        if not name:
            continue
        meta = MCP_TOOL_META.get(name)
        if meta is None:
            description = (getattr(tool, "description", "") or "").strip()
            purpose = f"未登记用途：{description[:120]}" if description else "未登记用途。"
            write: bool | None = None
            status = "待确认（新增注册项，默认不执行）"
            status_code = "pending"
        else:
            purpose, write = meta
            if name in MCP_NAMES:
                status = "已接入（新增读须显式开启）" if name in EXTRA_READS else "已接入"
                status_code = "connected"
            else:
                status = "Owner 排除：本轮禁止执行"
                status_code = "excluded"

        children = tuple(
            _legacy_row(child, name, effective, counts)
            for child in LEGACY_TOOLS
            if LEGACY_TOOLS[child][0] == name
        )
        rows.append(
            ToolRow(
                name=name,
                purpose=purpose,
                write=write,
                executable=name in MCP_NAMES,
                connected=name in MCP_NAMES,
                status=status,
                status_code=status_code,
                enabled=name in effective.enabled_tools if name in MCP_NAMES else None,
                call_count=counts.get(name, 0),
                children=children,
            )
        )

    for name, purpose in OWN_TOOLS:
        rows.append(
            ToolRow(
                name=name,
                purpose=purpose,
                write=False,
                executable=True,
                connected=True,
                status="已接入",
                status_code="connected",
                enabled=name in effective.enabled_tools,
                call_count=counts.get(name, 0),
            )
        )
    return rows


def switchable_tool_names() -> frozenset[str]:
    """当前可被页面开关控制的批准池（旧九项 + MCP 22 项）。

    配置只写批准名称；七个 canonical 写和未知注册项不会落库或执行。
    """
    from bot.tool_schema import TOOL_NAMES

    return frozenset(TOOL_NAMES | MCP_NAMES)
