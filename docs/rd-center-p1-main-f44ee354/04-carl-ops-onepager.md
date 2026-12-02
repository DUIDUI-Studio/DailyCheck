# Carl 一页操作说明（隔离合成 · W2-261202-F44EE354）

## 入口

| 项 | 值 |
| --- | --- |
| URL | `http://127.0.0.1:5122` |
| 工作树 | `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p1-main-f44ee354` |
| DB | 工作树内 `synth_p1_db/`（**非**共享 wdg-systemd） |
| 凭证 | `synth_p1_db/credentials.envelope.json`（chmod 600；私有通道交付，本文不写明文密码） |
| 保活 | 工程已 `nohup flask ... --port 5122 --no-reload`；若掉线由工程重启，Carl 勿改共享挂载 |

## 角色

| 用户名 | 用途 |
| --- | --- |
| `carl_rd_editor` | 试制、SOP 绑定编辑、抽检关联改版查看 |
| `carl_rd_approver` | 独立食安签核 / 配方批准（须独立于编辑人） |
| `carl_store_a` | 已采用门店：培训签收材料、本店抽检、只读 SOP |
| `carl_store_b` | 待签门店：可见 pending_ack，不可见 A 店抽检正文 |
| `carl_store_c` | 越范围对照：抽检/历史包应 403「越范围」 |
| `carl_cost_viewer` | 成本只读（本轮串通可选） |

## 最短串通

1. 编辑登录 → 合成研发仓 → V2 采用：A adopted / B pending_ack / C not_in_scope
2. V2 试制：40 / 0.8 → **50 元/kg**；盲评与偏差可读
3. V2/V3 历史包：同版 SOP、过敏原、食安签核、签收回读
4. A 店抽检可见本店发现且改版标 **V3**；B 不见 A 发现；C 越范围
5. V3 Gene 交接：仅主品项 / 业务版号 / 门店 / 生效停用；无成本 BOM；不表示上架
6. 店端「SOP / 食安 · 当前版本只读材料」进 history-packet；研发编辑仍走 `/sop`

## 只能看、不能提交（工程侧已证）

| 步骤 | 证据 |
| --- | --- |
| 门店打开 Gene 交接 | store_b → gene-handoff **403**（route probe / 权限） |
| C 店 history-packet / inspections | **403** + `out_of_scope` |
| 成本只读预览发布 | P0 replay：无发布按钮文案「确认发布」 |
| 编辑人食安自签 | 业务规则：食安路由挂 `recipe.rd.approve`；合成签核人为 `carl_rd_approver` |

Carl 业务验收：待本工程终态交付且入口在线后，由 Peter 安排一次性进行。
