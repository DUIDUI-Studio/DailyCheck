# Gene 订单专属权限签发（去值说明）

本页只写可运营步骤与范围形状，**不写真实用户名、仓外号对照以外的业务密钥或明文 token**。
生产签发与密钥交付留在授权工作记录；公开 PR / 报告使用本去值口径。

## 适用矩阵（业务）

| 动作 | 适用 | 仓要求 | 状态 | 不适用组合 |
|---|---|---|---|---|
| 列表 / 详情 | 是 | 任一参与仓 | 全部可见态 | 研发仓 `rd_*` 不在本流程 |
| 审核批准/拒绝 | 是 | **全部**参与仓 | 仅 `pending` | 无全参与仓覆盖；已有待确认变更时不可批准 |
| 发货 | 是 | 行来源仓 = 操作仓 | 仅 `approved` | 跨来源仓代发；非 DC |
| 提交变更申请 | 是 | 全部参与仓 + actor `order.approve` | `pending`/`approved` | 本入口**不接受**变更；接受仍走 Web |
| 创建门店订货 | 是 | 门店仓（及可选头仓） | — | 无 `order.create` |
| 创建调货 | 是 | 发货仓 + 收货仓 | 建单即 `approved` | 跨租户；非 DC 发货 |
| 收货 | **见入库 runbook** | 收货仓 | approved/shipped | Issue #71：`store_order_receive`；Web 仍 manager/admin |
| 变更接受 | **否（MCP）** | — | — | 变更接受仍走 Web 门店侧 |
| 取消 | **MCP 否** | — | — | MCP 无取消工具。Web：若主体在履约仓同时持有 `order.create`+`order.approve`（`order_ops` 整包绑仓时会发生），既有取消路由仍可能取消已审批单——运营绑仓时注意，不作为本交付目标能力 |
| 库存调整 / 主数据 / 平台管理 | **否** | — | — | 不得并入本凭据 |

## Web：旁支角色 `order_ops`

1. 部署含本变更的版本后，在目标环境执行一次 `flask reseed-builtin-roles`（只重建内置包，不动自定义角色）。
2. 将核准主体绑定到其操作仓：
   - 四门店仓：`order_ops`（获得 `order.create` / `order.receive` / `stock.restock` 等整包；Web 建单/购物车可用）
   - 两履约仓：`order_ops`（获得 `order.approve` / `order.ship` / `transfer.create` / `stock.restock` 等整包）
3. **发货入口口径**：Web `ship_order_route` 仍是 `require_role('staff')` 阶梯判定，`order_ops`（`rank=NULL`）**不能**从网页发货；履约仓发货走 MCP `store_order_ship`（**仅**认显式 `order.ship`，不走 staff/manager 阶梯兜底）。审核/变更申请可走 Web 权限点或 MCP。
4. **收货/采购到货**：见 `gene-inbound-issuance.md`（MCP `store_order_receive` / `purchase_receive`）。Web 收货仍 manager/admin。
5. 不要改用 `manager`/`admin` 包来「顺便」给订单权——会附带库存调整与主数据写点。

## MCP：订单范围经典 token（与只读报表凭据分离）

保留既有报表 / 门店只读策略令牌不变。另发**经典** agent token（非 `mp.` 策略前缀）：

```text
read-paths:  /api/v1/store-orders,/api/v1/store-orders/*
write-paths: /api/v1/store-orders,/api/v1/store-orders/*
warehouses:  <四店 + 两履约仓 code，显式列表，禁止空=全仓>
```

签发示例（合成或受控主机；**勿**把明文写入工单正文）：

```bash
flask --app app create-agent-token '<descriptive-name>' \
  --read-paths '/api/v1/store-orders,/api/v1/store-orders/*' \
  --write-paths '/api/v1/store-orders,/api/v1/store-orders/*' \
  --warehouses '<code>,<code>,...' \
  --bound-actor-id '<non-admin-user-id>'
```

约束：

- 写服务拒绝 `allowed_warehouses is None` 与策略只读令牌。
- **必须** `--bound-actor-id` 绑定一名活跃非管理员操作者；缺绑、停用、管理员或吊销后拒写。
- 写调用的 `actor_id` 须与绑定主体一致（可省略则用绑定主体）。不一致 → `forbidden_actor_mismatch`。
- 绑定主体须对目标仓持有对应权限点（审核=`order.approve` 全参与仓；发货=显式 `order.ship`——**MCP 不认 Web staff 阶梯**；门店建单=`order.create`；调货=`transfer.create`）。
- 不把库存 / canonical / admin 路径写进该 token。
- 明文只在签发瞬间交给核准保管方；公共渠道只记 token id / 前缀 / 范围哈希。

## Gene 隔离验收（无生产副作用）

在隔离合成环境或服务端保证无副作用入口：

1. 用订单专属 token 调 `store_order_list` / `store_order_detail`，确认四店+两履约可见、他租户/未授权仓不可见。
2. 对合成 pending 单：`store_order_review` 批准；缺参与仓应 `forbidden_order_scope`。
3. 对合成 approved 单：`store_order_ship` 带 `op_no`；同键重放 `replayed=true`。
4. `store_order_create` 分别试 `store_order` 与 `dc_transfer`；越权仓拒绝。
5. `store_order_change_submit` 仅产生 pending proposal，不改变正式接受态。
6. 旧只读报表凭据仍只能读、不能写。

版本差异验证由项目经理组织；生产授权在 Peter 收到完整交付包后另派发布 Worker。
