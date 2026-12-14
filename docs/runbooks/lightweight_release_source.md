# DailyCheck 固定许可来源接线

普通发布采用 [固定授权生产与一次性岗位入口](lightweight_release_source_orchestration.md)。以下字段用于核对生成物及已采用旧记录的兼容读取。

来源读口为现有 issuer 提供原岗位的 `approval`、VPS 的 `admission` 和两端的 `instruction-proof`。程序只读已经核实的正式授权和结果等待。发布负责人、人工审批方、VPS 管理员和原 operator SSH 身份沿用现有授权。所有示例路径和字段属于受保护的现场配置。

## 原岗位接入既有正式授权

1. 在原岗位的受审代码树安装 `deploy/scripts/lightweight_release_source-owner`，使用其已安装绝对路径及实际 SHA-256 设置原 `issuer.json` 的 `source`。启动器继承现有岗位工作目录和原生会话身份。
2. 在 `~/Library/Application Support/LucyV2/dailycheck-release-bridge/owner-source.json` 保存 0600 配置 `{version:1,owner,workspace,records}`。`records` 是现有签发入口或已授权核实人员提供已审定记录的私有目录。原岗位 OS 账户拥有目录和记录。使用规范绝对路径，记录为 0600 普通文件。
3. 沿用原人工核实的确切批准，不发起第二次审批。既有签发方把已核实的批准、当前正式原等待及适用证明，投递为 `records/<attempt>.json`。这是 issuer 生成 permit 之前的来源记录，共有 `version=1, approval, binding, proof` 四个字段。请沿用现场已授权的投递方式，并使用同目录的原子替换发布已复核的新快照。
   - `approval` 采用既有 issuer 的当前批准结构。它包含完整 v1 许可字段及 `repository_id=1448986421, scope=dailycheck-production-release, status=approved, paused=false, owner, step_id, goal_version`。正式答复加 `decision_ref, answer_sha256`，并设 `proof=null`。人工原指令加 `approval_kind=original_instruction`，并提供原指令核实后已有的完整 `OriginalInstructionProof`。原始指令原文、答复正文和凭据留在原有现场。
   - `binding` 为 `ResultWaitBinding` 的七个字段。用原负责人的绝对路径 `work-v2 --state` 读正式 `ticket show --events --checkpoints` 和 `resume`，固定该次等待的 `ticket_id, owner, step_id, goal_version, checkpoint_id, wait_revision, fallback_at_utc`。制品通过正式 `artifact show` 核对。记录暂停、改派、版次变化、已结算或兜底时间已到时，不返回新的批准。
4. 原 issuer 使用该读口完成 `issue`。它会重新核对正式绑定、GitHub 候选与 VPS 准入。原桥的固定 `lightweight_release_bridge-owner owner-run` 通过挂接的 `instruction_proof_reader` 使用同一已核实来源；正式答复链仍按原方式运行。原指令证明在仍获认可时可以供有效期内的已启动尝试结算。新签发的 `approval` 和 VPS 新准入仍要求有效期以内。岗位桥通过固定且钉住的 `instruction-proof` 端口复核此证明。已落账结果可通过原通知及正式结果事件对账。

岗位程序没有从建单、进度文字、既有 permit 文件或 GitHub 信号推断授权的路径。审批来源交接缺失时，现场继续保持关闭，等原有签发方提供已核实的记录。

## VPS 独立管理员快照

1. 在受审 VPS 代码树安装 `deploy/scripts/lightweight_release_source-vps`。以其实际绝对路径与 SHA-256 设置现有 `/etc/dailycheck-relay/lightweight-release-issuer.json` 中的 `source`。配套 `/etc/dailycheck-relay/lightweight-release-source.json` 为 root 0600 文件，包含 `{version:1, administrator, records}`。管理员名称须是现场已有 Unix 账户。程序按该账户的实际 UID 核验目录和每个 0600 文件，JSON 内的管理员标签同时须一致。VPS 读口以既有 relay root 身份运行。
2. 管理员独立从既有正式批准和已核对的正式等待读回取得证据，在私有目录投递 `<attempt>.json`。该目录独立于执行器 permit、issuer admission 投影及 owner session 输入。管理员使用原有权限和已批准的交接渠道，可在自己的保护目录准备 0600 快照后同目录原子更名。owner session 只提交原来的摘要和候选，无创建、更新或选择管理员快照的入口。
3. 管理员快照在岗位四字段之外增加 `administrator, observed_at, valid_until, wait`。两项时间为 UTC epoch 秒，`observed_at` 为实际核验时间，`valid_until` 为该次核验仍可用于准入的截止时间，不得超过原许可或原等待兜底时间。`wait` 对正式读回作如下固定投影。

| 字段 | 来自已核对的正式读回 |
| --- | --- |
| `ticket_id, assignee, step_id, goal_version, revision, checkpoint_id` | 对应原单、现任负责人、当前步骤、目标版本、等待版本和最新检查点，与绑定逐项相等。 |
| `state, drive, dispatch_paused` | 分别为 `in_progress`、`at`、`false`。原生 resume 省略暂停字段时据实际未暂停状态投影为 `false`。 |
| `result_wait` | 原生七字段。run 固定为 `dailycheck-release:<attempt>`，candidate 为完整 H。等待版本和 fallback 与原绑定一致，`outcome, evidence, recorded_at_utc` 为空。 |

4. 现有 VPS issuer 通过 `vps-project` 生成 admission 投影。保留已有单次出站会话，将精确的 `dailycheck-release-owner-session-v1` 路由到 **issuer VPS 的 `owner-session-ingress`**。该入口把 `verify_bridge_admission` 注入原结果桥，在打开会话及临启动等批准挑战时重读独立来源、核对现有投影。旧的静态 admission 文件不能独立开放发布。现有 issuer 的 stage/verify 路由和 operator 身份照旧。
5. 暂停、撤销、改派、等待变化或到期时，由原有授权来源与 VPS 管理员分别撤下或更新本端记录，原签发入口同时撤下其旧许可。VPS 在有效快照缺失时关闭，没有实时到 Mac 的访问或自动刷新依赖。合法的重新核验可更新观察时间与截止时间，精确批准和原等待绑定仍须相符。

## 离线联测

```sh
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3.12 -B -m pytest -q -p no:cacheprovider \
  tests/test_lightweight_release_source.py tests/test_lightweight_release_lucy.py \
  tests/test_lightweight_release_bridge.py tests/test_lightweight_release_request.py
```

合成用例复用 issuer 的实际 `InstalledPort`、批准验证、正式等待与 `verify_bridge_admission` 接口。现场仍需确认原有签发方和管理员的真实投递路径、配置及程序摘要、正式撤销在两端可见，以及现有 issuer ingress 的映射。测试和安装材料均不携带现场凭据。
