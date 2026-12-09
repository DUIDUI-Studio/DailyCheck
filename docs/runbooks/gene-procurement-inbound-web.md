# Gene 供应商采购单 / 来源登记 / 普通入库（Web）

原子单 W2-261209-28D297E5。在 Issue #71 MCP `purchase_receive` 之上，为非管理员 `gene_ops` 提供日常 Web 入口。
**不含**审批与支付；**不含** `stock.restock` 通用补货；管理员更正/跳过核验仍仅 `/admin/inbound-sources`。

## 角色与权限

| 包 | 本单相关点 | 说明 |
|---|---|---|
| `gene_ops`（9） | `procurement.po.manage`、`procurement.source.register`、`stock.purchase_receive`、`item.price.view` + 既有订单四点与 `order.receive` | 最小扩权；无 `stock.restock` |
| `order_ops` | 无上述三点 | 不得采购单/来源/入库 |
| 平台管理员 | `/admin/inbound-sources` 更正与 `skip_verify` | Gene 提交这两项被拒 |

部署后：`flask reseed-builtin-roles`；按仓绑定 `gene_ops`。

## 入口（首页 / 侧栏「采购」）

| 路径 | 动作 |
|---|---|
| `/procurement/orders` | 供应商采购单列表；新建 draft；修订未生效；submit → submitted；void |
| `/procurement/sources` | 登记 `external_mirror`（须核实）或 `paper_voucher`（可无外部单号） |
| `/procurement/inbound` | 按来源单/行普通入库；同键重提幂等 |

既有 MCP：`purchase_receive` / `store_order_receive` 行为不回归。

## 合成验收（同版 Docker / 无头）

```bash
# 工作树精确 HEAD
python3 scripts/gene_procurement_accept_headless.py
# 或 pytest
pytest tests/test_gene_procurement_web.py tests/test_purchase_order_pure.py -q
```

核对：越仓/无权 403；纸单与 WMS 分型读回；重复入库库存只加一次；流水一行。
生产真实单另授权；本 runbook 仅工程与合成。
