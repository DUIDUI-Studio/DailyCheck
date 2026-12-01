# Gene 入库专属权限签发（去值说明）

本页只写可运营步骤与范围形状，**不写真实用户名、仓外号对照以外的业务密钥或明文 token**。
生产签发与密钥交付留在授权工作记录；公开 PR / 报告使用本去值口径。

与订单写入口共用旁支角色 `order_ops`（因同仓只能绑一个 builtin 包）；本页只覆盖入库两类写动作。订单审核/发货/建单见 `gene-order-ops-issuance.md`。

## 适用矩阵（业务）

| 动作 | 适用 | 仓要求 | 状态 / 键 | 不适用组合 |
|---|---|---|---|---|
| 采购到货入账 `purchase_receive` | 是 | 实际收货仓 ∈ token 白名单；主体持 `stock.restock` | 必填 `doc_no`+`line_no`+`batch_code`；同键幂等 | 无源单行；冲突批次/数量；未绑定操作者；通配全仓写 |
| 调拨/订货收货 `store_order_receive` | 是 | 收货仓 = 单头 `store_warehouse_code`；主体持 `order.receive` | 订单 `approved`/`shipped`；按行已发未收上限；`op_no` 幂等 | 用通用 restock 模拟调拨；改状态捷径；Web manager 阶梯冒充 |
| 出库 / 库存调整 / 主数据 / 平台管理 | **否** | — | — | 不得并入本凭据 |
| 取消 / 变更接受 | **否（MCP）** | — | — | 不在本交付 |

## Web：旁支角色 `order_ops`（入库扩展）

1. 部署含本变更的版本后，在目标环境执行一次 `flask reseed-builtin-roles`（只重建内置包，不动自定义角色）。
2. 将核准主体绑定到其操作仓为 `order_ops`（四店 + 两履约仓形状；公开渠道不写具体 code）。
3. **收货入口口径**：Web `receive_order_route` 仍硬编码 manager/admin；`order_ops` **不能**从网页收货。收货走 MCP `store_order_receive`（仅认显式 `order.receive`）。
4. Web 通用补货页若主体在门店仓持有 `stock.restock` 可能可见；**不得**用它模拟仓间调拨。采购到货以 MCP `purchase_receive` 为专属回执入口。
5. 不要改用 `manager`/`admin` 包来「顺便」给入库权——会附带调整与主数据写点。

## MCP：入库范围经典 token

可与订单写共用同一经典 token（扩展写路径），或另发仅入库路径的 token：

```text
read-paths:  /api/v1/store-orders,/api/v1/store-orders/*,/api/v1/restock,/api/v1/restock/*
write-paths: /api/v1/store-orders,/api/v1/store-orders/*,/api/v1/restock/receive,/api/v1/restock/receive/*
warehouses:  <四店 + 两履约仓 code，显式列表，禁止空=全仓>
```

签发示例（合成或受控主机；**勿**把明文写入工单正文）：

```bash
flask --app app create-agent-token '<descriptive-name>' \
  --read-paths '/api/v1/store-orders,/api/v1/store-orders/*,/api/v1/restock,/api/v1/restock/*' \
  --write-paths '/api/v1/store-orders,/api/v1/store-orders/*,/api/v1/restock/receive,/api/v1/restock/receive/*' \
  --warehouses '<code>,<code>,...' \
  --bound-actor-id '<non-admin-user-id>'
```

约束：

- 写服务拒绝 `allowed_warehouses is None` 与策略只读令牌。
- **必须** `--bound-actor-id`；`actor_id` 须与绑定主体一致（可省略则用绑定主体）。
- 采购到货：目标仓 `stock.restock`；`doc_no`/`line_no`/`batch_code` 必填；冲突参数不改原记录。
- 调拨收货：收货仓 `order.receive`；`receive_partial` 上限与 `op_no` 幂等。
- warehouse schema 需到 v9（`restock_requests.created_by` / `batch_code`）；首次请求会迁移。

## Gene 隔离验收（无生产副作用）

在隔离合成环境：

1. `purchase_receive` 入一笔：核对返回的有效量/换算、`batch_code`、`created_by`、restock 行与库存流水 note。
2. 同键重放 `replayed=true`；改 `batch_code` 应冲突且库存不变。
3. 合成已发货调拨单：`store_order_receive` 部分收货再收齐；超量与范围外仓拒绝。
4. 旧只读报表凭据仍只能读、不能写。

真实单据需另有实际业务指令；生产授权在 Peter 收到完整交付包后另派发布 Worker。
