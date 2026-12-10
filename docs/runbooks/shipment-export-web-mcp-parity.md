# 发货订货单 Excel：Web / MCP 两端一致配置

关联：Issue #87、PR #88、原工单 W2-261207-76896203。

## 现状（生产原生模板）

- 私有映射文件：`/etc/dailycheck-application/shipment_export_profile.json`（目录 0700）。
- Web unit：`BindReadOnlyPaths` 挂到 `/run/dailycheck-web/shipment_export_profile.json`，并注入
  `DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH`；专用 Web 组只读。
- MCP unit：`MCP_APPLICATION_KEYS` **不含**该键；渲染时拒绝把
  `DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH` 投影给 MCP（见
  `tests/test_native_application_environment.py::test_shipment_profile_mount_is_explicitly_web_only`）。
- 应用层：Web 与 MCP **共用** `blueprints/shipment_export.py`。MCP 进程若读不到映射文件，
  会稳定得到带「资料待补」的回落工作簿，业务行可解析，但外部映射字段与 Web 完整件不一致。

## 业务验收要求的正式口径

两端对**同一发货仓、同一已发批次**输出：

1. 相同原始文件名（含「资料待补」标记是否出现）；
2. 相同工作簿业务内容（表头与数据行；容器生成元数据不要求相等）；
3. 相同授权边界：仅租户内、发货 DC、归属订单与已发批次；越仓/无 `order.ship` 不回文件。

合成 Docker 验收入口：`scripts/shipment_export_same_entry_docker.py`
（同候选镜像挂载源码与合成库；Web+MCP 注入**同一**
`DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH`）。

默认 Web `5200` / MCP `5300` / 容器名 `dailycheck-shipment-export-accept` 可被占用；
现场验收须用环境变量换独立端口与容器名，例如：

```bash
export SHIPMENT_EXPORT_DOCKER_WEB_PORT=5320
export SHIPMENT_EXPORT_DOCKER_MCP_PORT=5330
export SHIPMENT_EXPORT_DOCKER_NAME=dailycheck-shipment-export-w2-76896203
```

公开证据只保留 `ok`、文件名、字节数、越仓拒绝码；凭据与 xlsx 路径留在私有目录。

### 同入口结算验收（本单重试）

1. **Docker 同入口**（上表环境变量）：complete 两端文件名/字节一致且无「资料待补」；incomplete 两端均带「资料待补」；越仓 Web 404、MCP `forbidden_warehouse`。
2. **Web 无头路径**：isolate-up 或等价会话在无头浏览器/HTTP 会话下可见「下载订货单 Excel」，下载为可打开 xlsx，跨 DC 拒绝。
3. **权限**：Web `order_ops` + 发货仓会话；MCP 绑定主体显式 `order.ship` 且仓在范围内；staff 同字节仅作对照，不扩大角色。
4. **不得**空提交、不得改共享发布门禁、不得复推已被 failed-head 钉住的旧 H。

## 正式配置方案（保持数据边界）

目标：MCP 与 Web 读取**同一受保护源文件**的只读投影，不把私有配置写入仓库或业务 PR。

| 项 | 建议 |
|---|---|
| 源文件 | 维持 `/etc/dailycheck-application/shipment_export_profile.json` |
| Web 投影 | 维持 `/run/dailycheck-web/shipment_export_profile.json` + Web 专用组 |
| MCP 投影 | 新增 `/run/dailycheck-mcp/shipment_export_profile.json`（或同源第二绑定） |
| 环境变量 | Web/MCP 均设 `DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH` 指向**各自**私有挂载路径 |
| ACL | 文件对 Web 组与 MCP 组均只读；目录仍仅 root 可遍历；不把路径写进 PR/聊天 |
| 授权 | 业务权限仍按现有：Web=`assert_ship_permission`；MCP=绑定主体显式 `order.ship` + 仓范围 |

不接受的做法：把映射 JSON 提交进仓库；放宽 token 通配；把 Web 专用组并进 MCP 主组。

## 独立变更路线（发布控制，非本业务 PR）

触及 `scripts/prod_agent/native_pipeline.py`、
`tests/test_native_application_environment.py`、必要时 relay 观测校验 —— 属于**发布控制 /
原生 unit 投影**维护，应开独立工单与独立 PR（例如
`chore/issue-87-shipment-export-mcp-profile-mount`），按 Owner 批准的受保护发布入口推进；
**不要**并入仅业务功能的 PR #88。

独立 PR 最小 diff 方向：

1. 允许 `MCP_APPLICATION_KEYS` 包含 `DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH`，值格式改为
   MCP 私有挂载路径正则（与 Web 路径并列校验）。
2. `render_unit(role=mcp)` 在观测到该键时增加 `BindReadOnlyPaths=源:MCP投影`。
3. 翻转/替换「MCP 不得挂载导出配置」的单测，并补「Web 与 MCP 均挂同一源、不同投影」断言。
4. 发布观察：两端各下载同一合成批次，文件名与映射字段一致；MCP 仍无 Web-only 业务键。

本业务 PR 继续只交付应用逻辑、合成验收入口与本说明；合并/部署/VPS 操作仍按原工单另核。
