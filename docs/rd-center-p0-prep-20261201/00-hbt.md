# P0 打包 · H / B / tree

工单：W2-261201-5BF95C8A · 复用前序 W2-261201-E14F5439 / W2-261201-15866C35  
日期：2026-12-01 · 角色：coordinator + developer（本地候选）

| 项 | 值 |
|---|---|
| 工作树 | `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p0-local-5bf95c8a` |
| 分支 | `fix/rd-p0-local-5bf95c8a` |
| 基线 B | `393552ccdc6a5948f4434764c74e81fd28a67039`（GitHub main / 合入 #77 选测治理） |
| 复用旧候选 | `6cbfff6dcc5a1de76e3282c9c780435edae7b83e`（旧父 `0c39f0f…`，旧 tree `1a332b40…`） |
| 候选 H / tree | 以本分支 `git rev-parse HEAD` 与 `HEAD^{tree}` 为准 |
| 旧失败 PR | #73 / H=`75500e38…` / run `46563196329`（保留，不改写） |

## 新基线差异（相对旧父 0c39f0f）

main 自旧父起已合入 #77 选测治理与 #69 品项生命周期等。本候选在 cherry-pick 时手工合并：

- 保留 `item_ops` 与 `item.lifecycle.*`（#69）
- 保留 `rd_research` / `rd_approver` 与 `recipe.rd.*`（P0）
- 权限目录合计 32 点；内置角色包 9 个

冲突文件：`docs/ARCHITECTURE.md`、`permissions_manifest.py`、`tests/test_route_permission_matrix.py`。

## 范围声明

- **本树 / 本分支不含 P1 功能提交**。
- 本单仅为本地候选准备与合成验收；不推送、不开 PR、不跑正式 GitHub CI、不合入、不部署。
