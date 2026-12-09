# Gene 供应商采购单 / 来源登记 / 普通入库（Web）

原子单 W2-261209-28D297E5。在 Issue #71 MCP `purchase_receive` 之上，为非管理员提供日常 Web 入口。
**不含**审批与支付；**不含** `stock.restock` 通用补货；管理员更正/跳过核验仍仅 `/admin/inbound-sources`。

## 角色与权限（按动作 / 仓启用）

同仓只能绑一个 builtin 包。既有 `gene_ops` **不**因本单播种自动获得采购单、来源或成本。

| 包 | 本单相关点 | 说明 |
|---|---|---|
| `gene_ops`（6） | `stock.purchase_receive` + 订单四点 + `order.receive` | 既有入库/收货；**无**采购单/来源/成本 |
| `gene_po`（8） | 上表 + `procurement.po.manage` + `procurement.cost.view` | 仅采购单经办；成本不借用 `item.price.view` |
| `gene_source`（7） | 上表 + `procurement.source.register` | 仅来源登记 |
| `gene_procurement`（9） | 上表 + 采购单 + 来源 + `procurement.cost.view` | 全流程经办 |
| `order_ops` | 无上述采购点 | 不得采购单/来源/入库 |
| 平台管理员 | `/admin/inbound-sources` 更正与 `skip_verify` | Gene 提交这两项被拒 |

部署后：`flask reseed-builtin-roles`；按仓改绑目标旁支（不要整包扩写既有 `gene_ops`）。

## 入口（首页 / 侧栏「采购」）

导航按权限点启停，不按角色名：

| 路径 | 权限点 | 动作 |
|---|---|---|
| `/procurement/orders` | `procurement.po.manage` | 须选已核准供应商；draft→submit/void |
| `/procurement/sources` | `procurement.source.register` | WMS 绑定核实 qty/unit/ref；纸单须显式凭证号 |
| `/procurement/inbound` | `stock.purchase_receive` | 按来源单/行入账；同键重提幂等 |

既有 MCP：`purchase_receive` / `store_order_receive` 行为不回归。

## 同版 Docker + 无头三步

```bash
# 1) 起同版隔离 Docker（合成库 + 等效非管理员；凭据仅 private）
bash scripts/gene_procurement_docker_up.sh
# 公开：~/.local/share/dailycheck-dev/W2-261209-28D297E5-gene-procurement/public-meta.json
# 私密：.../private/secrets.json

# 2) 真实无头 Playwright（对 Docker URL）
set -a; source <(python3 - <<'PY'
import json
from pathlib import Path
p=Path.home()/".local/share/dailycheck-dev/W2-261209-28D297E5-gene-procurement/private/secrets.json"
m=Path.home()/".local/share/dailycheck-dev/W2-261209-28D297E5-gene-procurement/public-meta.json"
s=json.loads(p.read_text()); meta=json.loads(m.read_text())
print(f"ACCEPT_BASE_URL={meta['url']}")
print(f"ACCEPT_GENE_USER={s['gene_user']}")
print(f"ACCEPT_GENE_PASS={s['gene_pass']}")
print(f"ACCEPT_STAFF_USER={s['staff_user']}")
print(f"ACCEPT_STAFF_PASS={s['staff_pass']}")
print(f"ACCEPT_SUPPLIER_ID={s['supplier_id']}")
print(f"ACCEPT_ITEM_ID={s['item_id']}")
print(f"ACCEPT_MASTER_DB={s['master']}")
print(f"ACCEPT_DC_DB={s['dc']}")
PY
); set +a
python3 scripts/gene_procurement_accept_headless.py

# 或本机 ephemeral Flask + Playwright（默认 ACCEPT_MODE=playwright）
python3 scripts/gene_procurement_accept_headless.py

# CI stem 仅：
ACCEPT_MODE=flask_client pytest tests/test_gene_procurement_accept_headless.py -q
```

核对：staff / 既有 `gene_ops` 对采购单 403；纸单与 WMS 分型；WMS 冲突拒；重复入库库存只加一次；观测 HTTP 与 Playwright 一致；候选 SHA = 工作树 HEAD。
生产真实单另授权；本 runbook 仅工程与合成。
