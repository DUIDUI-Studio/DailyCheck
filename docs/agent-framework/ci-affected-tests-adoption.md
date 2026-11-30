# Issue #65：受影响 CI 选测 — 生产 pin 采用入口

本文件说明 **已安装原生策略** 如何在不降低门禁的前提下切换到新的选测证据形状。
不安装第二套 CI，不关闭 `test` / `agent-framework-reports` 保护，不伪造 `full_suite`。

## 当前已采用 pin（合并前主线基线）

| 钉 | 含义 | 合并前 main（`26ae90f…`）值 |
| --- | --- | --- |
| Workflow blob | `H:.github/workflows/ci.yml` 的 Git blob | 以当时 main 树为准（本 PR 会改） |
| Producer manifest blob | `CI_PRODUCER_MANIFEST_BLOB` / `ProducerPolicy.producer_manifest_blob_sha` | `391ade328b7ed3ac5805b7ad90ac7dacd276af5e` |

本 PR 合并后，以上两钉均变为 PR 合并提交树上的新值；以该提交的
`git rev-parse <H>:.github/workflows/ci.yml` 与 workflow 内字面
`CI_PRODUCER_MANIFEST_BLOB` 为准。

## 实际采用入口

| 项 | 路径 / 动作 |
| --- | --- |
| 策略文件 | `/etc/dailycheck-native/policy.json`（`InstalledPolicy`，root 0600） |
| 字段 | `producer.workflow_blob_sha`、`producer.producer_manifest_blob_sha`（及既有 `workflow_id` / `actions_app_id`） |
| 代码读者 | `scripts/prod_agent/github_readiness.py` → `_validate_native_runs`；加载侧 `scripts/prod_agent/native_ports.py` `InstalledPolicy` |
| 说明 | [`deploy/native/README.md`](../../deploy/native/README.md) |

## 批准动作（Peter / 受权发布 Worker）

1. 确认本 PR 的 GitHub 两项检查对精确 H 成功，且 job log / attestation 含真实
   `suite_mode` + `selection_sha256`（不得仅凭检查名绿）。
2. 从合并后的 main tip `H` 读取：
   - `workflow_blob_sha=$(git rev-parse H:.github/workflows/ci.yml)`
   - `producer_manifest_blob_sha=` workflow 中字面 `CI_PRODUCER_MANIFEST_BLOB`
3. 在受控变更窗口更新 `/etc/dailycheck-native/policy.json` 上述两字段（保留其余
   identity / App / workflow_id），按既有 CAS/备份规程写回。
4. 用只读 `NativeGitHubFacts` / 现有 admission 预检核对：新 H 的证据可被新 policy
   接受；旧 workflow blob 的证据在新 policy 下应因 pin 不匹配被拒（预期）。

## 迁移次序（不降低门禁）

1. **合并本 PR 到 main**（保护检查名不变；CI 开始产出选测义务）。
2. **在刷新 InstalledPolicy 之前**：发布读者仍钉旧 pin → 拒收新证据。这是预期
   窗口，不是缺口；期间不要用旁路或关闭保护放行。
3. **Peter 刷新两钉**（上节批准动作）。
4. **用真实 GitHub 运行的所选/所跑范围做验收**（`selection.json` / attestation
   `suite_mode` / pytest 路径计数），再进入后续发布。
5. 蓝绿 `verify.sh` check1 **保持部署时全量**，与 CI 选测分工不变。

## 回滚

恢复 `policy.json` 中旧 `workflow_blob_sha` + `producer_manifest_blob_sha` 只接受旧
证据形状；代码回滚须另按蓝绿协议，不在本文展开。
