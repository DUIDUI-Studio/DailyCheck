# Gene 入库专属权限签发（去值说明）

本页只写可运营步骤与范围形状，**不写真实用户名、仓外号对照以外的业务密钥或明文 token**。
生产签发与密钥交付留在授权工作记录；公开 PR / 报告使用本去值口径。

## 权限边界（相对仅订单角色）

| 包 | 权限点 | Web 通用补货 (`stock.restock`) | MCP 采购到货 | MCP 调拨收货 |
|---|---|---|---|---|
| `order_ops`（仅订单） | create/approve/ship/transfer.create | **否** | **否** | **否** |
| `gene_ops`（获准入库） | 上表四点 + `order.receive` + `stock.purchase_receive` | **否**（刻意不含 `stock.restock`） | **是** | **是** |
| `gene_po` / `gene_source` / `gene_procurement` | 见 `gene-procurement-inbound-web.md`（按动作启用采购单/来源/成本） | **否** | **是**（含基线收货） | **是** |
| `staff`/`manager`/`admin` | 既有阶梯包 | 按原包 | 非本单目标 | Web 收货仍受 manager/admin 硬编码约束 |

同仓只能绑一个 builtin 包：获准主体绑 `gene_ops`；既有仅订单主体保持 `order_ops`，**本单不得对其整包扩权**。部署后执行一次 `flask reseed-builtin-roles`。

## 适用矩阵（业务）

| 动作 | 适用 | 仓要求 | 状态 / 键 | 不适用组合 |
|---|---|---|---|---|
| 采购到货入账 `purchase_receive` | 是 | 实际收货仓 ∈ token 白名单；主体持 `stock.purchase_receive`；`inbound_source_lines` 命中且仓/品项一致 | 必填 `doc_no`+`line_no`+`batch_code`；同键幂等 | 无登记源行；仓/品项不符；冲突批次/数量；未绑定操作者；通配全仓写；用 `stock.restock` Web 页冒充 |
| 调拨/订货收货 `store_order_receive` | 是 | 收货仓 = 单头 `store_warehouse_code`；主体持 `order.receive` | 订单 `approved`/`shipped`；按行已发未收上限；`op_no` 幂等 | 用通用 restock 模拟调拨；改状态捷径；Web manager 阶梯冒充 |
| 出库 / 库存调整 / 主数据 / 平台管理 | **否** | — | — | 不得并入本凭据 |
| 取消 / 变更接受 | **否（MCP）** | — | — | 不在本交付 |

## 采购来源核对与正式登记

可读取的外部入向单据是 WMS（朴宇）入库单行（Web `/wms`；MCP `wms_documents_list` / 策略令牌下的 `wms_document_lines`）。
W2-261209-28D297E5 起另有供应商采购单 Web（`/procurement/orders`，draft/submit/void；**不含审批支付**）与 Gene 来源登记；详见 `gene-procurement-inbound-web.md`。

### 正式登记入口（受控）

| 项 | 口径 |
|---|---|
| 管理员入口 | Web `GET/POST /admin/inbound-sources`（更正 / `skip_verify` 仅此） |
| Gene 入口 | Web `/procurement/sources`（`procurement.source.register`；不得更正/跳过核验） |
| 类型 | `external_mirror`（WMS）；`paper_voucher`（纸质内部凭证，可无外部单号）；`synthetic`（隔离） |
| 核实 | 默认 `DAILYCHECK_INBOUND_SOURCE_VERIFY=wms`；隔离用 `synthetic` + `DAILYCHECK_INBOUND_SOURCE_FIXTURE` |
| 审计 | `admin_audit.log`；表内 `created_by`/`updated_by`/`created_at`/`updated_at` |
| 冲突 | 同键同载荷 → 幂等；同键不同载荷 → 拒写；管理员勾选更正并填原因 → 更新并审计 |

流程：外部原单或纸单登记 → Gene `purchase_receive`（MCP）或 `/procurement/inbound`（Web）→ 库存流水/`created_by` 回查。

`inbound_source_lines` 字段：`doc_no`,`line_no`,`warehouse_code`,`item_id`,`source_kind`,`expected_qty`（基位上限）,`source_qty`/`source_unit`/`source_ref`,`note`,审计列。  
`purchase_receive` / Web 入库：缺行/仓不符/品项不符/`expected_qty` 超量 → 拒写不入账。换算：`quantity×factor` 得基位有效量后再与 `expected_qty` 比较。

## Web 绑定

1. 目标环境 `flask reseed-builtin-roles`。
2. 获准主体在操作仓绑 `gene_ops`（按人、仓；公开渠道不写具体 code）。
3. 仅订单主体继续绑 `order_ops`，不要改成 `gene_ops` 除非单独批准入库。
4. Web `receive_order_route` 仍硬编码 manager/admin；`gene_ops` **不能**从网页收货。收货走 MCP。
5. `gene_ops` **不含** `stock.restock`，Web 通用补货提交仍拒。

## MCP：入库范围经典 token

```text
read-paths:  /api/v1/store-orders,/api/v1/store-orders/*,/api/v1/restock,/api/v1/restock/*
write-paths: /api/v1/store-orders,/api/v1/store-orders/*,/api/v1/restock/receive,/api/v1/restock/receive/*
warehouses:  <核准仓 code 显式列表，禁止空=全仓>
bound-actor: <获准非管理员 user id，须在目标仓持 gene_ops>
```

```bash
flask --app app create-agent-token '<descriptive-name>' \
  --read-paths '/api/v1/store-orders,/api/v1/store-orders/*,/api/v1/restock,/api/v1/restock/*' \
  --write-paths '/api/v1/store-orders,/api/v1/store-orders/*,/api/v1/restock/receive,/api/v1/restock/receive/*' \
  --warehouses '<code>,<code>,...' \
  --bound-actor-id '<non-admin-user-id>'
```

warehouse schema 需到 v9（`restock_requests.created_by` / `batch_code`）。

## 同版隔离入口（合成验收）

```bash
# 在 PR 工作树、精确同 H
python3 scripts/gene_inbound_isolate_up.py
```

公开回执只报：`url`、精确 `head`、`db_dir`、`private_delivery` 路径（**不贴凭据值**）。凭据仅在 private_delivery 文件。

合成样本：

1. 采购：`purchase_receive` 对已登记 `po:SYN-ISO-1`/`01`；核库存流水与 `batch_code`/`created_by`；同键重放；故意错仓/错品/缺源行应拒。
2. 调拨：订单 `TR-ISO-1`（已发）；`store_order_receive` 部分收货再收齐；超量与范围外仓拒绝。
3. 对照：`order_ops` 主体不得 `purchase_receive`；`gene_ops` 不得 Web `/restock/submit`。

真实单据需另有业务指令；生产授权在 Peter 收到完整交付包后另派发布 Worker。
