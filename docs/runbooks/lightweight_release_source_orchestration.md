# Lucy 原单自动发布

普通发布从 Lucy 原单已生效的生产授权和原结果等待开始。Mac 上的固定岗位工具与原岗位进程采用同一系统账户和信任边界。VPS 沿用已登记 Worker 的 SSH 身份、钉住的主机钥和零参 ForceCommand。管理入口由原角色保管，Worker 的命令范围限于本手册。安装和接管权仍由既有角色管理。

## 核对原授权

输入只传原单授权引用 `<W2-ticket>:<event_seq>` 和完整候选 H。工具直接向固定绝对路径的 `work-v2 --state` 读回原正式事件、制品、岗位、目标、决定、暂停和等待。两种已有来源可用：

- 已有用户正式答复由 `ticket record-reply` 关联到原答复制品。制品的完整答复 `dailycheck-production-release <完整 H>` 给出可机验的明确生产范围。咨询、试跑或不含明确范围的答复不能用于自动发布。
- 已经核实的原始指令沿用 `human resolve(existing_authorization_source)`、原岗位进度制品及原结果等待。正式来源核实记录可直接投影既有授权为 `"dailycheck_release":{"action":"dailycheck-production-release","head":"<完整 H>"}`。投影须来自同一已授权的原文核实动作，并保留原文定位和摘要。只有原文已涵盖这个 H 时才可登记投影。原文为上述指令时直接使用。结构化投影可含原授权的 UTC epoch 秒 `expires_at`，实际期限取它与原等待截止中的较早值。该投影来自原有正式来源核实，无需单独签发或另行确认生产权限。

原单结果等待的 `run_id` 为 `dailycheck-release:<attempt>`，`candidate` 须为同一个 H。候选、当前负责人、步骤、目标版本、等待修订和截止时间绑定本次尝试。原授权之后出现的新决定、后续正式答复或处置会使该引用失效。暂停或原等待关闭时禁止新动作。

## 私有安装输入

| 位置 | 所需输入 |
| --- | --- |
| 原岗位 `owner-source.json` | `version=1, owner, workspace, records`，指向原岗位已保护的记录目录。 |
| 原岗位 `owner.json` | `version=1, owner, workspace, permit_dir, binding_dir, result_dir, operator_ssh, report_actor_id`。`operator_ssh` 是历史配置字段名，引用现有 **Worker** 入口的 `host, user, port, identity, known_hosts`。使用已有身份材料的绝对路径和现有主机钥。 |
| 原岗位 `issuer.json` | `version=1, owner, workspace, permit_dir, binding_dir, journal_dir, workflow_id, workflow_blob, actor_id`。与 `owner.json` 共用原岗位和同一许可与等待目录。`issuer-github.json` 的 `gh` 指向原有固定 GitHub 身份配置。 |
| 原岗位 `source-run.json` | `version=1, plans, poll_seconds`。计划、请求意图和结果日志使用既有权限下各自私有目录。 |
| VPS | 保护的 `lucy-bridge-transport.json` 含 `version=1, admission_dir, callback_dir, evidence_program_sha256`。以[Worker 接管手册](lightweight-release-worker-ingress.md)钉住固定入口；以[本地 GitHub App 手册](lightweight-release-forge.md)配置固定来源登记和短期角色 token。 |

上述 Mac 配置位于登记账户的 `Library/Application Support/LucyV2/dailycheck-release-bridge`，由该账户所有，配置文件权限为 0600。安装包固定 Python 入口及其依赖；脚本不接收自定义 SSH 命令、远程路径或凭据。VPS 暴露一个既有 ForceCommand 令牌 `dailycheck-release-owner-session-v1`，其中只读 `facts` 帧按精确 PR 返回保护目录登记的来源摘要、在服基线和下一代数。执行会话在持原引擎锁时校验新鲜 Lucy 批准，并冻结许可及等待摘要；阶段开始和写入前的新 nonce 仍经同一条会话重新读取原授权。来源、实服和原尝试锁在 VPS 上独立复核。

## 执行与恢复

从原岗位登记目录调用固定启动器。由现有岗位运行入口传入原授权引用和完整 H。有效请求可以在同一次有截止时间的调用内等待正式双 CI，收到通过结果后自动推进。

```sh
printf '{"approval_ref":"%s","head":"%s"}\n' "$LUCY_APPROVAL_REF" "$HEAD_SHA" | "$SOURCE_RUN"
```

工具按 H/B/tree 检查同一运行和有效尝试上的 `test`、`agent-framework-reports` 及实时 PR 保护。GitHub 的请求工作流只接收随机请求 ID，持久意图最多发送一次。VPS 随后按同一精确 run 独立复查，沿原锁、数据兼容、健康、观察、回退和回件门禁执行。GitHub 和 Lucy 响应不明时沿持久意图对账。成功和已核定的失败经同一连接回传，原单结果由 `work-v2 result record` 的原等待事务落账。

```sh
printf '{"approval_ref":"%s","head":"%s"}\n' "$LUCY_APPROVAL_REF" "$HEAD_SHA" | "$SOURCE_RUN" readback
```

`readback` 使用已有本地计划、原尝试和固定 VPS 终态证据。它可在过期、暂停或撤销后对账同一 run；未见原起动、未关联报告、GitHub 写意图不明或运行身份漂移时返回 `run_unconfirmed`。该命令走只读终态路由。新发布、重新发送未知 POST 和新增原单结果都不属于这个命令。

接管后的现场验收须读回现有 Worker 的身份与 ForceCommand 映射、原岗位可见的有效 Lucy 授权范围、固定 GitHub 身份、来源及 v13 profile，再验证触发和原单回件。同一节点的测试证据、真实部署证据和回件证据分别留存。
