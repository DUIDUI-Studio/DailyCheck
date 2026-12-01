# P0 打包 · H / B / tree

工单：W2-261201-15866C35 · 业务主单 W2-261201-77FBBBD7 · Run `run_06c646869455`  
日期：2026-12-01 · 角色：developer（C1）

| 项 | 值 |
|---|---|
| 工作树 | `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p0-prep-20261201` |
| 分支 | `feat/rd-center-p0-prep-20261201` |
| 基线 B | `0c39f0f724a14737c53f368b34a61a807aff534f`（在服 / 现行基线） |
| 候选 H / tree | 以本分支 `git rev-parse HEAD` 与 `HEAD^{tree}` 为准（worker_done 交付精确值） |
| 代码 tip（配方/发布语义封板） | `e25afc57c212d1200084027c3b6198cbe3f2e51a` |
| tree（代码 tip） | `40d53d750a66b04f5239bb564022f5460f3839b6` |
| 旧最终候选（只读） | `dbc4570e5882c02765e20ae70d8ea14ef9f6a2e1` @ `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-center-remediation-20261130` |
| 旧候选 fork 点 | `26ae90f970575e2a9624a42d79f32be6789d38a1` |

说明：`e25afc5` 起后续提交仅为 P0 打包文档与提交列表刷新，**不含**配方/发布/成本业务代码变更，也不含 P1。

## 相对 B 的提交列表（cherry-pick 链，不含 P1）

见同目录 `commits-vs-base.txt`。语义对应旧链 `42eb63e…dbc4570` 共 8 个提交；合入现行基线时仅在 `f60a664` 等价提交上手工合并了 `order_ops` 与 RD 旁支角色计数。

## 范围声明

- **本树 / 本分支不含 P1 功能提交**（无试制/感官/过敏原/SOP 签收/业务采用写模型等新功能代码）。
- `business_adoption=unverified` 仅为 P0 回读占位，标明业务采用未验证（P1）。
- P1 工作另保留在其他工作树/分支（例如 `blairchen819-sudo/rd-p1-synth-20261201`），本阶段未合入。
