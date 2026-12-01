# Eric 待决清单

准确拍板前，P0 **不得**生产发布 / 合入 main / 授予真实业务权限。

| # | 待决项 | 说明 |
|---|---|---|
| 1 | **准确版本 SHA** | 是否批准本分支 tip `PENDING_PACKAGE_TIP`（代码 tip `e25afc57c212d1200084027c3b6198cbe3f2e51a`；相对 B `0c39f0f`）为 P0 放行候选；或要求再对齐 main 漂移后再封 |
| 2 | **研发仓** | 正式启用的 RD 仓库 code 清单；合成仓不得映射为生产 |
| 3 | **正式读 / 草稿 / 成本 / 预览边界** | 谁可受限研发读、谁持 `recipe.rd.edit`、谁持 `recipe.rd.approve`、谁持 `report.cost.view`、预览目标店范围 |
| 4 | **发布与试点店** | 首发目标门店集合、是否允许撤回、失败重试操作人 |
| 5 | **有效期** | 候选与独审引用（`ctx_61953c9e0b37` / `ctx_5634afea0d61`）在基线继续漂移时的有效窗口 |
| 6 | **独立审批人** | 生产侧独立批准人（与编辑人分离）；平台超管是否仅作发布执行 |
| 7 | **托管 CI / PR** | 是否授权 push + 开 PR 以取得 GitHub `test` / `agent-framework-reports`；本阶段本地默认 |
| 8 | **RBAC 合入窄缺口是否再独审** | order_ops ∪ RD 八角色播种是否需增量只读独审（配方语义已覆盖） |

旧证据与设计（只读）：`/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-center-remediation-20261130/docs/rd-center-remediation-20261130/`  
Carl T002 页面回执：`A-6b2cf6e247d745a1b85cee34b6270c25`
