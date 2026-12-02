# Carl 一页操作说明（可提交串通 · W2-261202-F44EE354）

## 入口

| 项 | 值 |
| --- | --- |
| URL | `http://127.0.0.1:5122` |
| 工作树 | `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p1-main-f44ee354` |
| DB | `synth_p1_db/`（非共享挂载） |
| 凭证 | `synth_p1_db/credentials.envelope.json`（chmod 600；私有通道，本文不写密码） |
| 重置 | `RD_P1_SYNTH_PORT=5122 ./scripts/rd_p1_synth_serve.sh --reseed`（验收前若待办已提交过，先重种） |

## 角色

| 用户名 | 用途 |
| --- | --- |
| `carl_rd_editor` | 试制、SOP 绑定、关联改版 |
| `carl_rd_approver` | 独立食安签核 / 配方批准 |
| `carl_platform` | 发布到获准门店（写入配方库） |
| `carl_store_a` | 培训本人签收、抽检登记 |
| `carl_store_b` | 待签对照 |
| `carl_store_c` | 越范围对照（应 403） |

## A. 预置读回（合成基料P1验收样例）

信封 `click_paths`：A adopted / B pending_ack / C not_in_scope；V2 历史包；V3 Gene 交接。用于核对已有结果。

## B. 可提交待办（合成待办样例P1）— 请按序提交

信封字段：`walkthrough_recipe_id` / `walkthrough_version_id` / `click_paths.walk_*`。

1. **编辑者录试制**：登录 `carl_rd_editor` → 合成研发仓 → 打开 `walk_trials` → 提交实称可用出成与盲评（采购批成本/出成可算单位成本）。
2. **同版 SOP**：打开 `walk_sop` → 绑定 SOP 码与过敏原（SOP 版本号=业务版号）。
3. **独立食安**：登录 `carl_rd_approver` → 同页食安签核（编辑者自签应拒）。
4. **门店本人签收**：登录 `carl_store_a` → `walk_adoptions` → 勾选培训完成并签收 → 回读 `business_adoption=adopted`。
5. **合法抽检→改版→生效后再停用**：
   - `carl_store_a` 在 `walk_inspections` 登记发现；
   - `carl_rd_editor` 改配方另存新版 → 提交 → `carl_rd_approver` 独立批准；
   - `carl_platform` 发布到 mock_a；编辑者配置采用；店 A 签收新版；
   - 回到**旧版**抽检页「关联后继版」；若尚未生效会提示旧版暂留；
   - 新版生效后点「确认停用旧版」；旧版 `history-packet` 仍可读。
6. **串错链拒绝**：把别的配方版本 id 填进关联框 → 应 409/错误「同一来源仓与配方链」。
7. **越范围**：`carl_store_c` 打开同路径 inspections/history-packet → 403「越范围」。

## 只能看、不能提交（已证）

| 步骤 | 证据 |
| --- | --- |
| 门店打开 Gene 交接 | 403 |
| C 店 history-packet / inspections | 403 + out_of_scope |
| 后继未采用就停用旧版 | 拒绝 / 旧版暂留提示 |
| 编辑者食安自签 | 拒绝 |

Carl 业务验收：工程终态与入口在线后，由 Peter 安排一次性进行。
