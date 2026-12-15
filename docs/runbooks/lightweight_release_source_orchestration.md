# Lucy 原单自动发布

普通发布从 Lucy 原单已生效的生产授权和原结果等待开始。Mac 上的固定岗位工具与原岗位进程采用同一系统账户和信任边界。VPS 沿用已登记 Worker 的 SSH 身份、钉住的主机钥和零参 ForceCommand。管理入口由原角色保管，Worker 的命令范围限于本手册。安装和接管权仍由既有角色管理。

## 核对原授权

发布入口读取原单授权引用 `<W2-ticket>:<原授权 event_seq>` 和完整候选 H。固定 `work-v2 --state` 读回正式事件、制品、岗位、目标、决定、暂停和结果等待。已有精确授权可沿用正式答复制品 `dailycheck-production-release <完整 H>`，也可沿用原始来源记录中经核实的精确生产范围。草稿、测试、咨询和普通进度无法形成授权。

### 已有授权早于候选

原流程维护和切换授权可能早于 H。用现有 Lucy 接口完成一次绑定，沿用原来源核实主体和管理权限。

1. 在原岗位以现有 `work-v2 progress <ticket> --lease-id <租约> --file <接收回执>` 保存工程接收证据。回执应写明准确 H/B/tree、独立接收结论及证据。记录该条正式 `progress` 的事件序号和 `progress_artifact`，再用 `artifact show` 核对原单、原岗位、`kind=checkpoint` 和 SHA-256。后续普通进度可以继续存在。
2. 原来源核实主体使用 `ticket show <ticket> --decisions --events --checkpoints` 核对原 `human create`、`human resolve(existing_authorization_source)`、已接收制品及当前目标。逐条核实原授权之后的正式决定和涉及权限的事件，确认既有授权仍有效，确实涵盖本次精确候选及拟执行动作。工程回执、精简决定或草稿评审各自保留原语义。遇到撤销、限制范围或待补决定时，按原权限处理。
3. 由同一核实主体以原有有权身份，把下方 JSON 作为现有 `work-v2 human resolve <E-id> --note <JSON>` 的处理备注，沿用原单的 `ledger-system` 事项。原事件与其原文保留，用一次绑定记录核实结论。摘要采用发布器里的 `instruction_event_digest(original_event)` 和 `release_review_digest(events_after_original, decisions)`。后者传入上述读取中原授权之后的全部事件和 `decisions` 原数组。函数只纳入会改变权限的事件。保存前如有新决定或权限事件，须先核清再计算摘要。整个过程复用既有授权，无需重复请批。
4. 读回该绑定事件及其指向的 A-。原岗位再为同一 H 创建原结果等待，`work-v2 checkpoint <ticket> --lease-id <租约> --file <交接快照> --then result dailycheck-release:<attempt> <H> <UTC 截止>`。固定入口仍接收原授权事件序号。绑定、暂停、撤销、改派、目标与等待变化均由正式记录复查。绑定后出现新的正式决定或权限事件时停止新动作，避免把含义未核实的回复当成继续授权。需要显式撤销来源时，沿用正式处置并在 `human resolve` 的备注登记 `{"kind":"dailycheck_release_revocation","source_event_seq":<原授权序号>}`。绑定不能恢复这条已撤销的来源。

```json
{
  "version": 1,
  "kind": "dailycheck_release_binding",
  "verified_by": "JARVIS",
  "ticket_id": "<W2-ticket>",
  "goal_version": 1,
  "action": "dailycheck-production-release",
  "source_event_seq": 101,
  "source_event_sha256": "<原来源事件摘要>",
  "reviewed_history_sha256": "<已核对的事件与决定摘要>",
  "head": "<完整 H>",
  "base": "<完整 B>",
  "tree": "<完整 tree>",
  "acceptance_event_seq": 120,
  "acceptance_artifact": "<A-id>",
  "acceptance_sha256": "<工程接收制品摘要>"
}
```

可加 `expires_at`（UTC epoch 秒）记录原授权的更早截止，实际许可仍受原结果等待截止约束。原来源只允许一条绑定记录，输入 H 或 GitHub B/tree 与记录不符时拒绝。发布器验证所选正式进度与不可变制品的身份和摘要。工程结论的原文范围由既有核实主体核对。

## 私有安装输入

| 位置 | 所需输入 |
| --- | --- |
| 原岗位 `owner-source.json` | `version=1, owner, workspace, records`，指向原岗位已保护的记录目录。 |
| 原岗位 `owner.json` | `version=1, owner, workspace, permit_dir, binding_dir, result_dir, operator_ssh, report_actor_id`。`operator_ssh` 是历史配置字段名，引用现有 **Worker** 入口的 `host, user, port, identity, known_hosts`。使用已有身份材料的绝对路径和现有主机钥。 |
| 原岗位 `issuer.json` | `version=1, owner, workspace, permit_dir, binding_dir, journal_dir, workflow_id, workflow_blob, actor_id`。与 `owner.json` 共用原岗位和同一许可与等待目录。`issuer-github.json` 的 `gh` 指向原有固定 GitHub 身份配置。 |
| 原岗位 `source-run.json` | `version=1, plans, poll_seconds`。计划、请求意图和结果日志使用既有权限下各自私有目录。 |
| VPS | 从原触发身份独立核对 v13 profile 的 `release_actor_id`，与 `issuer.json.actor_id` 对照。分别核实 `report_actor_id` 和既有报告权限。保护的 `lucy-bridge-transport.json` 含 `version=1, admission_dir, callback_dir, evidence_program_sha256`。以[Worker 接管手册](lightweight-release-worker-ingress.md)钉住固定入口；以[本地 GitHub App 手册](lightweight-release-forge.md)配置固定来源登记和短期角色 token。 |

上述 Mac 配置位于登记账户的 `Library/Application Support/LucyV2/dailycheck-release-bridge`，由该账户所有，配置文件权限为 0600。安装包固定 Python 入口及其依赖；脚本不接收自定义 SSH 命令、远程路径或凭据。VPS 暴露一个既有 ForceCommand 令牌 `dailycheck-release-owner-session-v1`，其中只读 `facts` 帧按精确 PR 返回保护目录登记的来源摘要、在服基线和下一代数。执行会话在持原引擎锁时校验新鲜 Lucy 批准，并冻结许可及等待摘要；阶段开始和写入前的新 nonce 仍经同一条会话重新读取原授权。来源、实服和原尝试锁在 VPS 上独立复核。

## 执行与恢复

从原岗位登记目录调用固定启动器。由现有岗位运行入口传入原授权引用和完整 H。有效请求可以在同一次有截止时间的调用内等待正式双 CI，收到通过结果后自动推进。

```sh
printf '{"approval_ref":"%s","head":"%s"}\n' "$LUCY_APPROVAL_REF" "$HEAD_SHA" | "$SOURCE_RUN"
```

工具按 H/B/tree 检查同一运行和有效尝试上的 `test`、`agent-framework-reports` 及实时 PR 保护。精确 CI run 仍活跃而必需 job 尚未齐时，在原截止内轮询并重查授权。歧义、失败、已完成运行缺 job、撤销和错版均阻止触发。VPS 核对许可、run 的 `actor.id` 和 `triggering_actor.id` 都与独立固定的 `release_actor_id` 一致。GitHub 的请求工作流只接收随机请求 ID，持久意图最多发送一次。VPS 随后按同一精确 run 独立复查，沿原锁、数据兼容、健康、观察、回退和回件门禁执行。GitHub 和 Lucy 响应不明时沿持久意图对账。成功和已核定的失败经同一连接回传，原单结果由 `work-v2 result record` 的原等待事务落账。

撤销或过期后，用同一原始输入重入已启动的计划。固定终态会话通过现有公共读口核对同一报告写入意图的精确评论、作者、PR/main，以及成功时的健康绿端 H 或回退时的健康蓝端原 B。保留 Mac 的原许可快照与 checkpoint 绑定供对账。原结果等待须仍匹配当前负责人、原版本和原 checkpoint，且未暂停。已证明回退、原结果等待仍有效且未暂停时，可以沿用既有报告权限发送一次尚未发送的失败报告。成功报告的首次发送仍须当前有效发布批准。已进入发送边界的评论仅做无凭据对账，未知时保留围栏。已关联评论及原单回执确认后释放下一次固定发布。已经落账的回件只读确认。

```sh
printf '{"approval_ref":"%s","head":"%s"}\n' "$LUCY_APPROVAL_REF" "$HEAD_SHA" | "$SOURCE_RUN" readback
```

`readback` 使用已有本地计划、原尝试和固定 VPS 终态证据。它可在过期、暂停或撤销后对账同一 run；未见原起动、未关联报告、GitHub 写意图不明或运行身份漂移时返回 `run_unconfirmed`。该命令走只读终态路由。新发布、重新发送未知 POST 和新增原单结果都不属于这个命令。

接管后的现场验收须读回现有 Worker 的身份与 ForceCommand 映射、原岗位可见的有效 Lucy 授权范围、固定 GitHub 身份、来源及 v13 profile，再验证触发和原单回件。同一节点的测试证据、真实部署证据和回件证据分别留存。
