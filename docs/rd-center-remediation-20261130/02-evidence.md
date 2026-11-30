# 研发中心 P0 本地验收证据

工单 W2-261130-6F829AF1 / W2-261130-B2FF7E6D · 2026-11-30
工作树 `rd-center-remediation-20261130` · 分支 `feat/rd-center-remediation-20261130`
起始 SHA `26ae90f970575e2a9624a42d79f32be6789d38a1`。用 `git rev-parse HEAD` 读取本证据所在候选提交。
环境 macOS 26.2 arm64，Python 3.12.13，SQLite 3.50.4，Flask 3.1.1，pytest 9.2.0，Ruff 0.17.6。请求执行路由为 Codex `gpt-6.2-sol` / `high`，执行端未暴露可独立核对的生效模型和 effort。

## Carl 自助回放

从上面的工作树根目录执行。若在其他机器，使用该候选的软件依赖已安装的 Python，替换第一行路径。

```sh
py_rd=/Users/ericmr/Documents/GitHub/DailyCheck/.venv/bin/python
PYTHONDONTWRITEBYTECODE=1 "$py_rd" -m scripts.rd_center_carl_replay
```

脚本用系统临时目录新建 master、合成研发仓与 A/B/C 三个模拟门店，直接建立合成 Flask 会话，禁用两个后台调度器，结束时清理数据库。失败时以非零状态退出并指出断言。回放使用 Flask 请求及独立 SQLite 文件，结果覆盖路由、模板和落库；浏览器交互与真实登录入口待验证。

1. 合成编辑人保存投料 1,000 g 的草稿。以受限读取身份打开配方列表、BOM 明细、版本历史。尝试成本、编辑、批准和发布，得到 403。成本身份能看成本总览，编辑仍得到 403。
2. 合成批准人提交可用出成 `800` g，版本为 `approved`，发布事件数为零。草稿直发、陈旧编辑、陈旧批准及重复批准返回 409。强制打开 CSRF 时，无 token 的批准请求返回 400。
3. 在成本 API 查看 V1 冻结数据。采购批成本 40 元和供货批成本 56 元分别产生 50、70 元/kg。把活价改到 80、96 后，V1 仍为 50、70 元/kg。回放另行验证缺价、真零、缺换算和零出成。
4. 发布 V1 到 A/B/C，再从批准的 V2 预览 A/B。在 B 的临时库对配方 UPDATE 注入失败，验证 B 仍可读取。发布后回读 A/B/C 为 `2/1/1`，对应 BOM 用量 `1200/1000/1000 g`。移除注入后重试只写 B，回读 `2/2/1`。授权撤回复原为 `1/1/1` 和 `1000/1000/1000 g`，C 的应用凭据计数全程保持 1。回放末尾另验证在门店修改 BOM 后回读返回 `changed_locally`。
5. 检查脚本结果中的 `business_adoption=unverified`。门店应用凭据与 BOM 只证明该库中的写入和回读。在业务样本上验收同版 SOP 和签收属于 P1。

### 本轮权限矩阵

| 动作 | 守卫 | 合成回放 |
| --- | --- | --- |
| 研发配方列表、BOM 明细、版本历史 | 登录并选择研发仓，沿用既有平台管理员仓型例外 | staff 200，隐藏金额、成本导出及发布回执 |
| 成本总览、API、CSV | `report.cost.view` | staff 403，manager 成本总览 200 |
| 新建、保存、删除草稿或 BOM | 平台管理员，已有配方保存需要当前编辑令牌 | staff / manager 403，陈旧保存 409 |
| 批准 | 研发仓平台管理员，校对草稿令牌与来源仓最新 BOM | staff 403，平台管理员单独批准 302，陈旧或重复 409 |
| 预览、发布、逐店回读 | 研发仓平台管理员，发布仅接受已批准的指定版本 | staff 403，draft 409，管理员按 A/B 预览、发布并回读 |
| 失败重试、撤回 | 研发仓平台管理员，限定原事件、来源和原门店 | staff 403，管理员完成 B 重试及 A/B 撤回 |

“独立批准”落实为单独请求、状态转换及批准人审计字段。夹具让两个平台管理员分别编辑和批准，现有平台角色没有新增强制双人制约。

### 成本及历史兼容

- 采购读取 `items.unit_cost`，供货读取 `items.selling_price`。分子先按 `BOM 克数 / gram_per_unit × 库存单位价` 计算，再按总可用产量折算每 kg。缺项及已知小计以采购、供货两个口径分别输出。空白或 NULL 缺价与数值 0 分开。某一侧不完整时仅返回该侧已知小计，零出成时保留批成本并返回空单位成本。
- 批准时从研发仓重新取价并将 BOM、换算、价格、批准人和时间封入 `snapshot_json`。总览和 API 默认在最新版本已批准或已发布时复算冻结输入。API 的 `?version_id=<id>` 指定历史冻结版本，`?live=1` 强制取研发仓现价。批准填写的可用出成属于该版本，留空沿用配方克数。
- 库存老字段存在默认 0。已落为数值 0 的历史资料无法凭这两个字段分辨「原来未录入」与「明确零价」。脚本用仓库 SQLite 允许的空白值证明缺价分支。研发成本总览及其 CSV、成本 API 用新口径，既有卡片、BOM CSV 与编辑页试算沿用原累计口径。
- 既有发布状态可显示在历史中。没有本轮门店凭据的记录回读为 `untracked`，同名门店配方会产生冲突以保住本地数据。已有本地同名基料的出品发布保留既有复用行为。有效的历史凭据建立与正式价源确认应基于业务样本另行验收。

## 复用、边界与待验

复用当前 Web 蓝图、仓库权限、配方快照、SQLite 逐店事件和主数据 `keep`。老 RD MCP 候选只作为语义参考。此候选无新 schema 或迁移，无新角色或权限项。路由登记、架构图与实现同步。受控门店故障、源仓锁及 CAS、并发批准、发布中断目标范围恢复均使用合成数据库。

待验证事项包括正式 Carl 账号绑定、真实门店数据库兼容与存量版本认领、历史零价来源、实际 SOP/培训/门店采用。Web 目前没有试制或感官台账。生产权限、线上系统、PR、CI、合并与部署均在本工作项的本地授权之外。

### P1 建议排期

以 Carl 完成 P0 业务验收为起点。Carl 负责定义与验收，Peter 核对每批交付证据，Eric 决定生产授权。

| 时段 | 任务 | 业务责任 |
| --- | --- | --- |
| 第 1 周 | 试制批次、称量与可用出成采集，关联配方版本 | Carl 定义、验收并指定记录责任人 |
| 第 2 周 | 盲评、改动理由、过敏原与食品安全签核 | Carl 定义与验收，食品安全负责人独立签核 |
| 第 3 周 | 同版门店 SOP、培训签收、抽检及门店反馈 | Carl 定义、验收并指定门店换版责任人 |
| 第 4 周 | 关联反馈的改版、停用和历史回读 | Carl 定义与验收，Peter 核对交付，Eric 审批生产执行 |

## 作者验证命令与结果

基线运行 `pytest tests/test_{recipe*,publish_recipe*,publish_item_route}.py`，退出 1，112 通过，1 失败。
唯一失败是仓库 `tests/known_failures.txt` 已登记的
`test_recipe_cost_route.py::test_create_item_stores_selling_price`。候选定向套件显式从此处排除该节点。

```sh
py_rd=/Users/ericmr/Documents/GitHub/DailyCheck/.venv/bin/python
tmp_rd=$(mktemp -d)
PYTHONDONTWRITEBYTECODE=1 DAILYCHECK_DB_DIR="$tmp_rd" "$py_rd" -m pytest -q -p no:cacheprovider \
  --basetemp "$tmp_rd/pytest" \
  --deselect tests/test_recipe_cost_route.py::test_create_item_stores_selling_price \
  tests/test_{rd_center_remediation*,recipe*,publish_recipe*,publish_item_route,arch_map,route_permission_matrix,csrf,dryrun_middleware}.py
status_rd=$?
rm -r -- "$tmp_rd"
printf 'pytest exit=%s\n' "$status_rd"
```

- 定向 pytest 退出 0，192 通过，1 个已知失败排除。两条既有 UTC 弃用警告来自登录和限流代码。
- `python -m scripts.rd_center_carl_replay` 退出 0。复跑后确认工作树没有残留 master 或门店 SQLite 文件。
- `ruff check --no-cache` 对本轮 13 个 Python 文件退出 0。`python scripts/arch_map.py --check` 和 `git diff --check` 均退出 0。
- 在独立临时库用内存变异分别移除批准门槛、把缺价解释为 0，两次均在对应的回放断言失败。候选源码未被变异。
