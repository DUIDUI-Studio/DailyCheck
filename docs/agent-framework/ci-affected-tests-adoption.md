# Issue #65：受影响 CI 选测 — 生产 pin 采用入口

本文件说明 **已安装原生策略** 如何在不降低门禁的前提下切换到新的选测证据形状。
不安装第二套 CI，不关闭 `test` / `agent-framework-reports` 保护，不伪造 `full_suite`。

## 当前已采用 pin（合并前主线基线）

| 钉 | 含义 | 合并前 main（`26ae90f…`）值 |
| --- | --- | --- |
| Workflow blob | `H:.github/workflows/ci.yml` 的 Git blob | 以采用前 main 树为准 |
| Producer manifest blob | `CI_PRODUCER_MANIFEST_BLOB` / `ProducerPolicy.producer_manifest_blob_sha` | 合并前 main 以当时 workflow 字面为准；W2-261201-E14F5439 治理候选拟将字面钉到 `eb7c84a46ae8c0614c893d4251318541979cefe7`（含 process/deploy/mjs 映射），**未批准前生产仍用旧钉** |

采用后，两项均取自新 main 提交树；以该提交的
`git rev-parse <H>:.github/workflows/ci.yml` 与 workflow 内字面
`CI_PRODUCER_MANIFEST_BLOB` 为准。

## 实际采用入口

| 项 | 路径 / 动作 |
| --- | --- |
| 策略文件 | `/etc/dailycheck-native/policy.json`（`InstalledPolicy`，root 0600） |
| 字段 | `producer.workflow_blob_sha`、`producer.producer_manifest_blob_sha`（及既有 `workflow_id` / `actions_app_id`） |
| 代码读者 | `scripts/prod_agent/github_readiness.py` → `_validate_native_runs`；加载侧 `scripts/prod_agent/native_ports.py` `InstalledPolicy` |
| 说明 | [`deploy/native/README.md`](../../deploy/native/README.md) |

## 批准动作（Peter）

1. 流程维护分支 `ci/issue-65-peter-maintenance` 推送精确 H 后触发 GitHub `CI`；
   手动 `workflow_dispatch` 可验证同一实现。以当前 `main`
   为 B，运行中的两个 job 都核对 H/B、分支上实际取到的提交及维护范围。确认 `test`
   执行了实际选中的测试，`agent-framework-reports` 读回同一运行的测试证据并核对变更范围。
2. 从采用后的 main 提交 `H` 读取：
   - `workflow_blob_sha=$(git rev-parse H:.github/workflows/ci.yml)`
   - `producer_manifest_blob_sha=` workflow 中字面 `CI_PRODUCER_MANIFEST_BLOB`
3. 在实际启用 InstalledPolicy 的环境更新它的两字段，保留现有 identity、App 和
   workflow_id。Relay 环境按实际已安装的准入读取端核对同提交的 GitHub 两项检查；
   采用之前先确定当前入口类型和文件，避免在没有启用 native 策略的主机创建空策略。
4. 采用后核对可信 workflow 及 producer manifest，并在现有业务或纯文档候选读取真实选测结果。

## 迁移次序（不降低门禁）

1. Peter 根据 Owner 授权和当前 `main` 保护规则采用精确维护提交。GitHub 主线要求
   PR 时，用 GitHub PR 的同一正式运行核对两项必需检查后通过原保护入口合并。
   正式 PR 源分支的当前提交必须是单父提交，基线必须是当前 `main`。
   更新基线时以当前 `main` 重新整理候选。若候选已经是合并提交，原生 H 产证会在测试前拒绝。
   合入后核对树对象、两项 required checks 和候选验证证据。
2. **在刷新 InstalledPolicy 之前**：发布读者仍钉旧 pin → 拒收新证据。这是预期
   窗口，不是缺口；期间不要用旁路或关闭保护放行。
3. **Peter 刷新两钉**（上节批准动作）。
4. **用真实 GitHub 运行的所选/所跑范围做验收**（`selection.json` / attestation
   `suite_mode` / pytest 路径计数），再进入后续发布。
5. 蓝绿 `verify.sh` 继续复用同一 H 的 GitHub 检查，VPS 按应用影响执行现场验证。

## 回滚

恢复 `policy.json` 中旧 `workflow_blob_sha` + `producer_manifest_blob_sha` 只接受旧
证据形状；代码回滚须另按蓝绿协议，不在本文展开。

## 业务权限覆盖门禁

现有必需检查 `agent-framework-reports` 使用固定生产者读取每个拉取请求的基线和候选提交。门禁会比较 Web 路由登记及新增装饰器、MCP 注册台账、有效的工具权限配置和管理台许可点。并组时逐成员核对变更，并复用同组原生 pytest 证据。

新入口使用 PR 正文的 `permission-coverage:v1` JSON 段逐项声明。正文中的三个字段分别给出动作身份、Web 路由和 MCP 工具。共同提供的动作使用 `web+mcp` 并关联实际两端的同一授权码。仅在一个渠道提供的业务动作要解释另一端缺席的业务原因。

````markdown
<!-- permission-coverage:v1 -->
```json
{
  "version": 1,
  "actions": [
    {
      "action": "store.bulk_approve",
      "channel": "web+mcp",
      "permission": "order.approve",
      "web_endpoint": "store.bulk_approve",
      "mcp_tool": "store_bulk_approve",
      "absent_channel_reason": null,
      "admin_configurable": true,
      "tests": {
        "positive": ["tests/test_store.py::test_warehouse_approve"],
        "negative": ["tests/test_store.py::test_user_without_approval"]
      },
      "sensitive_fields": {"required": false, "tests": [], "reason": "仅改变审批状态，回执仅返回请求编号与状态"},
      "warehouse_isolation": {"required": true, "tests": ["tests/test_store.py::test_other_warehouse_rejected"], "reason": null},
      "evidence": ["pytest tests/test_store.py 执行受理、角色拒绝和跨仓拒绝三个场景"]
    }
  ]
}
```
<!-- /permission-coverage -->
````

使用实际选中且通过的完整 pytest nodeid，包含参数化场景后缀。原生测试生产者只记录此次声明查询的节点。缺少正反测试、测试被跳过、跨仓或敏感边界声明与代码不符、配置不在对应渠道的动态管理台授权码中都会使门禁失败。自动发现的边界按新增实现、已知路由和权限代码判断，评审须检查静态分析难以追踪的辅助调用、字段投影及测试断言。

仅在一个渠道提供的动作需要独立评审。GitHub 审查须批准当前提交，并在审查正文独立一行写入门禁给出的 `Permission-Coverage-Review: <digest>`。摘要绑定本 PR 的具体例外声明。修改候选提交或例外声明后，使用新版本完成评审并重跑原检查。

平台授权管理及已登记的固定纠正入口使用平台权限。此类入口在显式的 `non_delegable_reason` 下登记，继续提供独立例外审查及正反测试。

原有 v1 行仍可使用。现有 MCP 工具可在同一动作行加
`field_conditions` 数组，每项填写 `field`、`operation`（`read` 或 `write`）、
`permission` 和 `tests`（各自的 `positive`、`negative` 完整 nodeid 数组）。
行上的 `permission` 仍填写工具入口码。当前可信映射覆盖品项成本、供店价在
lifecycle list/detail 的读取及 update 的写入和回执读取。条件须匹配
`FIELD_GRANTS`、managed actor grant、服务字段映射及有效工具入口码，字段码须在
动态许可字典中且不得出现在工具入口 grant 或 Web 路由 intent。字段行仍须提供敏感字段
和仓库作用域测试。评审核对每项相关的许可和拒绝断言，例如读取投影与脱敏、写入成功
与缺权限时拒绝且无状态变更。每个新增字段许可点须声明全部适用的工具、字段和读写组合，
包含 update 回执的读取组合。门禁核对实际 registry handler、工具调用路径和固定的字段执行代码。
并组时，扩展声明要求同一成员版本的整个测试树（含共享 fixture 和 helper）及运行输入，
核对范围沿用测试选择器的纯文档和流程元数据定义。

存量 MCP 控制使用 `admin_configurable: false`、`non_delegable_reason` 和
`existing_authority`。旧工具 grant 填
`{"kind":"legacy_tool_grant","policy_action":null}`；策略专属工具填
`{"kind":"policy_only","policy_action":"routing.pause"}` 一类的现行策略动作。
门禁核对基线已有注册、路径、模式、作用域、注册定义、冻结 grant 或原有 policy guard，
并检查许可点未进入可分配的渠道、内置角色包或 Web 路由。策略专属行还须提供仓库
作用域测试。每个新增旧权限码须声明所有冻结的工具关联。即使权限码已在基线中，
适用的注册、grant、作用域、处理器或共享授权逻辑发生变化时也须重新声明和独审。
维护方须更新可信映射后才能接受未识别的策略 guard 或字段绑定。
这些扩展行整体参与同一份 GitHub 独审摘要。独审须核对测试确实覆盖所声明的字段、
主体、作用域和拒绝原因，原生证据核对节点是否确切执行并通过。

本地可用 `python -m scripts.ci.permission_coverage --base <B> --head <H> --body-file <PR.md> --reports-dir <目录>` 检查。目录中的 `pytest-evidence.json` 可由现有 pytest 证据工具生成，运行相关测试时为各待验节点加 `--dc-passed-nodeid=<nodeid>`。本地收据用于工程验证。正式采用沿用本文件的生产钉入口，核对新版 workflow、producer manifest 和已安装读者。

GitHub 评审接口字段见 [Pull request reviews REST API](https://docs.github.com/zh/rest/pulls/reviews?apiVersion=2022-11-28)。
