# 与旧候选 `dbc4570` 的实际差异摘要

仅列**实际变化**（相对旧最终候选；不含「基线已有、旧树没有」的无关 MCP/CI 历史）。

## 无变化（P0 业务语义）

配方成本 pure/route、发布 pure、核心蓝图接线、仓数据层、Carl 脚本、配方模板：与 `dbc4570` **相同**。

## 有变化（合入现行基线必要适配）

| 区域 | 变化 |
|---|---|
| `permissions_manifest.py` | 保留基线 `order_ops`；并入 `rd_research` / `rd_approver`；`BUILTIN_ROLE_CODES` 为 8 包；`BUILTIN_PACKAGE_SIZES` 含 order_ops:4 + rd_*:1 |
| `db/__init__.py` 注释/播种契约表述 | 内置角色 8；权限点仍 28（相对旧候选角色数 7→8，因多 `order_ops`） |
| `tests/test_master_db_migrate.py` | 断言 roles==8、role_permissions==60（58 基线 + 2 RD） |
| `tests/test_route_permission_matrix.py` | 旁支绑定用例覆盖 viewer/finance/order_ops/rd_research/rd_approver |
| `docs/ARCHITECTURE.md` §8.7 | 文档同步为 28 点 + 8 包（含 order_ops 与 RD） |
| 基线自带、旧候选 fork 后合入 main 的内容 | 如 `bound_actor_id`、Gene order-ops MCP 等 —— **来自 B，非本 P0 新增** |

## 明确不含

- 任何 P1 新功能提交（试制台账、过敏原、SOP 签收、业务采用写路径等）
