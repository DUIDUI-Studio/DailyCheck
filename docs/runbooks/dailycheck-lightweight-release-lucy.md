# DailyCheck 固定发布的 Lucy 批准与结果接收

本说明覆盖固定发布的 Lucy 原单接收。批准检查与结果接收在原单当前负责人已登记的 Lucy 岗位环境运行。该环境提供本机身份，岗位主动以一次出站的固定 Worker SSH 会话接续执行器。

## 接线

实际启动器、保护文件、固定出站 SSH 路由和调用方法见 [Lucy 原单自动发布](lightweight_release_source_orchestration.md)。岗位启动器固定以下来源，异常以非零退出，命令行只输出结算状态。

| 接口 | 受保护来源与要求 |
| --- | --- |
| `work_v2` | `WorkV2()` 固定使用 `<owner-home>/Library/Application Support/LucyV2/bin/work-v2 --state <owner-home>/Library/Application Support/LucyV2/state`。继承启动器已登记岗位身份，命令行无身份覆盖参数。 |
| `permit_reader(attempt)` | 用 `lightweight_release_request.read_permit` 读取正式批准入口维护的私有目录。签发方确认并绑定原单、用户答复制品 A-、PR/H/B/tree/source、代数与尝试、实际在服基线、CI run/attempt、批准的 PR 正文、触发者及期限。撤回或变更后，实时批准关闭，冻结许可仍可用于同尝试对账。 |
| `binding_reader(attempt)` | 用正式 checkpoint 回执固定 `ResultWaitBinding(ticket_id, owner, step_id, goal_version, checkpoint_id, wait_revision, fallback_at_utc)`。原单先登记 `dailycheck-release:<attempt>` 和完整 H 的等待。回执由岗位环境保护，调用方无权替换。 |
| `instruction_proof_reader(attempt)` | 原岗位保护目录读口。已有人工原指令证明时返回 `OriginalInstructionProof`，缺失时返回 `None`。当前撤回由原单实时检查处理。走正式答复链的许可不调用此读口。 |
| `start_reader(attempt)` | 从认证后的执行器读取已持久化的同一启动意图，提供 `permit_sha256, request_run, start_intent_at`。时间为 UTC epoch 秒。新尝试还同时提交原启动瞬间经随机数和许可摘要绑定的批准回执 `approval_verdict`。未启动、未确认及仅领取时拒绝出具此证明。 |
| `relay_reader(attempt)`、`report_reader(attempt)` | 分别刷新已安装的非夹具 relay `status` 和 `report_status`，绑定同一尝试。终态需有 receipt 和 `finished_at`；候选预检拒绝需有空 `journal` 与 `failed_stage=candidate`。 |
| `runtime_reader()` | 独立读取当前 Web 和 MCP 的实际路由、健康和运行身份。返回 `web_sha, mcp_sha, healthy, identity`；两路 SHA 分别由现场证明。 |
| `github`、`report_actor_id` | 固定只读仓库客户端及正式回执发布身份。桥复验仓库、main、精确 PR 及与 relay 关联的评论。 |
| `result_directory` | 岗位私有目录暂存四字段结果，并保存私有的每尝试登记日志。新登记前即时复查暂停及版本。原生 CLI 校验原负责人、版本、checkpoint、run 与 H。 |

批准线协议与执行器 `current_approval` 一致。输入为 `version, nonce, attempt, ticket, approval, permit_sha256`。输出回显输入并追加 `active, paused, checked_at`。`checked_at` 是 UTC epoch 秒，执行器校验十秒请求窗口、随机数及精确许可。许可有效期为 `issued_at <= now < expires_at`。终态结算使用同一会话中的 `terminal-closeout` 挑战，检查原结果等待和暂停。此回包只供已确认的成功或回退结果使用。首次回退报告还须由 VPS 证明评论尚未发送、原 B 健康承流且 PR 未合并。

结果通知为 `_publish_terminal` 输出的 `outcome, phase, target, receipt, publication, actual_main, result`。桥复验现场证据并重新生成四字段 `run_id, candidate, outcome, evidence`。成功要求实际 Web、MCP、GitHub main、PR 合并提交与发布观察一致并核对关联评论。回退要求恢复实际在服基线，并核对原 main、未合并 PR 及关联失败回执。预检拒绝要求 relay 证明未进入切流流程。批准撤销或超过期限后，已核验的成功和回退可继续登记原结果。原启动意图须在许可期内成立，原结果等待须仍有效且未暂停，并须读回真实关联评论。首次登记须有随启动提交的有效批准回执。旧记录若没有此字段，则按原启动时间独立复核原批准来源。评论或终态未确认时维持原等待。

结果通过 `result record <ticket> --file <private-json>` 写入，响应须包含原单、checkpoint、run、H、结果、证据和 `duplicate/made_due`。桥从正式记录独立读回；相同回件返回 `duplicate=true, made_due=false`。写入响应丢失时只对账。`read_recorded_result(attempt)` 通过 Lucy CLI 查询原 checkpoint 和原结果事件，含糊响应不会发出成功放行回执。待办恢复并生成新 checkpoint 后，仍可沿原事件读回。已经变化的现场状态会阻止重新接收旧执行器通知，原记录可以单独读回。

## Lucy 结构化字段

- `ticket show <ticket> --events --checkpoints` 提供 `ticket`、按序 `events`、`checkpoints`。需要原单号、负责人、状态、drive、当前 step、revision、`goal_version`，以及定时等待的 `drive_at_utc`。正式事件需要 `event_seq, ticket_id, actor, command, at_utc, payload_json`。
- `resume <ticket>` 提供原单号、负责人、step、drive 和 revision。未暂停时可以省略 `dispatch_paused`，存在时须为布尔值。接收中的原等待需要 `result_wait` 的 run、H、等待版本、fallback、outcome、evidence 和落账时间。最新 checkpoint 必须与绑定相符。
- 批准证明使用原单上 `command=ticket record-reply` 的正式事件，许可 `approval` 对应 `payload_json.answer_artifact` 的 A- 编号。事件的 `escalation_id` 是 E-，用于关联此前同一等待 checkpoint。验证 Lucy 记录的 `decision_ref` 和回复时间。测试、审批等等待类型不决定授权。原批准的精确生产范围按操作说明从正式答复或已经核实的原指令读取。用户答复事件须早于原结果等待 checkpoint。后者的 `checkpoint_id` 与 `result_wait` 同级。
- `artifact show <A-id>` 提供原单、制品 ID、`kind=answer`、SHA-256 和固定 blob 路径。桥对同一不可写文件复核 SHA-256。制品文本只用于原正式许可入口的范围判定。
- `result record` 提供六个结果标识和两个布尔状态。首次落账后，`ticket show` 应存在同一 `result record` 事件；如原 checkpoint 仍是最新，`resume` 的记录也要一致。任一必要字段缺失或不一致则关闭该操作。

## 可选的人工原指令证明

管理员代建单的原流程维护可沿用原人工授权。原岗位核对有权主体的原始指令及其范围。授权早于候选时，沿用原来源核实主体，在正式台账里绑定精确 H/B/tree 和唯一的工程接收制品。`human create` 只定位原单及原负责人，`progress` 只定位原负责人登记的来源制品。标题、建单正文和进度措辞都不参与批准判定。

`instruction_proof_reader` 从原岗位的私有记录返回 `OriginalInstructionProof`。证明由已核实的正式事件及其原制品投影，保留在 Mac。运行时按同一原授权及当前等待复验。

| 证明字段 | 原授权绑定条件 |
| --- | --- |
| `version=1, status=approved, action=dailycheck-release` | 正式来源记录精确发布动作获批。每次读回提供当前状态并反映撤销。 |
| `source_ref, source_sha256, verified_by, verified_at` | 记录有权主体的原始指令定位符和原始内容摘要，以及原负责人和核验时间。定位符采用 `namespace:identifier`，不得用转述或进度文字充当原指令。原岗位须确认下述进度制品确实记录了对该原始来源的核实。 |
| `artifact_id, artifact_sha256` | `artifact_id` 必须等于许可的 `approval`。`artifact show` 的原单、A-、`kind=checkpoint`、`producer=原负责人`、SHA-256 和固定 blob 路径均须相符。桥复核不可写 blob 的实际摘要。 |
| `first_event_sha256, progress_event_sha256` | 对 `ticket show --decisions --events --checkpoints` 的原单首个 `actor=human, command=human create` 事件，以及同单同负责人登记该 A- 的 `progress` 事件，分别调用 `instruction_event_digest(event)`。`payload_json.progress_artifact`、step、ticket、revision 须对应，进度事件及正式绑定均须发生在原结果等待登记前。对于后补绑定，顺序是原来源、工程接收进度、正式绑定、结果等待。 |
| `goal_sha256, decisions_sha256` | 调用 `instruction_goal_digest(ticket, criteria)` 固定目标版本、目标内容和验收项定义。用 `relay_protocol.digest(decisions)` 固定核实当时完整的按序决定列表。绑定前的多条经核实决定可并存，绑定之后的权限变更、未核实决定和改派关闭新动作。 |
| `binding_sha256, permit_sha256` | 对 `asdict(ResultWaitBinding)` 和完整 v1 许可分别调用 `relay_protocol.digest`。完整许可绑定准确 PR/H/B/tree/source、在服基线、CI 运行及尝试、批准的 PR 正文、触发者、尝试和期限。 |
| `valid_from, expires_at` | UTC epoch 秒，须等于许可的 `issued_at` 和 `expires_at`。后补绑定使用既有授权回查和接收之后的绑定时间作为许可起点，批准复查须在有效期内。有效期内的持久起动声明保留作原尝试证据。撤销后的结果按上方终态与原等待条件处理。 |

桥在复核制品后重读原单决定、事件和授权状态。缺失任一链条、无法证明原负责人、原单改派、目标或决定变化、暂停、撤销和超期启动均拒绝。已经写入的回执仍沿原单作只读对账。

## 离线联测

在同一检出运行下面的命令。批准兼容性用例使用合成 CLI、制品和签发证明。执行器契约联测默认使用当前代码。

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3.12 -B -m pytest -q -p no:cacheprovider \
  tests/test_lightweight_release_lucy.py tests/test_lightweight_release_bridge.py \
  tests/test_lightweight_release_request.py
```

当前树交付固定岗位启动器、两端读回适配和合成联测。现场安装及真实端到端验收另行留证。
