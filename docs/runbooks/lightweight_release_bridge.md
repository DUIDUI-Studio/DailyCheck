# 固定发布桥的一次出站会话

固定发布桥由已登记的 Lucy 原负责人岗位启动。岗位通过已有出站 SSH 身份主动连接 VPS；独立管理通道及 Worker 签名见[固定发布授权接线](lightweight_release_source_orchestration.md)。批准复查、终态递送、证据读回和回执共用同一连接的版本化 stdio 帧。岗位进程在该次调用结束后退出。

## 岗位端安装与调用

1. 在 `<owner-home>/Library/Application Support/LucyV2/dailycheck-release-bridge/` 安装经审查的固定代码树为 `authority/`，安装 `deploy/scripts/lightweight_release_bridge-owner` 为 `bin/lightweight_release_bridge-owner`。启动器从运行账户的系统用户记录定位其主目录，使用固定的 `/opt/homebrew/bin/python3.12`。
2. 放置原负责人私有的 `owner.json`（0600）。字段为 `version=1, owner, workspace, permit_dir, binding_dir, result_dir, operator_ssh, report_actor_id`。`operator_ssh` 用已有的 `host, user, port, identity, known_hosts`。身份文件和主机钥文件路径由固定配置提供，通道请求无法指定。
3. 现有正式许可签发入口和原单 checkpoint 回执分别维护私有目录中的 `<attempt>.json`。许可使用原 v1 格式。绑定文件含 `attempt, ticket_id, owner, step_id, goal_version, checkpoint_id, wait_revision, fallback_at_utc`。岗位从绑定的原生工作目录启动，读取并核对正式答复制品、暂停、期限、岗位、版本和原结果等待。新尝试由 `lightweight_release_source-run` 发起并提供 Worker 签名。下面的原 `owner-run` 命令用于已登记结果的回执恢复，输入只含原尝试编号。

```sh
BRIDGE="<owner-home>/Library/Application Support/LucyV2/dailycheck-release-bridge/bin/lightweight_release_bridge-owner"
printf '{"request_id":"%s"}\n' "$ATTEMPT" | "$BRIDGE" owner-run
```

stdout 仅给出 `delivered`、`waiting` 或未确认状态。工单资料、凭据和证据正文留在受保护路径及通道内。等待状态保留原尝试，归因于执行器当前记录。一旦 Lucy 登记响应不明确，该尝试只允许读取原回执，接收桥保持未确认。

```sh
printf '{"request_id":"%s"}\n' "$ATTEMPT" | "$BRIDGE" owner-reconcile
```

本机对账输出 `recorded_result` 是否存在，不连接 VPS。若 Lucy 已存在与原意图和通知匹配的正式结果，但回执未到 VPS，重跑同一 `owner-run` 会进入 `ack-only`。它要求 VPS 已有同一已启动尝试和终态通知，仅通过原执行器结果接收器补回执。活跃尝试的后续接续使用同一授权引用及 H 的 `lightweight_release_source-run`，复用原尝试与请求。未知 POST 只对账原意图。

## VPS 现有 operator 通道接线

- 保留精确命令 `dailycheck-release-owner-session-v1` 到 issuer VPS 的 `owner-session-ingress` 映射及实时准入核验。沿用现有强制命令、主机钥及禁 PTY、agent 与转发的配置。该路由不接受附加参数。
- 将 `deploy/scripts/lightweight_release_bridge-vps-port` 安装为 `/etc/dailycheck-relay/lightweight_release_bridge-session`、`lightweight_release_bridge-approval` 和 `lightweight_release_bridge-result`，均为 root 所有的独立普通可执行文件。沿用 `/opt/dailycheck-relay/fixed-authority` 代码树。既有 `release_approval_checker` 和 `release_result_receiver` 指向后两者并固定 SHA-256。它们仅连接同一尝试在 VPS 上临时建立的 root 私有 Unix socket。VPS 无需岗位端 SSH 配置、Mac 入站访问或新增常驻身份。
- VPS 私有 `/etc/dailycheck-relay/lucy-bridge-transport.json` 含 `version=1, admission_dir, callback_dir, evidence_program_sha256`，启用本版执行时加 `require_worker_signature:true`。Worker 须应答 VPS 绑定当前会话及许可的随机挑战，管理端实时复查与岗位批准共同约束启动和写入。原执行器 `/etc/dailycheck-relay/dailycheck-release-fixed` 的摘要固定在此配置中。回读只执行它的 `evidence` 并传原尝试编号。发布阶段和回执持久化复用本机已有引擎锁、单尝试 `_drive` 及 `_delivery`，保留现有写入归属。独立启动器不调用会扫描其他尝试的 `drain`。
- 按[固定签发入口](lightweight-release-issuer.md)安装岗位和 VPS 配置。正式许可签发方从同一授权和原 checkpoint 回执，在 VPS 的 root 私有 `admission_dir/<attempt>.json` 提供 `version=1, permit_sha256, binding_sha256, checkpoint_id`。现有签发程序可以调用 `lightweight_release_bridge.admission_identity(permit, binding)` 生成该结构。摘要以仓库 `relay_protocol.canonical` 规范 JSON 计算，等待绑定摘要覆盖七个 `ResultWaitBinding` 字段。该对照文件由签发方维护。实际入口还从 VPS 独立签发源读回当前批准，核对撤销、暂停和投影。SSH 请求只能递交待核对的许可，不能写此准入目录。VPS 先对照摘要并向岗位挑战当前批准，才在既有许可目录排他落盘。已有同名许可必须字节语义一致。执行器自己的后续批准挑战继续复核正式准入和岗位实时状态。

证据回读为同一结果帧的子请求，VPS 各自复核已启动记录、relay、Web/MCP、GitHub PR/main 和公开回执。GitHub HTTPS GET 在 VPS 发出。岗位收到固定结构和评论摘要，按原有公开报告格式重建正文并比对摘要，再复验结果与第二次现场快照。GitHub/MCP 凭据、GitHub 响应正文和 relay 私有字段不经过 SSH。结果写入前立即复查 Lucy 暂停，原生命令负责校验原负责人、版本、checkpoint、run 和 H。

## 离线验证及现场待接

```sh
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3.12 -B -m pytest -q -p no:cacheprovider \
  tests/test_lightweight_release_bridge.py tests/test_lightweight_release_lucy.py \
  tests/test_lightweight_release_request.py
```

测试用匿名本机管道模拟 SSH 的双向字节流，执行当前 VPS 源码的批准查询、单尝试驱动、终态证据与结果回执接口。现场仍需现有 operator 路由注册精确命令、正式签发器产出上述受保护的摘要对照、双方安装并钉住实际程序路径，以及检查 VPS 的公共 GitHub 读口和回调时延。执行器的固定 CLI 提供 `run`、`drain`、`evidence`。出站会话在执行器原锁下调用 `_drive` 与 `_delivery`，以保持准入及终态的事务边界。
