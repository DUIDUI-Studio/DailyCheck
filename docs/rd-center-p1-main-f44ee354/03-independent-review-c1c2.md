# 独立只读审查 · W2-261202-F44EE354 C1/C2（归档）

- 候选 H（审查时）：`b38aade707de22d61c3af9e5b7fc4d05d82b38f5` / tree `a22c8e3321069561e754610ff82b50b98ee5fde4`
- Claude Code 路线：可用（`claude -p` 退出 0）；启动曾打印 `unrecognized_model` 警告但仍产出正文
- Cursor Task：`claude-sonnet-5-5-high` / `gpt-5.6-sol-medium` 周额度拒绝（凭证见 `.orca-w2-261202-f44ee354/task-quota-*.txt`）；改由 Grok 4.6 只读复核 → **有条件通过**（ARCHITECTURE_MAP 未再生）
- 合入条件处置：本归档提交前已 `python3 scripts/arch_map.py --write` 且 `--check` OK，将随同 commit

---
# 独立只读审查 · W2-261202-F44EE354 C1/C2 补齐

审查者只读复核：未改文件、未 commit/push、未部署、未写业务库；本会话未重跑 pytest/浏览器（环境无 pytest/flask，按工单「引用既有适用结果」口径采信既有证据，见证据摘要第 5 条）。本任务未产生临时文件。

## 实取锚点

| 项 | 实取 | 与工单 |
| --- | --- | --- |
| HEAD | `b38aade707de22d61c3af9e5b7fc4d05d82b38f5` | ✅ |
| HEAD^{tree} | `a22c8e3321069561e754610ff82b50b98ee5fde4` | ✅ |
| 先前候选 | `cf499c82…` 为 HEAD 父提交；B=`411ebcf3…` 在祖先链 | ✅ |
| 工作树 | 相对 HEAD 仅未跟踪 `.orca-w2-261202-f44ee354/` 与两份审查占位文件 | ✅ |
| 补齐范围 | `cf499c8..b38aade`：15 files，+761/−71，含 ARCHITECTURE 同 commit 更新（铁律满足） | — |

注：`03-independent-review-c1c2.md` / `-claude.md` 现内容仅一行 `unrecognized_model` 错误 JSON，是此前审查启动失败的占位，非有效审查结论；本报告以聊天正文交付（禁写文件）。

## 结论：**通过**

C1（抽检→改版锁同源仓/同配方链）与 C2（后继版在抽检店独立批准→发布→adopted 后才停用旧版）均已落地并有定向证据；RD 采用配置限当前源仓与当前租户门店；Carl 可提交串通样例与一页指南齐备。下列缺陷均为低危/记录项，不阻断本地候选。push/PR/托管 CI 仍属另行授权，不在本单。

## 逐项核对

1. **C1 链锁 — PASS**（`blueprints/rd_p1_pure.py:653-745`）
   - `link_inspection_to_revision` 强制 `origin_version_id` 关键字参数：抽检行 `recipe_version_id` 须等于 URL 原版（拒串链）；`assert_same_recipe_chain` 比对 `(recipe_type, recipe_id, source_warehouse_code)` 三元组且后继业务版号严格更大；后继须 `approved/published` 且过 `independently_approved`（复用 P0/#81 凭据校验，含 `by≠editor`、`by∉editor_ids`）。
   - 路由 `recipe_cost.py:2192` 传入 `origin_version_id=version_id`；失败 rollback + 409 JSON。
2. **C2 停用门控 — PASS**（`rd_p1_pure.py:670-697, 772-826`）
   - `successor_ready_at_store` = 独立批准 ∧ `status='published'`+`published_at` ∧ 抽检店 `business_adoption='adopted'`（adopted 判定复用 `store_adoption_status`，含 SOP 同版/食安签核/过敏原非空阻塞项）。
   - `retire_version_after_successor_effective` 以抽检行 `warehouse_code` 为门控店，再过一次链锁；`retire_version` 降为底层标记（reason 记 `V{n}@{store}`）。
   - 路由 revise：关联成功后尝试停用，门控未过则 commit 关联 + 「旧版暂留」提示；另有独立 `action=retire`。模板 `inspections.html` 展示「可停用/待生效」与「确认停用本版」表单。
3. **RD 源仓/租户范围 — PASS**（`recipe_cost.py:1865-1888, 1905-1985, 2157-2222`）
   - inspections GET/revise/retire：RD 会话源仓不符 → 403；adoptions RD 读/配置走 `_source_version`；`_p1_configurable_storefronts` 限 `tenant_id` 内 storefront（admin 全量），越界码 GET 行 `forbidden`、POST 403；configure 增版本状态 409 门。中间日志的 `sqlite3.Row.get` AttributeError 已在终态改为下标访问（`recipe_cost.py:1879`）。
4. **SOP/食安页 — PASS**（`recipe_cost.py:1786-1862`，`permissions_manifest.py:349`）
   - `/sop` GET 对 edit∨approve 开放（视图内 403 兜底，先于数据访问）；POST 绑定仍限 edit；食安签核走独立 `recipe.rd.approve` 路由且 `sign_food_safety` 拒自签；模板对批准人隐藏绑定表单。ROUTE_MATRIX 同 commit 改 LOGIN 并注释，装饰器与登记一致。
5. **主线权威 — PASS（引用既有适用结果）**：`B..H` 对 `config.py`/`permissions.py`/`mcp_server/`/`publish_recipe_pure.py`/`recipe_cost_pure.py` 零差异（本次实取 diff 为空）；P0/#81 成本快照、独立审批、逐店预览、MCP 空成本语义沿用 `03-independent-review.md`（712934d）PASS 结论，本轮未触及。
6. **seed + Carl + 浏览器证据 — PASS**：seed 断言「关联后 V2 不得 superseded」→ 发布/配置/签收后才 retire（`rd_p1_synth_seed.py:341-386`）；另留「合成待办样例P1」（已发布+已配置，SOP/试制/签收/抽检全留空）供提交式验收；一页纸含重种命令、角色、按序步骤与四类负例。

## 缺陷（均不阻断）

| # | 文件 | 严重度 | 描述 |
| --- | --- | --- | --- |
| 1 | `blueprints/rd_p1_pure.py:789` | 低 | `retire_version_after_successor_effective` 同时给 `feedback_id` 与 `resulting_version_id` 时，若抽检行尚未关联（resulting=NULL）会回退用传入参数，绕过「已关联」前提（与 docstring 不符）。路由只传 feedback_id，UI 路径不受影响；链锁+生效门控仍兜底。建议删掉该回退或补关联校验。 |
| 2 | `blueprints/rd_p1_pure.py:670-697` | 低 | 门控只查全局 `published`，不查发布事件是否覆盖抽检店；提示文案「发布到目标店」言过其实。与下游 `StoreReadyForOps`（published∧adopted）契约一致，故按契约判 PASS。另：停用是全局 superseded，门控却只看单一抽检店——他店仍 adopted 旧版时也会被停用；此为工单口径内的设计取舍，记录备查。 |
| 3 | `tests/test_rd_p1_pure.py` / 路由探针 | 低 | 路由级「跨源仓 RD 403」「门控未过 retire 409」无 pytest 用例（pure 测试 + 无头脚本覆盖；seed 子进程覆盖 retire 正路）。食安自签失败用例仍缺（上轮独审 §6 遗留，本轮未补）。 |
| 4 | `scripts/rd_p1_carl_browser_verify.mjs:262-270` | 微 | `walk_wrong_chain.still_open:false` 实为 409 JSON 替换页面后找不到发现正文，并非回读抽检状态；该字段未参与 `ok` 门，不影响结论，但语义误导。 |
| 5 | 证据台账 | 低 | 终态 `pytest-c1c2d.txt` 仅匿名摘要「65 passed in 63.13s」，无命令/node id（上轮同款缺口）。中间红灯（c1c2：2 failed BuildError；c1c2b：1 failed AttributeError）可对到已修复的中间态，但绿摘要不可独立复原用例列表。 |

## 证据摘要

1. **定向测试**：`.orca…/pytest-c1c2d.txt` = `docs…/evidence/pytest-c1c2.txt`（65 passed，含 pure/route/P0 replay/权限矩阵，口径见 `02-engineering-checks.md`）；`ruff-c1c2.txt` = All checks passed。本会话未重跑。
2. **pure 新测**（`tests/test_rd_p1_pure.py` 本轮 +66 行）：跨链 link 拒（match「同一来源仓与配方链」）、未生效 retire 拒（match「尚未在目标店生效」）、发布+SOP+签核+配置+签收后 retire 成功且 V2 历史包仍可读。
3. **浏览器**：`docs…/evidence/browser-verify-evidence.json` 与 `.orca…` 副本逐字节一致（diff 为空），`ok:true`；新增 `walk_trial_submit`(40/0.8→50)、`walk_sop_bind`、`walk_food_safety`(批准人签核)、`walk_store_ack`(adopted)、`walk_inspection_file`、`walk_wrong_chain`(status 409, rejected)、`walk_history_after_retire_gate`，且 `walkOk` 已并入总 `ok` 门。
4. **重种回执**：`reseed-c1c2.json` ok:true，`version_ids{v3:4, walk:5}` 与浏览器路径一致；A adopted / B pending_ack / C not_in_scope；入口 5122（一页纸显式 `RD_P1_SYNTH_PORT=5122`，消解上轮 5108/5122 口径分歧）。
5. **既有适用结果引用**：`03-independent-review.md`（712934d，PASS）之主线权威、四表 DDL、隔离库/未推送结论，本轮 diff 未触及其对象，予以沿用；其 §6 占位符冲突已由 cf499c8 中性化（现 placeholder「请描述抽检发现（勿粘贴他店记录）」，本轮实取确认）。

**终态说明**：本单为本地候选独立审查，无 PR/issue/CI/部署动作（分支无 upstream，未 push）；是否 push/PR 及 Carl 业务验收由 Peter/Eric 另行拍板。

---

## 附：Grok 4.6 只读复核（Cursor Task）

结论曾为 **有条件通过**，唯一合入阻塞为 `docs/ARCHITECTURE_MAP.md` 未随 P1 路由/四表再生（`arch_map.py --check` FAIL）。
本归档提交已执行 `python3 scripts/arch_map.py --write` 且 `--check` OK，条件项关闭。
其余残余项（跨源仓 RD 绑 storefront 的不对称、无头未跑完整停用正路、`still_open` 字段语义）维持低危记录，不阻断本地候选。

