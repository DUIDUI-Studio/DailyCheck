# Gene 订单专属权限签发（去值说明）

本页只写可运营步骤与范围形状，**不写真实用户名、仓外号对照以外的业务密钥或明文 token**。
生产签发与密钥交付留在授权工作记录；公开 PR / 报告使用本去值口径。

## 适用矩阵（业务）

| 动作 | 适用 | 仓要求 | 状态 | 不适用组合 |
|---|---|---|---|---|
| 列表 / 详情 | 是 | 任一参与仓 | 全部可见态 | 研发仓 `rd_*` 不在本流程 |
| 审核批准/拒绝 | 是 | **全部**参与仓 | 仅 `pending` | 无全参与仓覆盖；已有待确认变更时不可批准 |
| 发货 | 是 | 行来源仓 = 操作仓 | 仅 `approved` | 跨来源仓代发；非 DC |
| 预览 / 提交变更申请 | 是 | token 覆盖全部原来源仓和替换来源仓，actor 在这些仓均有 `order.approve` | 普通订货单 `pending`/`approved` | 订货方在 Web 独立决定 |
| 读取变更方案 | 是 | 与订单详情相同，任一参与仓或订货仓可见整份方案 | 全部可见态 | 订单超范围或方案不属于该单时返回 `not_found` |
| 撤回变更方案 | 是 | token 和操作者当前的 `order.approve` 均覆盖当前参与来源仓及方案记录的来源仓 | 方案 `pending` | Gene 撤回本人仍待确认的方案。符合相同 MCP 授权的联合审批人也可撤回 |
| 创建门店订货 | 是 | 门店仓（及可选头仓） | — | 无 `order.create` |
| 创建调货 | 是 | 发货仓 + 收货仓 | 建单即 `approved` | 跨租户；非 DC 发货 |
| 收货 | **见入库 runbook** | 收货仓 | approved/shipped | Issue #71：需 `gene_ops` + `store_order_receive`；Web 仍 manager/admin |
| 变更接受 | **否（MCP）** | — | — | 变更接受仍走 Web 门店侧 |
| 取消 | **MCP 否** | — | — | MCP 无取消工具。Web：若主体在履约仓同时持有 `order.create`+`order.approve`（`order_ops` 整包绑仓时会发生），既有取消路由仍可能取消已审批单——运营绑仓时注意，不作为本交付目标能力 |
| 库存调整 / 主数据 / 平台管理 | **否** | — | — | 不得并入本凭据 |

## Web：旁支角色 `order_ops`（仅订单，不附入库）

1. 部署含本变更的版本后，在目标环境执行一次 `flask reseed-builtin-roles`（只重建内置包，不动自定义角色）。
2. 将**仅订单**核准主体绑定到其操作仓为 `order_ops`（四店 + 两履约仓形状）：
   - 获得 `order.create` / `order.approve` / `order.ship` / `transfer.create`
   - **不含** `order.receive` / `stock.restock` / `stock.purchase_receive`
3. **发货入口口径**：Web `ship_order_route` 仍是 `require_role('staff')` 阶梯判定，`order_ops`（`rank=NULL`）**不能**从网页发货；履约仓发货走 MCP `store_order_ship`（**仅**认显式 `order.ship`，不走 staff/manager 阶梯兜底）。审核/变更申请可走 Web 权限点或 MCP。
4. **收货/采购到货**：获准主体绑 `gene_ops`，见 `gene-inbound-issuance.md`。Web 收货仍 manager/admin。
5. 不要改用 `manager`/`admin` 包来「顺便」给订单权——会附带库存调整与主数据写点。

## MCP：订单范围经典 token（与只读报表凭据分离）

保留既有报表 / 门店只读策略令牌不变。另发**经典** agent token（非 `mp.` 策略前缀）。

**推荐（权限点签发包）**：

```bash
flask --app app create-agent-token '<descriptive-name>' \
  --package mcp_order_ops \
  --warehouses '<code>,<code>,...' \
  --bound-actor-id '<non-admin-user-id>'
```

包内点：`order.view` + `order.create` + `order.approve` + `order.ship` + `order.change` + `transfer.create`（path 由系统展开写入审计字段）。查表见 `docs/integrations/dailycheck-mcp/PERMISSION_MATRIX.md`。

**遗留 path 写法（仅存量对照；新签发勿再用，除非 `--allow-path-only` 调试）**：

```text
read-paths:  /api/v1/store-orders,/api/v1/store-orders/*
write-paths: /api/v1/store-orders,/api/v1/store-orders/*
warehouses:  <四店 + 两履约仓 code，显式列表，禁止空=全仓>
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
5. 按下文完整走一遍提议方路径，分别隔离核验撤回、Web 接受和 Web 拒绝。
6. 旧只读报表凭据仍只能读、不能写。

## Issue #83 提议方调用顺序

以下数据为合成示例。路径是 MCP token ACL 的路径，客户端使用 MCP `tools/call`，传入工具名和 JSON 参数。四店和两履约仓均以签发记录中的显式仓代码为准，示例的 `dc_alpha` 是原单参与履约仓。

| 工具 | ACL | 身份与范围 | MCP 变更开关 | 验证结果 |
|---|---|---|---|---|
| `store_order_detail` | GET `/api/v1/store-orders/<id>` | 订单任一参与仓或订货仓可见 | 任意 | 原单、商业版本、行版本、发货/收货状态和变更摘要 |
| `store_order_change_preview` | GET `/api/v1/store-orders/<id>/changes/preview` | 经典 token 绑定活跃非管理员，匹配 actor，当前仓是原参与 DC，所有原来源和替换来源 DC 均在 token 范围且 actor 均持 `order.approve` | 任意 | 主库和仓库报价只读，无库存预留、方案、命令或通知写入 |
| `store_order_change_submit` | POST `/api/v1/store-orders/<id>/changes` | 同预览，另需写路径和显式仓列表；事务内复核 | 开启 | 仅增加待确认方案、命令、事件及通知，并暂缓受影响行发货；重复同键同载荷无新增 |
| `store_order_change_detail` | GET `/api/v1/store-orders/<id>/changes/<proposal_id>` | 与订单详情相同，读路径无需绑定 actor | 任意 | 方案状态、版本和逐行操作；只读 |
| `store_order_change_withdraw` | POST `/api/v1/store-orders/<id>/changes/<proposal_id>/withdraw` | 经典写 token 绑定活跃非管理员。原提议人或联合审批人的 token 和当前 `order.approve` 均覆盖当前参与 DC 和方案所需 DC，包括替换来源仓 | 任意 | 原因和状态入账，解除该方案对受影响行的发货限制。同键同载荷重放重新鉴权后返回原回执 |

1. 调用 `store_order_detail`，参数 `{"order_id":101}`。读取 `order.change_revision`、`items[].line_revision`、行 ID、来源仓、有效数量和已发量。
2. 调用 `store_order_change_preview`。下例把行 501 的未发量换成品项 207 的 3 件。其他操作可用 `{"order_item_id":501,"operation":"cancel"}` 或 `{"order_item_id":501,"operation":"reduce","remove_quantity":1}`。

   ```json
   {
     "order_id": 101,
     "actor_id": 4,
     "current_warehouse_code": "dc_alpha",
     "intent": {
       "base_change_revision": 0,
       "reason": "缺货调整",
       "lines": [
         {
           "order_item_id": 501,
           "operation": "replace",
           "replacement_canonical_id": 207,
           "replacement_quantity": 3
         }
       ]
     }
   }
   ```

3. 核对 `before` / `after` 的品项、数量、货款、运费和合计，及 `delta`（变更后合计减变更前合计）。历史缺价时使用 `intent.historical_prices` 按行 ID 提供 `price`、`reference`、`note`。没有旧运费规则且确需人工调整时，提供 `intent.after_fee`、`fee_reference` 和 `fee_note`。金额和数量使用十进制字符串返回。
4. 调用 `store_order_change_submit`，沿用预览的所有参数，加入业务请求唯一的 `request_key`，如 `"gene-101-propose-1"`，并把预览的 `digest` 原样填入 `seen_digest`。只重试同一次请求时复用该键和载荷。旧客户端仍可只传原有字段，省略 `seen_digest` 时由服务按提交时的快照计算。旧请求和新请求成功时都返回 `applied`、`replayed`、`request_key`、`proposal_id`、`status`、`snapshot_digest`、`order`。商业版本或报价冲突返回 `change_rejected`，应重新读单、更新 `base_change_revision`、重新预览并确认，再用新键提交。
5. 调用 `store_order_change_detail`，参数如 `{"order_id":101,"proposal_id":201}`。使用提交回执的方案 ID 核对 `status`、`base_change_revision`、`required_warehouses` 和 `lines`。待确认期间，订单详情的受影响行显示 `ship_blocked_reason`。
6. Gene 仍有全部所需来源仓的 `order.approve` 时，可以撤回本人仍待确认的方案。调用 `store_order_change_withdraw`，参数如 `{"order_id":101,"proposal_id":201,"actor_id":4,"current_warehouse_code":"dc_alpha","request_key":"gene-101-withdraw-1","note":"改用另一个方案"}`。核对方案 `withdrawn`、原单数量和版本未变，以及受影响行的方案发货限制已解除。若任一所需仓的审批权已撤销，MCP 返回 `forbidden`，原方案继续待确认，发货限制仍生效。
7. 若交订货方决定，订货方在目标门店的 Web 订单方案页核对整份申请并接受或拒绝。Web 进程须启用变更，且操作者必须为同租户活跃、不同于提议人的用户，并满足以下其一：原下单人且持目标门店 `order.create`，该店 `manager` / `admin` 且持 `order.receive`，或该租户的平台管理员。完成后通过 MCP 读回 `store_order_change_detail` 的决定状态，及 `store_order_detail` 的商业版本、行版本、数量、发货限制、已发量与发货批次。接受会应用整份变更，拒绝保留原商业数据。MCP 工具集合不含方案接受或拒绝。

测试用合成数据先核对只读步骤前后的订单、变更、通知与库存状态，再执行写操作。范围外订单与缺失 ID 应返回相同 `not_found`，已可见但缺原/替换来源仓范围或 actor 缺相应权限应返回 `forbidden`。MCP 常规工具访问审计照常记录。

## 两阶段启用

1. **应用阶段**。用与候选提交一致的隔离服务和合成数据，验证 MCP 进程的 `ORDER_CHANGES_ENABLED` 为 true 时全路径可执行。为 false 时，提交（含重放）报 `change_rejected` 和「订单变更入口尚未启用」，预览、详情和撤回照上表授权执行。
2. **生产启用由 Peter 接手**。受保护发布的 Web 环境投影已有 `DAILYCHECK_ORDER_CHANGES`，`native_pipeline.py` 的 `MCP_APPLICATION_KEYS` 未授予该键，`relay_pipeline.py` 按 Web 专用处理。沿现有受保护发布入口取得 MCP 角色对该单键的最小授权，将 `DAILYCHECK_ORDER_CHANGES=true` 投影到实际承接 MCP 请求的进程，并核对备用发布侧的同键与 Web 侧各自的有效配置。分别留存精确候选、MCP 有效开关、经授权经典 token 的 ACL/绑定、隔离样例写入验收与实际在服只读回执。已有生产申请由业务正常处理。
