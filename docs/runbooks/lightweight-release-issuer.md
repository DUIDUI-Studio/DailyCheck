# DailyCheck 固定签发入口

已登记的发布负责人在原岗位工作目录运行固定签发命令。安装配置复用，每次从 stdin 传一个 32 位小写十六进制 `request_id`。同一个 ID 贯穿批准、候选、Lucy 结果等待、VPS admission 和 GitHub 请求。每次发布使用既有批准源分配的 ID。GitHub 只收到 `ref=main` 和 `inputs.request_id`。

## 命令与边界

仓库中的 `deploy/scripts/lightweight-release-issuer-owner` 与 `deploy/scripts/lightweight-release-issuer-vps` 由安装账户以 Python 隔离模式加载 `scripts.prod_agent.lightweight_release_issuer`。下面的 `$ISSUER` 代表已安装的岗位固定启动器。岗位签发、对账与准入投影命令使用同一份 JSON 格式，路径、岗位身份和授权材料均由安装配置和受保护读口决定。

| 位置和模式 | 行为 |
| --- | --- |
| 原岗位 `issue` | 读取已审核的当前批准。通过既有 `work-v2` 核对原工单、职责、目标版本、暂停、正式答复及当前 `result_wait`。比对 GitHub 候选和 VPS 独立投影，在私有文件持久化切实的绑定和触发意图，最多尝试一次 POST。 |
| 原岗位 `reconcile` | 用私有触发意图及原 permit 对账精确工作流。有效期结束后仍可读回期限内创建的原运行。 |
| VPS `vps-project` | 从 VPS 独立受保护读口取得同一批准和正式等待绑定，写入并回读 admission。调用身份固定为 Linux root。 |
| 原岗位 `source-run`、`owner-run` / `owner-reconcile` | 新执行由 `source-run` 发起签名会话。原两命令保留已登记结果的回件与本机对账。原指令证明继续通过固定受保护读口。 |
| VPS `owner-session-ingress` | 产品现有 owner session 的独立强制入口，复用原结果桥会话并注入实时准入校验。 |
| VPS `vps-verify` | 再读独立批准源、等待绑定和已安装 admission，核对撤销、暂停、过期及投影内容。结果桥可将 `verify_bridge_admission(profile, attempt, expected)` 接到 `vps_session(admission=...)`。 |

```sh
printf '{"request_id":"%s"}\n' "$ATTEMPT" | "$ISSUER" issue
printf '{"request_id":"%s"}\n' "$ATTEMPT" | "$ISSUER" reconcile
```

`dispatch_accepted` 记录固定端收到 HTTP 204。 `dispatch_observed` 另带独立读回的 `run_id`，表示已校验唯一的请求运行身份，运行仍可能排队。发布准入由原执行器继续核对工作流成功、作业、步骤及最新批准。`dispatch_unknown` 或 `dispatch_conflict` 保留原尝试，后续仅对账。已写意图后，即使进程在 POST 前中断，也不会自动重发。`not_started` 表示本地没有该尝试的签发意图。先看到外部运行且本地没有意图时返回冲突。已有真实发布结果仍由原结果桥登记。

## 已有入口与待接线的程序

下表列出固定安装项及需要现场验收的现有能力。

| 入口 | 存在性与接线 |
| --- | --- |
| `<owner-home>/Library/Application Support/LucyV2/bin/work-v2` | 复用 `WorkV2()` 固定绝对路径、原岗位身份和既有状态路径。签发只调用 `ticket show <ticket> --events --checkpoints`、`resume <ticket>` 和 `artifact show <A-id>`。 |
| `deploy/scripts/lightweight_release_bridge-owner`、`deploy/scripts/lightweight_release_bridge-vps-port`、`deploy/scripts/dailycheck-release-fixed` | 集成树提供 `owner-run`、固定 owner session、实时 VPS admission 校验和固定发布驱动。 |
| `.github/workflows/dailycheck-release-request.yml` | 仓库已有固定工作流。需要接入既有获准 GitHub 身份，并读回当前工作流 ID、批准的 blob 与实际触发者 ID。 |
| `InstalledPort(source)`，岗位端 `approval` | 使用已钉住的岗位来源程序，读已审定许可和当前等待。见[固定许可来源](lightweight_release_source.md)。 |
| `InstalledPort(source)`，VPS 端 `admission` | 使用已钉住的 VPS 来源程序。管理员通过原受保护通道独立提供限时证据并同步撤销。 |
| `InstalledPort(vps)`，`stage` / `verify` | 岗位启动器已实现 `stage` / `verify`，映射到 VPS 启动器的 `ingress`。待安装与核验现有受保护 SSH 路由。 |
| `InstalledPort(github)`，`preflight` / `dispatch` / `list` / `read` | 岗位启动器已实现四种模式。运行时沿用该账户现有 gh 登录，通过现有只读客户端查询，且只在专属端口对固定工作流发一次 POST。现场 Actions dispatch 权限仍需确认。 |
| 签发器固定启动器与两个配置 | 仓库已交付两个固定启动器、专属端口和以下配置示例。现场未安装。 |

每个 `InstalledPort` 配置为 `{"path":"<absolute executable>","sha256":"<reviewed file SHA-256>"}`。单一 argv 为下表模式，stdin 和 stdout 为各一个 JSON 对象。非零退出、超时和不匹配一律关闭新动作。部署者固定从原生身份读取授权，响应只投影所列字段。端口程序的已审核实现也须限制路由，`dispatch` 必须关闭自动重试。命令和日志中省去答复原文、私有定位及凭据。

| 配置和模式 | 输入和输出 |
| --- | --- |
| 岗位 `source approval` | 输入 `{request_id}`。输出下面的当前批准对象。 |
| 岗位和 VPS `source instruction-proof` | 输入 `{request_id}`，输出 `{proof}`。值为结果桥定义的全部 `OriginalInstructionProof` 字段或 `null`。证明由既有核验来源生成并反映撤销。仍获认可的已到期证明及原批准资料可供结果桥对期限内已启动尝试作结算，签发及 VPS 新准入仍执行当前期限。正式答复链无需调用该端口。 |
| VPS `source admission` | 输入 `{request_id}`。输出 `{approval,binding}`。两项从 VPS 的独立受保护来源取得，`binding` 为正式 Lucy 等待读回。owner session 的包体不能充当此来源。 |
| 岗位 `vps stage` / `vps verify` | 输入 `{request_id}`。输出 `{version:1,permit_sha256,binding_sha256,checkpoint_id}`。 |
| 岗位 `github preflight` | 输入 `{request_id,pr,head,base,workflow_id}`。输出 `{repository_id,repository,default_branch,workflow_id,workflow_blob,actor_id,pr_id,pr_node,ref,head,base,tree,ci_run,ci_attempt,body_sha256}`。服务侧复用 `_github_preconditions` 校验分支保护、精确 CI 和 H/B，另读 H 的 tree、B 上的工作流 blob、当前仓库及真实触发身份。 |
| 岗位 `github dispatch` | 输入 `{method:"POST",path:"/repos/DUIDUI-Studio/DailyCheck/actions/workflows/<workflow-id>/dispatches",body:{ref:"main",inputs:{request_id}}}`。只在收到明确的 HTTP 204 时返回 `{status_code:204}`。其余视为未知并对账。 |
| 岗位 `github list` / `github read` | `list` 接收 `{request_id,path,params}`，分别为固定工作流 runs 路径及 `branch, event, created` 过滤。完整读取分页后仅返回与该尝试同名的 `{workflow_runs:[{id,display_title}]}`。读口不按运行状态筛选。 `read` 接收 `{request_id,path}`，只准读取该仓库单个运行及固定路径在 B 上的工作流，只返回校验所需字段。 |

## 专属端口配置示例

岗位 `issuer.json` 的 `github` 和 `vps` 均将 `path` 固定为已安装的
`lightweight-release-issuer-owner` 绝对路径，`sha256` 固定为该程序的实际受审摘要。
独立 `source` 程序继续由受保护审批源维护。

下列文件均为私有安装配置。示例使用虚构主机和占位值，安装时替换为现有受审入口信息。

`issuer-github.json`

```json
{
  "version": 1,
  "gh": {
    "path": "/absolute/path/to/reviewed/gh",
    "sha256": "<sha256-of-resolved-gh-binary>"
  }
}
```

`issuer-ssh.json`

```json
{
  "version": 1,
  "operator_ssh": {
    "host": "release-vps.example.invalid",
    "user": "existing-release-ingress",
    "port": 22,
    "identity": "/absolute/path/to/existing-restricted-identity",
    "known_hosts": "/absolute/path/to/verified-known-hosts"
  }
}
```

GitHub 运行时从固定的本地 gh 登录读取现有身份，核对 `/user` 返回的 actor ID。
触发端再次读取受保护批准、正式等待和 VPS 投影，保留独立的 `<attempt>.post.json`
出站意图，再向固定 GitHub HTTPS 地址发一次 POST。不会跟随重定向，无法核实的出站动作只读对账。

准入出站使用的现有限权 SSH 身份应绑定 VPS 上安装的 `lightweight-release-issuer-vps ingress` 作为唯一强制命令，
保留 `SSH_ORIGINAL_COMMAND`。入站只精确匹配 `dailycheck-issuer-admission-stage-v1`
和 `dailycheck-issuer-admission-verify-v1`。原 owner session 走独立路由，保留原命令
`dailycheck-release-owner-session-v1`，由受保护部署映射到 VPS `owner-session-ingress`。
该入口沿用结果桥并安装实时准入回调。SSH 使用现有身份、独立主机钥、无 PTY 和无转发。
VPS 安装配置须让受保护入口以已有原生 Linux root 身份运行这两个固定动作。
若现场没有此路由或实际 dispatch 权限，记录缺少的条件。

## 批准、目录和发布执行接线

- 当前批准对象必须包含 `version=1, repository_id=1448986421, scope="dailycheck-production-release", status="approved", paused=false, owner, step_id, goal_version`，以及 v1 permit 的全部字段。正式答复链附带 `decision_ref, answer_sha256`。人工原指令链改附 `approval_kind="original_instruction"`，另从同一受保护来源读取专属证明。由批准源固定 `ticket, approval, target, actor_id, ci_run, ci_attempt, approved_body_sha256, runtime_base, issued_at, expires_at`，可含已有的 `retry_of`。`target` 仍按原 v1 优先校验 PR 身份、分支、H/B、tree、来源摘要、代数与尝试。唯有既有受保护审批源判定原答复授权了此精确发布范围并确认有效、未撤销时才返回批准。普通工单、测试结论、答复制品存在或等待类别都无法单独授权。
- 正式答复链保留原 `ticket record-reply`、`A-` 答复制品和答复引用检查。原指令链要求由受保护读口提交完整、当前的 `OriginalInstructionProof`，并由同一安装版本的结果桥复核人工建单、原负责人登记、目标、决定、制品、permit 和等待。存在匹配答复时拒绝改走原指令链。
- 岗位端从当前等待回读 `ticket_id, owner, step_id, goal_version, checkpoint_id, wait_revision, fallback_at_utc`，绑定 `dailycheck-release:<attempt>` 和完整 H，要求待结果、未暂停且 fallback 未到期。等待先经正式岗位流程登记。签发器不会调用台账写接口。
- 岗位私有 `issuer.json` 位于既有桥目录，由固定安装账户和工作目录加载。字段为 `version, owner, workspace, permit_dir, binding_dir, journal_dir, source, vps, github, workflow_id, workflow_blob, actor_id`。前三个输出目录分别保存原桥可读的 `<attempt>.json` permit、含 `attempt` 的绑定、单飞锁及触发意图。三个目录须各自受保护。继续对账时保留原工作流配置和原始意图。
- VPS 私有 `/etc/dailycheck-relay/lightweight-release-issuer.json` 字段为 `version, source, admission_dir`。`admission_dir` 必须与结果桥配置一致。`<attempt>.json` 的四个字段与现行 `verify_admission` 严格一致。接到 `verify_bridge_admission` 后，打开 owner session 和执行器批准护栏均能即时核对独立来源的撤销和暂停。现场接通之前，静态投影只能证明内容一致性。批准已撤销或不明时禁止把静态文件当作当前批准。
- 签发器生成 GitHub 请求信号。执行器运行、观察、回退和回件仍由原结果桥及发布驱动负责。现场需验证原 owner session 已接入实时准入校验、既有批准的撤销分发和执行器回执通路。

## 离线验证

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3.12 -B -m pytest -q -p no:cacheprovider \
  tests/test_lightweight_release_issuer.py tests/test_lightweight_release_issuer_ports.py \
  tests/test_lightweight_release_issuer_instruction.py tests/test_lightweight_release_request.py \
  tests/test_lightweight_release_lucy.py tests/test_lightweight_release_bridge.py
```

原指令用例直接加载同一检出的签发与结果实现，并复核两端撤销和正式答复路径。

测试使用合成答复制品、正式 CLI 的结构化替身、模拟的 VPS 独立读口和 GitHub 响应。验证审批边界、实际读回字段、审批变动、持久防重与未知响应对账。
