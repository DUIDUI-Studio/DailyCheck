# P0 重放候选 · H / B / tree

工单：W2-261201-565C7616（发布准备子单）· 主单 W2-261201-77FBBBD7
授权：主单非生产准备范围 + Carl 回执 A-d05130acd989417ebb82145f80afca54
日期：2026-12-01 · 角色：项目经理（协调 + 本地工程交付）
工作树：`/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p0-replay-565c7616`
分支：`local/rd-p0-replay-565c7616`
模型：Cursor Auto

| 项 | 值 |
|---|---|
| 当前基线 B | `31c759e590df18bab7f15dc097f3783e0f2c56ea`（GitHub main 全 SHA） |
| tree(B) | `572dced9521e26a44aad793f06bb63dbf3f9df9f` |
| 旧已验收 P0 H | `4778bd78c14c0f5d928076704949d9146bea4f2a` |
| 旧 B | `393552ccdc6a5948f4434764c74e81fd28a67039` |
| 旧 tree | `b1ac5eb097541dbbfc04282eb82110aece63b499` |
| 旧证据 CI | run `46597243133` / attempt a1（仅证据，不重跑正式 CI） |
| 公开来源 | Issue #80（复用） |
| 草稿映射 | PR #79（按 PR 编号绑定复用；本单不改写 #79） |
| 新候选 H / tree | 以本分支提交后 `git rev-parse HEAD` / `HEAD^{tree}` 为准 |

## 与 #71/#72 等新增变更的交集

旧 B→现行 B 已合入 Gene 入库与正式采购来源登记（含 `gene_ops`、`stock.purchase_receive`、`external_mirror` 受控入口及后续门禁对齐）。与旧 P0 文件交集：

- `permissions_manifest.py` / `db/__init__.py` / RBAC 测试
- `docs/ARCHITECTURE.md` / `docs/ARCHITECTURE_MAP.md`
- `mcp_server/data/warehouse.py`（自动合并；保留空白采购价 → COGS null）

处理理由：并集保留基线 Gene 入库旁支与 P0 研发旁支，不互删。

- 权限点：33（基线 31 + `recipe.rd.edit` + `recipe.rd.approve`）
- 内置角色包：10（基线 8 + `rd_research` + `rd_approver`）
- `role_permissions` 契约合计：70

## 功能口径追踪（旧 P0 → 新候选）

| 能力 | 旧 P0 | 新候选 |
|---|---|---|
| 配方成本快照冻结 | 有 | 同语义重放 |
| `rd_research` / `rd_approver` 分离审批 | 有 | 保留，并与 `gene_ops`/`item_ops` 并存 |
| 门店仅见生效版本回读 | 有 | 同语义重放 |
| 空白采购价 COGS null | 有 | 保留 |
| Gene 入库 / external_mirror | 旧候选无 | 继承现行 B，不回退 |

## 范围声明

- 仅本地候选；可本地提交固定 H。
- 不 push、不改 #79、不新建 PR、不触发 GitHub CI、不调 VPS/签名入口、不改正式权限与门店。
- 旧 PR #79 / 旧工程树 / 生产保持原状。
