# 研发中心整改 — 复用范围与基线核对

工单：W2-261130-6F829AF1 / 子单 W2-261130-B2FF7E6D  
工作树：`rd-center-remediation-20261130` · 分支 `feat/rd-center-remediation-20261130`  
基线 HEAD：`26ae90f970575e2a9624a42d79f32be6789d38a1`（与生产 #55 第 46 代一致）  
核对日：2026-11-30 · 协调者：Cursor Auto（Eric V2 #73）

## 1. 旧本地候选（只读对照，未改动）

| 项 | 值 |
|---|---|
| 路径 | `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-mcp-first-phase-20261118` |
| 分支 | `feat/rd-mcp-first-phase-20261118` |
| HEAD | `aa565072e01dfd3d09618344d29a0151ad48371e`（**早于**现行基线） |
| 状态 | 大量未提交改动 + 未跟踪 RD MCP 模块；**不作本组合验证证据** |
| 旧证据 | `docs/integrations/dailycheck-mcp/rd-first-phase/acceptance.md`（绑定旧候选字节，不可沿用） |

### 旧候选新增/改动（相对其自身 HEAD，未并入 main）

- 新增：`db/rd_mcp.py`，`mcp_server/service/rd/{recipes,calculations,prices,releases,common}.py`，`mcp_server/protocol/tools/rd.py`，`tests/mcp_server/test_protocol/test_rd_http.py`
- 改动：`registry` / `auth` / `server` / 契约文档等，引入 `rd_recipe_*` 工具族
- 语义亮点（可作**设计参考**）：缺价≠真零、冻结取价、CAS 草稿、独立批准票据、逐店失败重试、DRY_RUN、同族发布锚点

### 与现行基线的关系

- 现行在服注册表：**无** `rd_recipe_*`（本工作树 `registry` 实测确认）。
- 现行 Web 已具备：RD 仓基料/出品、草稿、`recipe_versions` 历史、双价字段（`unit_cost`/`selling_price`）、`publish_version` 逐店 success/failed 记录。
- 旧候选相对现行 main 的 tracked diff 还夹杂路由/WMS/policy 等无关删减（因其起点过旧），**整树 cherry-pick 成本高、冲突面大**。
- **本轮沿用决策**：不整体移植 MCP `rd_*` 首期。P0 优先在现行 Web/`recipe_cost*`/`publish_recipe*` 上补齐 Carl 已证实缺口；旧候选仅复用**语义与测试思路**（缺项结构、冻结口径、逐店重试/回读），代码按需摘抄到 pure 层而非复制未提交树。

## 2. 基线算术探针（本工作树，合成，非业务数据）

| 场景 | 现行行为 | 相对 C2 期望 |
|---|---|---|
| `unit_cost=None` | `_safe_decimal` → 0.00，行成本 0 | **缺口**：缺价伪装成零价，低估 |
| `unit_cost=0` | 行成本 0 | 真零可算，但与缺价不可区分 |
| 批成本 40 / 出成 0.8 kg | pure 层**无**「可用出成→单位成本」字段；仅 BOM 批成本与 `output_qty` 克出成 | **缺口**：50 元/kg 口径需显式可用出成/单位成本 API |
| `output_qty=0` 被出品引用 | `per_unit_*=0`，引用行成本归零 | **缺口**：零出成仍给出可用单位成本（低估） |
| `gram_per_unit` 空/0 | 用量按库存单位计，可严重高估 | **缺口**：缺换算未标缺项 |

## 3. 发布与权限（代码初读，待夹具实测补强）

| 能力 | 现行 | P0 期望 |
|---|---|---|
| 草稿→发布 | `status=='draft'` 即可由平台超管发布 | 需独立批准/冻结门闸 |
| 逐店结果 | `recipe_publish_event_warehouses` success/failed | 已有写入回执 |
| 失败重试 | 未见「仅失败店」专用 API | 需补 |
| 门店实际采用回读 | 回执确认目标写入；业务采用/签收未建模 | 需可读回仓内现行配方版本 |
| 试制/感官 | Web 配方域未发现 | P1 |
| 成本总览 | `report.cost.view` | 保留 |
| 草稿编辑/发布 | `require_platform_admin` | 需拆分受限研发读 vs 改 vs 批 vs 发 |

## 4. 制品依据

- Carl 方案：`A-a117eb15d90844da95865fad50e11041`（本地副本 `…/carl-casper-gelato-rd-2/outputs/DailyCheck-研发中心能力核验与整改方案.md`）
- Peter 现状：`A-353a425453b240e78704efe0221e1e74`（经 Carl 方案引用；Orca artifacts list 对本账号为空，以方案内嵌核对为准）

## 5. 约束

- 仅开发/测试；合成身份/价格/配方/三店；不碰真实业务数据、不发凭据、不改生产权限、不申请 merge/发布。
- 旧工作树与会话保持只读、不改动。
