# 固定 Worker SSH 入口接管

现有 Worker SSH 继续使用零参的 `sudo -n /usr/local/sbin/dailycheck-relay-ssh`。保持
既有用户、sudoers、authorized_keys、ForceCommand 和仅保留 `SSH_ORIGINAL_COMMAND` 的
环境策略。接管只原子置换该路径的入口文件，保持 root:root、0555 和现有扩展属性。
新脚本由隔离 Python 以固定模块名启动。调用方的原始命令按完整字节串查表。

| 允许的 `SSH_ORIGINAL_COMMAND` | 既有处理入口 |
| --- | --- |
| `dailycheck-issuer-admission-stage-v1` | issuer ports `ingress`，映射到 `vps-project` |
| `dailycheck-issuer-admission-verify-v1` | issuer ports `ingress`，映射到 `vps-verify` |
| `dailycheck-release-owner-session-v1` | issuer ports `owner-session-ingress` |
| `dailycheck-reviewed-source-worker-v1` | source operator `worker-ingress`，先验签，再只读授权记录 |

原安装入口在接管前继续按旧契约运行。新入口的持久回执提交后，拒绝旧 `dailycheck-release-relay-v1`、
旧快照的三个管理或回件令牌，以及管理 `facts`、`update`、`watch`。管理身份继续使用原管理通道。结果桥的
`require_worker_signature` 必须为 `true`，Worker 查读和 owner 活跃会话继续使用
原系统 allowed-signers 及其既有验签协议。owner 的纯终态读回沿用原只读契约。

## 供集成与现场审核的输入

- 首装与切换复用同一受审 Git 依赖闭包。已安装 authority 包括 Worker 新入口的审核副本、接管工具、
  ingress 模块及 source operator。原固定发布 launcher 单独安装。另按固定配置安装 issuer source、
  forge 候选绑定、批准回调、结果接收和 reviewed-registry 端口，路径及 SHA-256 以审核材料为准。
- 使用已审核的 Git commit/tree 和受保护本地 Git 库。`reviewed_package(repo, commit, tree)`
  返回 `(authority_files, worker_entry_bytes, fixed_release_launcher_bytes)`，第一项与首装实际
  放入 authority 的树严格相同，含 Worker 入口审核副本。外部 ForceCommand 和固定发布 launcher
  各自按对应 Git blob 验证。检查经批准的文件模式和 SHA-256，再运行 shell 语法和固定解释器导入检查。
- root 私有的批准计划字段为 `version=1`、`authority_commit`、`authority_tree`、
  `old_entry_sha256`、`legacy_relay_sha256`、`new_entry_sha256`、`authority_files`、
  `profiles` 和 `executables`。旧入口和旧 authority 的 `relay_vps.py` 使用现场审核字节，
  Git 内的历史入口模板不代替现场 pin。新入口摘要来源为已审核 Git blob。
- `profiles` 对应 `legacy`（旧 VPS profile）、`fixed`（固定 v13 profile）、
  `bridge`、`issuer`、`source`、`operator` 六份私有配置及 `worker_signers` 验签公钥文件。
  分别填写实际字节的 SHA-256。旧入口和注册表引用同一份 allowed-signers。配置必须保持
  原共享状态和原物理数据库，issuer 与 bridge 须共享原准入目录。
- `executables` 固定四个实际绝对路径的 SHA-256，分别为
  `/bin/sh`、`/usr/bin/env`、`/usr/bin/python3`、`/usr/bin/ssh-keygen`。
  计划的原始 JSON 字节 SHA-256 由独立审批渠道发布。

## 切换与读回

从已审核的管理端代码树以 Linux root 的隔离解释器调用。以下变量均来自独立审批。

```sh
/usr/bin/python3 -I -B -c 'import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module("scripts.prod_agent.lightweight_release_cutover",run_name="__main__")' \
  "$REVIEWED_ROOT" inspect --repo "$PROTECTED_GIT" --plan "$APPROVED_PLAN" \
  --plan-sha256 "$APPROVED_PLAN_SHA256"
```

1. 在新来源的调度启用前，确认旧发布目标已停发，当前目标是已结算且评论已关联的旧
   静态目标。检查过程持有原 attempt/global 锁、writer 共享租约和已有固定引擎锁。
   当前尝试、原生队列、未结算 SQLite claim、待送结果、Worker 回调或管理 watch 会话
   都会阻断切换。锁按原 inode 重验。旧静态目标须与已结算代数相同，迟到的旧起动请求
   因旧入口要求下一代而不能再准入。
2. 审核 `inspect` 的 `inspection_sha256` 后用相同参数调用 `apply`，额外传入
   `--inspection-sha256`。如首次固定入口的引擎锁尚未建立，`apply` 使用引擎既有锁协议
   初始化并持有该锁。工具先私下封存旧字节，然后持锁保存 `prepared` 回执，原子置换
   入口。读回身份后保存 `committed` 回执，新入口此时才放行白名单。
3. 在开启发布调度前运行 `readback`，核对新文件、封存文件、签名配置和已提交回执。通过
   原 Worker 身份验证旧令牌与管理命令拒绝、签名只读查询成功及错误签名拒绝。随后在
   原正式审批范围内验收 stage、verify 和 owner session。
4. 文件置换前后若中断，先用 `inspect` 辨认旧或新字节和 `prepared` 回执。无回执且旧入口
   完整时，可使用原审核摘要重试 `apply`。有 `prepared` 回执时，用原批准摘要和
   原 `--inspection-sha256` 运行 `recover`。置换已完成时，它只完成回执；旧入口仍完整且
   边界未漂移时，它接续置换。遇到其他字节、权限、签名配置或运行状态变化时保存证据。
   封存文件只用于审计，新流程没有自动重新启用旧入口的路径。

上述流程仅准备和接管 Worker SSH 路由。现场的保护配置发布、角色端口功能验收和首发
批准继续分别由原授权流程承担。
