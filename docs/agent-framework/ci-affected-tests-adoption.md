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

1. Peter 按 Owner 授权通过管理入口将已通过两项检查的精确维护提交写入 `main`。
   流程维护不用新建 PR。保留两项 required checks 和候选验证证据。
2. **在刷新 InstalledPolicy 之前**：发布读者仍钉旧 pin → 拒收新证据。这是预期
   窗口，不是缺口；期间不要用旁路或关闭保护放行。
3. **Peter 刷新两钉**（上节批准动作）。
4. **用真实 GitHub 运行的所选/所跑范围做验收**（`selection.json` / attestation
   `suite_mode` / pytest 路径计数），再进入后续发布。
5. 蓝绿 `verify.sh` 继续复用同一 H 的 GitHub 检查，VPS 按应用影响执行现场验证。

## 回滚

恢复 `policy.json` 中旧 `workflow_blob_sha` + `producer_manifest_blob_sha` 只接受旧
证据形状；代码回滚须另按蓝绿协议，不在本文展开。
