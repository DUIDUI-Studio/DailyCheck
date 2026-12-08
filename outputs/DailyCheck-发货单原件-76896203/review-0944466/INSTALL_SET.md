# W2-261207-76896203｜0944466 在服三文件安装集合

权威哈希见同目录 `shipment-installed-authority-sha256.json`。

## 可安装（仅此三文件）

以现场已装哈希为基线，叠加 `shipment-installed-authority-overlay.patch` 后的审阅结果：

| 文件 | 角色 | SHA-256 |
|---|---|---|
| `scripts/prod_agent/native_pipeline.py` | overlay | `f93cc98b72c49c78eb0a75d7efc4f97bbad8cb18a916ac311622e53ce23f911e` |
| `scripts/prod_agent/native_prepare.py` | overlay | `4e1a7dfd6864e2121ef7d31cd024a084e57a0d528ecaf85d19af2906c73e4b6e` |
| `scripts/prod_agent/relay_pipeline.py` | overlay | `b45faa48162d825d40ce6f8add193f75895e67b256d8fad5e590d00d095303a5` |

## 禁止用 Git 覆盖（保留在服字节）

| 文件 | SHA-256 |
|---|---|
| `scripts/prod_agent/relay_vps.py` | `4e6534433dfc99bc6e1fd60108ce31c8c114c25dd93b6c42b0583988b1ab73d6` |
| `scripts/prod_agent/relay_git.py` | `97d0f054bd45ed0338571146fcbc91cd86edd4420e86207c4504e558cdc3a5fe` |
| `scripts/prod_agent/relay_protocol.py` | `d2e9284ed617feb28514cb65594519fda5dafb52ae6ec73ac03da49d0156c1ac` |
| `scripts/prod_agent/release_docs.py` | `f1651cda9c987b6c8446ac0522b33d8697f803145f4f5488efe2b7bc0b3b5010` |
| `scripts/prod_agent/native_ports.py` | `59917b418a7abbd52bde3f691624c400542811154dae1c6d89b65c830b4d9826` |

在服 `relay_vps` 含 `dispatch_readiness`、写入围栏与独立 `runtime_base`（profile / 文档历史核验）。不得用缺少这些能力的 Git 树版本覆盖主机。

## 回退核对要点

- 旧基线观察身份摘要：未开 MCP 发货投影时，`live_route` 身份**不含** `shipment_profile_sha256`。
- stockout：对象不可读时 `_stockout_release` 失败关闭（`stockout object lookup failed`），不用裸 `ls-tree` 假阴性。
- 订单变更：继续按 `mcp_order_changes_releases` ∩ `{head, runtime_base}` 批准；回退到已批准的 `runtime_base` 时 MCP 订单变更许可仍可保留。
- 现网只读态（`production-release-state-readonly.json`）：`deployed` / `live_runtime_base` = `a641049…`，配置 `head` = `095b8a0…`。

## 启用补丁（路由锁并存，本轮）

MCP 发货投影启用后主组仍为独立 MCP GID，但 setpriv 使用既有应用组
`--groups=<app_gid>`（现网 988）保留对 `root:app_gid` `0710` 目录下
`routing-writes.lock` 的遍历；目录模式、无 ACL、Web `0440` 配置与额外文件仍拒绝。
勿把目录放宽为更宽 mode，勿给 MCP 附加 Web GID。

## 启用锁并存增量（本轮候选）

在已审阅三文件 overlay 之上的精确增量 SHA-256：

| 文件 | SHA-256 |
|---|---|
| `native_pipeline.py` | `f0b14ed7e8b8b970a81a0131cfb93bc9dd3e8e809783d3f376f17f3245cec7a2` |
| `native_prepare.py` | `16f38fc2e6d9b07ade85c878260249eb740784e62266f1e2a32f9e9535fa5fcf` |
| `relay_pipeline.py` | `7d8bf8b3af19299295d1a051dcaea242a9faf10c43c7896bf67ee9f140f48bc3` |

仍禁止覆盖在服 `relay_vps` 等 preserved 同伴。

## 观察附加组增量（本轮）

`SystemdObserver` 必须随启用投影识别 MCP 精确附加组 `{app_gid}`。本轮可安装集合扩展为：

| 文件 | SHA-256 |
|---|---|
| `native_ports.py` | `ae42101a5faf2c4b910dee96a6c659c561dd54e0e4bdc9f1f149fc7eee0e99aa` |
| `relay_pipeline.py` | `bea4b1b3d9cf926cc232de76ef1ce6f276aeba5055bca211b0bb6a53b42aeb65` |

`native_pipeline.py` / `native_prepare.py` 仍用上一轮锁并存 SHA（主组+`--groups` 渲染未改）。默认 Web/未启用 MCP 仍要求空附加组。

## 首次启用在服绿组（本轮）

`observe_processes` 区分承流旧绿与执行中候选绿。可装：

| 文件 | SHA-256 |
|---|---|
| `native_ports.py` | `9b6c1934f4c022bbb9ff59aade46aa6d860d4a0af73ab937a6672f59398eccd0` |

## 切流前转正观察时序（本轮）

`candidate-standby` 只表示 promote 后、switch 前：蓝仍承流，绿已是应用 UID /
正式源库 / `DRY_RUN=false`。隔离预览仍由 verify / 转正前检查负责。可装增量：

| 文件 | SHA-256 |
|---|---|
| `relay_pipeline.py` | `bdaa47f891d08db6556a7ce117273800ab804b2e8c4eae7a3acd4ef7905bb2aa` |

`native_ports.py` 仍用首次启用 SHA；禁止覆盖在服 `relay_vps`
（`4e6534433dfc99bc6e1fd60108ce31c8c114c25dd93b6c42b0583988b1ab73d6`）。
