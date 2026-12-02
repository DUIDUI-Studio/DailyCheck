# W2-261202-F44EE354 · 本地候选 H/B/tree 与差异

| 项 | 值 |
| --- | --- |
| 工单 | W2-261202-F44EE354 |
| 基线 B | `411ebcf398557b8cd3a6f7623fcf84fe458d9f44`（核实现行主线） |
| 源合成候选 | `822fc8e7e13095786cd82eddd3552b1eac3a072b`（保留树 `rd-p1-synth-20261201`） |
| 工作树 | `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p1-main-f44ee354` |
| 分支 | `feat/rd-p1-main-f44ee354` |
| H / tree | 见同目录 `01-versions.md`（以 `git rev-parse HEAD` / `HEAD^{tree}` 为准） |

## 移植策略

以现行主线为权威，套用合成候选 `75500e3..822fc8e` 的 P1 增量（约 24 文件）。
重叠文件（`.gitignore`、`db/__init__.py`、`permissions_manifest.py`、
`blueprints/recipe_cost.py`、`docs/ARCHITECTURE.md`）手工对齐；其余新增文件直接引入。

## 保留的主线能力

- #81 / P0：研发配方与成本快照、独立审批、逐店预览与生效读回
- MCP 缺失成本语义（空白 `unit_cost` → 空 COGS）
- 现行权限区分（`rd_research` / `rd_approver` / `order_ops` / `gene_ops` / `item_ops` 等）
- 现行品项分类及主数据关联（未回退旧分类模型）

## 数据版本处理

- 增量四表：`recipe_sop_bindings` / `store_recipe_adoptions` /
  `recipe_trial_batches` / `store_inspection_feedback`
- 升级：`MASTER_SCHEMA` 追加 + 运行时 `ensure_p1_tables`（`CREATE IF NOT EXISTS`）
- 原库兼容：无 P1 表的旧库在进入 P1 路由时自动建表；非 P1 路径不受影响
- 回退：合成口径可 `DROP` 四表；业务版号停用（`superseded`）与 schema 回退分离
- 证据：`.orca-w2-261202-f44ee354/db-upgrade-rollback.json`

## 正式 CI / PR / 发布

本单范围：**本地选测**。未 push、未开 PR、未跑托管 GitHub Actions、未部署。
正式 CI 仍需授权 push + PR 后由 `test` / `agent-framework-reports` 结算。
