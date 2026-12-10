# MCP 权限矩阵（Agent / 管理员查表）

> 单一查表入口。设计正文见 [`permission-design.md`](permission-design.md)。
> 本表与 `PERMISSION_MATRIX.json` / `mcp_server/protocol/tool_grants.py` 对齐；`mcp_contracts --check` 校验。
> 运行时：`permission_codes_json` 非空按权限点执法；`NULL` 仍走 legacy path ACL。

## 怎么用

1. 定任务 → 先看下方「签发包」，能套包就套包。
2. 套不了 → 在工具表按工具勾选 `token_permission_codes`。
3. 若 `needs_bound_actor=true`：选人、确认其人在目标仓角色包含 `actor_permission_codes`。
4. 写操作仓白名单必须显式列表（禁止空=全仓），策略工具走独立 policy 签发。

## 签发包

| 包名 | token_kind | 典型人侧角色 | 权限点 / 策略动作 | 要绑操作者 | 说明 |
|---|---|---|---|---|---|
| `mcp_ops_readonly` | classic | — | `inventory.view, stock.restock.view, stock.outbound.view, consumption.view, forecast.view, procurement.view, order.view, canonical.view, wms.view` | 否 | 只查询；禁止写 path / 写点 |
| `mcp_order_ops` | classic | order_ops | `order.view, order.create, order.approve, order.ship, order.change, transfer.create` | 是 | 不含 order.receive / purchase_receive；仓=四店+履约仓显式列表 |
| `mcp_inbound` | classic | gene_ops | `order.view, order.receive, stock.purchase_receive` | 是 | 可与 order_ops 分 token 或同 actor 扩 gene_ops |
| `mcp_item_lifecycle` | classic | item_ops | `item.lifecycle.view, item.lifecycle.create, item.lifecycle.update, item.lifecycle.publish, item.lifecycle.orderable, canonical.view` | 是 | 不发 /api/v1/canonical* 写 |
| `mcp_canonical_admin` | classic | — | `canonical.view, canonical.create, canonical.update, canonical.claim, canonical.unclaim, canonical.fanout, canonical.resolve_conflict, canonical.set_binding_active` | 否 | 现状不绑 actor；平台侧慎发；fanout 不受仓白名单约束 |
| `mcp_stock_mutate` | classic | — | `inventory.view, stock.restock, stock.restock.view, stock.outbound, stock.outbound.view, stock.outbound.rollback` | 否 | restock/outbound 现状 token 身份执行；高敏，默认不进业务签发包 |
| `mcp_wms_readonly` | classic | — | `wms.view` | 否 | 不含 document_lines |
| `mcp_wms_lines` | policy | — | `wms.document_lines.read` | 否 | 字段掩码特供 |
| `mcp_prod_consumption` | policy | — | `production_consumption.read` | 否 | 授权门店白名单 |
| `mcp_routing_ops` | policy | — | `routing.view, routing.pause, routing.restore` | 否 | Gene 停订策略令牌 |

## 拟新增权限点（实施进 PERMISSION_CATALOG）

| code | category | risk | 说明 |
|---|---|---|---|
| `inventory.view` | inventory | normal | MCP/库存只读：仓列表、品项、流水 |
| `stock.restock.view` | stock | normal | 入库记录只读 |
| `stock.outbound.view` | stock | normal | 出库记录只读 |
| `consumption.view` | consumption | normal | 消耗统计只读 |
| `forecast.view` | forecast | normal | 需求预测只读 |
| `procurement.view` | procurement | normal | 采购建议只读 |
| `order.view` | order | normal | 门店订单 list/detail/变更方案只读 |
| `order.change` | order | sensitive | 订单变更预览/提交/撤回（token 层；操作者仍要 order.approve） |
| `canonical.view` | canonical | normal | 主数据只读 |
| `canonical.create` | canonical | critical | 新建主数据 |
| `canonical.update` | canonical | critical | 更新主数据字段 |
| `canonical.claim` | canonical | sensitive | 仓内品项认领到主数据 |
| `canonical.unclaim` | canonical | sensitive | 解绑仓内品项与主数据 |
| `canonical.fanout` | canonical | critical | 主数据扇出到多仓 |
| `canonical.resolve_conflict` | canonical | critical | 裁决主数据冲突 |
| `canonical.set_binding_active` | canonical | sensitive | 启停仓内绑定 |
| `item.lifecycle.view` | item | normal | 品项生命周期 list/detail |
| `wms.view` | wms | normal | 外仓库存/单据只读（不含 document_lines） |
| `routing.view` | routing | normal | 停订路由状态（策略通道对齐） |
| `routing.pause` | routing | critical | 暂停原仓新订货 |
| `routing.restore` | routing | critical | 恢复原仓订货 |
| `production.consumption.view` | production | sensitive | 生产耗料只读（策略通道对齐） |

## 工具 → 权限映射（54）

### inventory

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `warehouse_list` | read | classic | `inventory.view` | — | 否 | `token_filter` | `GET /api/v1/warehouses` | 是 | normal | filter warehouses by token |
| `items_list` | read | classic | `inventory.view` | — | 否 | `token_filter` | `GET /api/v1/items` | 是 | normal | warehouse_code checked in handler/service |
| `items_detail` | read | classic | `inventory.view` | — | 否 | `token_filter` | `GET /api/v1/items/<id>` | 是 | normal | warehouse_code checked in handler/service |
| `movements_list` | read | classic | `inventory.view` | — | 否 | `token_filter` | `GET /api/v1/movements` | 是 | normal | warehouse_code checked in handler/service |

### inbound

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `restock_create` | write | classic | `stock.restock` | — | 否 | `required_explicit` | `POST /api/v1/restock` | 是 | sensitive | 现状以 token 身份执行，不要求 bound_actor；统一绑操作者另开运行时工单 |
| `restock_list` | read | classic | `stock.restock.view` | — | 否 | `token_filter` | `GET /api/v1/restock` | 是 | normal | warehouse_code checked in handler/service |
| `purchase_receive` | write | classic | `stock.purchase_receive` | `stock.purchase_receive` | 是 | `required_explicit` | `POST /api/v1/restock/receive` | 否 | sensitive | warehouse must be in token scope; bound actor holds stock.purchase_receive; source line registered |

### outbound

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `outbound_create` | write | classic | `stock.outbound` | — | 否 | `required_explicit` | `POST /api/v1/outbound` | 是 | sensitive | 现状以 token 身份执行，不要求 bound_actor |
| `outbound_list` | read | classic | `stock.outbound.view` | — | 否 | `token_filter` | `GET /api/v1/outbound` | 是 | normal | warehouse_code checked in service |
| `outbound_rollback` | write | classic | `stock.outbound.rollback` | — | 否 | `required_explicit` | `POST /api/v1/outbound/rollback` | 是 | critical | 现状以 token 身份执行，不要求 bound_actor |

### consumption

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `warehouse_consumption` | read | classic | `consumption.view` | — | 否 | `token_filter` | `GET /api/v1/consumption/warehouse` | 是 | normal | warehouse_code checked in service |
| `item_consumption` | read | classic | `consumption.view` | — | 否 | `token_filter` | `GET /api/v1/consumption/item/<id>` | 是 | normal | warehouse_code checked in service |

### forecast

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `item_forecast` | read | classic | `forecast.view` | — | 否 | `token_filter` | `GET /api/v1/forecast/item/<id>` | 是 | normal | warehouse_code checked in handler/service |

### procurement

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `procurement_store` | read | classic | `procurement.view` | — | 否 | `token_filter` | `GET /api/v1/procurement/store` | 是 | normal | warehouse_code checked in handler/service |
| `procurement_hub` | read | classic | `procurement.view` | — | 否 | `token_filter` | `GET /api/v1/procurement/hub` | 是 | normal | filter authorized warehouses before aggregation |

### canonical

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `canonical_list` | read | classic | `canonical.view` | — | 否 | `global` | `GET /api/v1/canonical` | 是 | normal | global; no token warehouse filtering |
| `canonical_detail` | read | classic | `canonical.view` | — | 否 | `global` | `GET /api/v1/canonical/<id>` | 是 | normal | global bindings; no token warehouse filtering |
| `canonical_categories` | read | classic | `canonical.view` | — | 否 | `global` | `GET /api/v1/canonical/categories` | 是 | normal | global; no token warehouse filtering |
| `canonical_fanout_targets` | read | classic | `canonical.view` | — | 否 | `global` | `GET /api/v1/canonical/fanout-targets` | 是 | normal | global; no token warehouse filtering |
| `canonical_conflicts` | read | classic | `canonical.view` | — | 否 | `global` | `GET /api/v1/canonical/conflicts` | 是 | normal | global; no token warehouse filtering |
| `canonical_fanout_event` | read | classic | `canonical.view` | — | 否 | `global` | `GET /api/v1/canonical/fanout/event/<id>` | 是 | normal | global; no token warehouse filtering |
| `canonical_create` | write | classic | `canonical.create` | — | 否 | `global` | `POST /api/v1/canonical` | 否 | critical | 全局写；不按 token 仓过滤；不绑 bound_actor（现状） |
| `canonical_update` | write | classic | `canonical.update` | — | 否 | `global` | `POST /api/v1/canonical/<id>/update` | 否 | critical | 全局写；不按 token 仓过滤；不绑 bound_actor（现状） |
| `canonical_claim` | write | classic | `canonical.claim` | — | 否 | `token_filter` | `POST /api/v1/canonical/claim` | 否 | sensitive | 检查 warehouse_code ∈ token；不绑 bound_actor（现状） |
| `canonical_unclaim` | write | classic | `canonical.unclaim` | — | 否 | `token_filter` | `POST /api/v1/canonical/unclaim` | 否 | sensitive | 检查 warehouse_code ∈ token；不绑 bound_actor（现状） |
| `canonical_fanout` | write | classic | `canonical.fanout` | — | 否 | `caller_args` | `POST /api/v1/canonical/fanout` | 否 | critical | 目标仓由调用方 warehouse_codes 指定，不受 token 仓白名单约束（现状）；须含 DC |
| `canonical_resolve_conflict` | write | classic | `canonical.resolve_conflict` | — | 否 | `global` | `POST /api/v1/canonical/conflicts/<id>/resolve` | 否 | critical | 全局写；不绑 bound_actor（现状） |
| `canonical_set_binding_active` | write | classic | `canonical.set_binding_active` | — | 否 | `token_filter` | `POST /api/v1/canonical/binding-active` | 否 | sensitive | 检查 warehouse_code ∈ token；不绑 bound_actor（现状） |

### store_order

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `store_order_list` | read | classic | `order.view` | — | 否 | `token_filter` | `GET /api/v1/store-orders` | 是 | normal | any participating warehouse grants full order visibility, including other warehouses; optional warehouse filter |
| `store_order_detail` | read | classic | `order.view` | — | 否 | `token_filter` | `GET /api/v1/store-orders/<id>` | 是 | normal | any participating warehouse grants full order visibility, including other warehouses |
| `store_order_review` | write | classic | `order.approve` | `order.approve` | 是 | `required_explicit` | `POST /api/v1/store-orders/<id>/review` | 否 | critical | token must cover all participating warehouses; actor audited |
| `store_order_ship` | write | classic | `order.ship` | `order.ship` | 是 | `required_explicit` | `POST /api/v1/store-orders/<id>/ship` | 否 | sensitive | operator warehouse must be in token scope and own the shipped lines |
| `store_order_receive` | write | classic | `order.receive` | `order.receive` | 是 | `required_explicit` | `POST /api/v1/store-orders/<id>/receive` | 否 | sensitive | receiving warehouse must be in token scope; actor holds order.receive |
| `store_order_create` | write | classic | `order.create`, `transfer.create` | `order.create`, `transfer.create` | 是 | `required_explicit` | `POST /api/v1/store-orders` | 否 | sensitive | 门店订货验 order.create；调货验 transfer.create。签发时常同时开两点 |
| `store_order_change_submit` | write | classic | `order.change` | `order.approve` | 是 | `required_explicit` | `POST /api/v1/store-orders/<id>/changes` | 否 | sensitive | token 层 order.change；操作者层 order.approve |
| `store_order_change_preview` | read | classic | `order.change` | `order.approve` | 是 | `required_explicit` | `GET /api/v1/store-orders/<id>/changes/preview` | 否 | sensitive | token 层用 order.change；操作者层仍验 order.approve（与现行代码一致） |
| `store_order_change_detail` | read | classic | `order.view` | — | 否 | `token_filter` | `GET /api/v1/store-orders/<id>/changes/<proposal_id>` | 否 | normal | any participating warehouse or destination grants full proposal visibility |
| `store_order_change_withdraw` | write | classic | `order.change` | `order.approve` | 是 | `required_explicit` | `POST /api/v1/store-orders/<id>/changes/<proposal_id>/withdraw` | 否 | sensitive | token 层 order.change；操作者层当前须持有 order.approve |

### item_lifecycle

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `item_lifecycle_list` | read | classic | `item.lifecycle.view` | — | 否 | `token_filter` | `GET /api/v1/item-lifecycle` | 否 | normal | 主档列表不按仓隐藏行；详情绑定按仓过滤 |
| `item_lifecycle_detail` | read | classic | `item.lifecycle.view` | — | 否 | `token_filter` | `GET /api/v1/item-lifecycle/<id>` | 否 | normal | bindings filtered to token warehouses |
| `item_lifecycle_create` | write | classic | `item.lifecycle.create` | `item.lifecycle.create` | 是 | `required_explicit` | `POST /api/v1/item-lifecycle` | 否 | sensitive | bound actor; scoped warehouses; no price writes |
| `item_lifecycle_update` | write | classic | `item.lifecycle.update` | `item.lifecycle.update` | 是 | `required_explicit` | `POST /api/v1/item-lifecycle/<id>/update` | 否 | sensitive | bound actor with item.lifecycle.update; price/category sync needs warehouse_codes |
| `item_lifecycle_set_source` | write | classic | `item.lifecycle.publish` | `item.lifecycle.publish` | 是 | `required_explicit` | `POST /api/v1/item-lifecycle/<id>/source` | 否 | sensitive | source DC must be in token scope; per-warehouse ACL |
| `item_lifecycle_publish` | write | classic | `item.lifecycle.publish` | `item.lifecycle.publish` | 是 | `required_explicit` | `POST /api/v1/item-lifecycle/<id>/publish` | 否 | sensitive | each target store and source DC checked individually |
| `item_lifecycle_set_orderable` | write | classic | `item.lifecycle.orderable` | `item.lifecycle.orderable` | 是 | `required_explicit` | `POST /api/v1/item-lifecycle/<id>/orderable` | 否 | sensitive | warehouse in token scope; item.lifecycle.orderable |
| `item_lifecycle_delist` | write | classic | `item.lifecycle.orderable` | `item.lifecycle.orderable` | 是 | `required_explicit` | `POST /api/v1/item-lifecycle/<id>/delist` | 否 | sensitive | storefront in token scope; does not touch is_active |

### wms

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `wms_stock_list` | read | classic | `wms.view` | — | 否 | `token_filter` | `GET /api/v1/wms/stock` | 否 | normal | tenant fixed by server config; caller cannot widen it |
| `wms_stock_summary` | read | classic | `wms.view` | — | 否 | `token_filter` | `GET /api/v1/wms/stock/summary` | 否 | normal | tenant fixed by server config; caller cannot widen it |
| `wms_documents_list` | read | classic | `wms.view` | — | 否 | `token_filter` | `GET /api/v1/wms/documents` | 否 | normal | tenant fixed by server config; caller cannot widen it |
| `wms_document_lines` | read | policy | policy:`wms.document_lines.read` | — | 否 | `policy_bound` | `GET /api/v1/wms/document-lines` | 否 | sensitive | 仅 StreamableHTTP 绑定策略；不可塞进经典 token |

### routing

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `routing_item_status` | read | policy | policy:`routing.view` | — | 否 | `policy_bound` | `GET /api/v1/item-routing/read` | 否 | normal | 策略通道；词汇对齐 routing.view |
| `routing_pause_item` | write | policy | policy:`routing.pause` | — | 否 | `policy_bound` | `POST /api/v1/item-routing/pause` | 否 | critical | exact authorized tenant/canonical/warehouse pair; transitions require original source |
| `routing_restore_item` | write | policy | policy:`routing.restore` | — | 否 | `policy_bound` | `POST /api/v1/item-routing/restore` | 否 | critical | exact authorized tenant/canonical/warehouse pair; transitions require original source |

### production_consumption

| 工具 | 意图 | token_kind | token 权限点 | 操作者权限点 | 绑操作者 | 仓范围 | path | bot | risk | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|
| `production_consumption` | read | policy | policy:`production_consumption.read` | — | 否 | `policy_bound` | `GET /api/mcp/` | 否 | sensitive | 仅绑定策略 + 授权门店；对应权限点 production.consumption.view 作词汇预留 |

## Web 预留 / 无 MCP 工具的点

| code | mcp_exposure | 说明 |
|---|---|---|
| `stock.stocktake` | none | Web 盘点；无 MCP 工具 |
| `stock.stocktake.approve` | none | Web 盘点审批 |
| `stock.adjust` | none | Web 库存调整 |
| `item.create` | none | Web 品项新建（非 lifecycle） |
| `item.edit` | none | Web 品项编辑 |
| `item.delete` | none | 平台级删除 |
| `item.price.view` | none | Web 价格读；lifecycle 另有受限定价同步 |
| `item.price.edit` | none | 全局改价；lifecycle 不授予 |
| `item.view` | none | Web 品项读；MCP 库存读用 inventory.view |
| `report.view` | none | Web 报表 |
| `report.export` | none | Web 导出 |
| `report.cost.view` | none | Web 成本列 |
| `recipe.rd.edit` | none | 研发配方 |
| `recipe.rd.approve` | none | 研发批准 |
| `admin.user.manage` | none | 用户管理 |
| `admin.token.manage` | none | Token 管理 UI |
| `admin.warehouse.manage` | none | 仓库管理 |
| `admin.canonical.manage` | partial | 过渡超集；MCP 细粒度用 canonical.* 动作点，勿再作唯一写闸 |
| `admin.role.manage` | none | 角色矩阵 |
| `order.cancel.any` | none | Web 越权撤单；MCP 无取消工具 |

## Runbook 改写清单（Phase B，不在本期改正文流程）

| 现有手册 | 改写要点 |
|---|---|
| `docs/runbooks/gene-order-ops-issuance.md` | path 列表 → 包 `mcp_order_ops` + 点清单；强调 actor 缺 `order.approve`/`order.ship` 是常见拒写原因；变更用 `order.change`（token）+ `order.approve`（人） |
| `docs/runbooks/gene-inbound-issuance.md` | → 包 `mcp_inbound`；`order.receive` + `stock.purchase_receive` |
| `docs/runbooks/gene-item-lifecycle-issuance.md` | → 包 `mcp_item_lifecycle`；勿附带 canonical 写 path |
| 报表/门店只读策略令牌 | 保持 policy；矩阵 `mcp_wms_*` / `mcp_prod_consumption` / `mcp_routing_ops` |

