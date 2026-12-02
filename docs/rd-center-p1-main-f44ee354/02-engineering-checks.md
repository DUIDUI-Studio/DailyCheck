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

## C1/C2 补齐定向（本轮）

| 检查 | 结果落点 |
| --- | --- |
| 抽检同源仓/同配方链 + 后继店生效后再停用（pure） | `.orca-w2-261202-f44ee354/pytest-c1c2d.txt`（含 `test_rd_p1_pure`） |
| P1 route / P0 carl replay / 权限矩阵 | 同上：65 passed |
| ruff 触及面 | `.orca-w2-261202-f44ee354/ruff-c1c2.txt` |
| 无头浏览器：预置读回 + 待办提交串通 + 串错链 409 | `.orca-w2-261202-f44ee354/browser-verify-evidence.json`（`ok: true`，含 `walk_*`） |

## 对齐现行主线 a641049（本轮）

| 检查 | 结果落点 |
| --- | --- |
| `merge origin/main`（B=`a641049`） | merge commit；文件级与 P1 直接交集仅 `docs/ARCHITECTURE.md`（ort 自动合并，无冲突标记） |
| 复用 | C1/C2 pure/route/权限/无头证据；P0 carl replay |
| 新增定向 | `tests/test_store_order_mcp_change.py` + 既有 P1/权限矩阵 → `.orca-w2-261202-f44ee354/pytest-align-a641049.txt`（75 passed） |
| `arch_map --write/--check` | store_order 工具 7→10 后再生；OK |
| 无头浏览器（对齐后重种） | `.orca-w2-261202-f44ee354/browser-verify-evidence.json` |

## 用户动作受影响段（相对已验收合成）

1. 运行基线改为现行主线 `411ebcf`（含 #69/#72/#75/#81 后语义）
2. `recipe_gene_handoff` 补入 `ROUTE_MATRIX`（主线权限矩阵硬门禁；合成树曾缺登记）
3. `test_rd_p1_route` 改为子进程 probe，避免污染共享 pytest 进程
4. 发布预览文案避开 P0 replay 对「确认发布」按钮出现条件的断言冲突，同时保留「写入≠Gene 上架」声明

## 独立审查

另启只读会话复核本目录与精确 H；结论写入 `03-independent-review.md`。
