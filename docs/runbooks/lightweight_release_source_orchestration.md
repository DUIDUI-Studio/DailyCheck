# 固定发布授权与原岗位入口

原正式决定、管理通道采用精确候选和 Worker 发起发布是三个独立环节。管理入口复用已获准采用发布目标的 operator SSH 身份。Worker 沿用已登记的发布 SSH 身份和既有 `worker_signers` 签名身份。岗位和 stage 的写权保持在原范围内。

同一台 Mac 可以使用同一个系统用户目录和正式 LucyV2 state。信任边界在实际持有管理 SSH 能力的受保护执行上下文、VPS root 注册目录和 Worker 的独立发布身份。如果普通岗位进程也能调用 operator 管理权限、控制运行中的管理核验程序或篡改它使用的正式 CLI，则该接线不具备独立性，生产入口保持关闭。配置文件权限和系统用户名无法独立证明同用户进程隔离。管理咨询、普通进度、标题、转发 JSON 和自行计算的摘要均不授予生产权限。

## 通道和固定配置

| 接点 | 安装与核验 |
| --- | --- |
| 本机 `source-operator.json` | 私有配置放在现有发布桥配置目录。字段为 `version=1, workspace, actor_id, operator_ssh`。管理 SSH 字段为 `config, host, known_hosts, host_key_alias`，分别引用既有受审 SSH 配置、其管理 alias、实际钉住的 known_hosts 文件，以及该 alias 的实际 HostKeyAlias。程序显式使用 `UserKnownHostsFile`、`HostKeyAlias` 和 `StrictHostKeyChecking=yes`，保留既有 alias 的认证方式。 |
| VPS 已有管理 SSH | 已有 root 管理路径调用受保护的 `/usr/local/sbin/lightweight_release_source-operator`。该启动器只接受 `facts`、`update`、`watch`。Worker、stage 和 owner-session 的现有强制路由不得调用它。保留原管理权限边界。 |
| VPS 管理注册目录 | 现有 `lightweight-source-admin.json` 指向 root 私有 `receipts` 和已登记 `owner`。增加 `worker_signers`，引用已部署的同一份 root 独占 0600 的 allowed-signers 文件。`worker_signers` 必须与现有 relay profile 指向同一文件。`binding_source` 必须固定 `/etc/dailycheck-relay/lightweight-release-forge-source` 及已审核 launcher 的 SHA-256。VPS source 的 `administrator` 使用已有 root 身份，`records` 由其独占，`review` 钉住 `/etc/dailycheck-relay/lightweight_release_source-reviewed-vps`，字节与已审核的 launcher 相同。 |
| 本机 `source-worker.json` | 从既有已审核发布入口配置一次提取 `ssh_host, ssh_user, ssh_port, ssh_identity, ssh_known_hosts, worker_signing_key`，加 `version=1`，存原岗位私有配置目录。`ssh_identity`、`ssh_known_hosts`、`worker_signing_key` 只引用现有绝对路径。安装方核对 Worker 的权限边界、原主机钥及公钥归属。无需原目标、原工作目录、密钥副本、GitHub token 或独立全局 Worker 配置。旧批准目录应可追溯，固定路径应继续指向现有受保护身份材料。 |
| VPS 现有 Worker 强制命令 | 按[Worker 零参入口接管](lightweight-release-worker-ingress.md)批准接管后，既有 ForceCommand 通过精确白名单将 `dailycheck-reviewed-source-worker-v1` 分派给固定 operator 的 `worker-ingress`。接管前维持原映射。新分支只接受签名的授权引用、H 和 nonce，并从 root 注册目录返回匹配快照。禁止映射管理子命令。 |
| 现有 VPS owner session | 原 bridge profile 增加 `require_worker_signature:true`。保留 issuer 的 `owner-session-ingress` 及其独立准入校验。真实固定入口在运行或接续前要求 `require_worker_signature:true`；缺项或假值时关闭。它以原 `worker_signers` 验证对 VPS 当次随机挑战的签名，绑定会话、运行模式、原许可摘要、原等待绑定摘要和 checkpoint。终态只读及已登记回执对账按原契约处理。 |
| 原岗位来源与 issuer | `owner-source.json` 的 `review` 钉住本机 `lightweight_release_source-admin review`。它只通过 Worker 出站通道读取匹配许可。`source-run.json` 保留 `version=1, plans, poll_seconds`。issuer 的 stage/verify 和一次性 GitHub 请求沿用原接口。 |

从既有已审核的 Worker 配置文件提取固定投影时，可在其原受保护管理上下文中使用下列命令。保持源文件及身份材料原位。输出文件路径指向尚未建立的 `source-worker.json`。

```sh
(
  umask 077
  set -C
  jq -e '{version:1, ssh_host, ssh_user, ssh_port, ssh_identity, ssh_known_hosts, worker_signing_key}
         | select(all(.[]; . != null))' "$REVIEWED_WORKER_PROFILE" > "$SOURCE_WORKER_CONFIG"
)
```

管理员候选读口固定 `InstalledPort(binding_source)("candidate-binding", {repository_id,pr})`，返回 `{repository_id,pr,provider:"github",source_sha256}`。管理员、固定执行器及 Server 核对同一正式来源。固定读口缺失、保护目录读回变化或候选来源缺失均关闭。

### 保留命令和退役范围

| 原精确命令 | 本次接线 |
| --- | --- |
| `dailycheck-release-relay-v1` | 接管前保留原 Gen67 入口；须核验原发布及回件结清。接管提交后拒绝旧令牌，封存原入口供审计。 |
| `dailycheck-release-owner-session-v1` | 保留 issuer VPS 的 `owner-session-ingress` 映射。正式 run 和 started-only 新增 Worker 随机挑战与独立管理实时回查。既有终态证据及已登记回执继续按原契约对账。 |
| `dailycheck-reviewed-source-facts-v1`、`dailycheck-reviewed-source-publish-v1` | 属于旧签名快照入口 `lightweight_release_source-manager`。保留旧工件和材料以供核对，新的 operator 线路用已授权管理 SSH 执行 `lightweight_release_source-operator facts/update/watch`。 |
| `dailycheck-reviewed-source-receipt-v1` | 属于旧签名快照读口。固定版 `lightweight_release_source-receipt` 只接 `dailycheck-reviewed-source-worker-v1`。如仍有旧代回件，继续用原代已安装入口处理，直至结清。 |

先核对实际强制命令、权限和旧代在途状态。切换工具依据独立批准的计划和检查摘要原子替换入口，持久回执提交后才开放新版路由。封存旧入口用于审计。

## 管理通道采用并实时复查

1. 在获准采用目标的既有登记上下文中运行 `lightweight_release_source-admin preview`。输入 `approval_ref`（`W2-…:<event_seq>`）、完整 `head`、原批准限定的 `expires_at` 和 `original`。正式答复或唯一原指令进度使用 `original:null`。多个原指令进度时可给已有 A- 的 `original:{"artifact_id":"A-…"}`。程序通过正式 `work-v2 --state` 读原单、审批事件、A-、当前等待和暂停，核对唯一精确 GitHub 候选、正式 CI 及 VPS 原受保护来源、在服基线和代数。
2. 已获准的采用者核对原决定确实覆盖本次目标及生产动作，确认同一输入加 `review_sha256` 后运行 `attest`。摘要只用于防止核定与投递之间的目标漂移。管理 SSH 负责认证投递身份，VPS 用服务端时间登记不可变快照，记录精确许可、原工单与事件摘要、原制品、范围、正式等待和有效期。重送完全相同材料可对账，变更或撤销后重放会被拒绝。
3. 在同一受保护管理上下文以同一引用和 H 启动一次性的 `watch`。它通过既有出站管理 SSH 保持一个有截止时间的会话。每个执行门禁由 VPS 生成新 nonce，管理侧直接重读正式台账上的原授权、目标、决定、制品、等待和暂停，并在根通道回复。执行器的开工和最终提交前检查要求管理复查、原岗位即时检查及 VPS 注册读回同时有效。管理会话缺失、断线、超时、发生撤销或无法确认独立身份时，生产动作关闭。
4. 撤销由同一受保护管理入口调用 `revoke`，输入原授权引用与 H。VPS 保留不可覆盖的撤销标记。岗位或 Worker 无权写入撤销或登记。回执不明时重送同一撤销操作。

原指令分支使用正式的 `human create → human resolve(existing_authorization_source) → owner progress A- → checkpoint`。复核原单、目标版本、原建单事件、JARVIS 验证声明、原来源定位和原文摘要。它还需要获准管理通道按真实原批准核定精确范围。正式答复分支复用原生 `ticket record-reply` 回查过的原始用户消息和答复制品。汇总结果和发布输出不含私有原文。

## 岗位一次执行与只读恢复

在原登记岗位目录运行固定 `lightweight_release_source-run`。输入与管理登记一致。

```sh
printf '{"approval_ref":"%s","head":"%s"}\n' "$REVIEW_REF" "$HEAD_SHA" | "$SOURCE_RUN"
```

岗位通过 Worker 签名读原许可，复查当前正式等待、精确 CI 和 VPS 准入，自动生成原岗位记录并沿用持久意图最多发一次 GitHub POST，再核对原 Actions run。原会话负责执行和结果回件，按原协议验证终态并在原单登记。未知 POST 和未知登记响应只对账原意图。暂停、撤销、授权过期、管理活性无法独立验证时均禁止新发布动作。

```sh
printf '{"approval_ref":"%s","head":"%s"}\n' "$REVIEW_REF" "$HEAD_SHA" | "$SOURCE_RUN" readback
```

只读模式使用已有岗位计划、原等待绑定和原 VPS 证据，从持久启动记录复验原许可及精确 run。它可在授权关闭后取证，不加载管理或 Worker 签名凭据，不续跑、不发送回执、不读写 Lucy 台账。原许可到期或已撤回且冻结记录、已关联回执、实时路由和 GitHub 只读证据仍吻合时，可重复读回同一终态。GitHub 写意图未结算或报告尚未关联时返回 `run_unconfirmed`，保留原围栏并禁止重发。过期后对账依赖另行获准的受保护只读入口。

## 现场验收界线

离线测试覆盖双通道信任、管理注册及撤销、合成正式决定和等待、独立管理会话的实时拒绝、Worker 签名、原准入和回件边界。现场采用还需核对两条既有 SSH 路由使用不同授权、现有管理会话不会向普通岗位暴露控制能力、已登记 Worker 签名与 VPS allowed-signers 一致，以及两次正式台账读回能在既有执行器时限内完成。单凭具有 root 权限的连接测试、历史批准或注册快照无法满足实时门禁。
