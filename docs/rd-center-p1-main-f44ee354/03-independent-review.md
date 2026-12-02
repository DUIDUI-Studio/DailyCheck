# 独立只读审查 · W2-261202-F44EE354

审查者只读复核，未改代码、未 commit/push、未部署、未写业务库。未重跑 pytest / 浏览器。

## 实取锚点

| 项 | 实取 |
| --- | --- |
| HEAD | `712934d06b9571e179229a486ed4384c584ef761` |
| HEAD^{tree} | `292039a50797b4bc8958d4321bba8dc1522eaec5` |
| 分支 | `feat/rd-p1-main-f44ee354`（无 upstream） |
| B | `411ebcf398557b8cd3a6f7623fcf84fe458d9f44`，是 HEAD 祖先 |
| 特征代码 | `33c507052873d139b65ee9fbaafb308f44870048`，tree `4633905c9bc07f049644ea3e21667239f16f88ac` |
| 33c5070..HEAD | 仅 `01-versions.md` 与合成 Carl 点击包，无代码差 |
| 源合成 | `822fc8e7e13095786cd82eddd3552b1eac3a072b` 存在，tree `2844fc9ac277f18e30c05b1fbd376c2b671a6353` |
| 工作树 | 相对 HEAD 仅未跟踪 `.orca-w2-261202-f44ee354/` |

## 逐项

### 1. 现行主线权威 — PASS

`B..HEAD` 不改 `config.py`、`permissions.py`、`mcp_server/`、`publish_recipe_pure.py`、`recipe_cost_pure.py`。空白 `unit_cost` → 空 COGS 仍在 `mcp_server/data/warehouse.py` 与 `tests/test_core_blank_unit_cost.py`、`tests/mcp_server/test_data/test_warehouse.py`。角色包 `rd_research` / `rd_approver` / `order_ops` / `gene_ops` / `item_ops` 未改；`permissions_manifest.py` 只追加 P1 路由登记。品类与主数据文件无差异。

`recipe_publish_preview` 的 `can_publish` 仍是平台管理员 + `approved` + `independently_approved`。批准路由仍挂 `recipe.rd.approve`。逐店预览仍走 `validate_publish_targets` 与按店回读。发布函数只改了成功文案，改为业务版号并写明不含 Gene 上架。

### 2. P1 行为 — PASS

`rd_p1_pure.py` 与 `recipe_cost.py` P1 路由：

- SOP/过敏原绑定；`sign_food_safety` 拒绝 `user_id == editor_id`；路由分别挂 `recipe.rd.edit` / `recipe.rd.approve`。种子用 `carl_rd_editor` 绑定、`carl_rd_approver` 签核。
- 采用状态分开：`adopted` / `pending_ack` / `pending_confirm` / `not_in_scope`；有待签时聚合不是 `adopted`。
- `freeze_cost_from_trial`：40 / 0.8 = 50。单测断言 `unit_cost_per_kg_purchase == 50`。
- 抽检关联 `resulting_business_version`（如 V3）与 `resulting_version_internal_id`。历史包在 `superseded` 后仍回读 SOP/试制/签收。
- 抽检与历史包按授权店过滤；C 无作用范围返回 403 与「越范围」，且 `inspections: []`。`scripts/rd_p1_route_probe.py` 覆盖 A/B/C 与 C 代签 A 的 403。
- Gene 交接只有主品项（`recipe_versions.recipe_id`）、业务版号、目标店、生效/停用；note 写明不表示已上架；JSON 不含 `unit_cost` / `orderable`。门店账号在 `_require_rd` 与路由双重 403。种子里 V3 内部 id=4、业务版号=3。

浏览器 JSON 的 `store_b_inspections_isolated.no_a_finding: true` 不能当作现行树的有效证据：`inspections.html` 对范围内门店（含 pending_ack 的 B）渲染占位符「口感偏淡，建议改版」，而 A 的发现正文是「口感偏淡，建议微调乳脂」。脚本用 `includes("口感偏淡")` 判隔离，按现行模板重跑会把 `ok` 打成 false。数据隔离以列表过滤和 probe 的 JSON 断言为准，B 的载荷不含 A 的行。

### 3. DB 四表与版号 — PASS

`MASTER_SCHEMA` 与 `ensure_p1_tables` 均为四表 `CREATE TABLE IF NOT EXISTS`：`recipe_sop_bindings`、`store_recipe_adoptions`、`recipe_trial_batches`、`store_inspection_feedback`。未改 `recipe_versions` 列（`version` 为业务版号，`id` 为内部行）。P0 路径不调用 `ensure_p1_tables`。无其他表引用这四表，DROP 四表不回写业务版号；`retire_version` 把状态写成 `superseded` 并在快照里记 `retired.at`，与 schema 回退分开。

`evidence/db-upgrade-rollback.json` 只记录临时目录表名循环（升级/DROP/再升级）和 `recipe_versions` 列名，没有驱动脚本，临时目录已不在。与现行 DDL 一致，但不能独立复跑。

### 4. 探针隔离与相关套件 — PASS

`tests/test_rd_p1_route.py` 用子进程跑 `scripts.rd_p1_route_probe`，父进程不改 `DAILYCHECK_DB_DIR`。probe 在子进程内把 master 指到传入的 `--db-dir`。

指定终态 `evidence/pytest-final-related.txt` 只有 `95 passed in 22.90s`，无命令、无 node id。同目录还有无命令的 `109 passed`，以及 `43 failed, 66 passed`（矩阵/配方路由，形态符合进程内库污染）和 P0 replay 2 failed（当时预览 HTML 仍含「确认发布」）。现行 `publish_preview.html` 已无「确认发布」；`scripts/rd_center_carl_replay.py:298` 只断言该字符串不出现。发布权限代码未放宽。按现行源码，这两处历史红灯的直接原因已不在。独审未重跑，不能把匿名绿摘要还原成用例列表。

### 5. 隔离 dev、凭证、未推送 — PASS

- 信封 `synth_p1_db/credentials.envelope.json` 模式 `600`。`db_dir` 为工作树内 `synth_p1_db`，`url` 为 `127.0.0.1:5122`。未把口令写入审查正文。
- `synth_p1_db/master.db` 不是符号链接，inode 与 `/Users/ericmr/Documents/GitHub/DailyCheck/db/master.db` 不同。共享 master mtime 仍为 2026-12-01 15:39:25；合成库 mtime 为 2026-12-02 09:57:02。工作树 `db/master.db` 不存在。`.gitignore` 忽略 `synth_p1_db/`，`git ls-files` 无该目录。
- 分支无 upstream。`git ls-remote` 无 `feat/rd-p1-main-f44ee354`。`gh pr list --head` 为空。`git branch -r --contains HEAD` 为空。无 PR，故无该分支的托管 CI。

### 6. 回归风险与缺口

- 浏览器隔离布尔与现行占位符冲突，见第 2 点。Carl 肉眼若只搜「口感偏淡」，B 店抽检页会误判。应改占位符或改断言后再做业务点击。
- pytest 终态日志不可复原；全量 pytest 与 GitHub `test` / `agent-framework-reports` 未跑。中间日志曾出现进程内污染导致的大面积 403/302。
- `ruff2.txt` 报 `rd_p1_route_probe.py` 未使用 `sys`；现行该文件已无此 import。`ruff.txt` 为 All checks passed。两份 ruff 日志不能对到同一次命令。
- 食安自签有代码拒绝，纯测只覆盖编辑者 id=1、签核者 id=2，没有自签失败用例。
- `rd_p1_synth_serve.sh` 默认 5108 且 `--debug`；ARCHITECTURE 写 5108；Carl 一页纸与信封写 5122。日志曾在 5122、debug off 收到 `GET /login`。审查时 pid `60038` 已不在，5122/5108 无监听。
- 四表回退证据无脚本。`ensure_p1_tables` 走 `executescript`，首次进入 P1 路由会在当时的 master 上建表；隔离入口靠 `DAILYCHECK_DB_DIR`，不能靠「忘设环境变量」防写到默认 `db/`。
- 正式试点名单仍空，Carl 业务验收未做。符合本单「本地候选、未发布」。

## 结论

**PASS**

现行树保留 #81/P0 成本快照、独立审批、逐店预览与 MCP 空成本语义，P1 控制面与四表增量同向，隔离库未碰到共享挂载，分支未 push / 未开 PR。不构成阻断。第 6 点的浏览器占位符冲突和不可复原的测试摘要应在 Carl 点击与正式 CI 前处理，不否定本候选的本地工程结论。


## 审查后处置（工程）

- 已将 `inspections.html` 占位符改为不含「口感偏淡」的中性文案，并重跑无头浏览器：`evidence/browser-verify-evidence.json` → `ok: true`，`store_b_inspections_isolated.no_a_finding: true`。
- 隔离合成入口 `http://127.0.0.1:5122` 于处置后仍 `login=200`。
