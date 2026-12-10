# Carl P1 独立合成验收包

工单 W2-261202-F44EE354（移植自主线）· 源合成单 W2-261201-15866C35 · 对齐 Carl-P1 验收原件 + 四项修正。
现行主线操作一页见 [`../rd-center-p1-main-f44ee354/04-carl-ops-onepager.md`](../rd-center-p1-main-f44ee354/04-carl-ops-onepager.md)。

## 独立入口（非共享挂载）

| 项 | 值 |
| --- | --- |
| 工作树 | `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p1-main-f44ee354` |
| URL | `http://127.0.0.1:5122`（本单合成；脚本默认仍可用 `5108`） |
| DB | 工作树内 `synth_p1_db/`（`DAILYCHECK_DB_DIR`，**不是** wdg-systemd `/opt/dailycheck/db`） |
| 启动 | `RD_P1_SYNTH_PORT=5122 ./scripts/rd_p1_synth_serve.sh --reseed`（首次或重置）；日常省略 `--reseed` |
| 凭证信封 | `synth_p1_db/credentials.envelope.json`（chmod 600；私密通道交付，勿贴公开聊天） |

> 本轮若执行了 `--reseed`：**信封已更新、角色名不变**（密码不在公开文档写出）。

## 已备角色（合成账号）

| 用户名 | 角色 |
| --- | --- |
| `carl_rd_editor` | 研发编辑（`rd_research` @ mock_rd） |
| `carl_rd_approver` | 独立审批 / 食安签核（`rd_approver` @ mock_rd） |
| `carl_cost_viewer` | 成本只读（finance） |
| `carl_store_a` | 门店 A 经理（已采用并签收） |
| `carl_store_b` | 门店 B 经理（已配置生效、待签） |
| `carl_store_c` | 门店 C 经理（对照无权采用） |
| `carl_platform` | 平台（仅工程发布演示，业务验收可不使用） |

密码仅在凭证信封；本页不写明文。

## 最短点击路径（对齐 Carl 阶段 + 四项修正）

1. **正式就绪 / 身份**：登录 `carl_rd_editor` → 选「合成研发仓」→ 打开「合成基料P1验收样例」版本历史。
2. **逐店采用 / SOP / 训练**：打开 V2「门店采用」；应见 A=`adopted`、B=`pending_ack`、C=`not_in_scope`；聚合不得为单一 `adopted`。用 `carl_store_b` 打开同页只看 B，确认不是已采用。打开「合成缺陷演示基料」采用页，确认 `pending_confirm` 与食安/错版理由。店端采用页入口名为 **「SOP / 食安 · 当前版本只读材料」**（进 `history-packet`，非研发写入页）；`carl_store_a` 在 V3 采用页点此可读本店 V3 SOP/食安。未获准店同路径应越范围。研发仍用版本页或采用页上的「SOP / 食安 · 研发编辑」。
3. **研发试制**：V2「试制」页，见投料 1 kg / 出成 0.8 kg / 采购 40 → **50 元/kg**。
4. **抽检改版与历史（按店隔离）**：
   - `carl_store_a` 打开 V2「抽检改版」可见本店抽检，改版显示 **V3**（可附内部 id 说明，勿把内部 id 当业务版号）。
   - `carl_store_b` 打开同页**不得**见 A 店发现正文。
   - `carl_store_c` 返回明确 **越范围**，不披露他店详情。
   - V2「历史包」仍可回读同版 SOP/批准/试制/签收；签收与抽检行已按店过滤。
5. **V3 生效**：版本历史中 V3=`published` 且有 `published_at`；V2=`superseded` 且有停用时间；获准目标店 mock_a 上 V3 + 同版 SOP 已生效。
6. **Gene 交接**：打开 V3「Gene 交接」只读主品项 ID / 业务版号 V3 / 目标店 / 生效与停用时间；无成本、无 BOM；文案声明不表示 Gene 订货上架。
7. **放行**：本包仅合成证据；正式权限与试点由 Eric / 授权人另批（本 worker 未部署、未 merge、未授生产权限）。

精确路径（seed 后信封 `click_paths`）示例：

- `/recipe-cost/ic_recipe/<recipe_id>/versions/<v2>/adoptions`
- `/recipe-cost/ic_recipe/<gap_recipe_id>/versions/<gap>/adoptions`
- `/recipe-cost/ic_recipe/<recipe_id>/versions/<v2>/trials`
- `/recipe-cost/ic_recipe/<recipe_id>/versions/<v2>/history-packet`
- `/recipe-cost/ic_recipe/<recipe_id>/versions/<v2>/inspections`
- `/recipe-cost/ic_recipe/<recipe_id>/versions/<v3>/gene-handoff`

## 版本与证据

| 项 | 值 |
| --- | --- |
| P0 放行候选 SHA（C1 tip / H） | `75500e38e12f24760bc3b09949986b5fdf2a80a2` |
| P0 代码 tip（语义封板） | `e25afc57c212d1200084027c3b6198cbe3f2e51a` |
| P1 基于 C1 tip 追加提交（见本目录 `01-versions.md`） | 本工作树分支 `blairchen819-sudo/rd-p1-synth-20261201` |
| 定向测试 | `pytest tests/test_rd_p1_pure.py tests/test_rd_p1_route.py` |
| 无头浏览器 | `docs/rd-center-p1-synth-20261201/browser-verify-evidence.json` |
| 独审 / 托管 CI / 生产发布 | **缺项**（本轮非目标；未提 PR 合并、未部署） |

## 未决项

1. Carl 用正式身份做页面验收（本包只备合成身份）。
2. Eric 正式放行、生产权限与试点门店授权。
3. Gene 主单仅接收品项 ID / 配方版本 / 门店 / 生效停用时间；订货上架状态仍由 Gene 维护（本包不做真实 Gene 操作）。

## Rebase 记录（2026-12-01）

- 已将原 `dbc4570..9474aad` 的 5 个 P1 提交 `--onto` 到 C1 tip `75500e3`；**无冲突**。
- 历史形态：P0 放行段止于 `75500e3`（含代码 tip `e25afc5`），其后仅为 `feat(rd-p1):` / `docs(rd-p1):`。
- 未部署、未 merge；C1 / `rd-p0-prep` tip 未被改动。
