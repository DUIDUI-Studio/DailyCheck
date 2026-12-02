# 定向工程检查与独审入口

## 复用

- 原单 W2-261201-15866C35 合成验收与 Carl T002/T003/T004（含 A-170d5557759b4674a935e678402b7baf）
- 主线已合入的 P0/#81 配方成本与权限矩阵

## 本次主线对齐补测

| 检查 | 结果落点 |
| --- | --- |
| `pytest tests/test_rd_p1_pure.py tests/test_rd_p1_route.py` | `.orca-w2-261202-f44ee354/pytest-final-related.txt` |
| 相关回归：权限矩阵 / publish / recipe_cost / P0 carl replay | 同上（全绿） |
| `ruff check` 触及 Python | `.orca-w2-261202-f44ee354/ruff2.txt` |
| 隔离 DB 升级/回退 | `.orca-w2-261202-f44ee354/db-upgrade-rollback.json` |
| 无头浏览器串通 | `.orca-w2-261202-f44ee354/browser-verify-evidence.json`（`ok: true`） |
| P0 与门店隔离留存 | 浏览器 checks：`store_b_inspections_isolated` / `store_c_out_of_scope`；route probe 同口径 |

## 用户动作受影响段（相对已验收合成）

1. 运行基线改为现行主线 `411ebcf`（含 #69/#72/#75/#81 后语义）
2. `recipe_gene_handoff` 补入 `ROUTE_MATRIX`（主线权限矩阵硬门禁；合成树曾缺登记）
3. `test_rd_p1_route` 改为子进程 probe，避免污染共享 pytest 进程
4. 发布预览文案避开 P0 replay 对「确认发布」按钮出现条件的断言冲突，同时保留「写入≠Gene 上架」声明

## 独立审查

另启只读会话复核本目录与精确 H；结论写入 `03-independent-review.md`。
