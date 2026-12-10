# MCP Agent 权限设计（修正版 · 选项 A）

> 状态：**设计锁定（D0 文档）** · 2026-12-10  
> 拍板：三维授权 + 与 Web 共用权限词汇；执法面采用 **工具注册表直挂 `permission_codes`**（选项 A），path 保留给审计与存量 legacy。  
> 查表：[`PERMISSION_MATRIX.md`](PERMISSION_MATRIX.md) / [`PERMISSION_MATRIX.json`](PERMISSION_MATRIX.json)  
> 本期**不改运行时**；Phase B/C 另开工单。

---

## 1. 问题与根因

管理员给 Agent 开权时经常漏一项、再补工单。根因**不是**「path 颗粒度粗到盖不住单工具」——54 个工具的 `AccessContract` 路径已一一对应、互不重复，现有 path ACL 理论上可以控到单工具。

真正反复补单的原因：

1. **签发界面/手册用通配符**（如 `/api/v1/store-orders/*`），按「域」一把开，而不是按动作勾选；新人无法从业务名反查该开哪条 path。
2. **第二层常被漏**：订单 / 入库 / 品项生命周期写工具还要求 `bound_actor` 本人在目标仓持有对应权限点。Token path 开对了、人缺 `order.ship` 等，照样 `forbidden_actor_permission`。
3. **`permission_codes_json` 列已存在但 MCP 运行时未读**；`permission_routes` 空表。分配心智仍停在手填 path。

因此权限表每一行必须同时写清：**token 要什么点**、**操作者要什么点**、**是否绑操作者**、**仓范围语义**。

---

## 2. 三轴授权模型

| 轴 | 含义 | 存哪 | 纪律 |
|---|---|---|---|
| **能力点** `permission_code` | 业务动作：读 / 建 / 审 / 发 / 收 / 改 / 回滚… | 新签发：`agent_tokens.permission_codes_json` | 读写改分列，禁止 `*` path 作为主签发面 |
| **仓范围** | 哪些仓可操作 | `allowed_warehouse_codes_json` | 写禁止 `null` 全仓；矩阵注明 `global` / `caller_args` 例外 |
| **操作者** | 写落谁名下 + 人侧 RBAC | `bound_actor_id` | **仅当该工具现状要求绑定时**强制；见 §4 |

读/写/改编进 `domain.action`（如 `order.view` / `order.create` / `order.change`），不是第三套枚举。签发包显式列出读点，**不**隐式「给了写就推断全读」。

策略类工具（`wms_document_lines` / `production_consumption` / `routing_*`）继续走 **policy preset**（字段掩码 + 绑定动作），不塞进经典 token 的权限点展开；矩阵 `token_kind=policy`。

---

## 3. 词汇表（与 Web 共用，不另建 MCP 第二套名字）

- 复用 [`permissions_manifest.py`](../../../permissions_manifest.py) 的 `PERMISSION_CATALOG`。
- 实施时**新增**矩阵 JSON 里的 `new_permission_codes`（约 22 个读点 / 订单变更 / canonical 动作拆分 / WMS / routing / 生产耗料 / lifecycle 读）。
- `admin.canonical.manage` 仅作过渡超集；MCP 细粒度签发用 `canonical.create|update|claim|…`，勿再当唯一写闸。
- 尚无 MCP 工具的 Web 能力（盘点、配方、报表、通用品项 CRUD、平台管理等）在矩阵 `reserved_web_codes` 标 `mcp_exposure=none`，只预留名字，不假装已有工具。

### 3.1 `order.change` 的双层语义（重要）

| 层 | 点 | 用途 |
|---|---|---|
| Token | `order.change` | 允许调用变更预览 / 提交 / 撤回工具 |
| 操作者 | `order.approve` | 现行代码与 runbook：变更范围上的来源仓均须持有审批点 |

人侧若也要拆出独立的「变更权」，需改角色包与服务层，**不在 D0/本期**。

---

## 4. 现状写工具与 `bound_actor`（按代码事实标注）

**要求绑定**（token ∩ actor 同时满足）：

- 门店订单写：`store_order_review|ship|receive|create|change_*`（含 `change_preview`）
- 采购到货：`purchase_receive`
- 品项生命周期写：`item_lifecycle_create|update|set_source|publish|set_orderable|delist`

**不要求绑定**（以 token 身份执行，矩阵 `needs_bound_actor=false`）：

- `restock_create`、`outbound_create`、`outbound_rollback`
- 全部 7 个 canonical 写工具

其中 `canonical_create|update|resolve_conflict` 为 **global**（不按 token 仓过滤）；`canonical_fanout` 为 **caller_args**（调用方自带目标仓，**不受** token 仓白名单约束）。若要把这些统一成「显式仓 + bound_actor」，属**运行时行为变更**，须单独拍板与工单，D0 只如实标注。

---

## 5. 执法设计（选项 A · Phase B）

相对 2026-10-12 ADR-004「MCP 与 Web 共用 `permission_routes` 展开 path」的增量决定：

> **MCP 主执法**：`ToolRegistration.permission_codes`（与工具同文件登记）→ `auth` 在 `tools/call` 校验 token 的 `permission_codes_json` 是否覆盖该工具所需点。  
> **path**：签发时仍可展开写入 `allowed_*_paths_json` 便于审计与双读过渡；存量 `permission_codes_json IS NULL` 永久走 legacy path。  
> **Web**：继续用 `ROUTE_MATRIX` / 将来的 `permission_routes`；不要求 MCP 绕 path 表再匹配一遍。

```mermaid
flowchart TB
  Call[tools/call] --> Resolve[resolve_ctx]
  Resolve --> Kind{token_kind}
  Kind -->|policy| Policy[BoundPolicy action + fields]
  Kind -->|classic| Codes{permission_codes_json?}
  Codes -->|非空| ToolCodes[registry 工具所需 permission_codes ⊆ token]
  Codes -->|NULL| Legacy[legacy allowed_*_paths_json]
  ToolCodes --> Wh[check_warehouse / 工具自有仓语义]
  Legacy --> PathMatch[path_matches AccessContract]
  PathMatch --> Wh
  Wh --> Write{needs_bound_actor?}
  Write -->|是| Actor[bound_actor + 人侧权限点]
  Write -->|否| Exec[执行]
  Actor --> Exec
  Policy --> Exec
```

要点：

1. 新工具漏填 `permission_codes` → CI（扩展现有 `scripts.mcp_contracts`）失败。
2. 矩阵 / 文档由 registry 生成，**禁止**长期手维第二份 `MCP_TOOL_GRANTS` 平行表（D0 的 JSON 是种子；B1 起改生成）。
3. Bot 批准池不变（[`bot/tool_contract.py`](../../../bot/tool_contract.py)）；矩阵列 `bot_approved` 仅标注。
4. 经典写不得依赖 env `DAILYCHECK_MCP_TOKEN` 旁路；policy-only 不得混进经典包。

---

## 6. 查表签发流程

1. 定任务 → 打开 [`PERMISSION_MATRIX.md`](PERMISSION_MATRIX.md) → 优先选 **签发包**。
2. 定仓白名单（写：显式列表）。
3. 若包/工具 `needs_bound_actor=true`：选 `bound_actor`，确认其人仓角色包已含 **操作者权限点**（常见漏项）。
4. 签发：写 `permission_codes_json`（Phase B UI/CLI）；过渡期可同时写出展开 path。禁止以手填零散 path 作为常规流程（调试 legacy 除外）。

常用包见矩阵「签发包」节：`mcp_ops_readonly` / `mcp_order_ops` / `mcp_inbound` / `mcp_item_lifecycle` / `mcp_canonical_admin` / `mcp_wms_readonly` / 三个 policy 包。

### 6.1 Runbook 改写清单（Phase B 文档工单）

| 手册 | 改写 |
|---|---|
| [`gene-order-ops-issuance.md`](../../runbooks/gene-order-ops-issuance.md) | path 通配 → 包 `mcp_order_ops`；双层表（token / actor）；变更 = `order.change` + 人 `order.approve` |
| [`gene-inbound-issuance.md`](../../runbooks/gene-inbound-issuance.md) | → `mcp_inbound` |
| [`gene-item-lifecycle-issuance.md`](../../runbooks/gene-item-lifecycle-issuance.md) | → `mcp_item_lifecycle`；禁止附带 canonical 写 |

---

## 7. 颗粒度与敏感度

- 默认最小权限；敏感/critical（审批、回滚、扇出、停订、主数据写）签发需更高审批口径（文档约定，不做审批引擎）。
- 禁止混装：policy 工具 ≠ 经典 path 包。
- Bot 不从动态发现扩权。

---

## 8. 实施分期

| 阶段 | 内容 | 状态 |
|---|---|---|
| **D0** | 本设计 + 54 行矩阵 + 签发包 + ARCHITECTURE 指针 | ✅ |
| **B1** | catalog 扩点；`tool_grants`→registry；`auth` 双读（codes 优先 / NULL legacy）；grants/矩阵一致性进测试 | ✅ 同 PR |
| **B2** | `agent_tokens` UI/CLI：`--package` / 权限点；展开 path 审计 | ✅ 同 PR |
| **C** | 新 token 默认禁纯 path（`--allow-path-only` 逃生）；registry↔grants↔矩阵测试门禁；runbook 指向包名；不改钉死 producer 闭包（`scripts/ci/*`、`scripts/mcp_contracts.py`） | ✅ 同 PR |

**明确不做（本期）**：改写工具是否强制 `bound_actor`、收紧 canonical fanout 仓约束、人侧拆分 `order.change`、自定义角色 CRUD、审批引擎。

---

## 9. 已拍死决策

1. 分配以**权限点**为准；与 Web 共用词汇；不另建 MCP 专用第二词汇表。
2. MCP 执法走 **工具 → permission_codes**（选项 A）；path 为审计/legacy。
3. 读与写可拆；订单变更 token 层与审批拆开；canonical 写拆到动作级。
4. 矩阵同时列 token 点与 actor 点；按代码标注 `needs_bound_actor` / 仓语义。
5. 策略工具独立通道；存量 token 兼容；无 MCP 的能力只预留点。
