# DailyCheck — 轻量库存管理系统

> **每次 session 启动按顺序先读**：
> 1. [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — **项目技术架构图（系统拓扑/数据/模块/请求生命周期/鉴权/MCP/业务领域/部署/PWA/测试/约定）**。改动任何子系统前必须先读。
> 2. [`docs/DEV_ENV.md`](docs/DEV_ENV.md) — 记录了当前 dev 环境的部署方式(wdg-systemd 容器)、入口、调试命令和已知坑。错误的部署模型会导致走错方向(例如以为有独立 Dockerfile)。
> 3. [`docs/agent-framework/workflow.md`](docs/agent-framework/workflow.md) — **Dev/Prod/Owner 三方协作工作流（权威口径）**：角色分工、push/merge 政策、PR 模板与门禁、蓝绿部署、应急。任何提交代码 / 提 PR / 部署动作前必须对齐。
> 4. 全局执行政策 `~/.agents/AGENTS.md` 与模型策略 `~/.agents/skills/orca-model-routing/{SKILL.md,routing.json}`；项目不再维护独立模型编排文档。

## 协作工作流速记（细节以 workflow.md 为准）

- **角色**：Dev Agent = 开发/测试/提 PR（**不 merge**）；Prod Agent = merge 判定 + 蓝绿部署；Eric = 需求拍板 + 红线。
- **push 已放开**（2026-10-15）：普通 push 不需 Eric 事先确认（hook 恒 exit 1，用 `git push --no-verify` 是既定姿势）；`--force`/删远程分支/改保护规则仍需确认。
- **提 PR 必含三段**（`check_reports.py` 门禁强制）：`## 报告 1/4`（R 表 ❌ 待填全消解）+ `## Checklist` + `## 生产侧事项`（只写规范流程粒度，不写操作脚本）；body 全文禁字面「❌」字符。
- **红线**（须 Eric 拍板）：扩张 `tests/known_failures.txt`、改 CI workflow、改分支保护、删 ARCHITECTURE 铁律、改 workflow.md 自身。
- **汇报必须给 PR 终态**（Eric 硬要求，2026-10-19）：任务收尾回复**必须显式写清三件事** —— ① PR 是否已合并（给出 PR 号 + merged/仍 open）；② 对应 issue 是否已关闭；③ CI 与部署是否成功（未部署/部署中要说明卡在哪一步、何时有结论）。禁止「已交付，等 CI」这类看不出终态的表述。

## 技术栈
- **后端**: Flask 3.1.1 + Python 3.10+
- **数据库**: SQLite（`master.db` 全局 + `db/warehouses/*.db` 每个仓库独立文件）
- **前端**: Jinja2 模板 + 原生 CSS（移动端优先，约 1235 行）+ PWA（Service Worker + manifest）
- **生产服务器**: Gunicorn 23.0.0（2 workers, port 8080）
- **MCP 服务器**: Python MCP SDK + Starlette + Uvicorn（支持 stdio 和 HTTP/SSE 两种模式）
- **测试**: pytest
- **Lint**: Ruff（target Python 3.10, line_length=100, 规则 E/F/W/I/B/UP）
- **部署**: 生产 = Prod Agent 蓝绿部署（VPS 蓝绿双机 + nginx 切流）；CI 只做门禁（自动部署已禁用）

## Dev 环境（在 wdg-systemd 容器里）

dev 跟生产路径不同 — 本地不跑独立 Docker 容器,而是部署到 `wdg-data-foundation` 项目里的
`wdg-systemd` 容器,跟 WDG UI / Portal / Agent 一起在同一个 docker network 上,方便联调。

| 项 | host 路径 | 容器内路径 |
|---|---|---|
| 源码 | `~/Documents/GitHub/DailyCheck/` | `/opt/dailycheck/` (bind mount) |
| DB | `./db/master.db` + `./db/warehouses/*` | 同上 (bind mount, 同一份 SQLite 文件) |
| Flask | http://localhost:8080 | systemd `dailycheck-app.service` |
| MCP   | http://localhost:5100 | systemd `dailycheck-mcp.service` (Bearer `dev-mcp-token-for-testing`) |

**启动 / 重建**:
```bash
# 容器外 — 启动 wdg-systemd 容器 (首次或改了 docker-compose.yml)
cd /Users/ericmr/Documents/GitHub/wdg-data-foundation
docker compose up -d systemd-stack

# 容器内 — install DailyCheck 的 unit (容器重建后会丢, 跑一次恢复)
docker exec wdg-systemd bash /opt/dailycheck/scripts/install-in-wdg-systemd.sh
```

**日常调试**:
```bash
docker exec wdg-systemd bash -c 'systemctl status dailycheck-app dailycheck-mcp'
docker exec wdg-systemd bash -c 'systemctl restart dailycheck-app'   # 改 unit 后用
docker exec wdg-systemd bash -c 'journalctl -u dailycheck-app -f'
```

**live reload**: Flask 用 `--debug` 模式,改 `app.py` / blueprint 自动 reload,不需要 systemctl restart。

**standalone 启动**(仅当不想用 wdg-systemd 时,例如 lint/checkout 自检):
```bash
flask --app app run --host 0.0.0.0 --port 5001 --debug
RUNAPP=1 python3 app.py                                                # 等价
flask mcp                                                              # MCP stdio 模式
python3 -m mcp_server --transport http                                 # MCP HTTP 模式
```

## 目录结构
```
app.py                     # Flask 应用工厂（create_app），注册蓝图、过滤器、CLI
config.py                  # 路径配置、固定品类、角色等级
permissions.py             # 基于角色的访问控制（login_required, require_role）
cli.py                     # Flask CLI 命令（init-master, create-user, assign-role, clone-warehouse, mcp 等）
db/
  __init__.py              # 数据库连接（get_master_db / get_warehouse_db）、DDL 定义
  clone.py                 # 仓库目录克隆
  migrate.py               # 旧版 inventory.db 迁移
  import_items.py          # CSV 导入库存品
blueprints/                # 14 个功能模块
  auth.py                  # 登录/登出/仓库选择，before_request 钩子
  core.py                  # 仪表盘/首页，品类管理
  items.py                 # 库存品 CRUD，库存视图，低库存预警
  stocktake.py             # 盘点（开始盘点 → 填写数量 → 提交/回滚批次）
  restock.py               # 入库/补货申请
  outbound.py              # 出库申请（创建/提交/回滚）
  production.py            # 生产录入（产品 BOM 定义 + 生产批次 + CSV 导入导出）
  reports.py               # 入库/出库报表
  users.py                 # 用户管理
  import_items.py          # CSV 导入库存品
  forecast.py              # 需求预测（含定时调度器）
  procurement.py           # 采购建议
  notifications.py         # 应用内通知
  agent_tokens.py          # Agent 令牌管理
  consumption.py           # 消耗分析
  _helpers.py              # Jinja2 过滤器与模板上下文
mcp_server/                # MCP 协议服务器
  __main__.py              # CLI 入口
  main.py                  # Starlette 应用（SSE + health + JSON-RPC）
  agent_mpc_pure.py        # 路径匹配逻辑
  protocol/                # MCP 协议层（server.py + tools/）
  data/                    # 数据访问层（unit_of_work.py, master.py, warehouse.py）
  service/                 # 业务逻辑层（auth, inventory, inbound, outbound, consumption, forecast, procurement）
  infra/                   # 基础设施（errors.py, access_log.py）
templates/                 # 27+ 个 Jinja2 模板（移动端优化）
static/
  style.css                # 移动端优先 CSS
  sw.js                    # Service Worker（离线缓存）
  manifest.webmanifest     # PWA 清单
  offline.html             # 离线回退页
tests/                     # 约 27 个测试文件
  conftest.py              # 测试夹具（logged_client, staff_client, helper 函数）
  mcp_server/              # MCP 服务器测试
  test_forecast_pure.py    # 预测逻辑测试
  test_forecast_route.py   # 预测路由测试
  test_forecast_scheduler.py
  test_procurement_pure.py
  test_procurement_route.py
  test_notifications_pure.py / test_notifications_route.py
  test_outbound_*.py       # 出库测试
  test_stocktake_*.py      # 盘点测试
  test_items_route.py      # 库存品路由测试
  test_production_grams.py # 生产克重转换测试
  test_import_items_*.py   # CSV 导入测试
  test_clone_warehouse.py  # 仓库克隆测试
  test_grams_to_stock.py   # 克重转换测试
  test_inventory_daily_avg.py
  test_summary_*.py        # 报表测试
  test_restock_delete_rollback.py
  test_nav_integration.py
  test_warehouse_categories_in_clause.py
  test_category_consumed_fix.py
scripts/
  sync_revenue.py          # 每日营收同步脚本（可能为 cron 任务）
docs/
  mcp-configuration.md     # MCP 配置文档
  superpowers/             # 开发计划文档
```

## MCP 服务器（56 个工具）

权威登记：`mcp_server/protocol/registry.py`；完整生成台账与实调输出契约见
[`registry.md`](docs/integrations/dailycheck-mcp/registry.md) / `registry.json`。
`python -m scripts.mcp_contracts --check` 校验56项与实现/生成文档，外部 `tools.json`
明确仅19项；Bot批准池仍22项，七项canonical写、品项生命周期写与 Gene 入库写禁止Bot执行。

通过 Model Context Protocol 提供 AI Agent 数据访问能力。支持两种传输模式：
- **stdio**: 本地 Claude Code 使用（`flask mcp`）
- **HTTP/SSE**: 远程 Agent 通过 TCP 端口（`python3 -m mcp_server --transport http`）

| 工具 | 功能 |
|------|------|
| `warehouse_list` | 列出 token 可见的仓库（code + name） |
| `items_list` | 列出仓库所有库存品 |
| `items_detail` | 单个库存品详情 |
| `movements_list` | 近期库存变动流水 |
| `restock_create` | 创建入库记录 |
| `restock_list` | 列出入库记录 |
| `purchase_receive` | 采购到货入账（源单行/批次/绑定操作者；同事务入账） |
| `internal_receive` | 按仓按渠道内部普通入库（独立权限；服务端操作者；无副作用预览；复用普通入库事务） |
| `outbound_create` | 创建出库申请（扣减库存） |
| `outbound_list` | 列出出库申请 |
| `outbound_rollback` | 回滚出库申请 |
| `warehouse_consumption` | 按品类汇总消耗 |
| `item_consumption` | 单品消耗统计（7天/30天/月度） |
| `item_forecast` | 单品需求预测 |
| `procurement_store` | 店铺采购建议 |
| `procurement_hub` | 全仓库采购建议 |
| `canonical_list` | 列品项主数据 |
| `canonical_detail` | 单条主数据详情（+ 别名 + 跨仓绑定） |
| `canonical_categories` | 主数据品类清单 |
| `canonical_fanout_targets` | 扇出目标仓候选 |
| `canonical_conflicts` | 未裁决的主数据冲突 |
| `canonical_fanout_event` | 扇出事件流水 |
| `canonical_create` | 新建主数据 |
| `canonical_update` | 更新主数据可编辑字段 |
| `canonical_claim` | 仓内 items 行认领到主数据 |
| `canonical_unclaim` | 解绑 items 行与主数据 |
| `canonical_fanout` | 主数据字段扇出到多个仓 |
| `canonical_resolve_conflict` | 裁决主数据冲突 |
| `canonical_set_binding_active` | 按仓启停 items 绑定行 |
| `store_order_list` | 列门店订单（只读；可按仓库/状态/分页过滤） |
| `store_order_detail` | 单张门店订单详情（只读；头 + 明细 + 发货 + 收货 + 状态历史） |
| `store_order_shipment_export` | 已发批次订货单 Excel 原件（base64；显式 order.ship；与 Web 同源） |
| `store_order_review` | 审核门店订单（批准/拒绝；须覆盖全部参与仓） |
| `store_order_ship` | 按行来源仓发货（op_no 幂等） |
| `store_order_receive` | 按行收货入账（收货仓 order.receive；op_no 幂等） |
| `store_order_create` | 创建门店订货或总仓调货 |
| `store_order_change_submit` | 提交订单变更申请（不接受） |
| `store_order_change_preview` | 只读预览订单变更、金额和运费 |
| `store_order_change_detail` | 读取变更方案状态与逐行操作 |
| `store_order_change_withdraw` | 幂等撤回待确认的变更方案 |
| `item_lifecycle_list` | Gene 品项生命周期：列主数据 |
| `item_lifecycle_detail` | Gene 品项生命周期：详情与范围内绑定 |
| `item_lifecycle_create` | Gene 品项生命周期：新建主数据（无价格） |
| `item_lifecycle_update` | Gene 品项生命周期：更新白名单字段；显式仓可同步已绑定分类与受限定价（#75） |
| `item_lifecycle_set_source` | Gene 品项生命周期：唯一来源仓映射 |
| `item_lifecycle_publish` | Gene 品项生命周期：发布到目标门店 |
| `item_lifecycle_set_orderable` | Gene 品项生命周期：切换可订（不改 is_active） |
| `item_lifecycle_delist` | Gene 品项生命周期：门店下架（仅 is_orderable） |
| `wms_stock_list` | 外部 WMS（朴宇冷库）本货主当前库存明细（只读） |
| `wms_stock_summary` | 外部 WMS 本货主分仓汇总（只读） |
| `wms_documents_list` | 外部 WMS 本货主出入库单据（只读） |
| `wms_document_lines` | 朴宇冷库（1）本货主原单明细（仅 StreamableHTTP 独立策略令牌） |
| `production_consumption` | 按授权门店、北京时间日/周读取生产耗料计数和可追溯原始行（仅绑定策略的 StreamableHTTP） |
| `routing_item_status` | 按 Gene 精确策略查询主品项、授权仓绑定、路由和模式 |
| `routing_pause_item` | 核实无可配量后暂停原仓新订货 |
| `routing_restore_item` | 按暂停记录和新可配确认恢复原仓 |

门店订单只读域（Issue #73）：`store_order_list` / `store_order_detail` 走路径级 ACL
（`GET /api/v1/store-orders`、`GET /api/v1/store-orders/<id>`），token 的
`allowed_read_paths` 需覆盖 `/api/v1/store-orders`；仓库范围按「门店仓或总仓任一命中
`allowed_warehouses` 即可见」。

认证方式：Bearer Token（环境变量 `DAILYCHECK_MCP_TOKEN`）或 `agent_tokens` 表票据验证，支持路径级别的 ACL 和仓库范围权限。

## 核心业务规则
- **固定品类**: 包材、辅料、调味酱、调味酱 分、风味奶浆、乳制品、生产消耗品、生产工具、冰激凌成品（共 9 个，不可增删）
- **安全库存**: 每个库存品可设 safety_stock，低于时触发预警
- **库存品删除保护**: 存在关联业务记录（入库/盘点/补货）的库存品不可删除
- **入库回滚**: 删除入库记录时会自动回滚对应库存
- **产品与 BOM**: `products` 表独立于 `items`，产品不入库不产生库存；生产录入时若任一原料库存不足则硬性拦截
- **盘点流程**: 开始盘点 → 进入盘点会话 → 填写盘点数量（可留空）→ 提交生成批次 → 支持回滚批次
- **出库回滚**: 支持回滚出库申请，恢复库存
- **需求预测**: 后台定时调度器运行预测，带锁机制防止并发，支持失败计数追踪
- **采购建议**: 基于消耗速率、覆盖天数、安全库存、在途数量计算建议采购量

## 角色与权限
| 角色 | 等级 | 说明 |
|------|------|------|
| `staff` | 1 | 普通员工 |
| `manager` | 2 | 经理 |
| `admin` | 3 | 仓库管理员 |
| `viewer` / `finance` / `order_ops` / `item_ops` | — | 旁支包（rank 空；订单或品项生命周期专属） |
| `is_admin` | — | 平台管理员（全局绕过仓库角色检查） |

权限装饰器：`@require_login`、`@require_role(min_role)`、`@require_platform_admin`

## 测试相关
```bash
# 运行全部测试
pytest

# 运行特定测试文件
pytest tests/test_forecast_pure.py -v

# 运行 MCP 测试
pytest tests/mcp_server/ -v
```

测试夹具在 `tests/conftest.py` 中可用：
- `logged_client`：临时数据库 + 管理员 session
- `staff_client`：临时数据库 + staff 角色
- `_seed_item`、`_seed_outbound`、`_seed_production_consumption` 等辅助函数

## CLI 命令
| 命令 | 功能 |
|------|------|
| `flask init-master` | 初始化 master.db 数据库 |
| `flask create-warehouse <code> <name>` | 创建新仓库 |
| `flask clone-warehouse <src> <new> <name>` | 克隆仓库目录（含品类、库存品、产品、BOM） |
| `flask create-user <username> <password>` | 创建用户（`--admin` 创建平台管理员） |
| `flask assign-role <username> <warehouse_code> <role>` | 分配仓库角色 |
| `flask list-users` | 列出所有用户及其角色 |
| `flask bootstrap` | 一键初始化（创建 master.db + 管理员 + 第一个仓库） |
| `flask mcp` | 启动 MCP 服务器（stdio 模式） |
| `flask create-agent-token <name>` | 创建 Agent 令牌（支持 `--read-paths`、`--write-paths`、`--warehouses`） |

## 部署
- ⚠️ **自动部署已禁用**（2026-10-11 Eric 拍板）：push 到 main **不**触发部署，deploy job 仅 `workflow_dispatch`。生产发版走 Prod Agent 蓝绿流程（见 `docs/agent-framework/workflow.md` §五）。
- 旧的手动部署流程（tar → SSH → 重启 gunicorn）已被蓝绿部署取代，仅作应急参考
- 数据库文件（`master.db`、`db/warehouses/*.db`）保留在服务端，不随部署推送

## 环境变量
| 变量 | 说明 |
|------|------|
| `DAILYCHECK_SECRET_KEY` | Flask secret key |
| `DAILYCHECK_MCP_TOKEN` | MCP HTTP 模式 Bearer Token |

## 提交前验证
1. **必读 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)** —— 改子系统前先看，确认你对设计的理解与文档一致
2. 测试通过：`pytest`
3. Lint 检查：`ruff check .`
4. 关键页面可访问：`/`、`/items`、`/stock-in`、`/stocktake`、`/restock`
5. 盘点流程可走通
6. 不提交运行时文件：`.venv/`、`*.db`、`*.log`、截图/PW 调试文件

## 架构文档同步（铁律）
- 任何 commit 触及 `blueprints/` / `db/` / `mcp_server/` / `app.py` / `config.py` / `permissions.py` / `templates/` / `static/` / `tests/` / `.github/workflows/` / `deploy/` / `scripts/` 时，**必须**在同一 commit 内更新 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 对应章节。
- 门禁脚本：`scripts/git-hooks/pre-commit`（已装到 `~/.workbuddy/git-hooks/`）。触及子系统但 `docs/ARCHITECTURE.md` 未在同 commit → **拒绝 commit**。
- 辅助工具：`python scripts/arch_touched_sections.py` —— 基于 `git diff --cached` 提示本 commit 须更新哪些章节。
- 维护成本：通常 < 5 分钟/次。**不维护的代价**：下一个开发者必然踩同样的坑。
- bypass 仅限纯测试/工具内部重构（git commit `--no-verify`）。**禁止把 bypass 当默认值**。

## 代码规范
- Python 3.10+ target
- 行长度 100
- Ruff linting（E/F/W/I/B/UP，忽略 E501、B008）
- 遵循 `AGENT.md` 中更详细的开发指南
