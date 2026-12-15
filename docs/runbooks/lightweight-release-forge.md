# 固定发布的 VPS 本地 GitHub App 签发

固定发布沿用 VPS 上既有 GitHub App SHIM、同一安装身份和原发布锁。Mac 保留已有的工作流触发、批准回调和结果会话。本入口由 VPS 上的 `LocalWorker.client()` 直接调用，grant 经私有子进程管道返回给同机 Worker。部署时不要把入口加入 SSH、RPC、调度响应或日志。

## 接线接口

| 调用者 | 固定接口 |
| --- | --- |
| `LocalWorker.client(phase, role)` | 在 v13 profile 的 `auth`、`auth_sha256` 钉住 `/etc/dailycheck-relay/lightweight-release-forge-auth`，其字节须与已审核的 authority launcher 相同。启动器无命令行参数，stdin 为 `{phase,target}`。成功 stdout 为既有 `{phase,target,repo_id,installation_id,expires,token}`，失败非零退出且无 stdout。 |
| 固定 Worker 会话的 `facts` | 会话以 `{pr:n}` 调 `lightweight_release_bridge.release_facts`。它通过 `lightweight_release_forge.installed_source()` 读取受保护的 PR 注册和固定 profile，返回 `{runtime_base,generation,source}`。本机管理核对可使用既有 `lightweight-release-forge-source candidate-binding`，输入 `{repository_id:1448986421,pr:n}`，返回仓、PR、provider 和来源摘要。候选绑定读口无需 permit、票单资料、SHIM 或 GitHub grant。 |
| `LocalWorker.source()` 和固定入口的 `relay_vps.Server.source()` | 两处调用同一 `lightweight_release_forge.verify_release_source`，同时核对固定 profile 摘要。它通过本地正式许可固定完整目标，并用同一候选读口重新计算 `source_sha256`。调用方也可使用 `lightweight-release-forge-source permit-binding`，传 `{request_id}`，得到候选读口的四字段加本机计算的 `permit_sha256`。旧 SSH Worker 路径仍由旧调用者维护。 |

原发布的 `release_automatic` 和 `release_selector` 都调用
`publication_authority.resolve_source_binding`。本入口沿用同一正式 PR 注册结构与规范摘要，
要求固定 code/ops 仓库、正式 Issue 编号与独立资源 ID。与 `release_issues` 一样，来源身份来自受保护注册。
PR 正文完全不参与来源判定。安装时一次指定现有正式注册目录，本工具只读该目录的
`bindings.json`，不创建补充的逐 PR 或逐次任务文件。旧 state / worker 目录内如有同 PR 条目，
它们必须与正式注册相同。无同 PR 条目时直用正式注册。缺正式条目、双重匹配或摘要漂移时关闭准入。
现有正式注册是否涵盖待发布候选须由现场读回确认。摘要本身无法推回缺失的正式记录。

### 已接入的调用顺序与现场依赖

1. `Server._admit()` 在调用 `authorize` 时已持有独占 `.state.lock`，固定签发进程必须取得同一文件的共享锁。执行器在进入 `admit_local` 前取得新的只读 preflight grant。锁内沿用此客户端，复验 GitHub 证据和实时批准，并核对 grant 的时效。嵌套启动 auth 将拒绝。
2. 固定 Worker 的 `facts` 与两个 `source()` 调用点共用 `installed_source()` 和同一份受保护的正式 PR 注册。保留 VPS 私有 `worker_state` 用于原启动、结算及凭据摘要防重记录。若构造器仍要求 `worker_binding` 路径，可以保留现有私有目录，固定入口无需在该目录安装每次绑定。
3. 发布阶段签发要求当前批准有效且未暂停。固定 `dailycheck-release-fixed evidence` 依据原启动、终态、已关联回执和实时路由只读取证。当前许可撤下后仍可读取。已明确未发写请求的回退和原合并意图对账使用固定公共读口。合并仍在途或结果未知时继续保留意图和围栏。
4. 已实际回退并独立验证原 B 健康承流时，同一 Worker 可依据原持久启动和未暂停的原结果等待，使用原 `report` 权限关联该次回退的正式评论。VPS 从受保护 PR 注册复验冻结目标的来源；发证、评论准备、发送和关联仍经原锁和即时等待检查。`prepared` 只冻结同一回执及其正文，尚无发送资格。远端复核或最后的等待检查失败时，保留 `prepared` 供解除暂停或恢复后重验。最后一次检查通过后，在原锁内一次性转为 `uncertain`，随后才尝试 POST。跨过该边界即只查原评论，包括转态响应丢失或进程中断的情况。此前版本留下的 `uncertain` 同样只允许查回；查不到就保留围栏。已关联的报告只读核验，原单回执确认前仍阻止下一次准入。
5. 两个 VPS launcher 从 `/opt/dailycheck-relay/fixed-authority` 导入。安装方按经审核的 authority 闭包取得并固定这些 launcher 的字节。

## VPS 私有安装配置

`/etc/dailycheck-relay/lightweight-release-forge.json` 由 Linux root 安装为 0600。下面均为虚构值或占位符。

```json
{
  "version": 1,
  "engine_profile": {"path": "/absolute/path/to/existing-v13-profile.json", "sha256": "<sha256>"},
  "shim": {"path": "/absolute/path/to/existing-github-app-shim.py", "sha256": "<sha256>"},
  "app_id": 123,
  "app_slug": "example-approved-app",
  "installation_id": 456,
  "installation_account": "example-approved-account",
  "source_binding_directory": "/absolute/path/to/existing-formal-issue-registration-directory",
  "report_permission": null
}
```

SHIM 通过已核对的 0600 普通文件、所有者及实际载入字节摘要后，才调用既有
`jwt()` 和 `request(method, route, bearer, payload=None)`。每次核实 App、slug、账户、
installation、未暂停和原阶段权限，再对固定 code 仓库申请一个精确权限 grant。
返回值必须证明唯一仓库、精确权限和有效期限。App 写请求只允许固定的安装发证端点。
授权与持久状态在发证前后分别复查。读回分歧或响应丢失时本轮不交付 token，也不自动补发。

- `preflight`、`merge-read` 沿用 Actions、administration、checks、contents、pull_requests 的读权限。`finalize` 只将 contents 提升到既有写权限。
- `abort-read`、`reject-read`、`reconcile` 仅 contents 和 pull_requests 读。尝试、代数、持久前任、记录、启动意图、部署或发布围栏按阶段复查。正式 finalize 和报告写入沿用原 Worker 的精确请求、持锁和持久意图。
- 历史 broker 没有 `report` 阶段。仓库的既有 Issue writer 定义了同一 App 与安装身份下的 issues 写权限，现场尚未验证该权限可用于本端口及原报告作者。只有确认后才把 `report_permission` 设为 `"issues"`。没有该配置时关闭新评论授信。
- App grant 的 GitHub 平台范围为单仓库和指定权限。精确 PR、候选和阶段在本地签发及原 Worker 的有限 GitHub 写接口上校验。令牌不作为远程返回或持久文件保存。

## 离线验证

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3.12 -B -m pytest -q -p no:cacheprovider \
  tests/test_lightweight_release_forge.py tests/test_lightweight_release_request.py
```

测试复用原 `LocalWorker.client()`，使用合成 SHIM、文件、flock 和正式 PR 注册。无现场网络、密钥或发布业务动作。
