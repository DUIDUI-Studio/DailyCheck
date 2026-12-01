# 本地定向测试与独审适用性

## 测试命令与结果

环境：旧隔离树只读 venv  
`/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-center-remediation-20261130/.venv`（Python 3.12）  
`DAILYCHECK_DB_DIR` / pytest basetemp 指向 `/tmp/rd-p0-prep-*` 合成目录。

### Ruff（触及范围）

```text
ruff check --no-cache blueprints/publish_recipe_pure.py blueprints/recipe_cost.py \
  blueprints/recipe_cost_pure.py blueprints/core.py db/__init__.py permissions_manifest.py \
  mcp_server/data/warehouse.py scripts/rd_center_*.py tests/rd_recipe_helpers.py \
  tests/test_rd_center_remediation_*.py tests/test_publish_recipe_*.py \
  tests/test_recipe_cost_route.py tests/test_recipe_rd_upgrade_route.py \
  tests/test_recipe_bom_delete.py tests/test_master_db_migrate.py \
  tests/test_route_permission_matrix.py
→ All checks passed!
```

### Pytest（核心）

```text
pytest -q -p no:cacheprovider \
  --deselect tests/test_recipe_cost_route.py::test_create_item_stores_selling_price \
  tests/test_rd_center_remediation_pure.py tests/test_rd_center_remediation_route.py \
  tests/test_publish_recipe_pure.py tests/test_publish_recipe_route.py \
  tests/test_recipe_cost_route.py tests/test_recipe_rd_upgrade_route.py \
  tests/test_recipe_bom_delete.py tests/test_master_db_migrate.py \
  tests/test_route_permission_matrix.py tests/test_arch_map.py
→ 151 passed, 1 deselected
```

### Pytest（相关扩展）

另含 `test_csrf` / `test_dryrun_middleware` / `test_users_admin_v2` /
`test_fulfillment_pure` / `test_inventory_value` / `tests/mcp_server/test_data/test_warehouse.py`：

```text
→ 285 passed, 1 deselected, 5 warnings（既有 utcnow 弃用，与旧证据一致）
```

### 其他

| 检查 | 结果 |
|---|---|
| `python -B scripts/arch_map.py --check` | OK |
| `python -B -m scripts.rd_center_carl_replay` | exit 0；C1/C2/C3 与旧冻结口径一致（见 `carl-replay-output.json.txt`） |
| 网页无头浏览器 | 本轮未重跑 Carl T002 浏览器；引用旧回执 `A-6b2cf6e247d745a1b85cee34b6270c25`，且 `recipe_cost`/模板字节与 `dbc4570` 相同 |

## 与旧候选 `dbc4570` 的代码同一性

以下路径 **与 `dbc4570` 字节一致**（`git diff` 空）：

- `blueprints/publish_recipe_pure.py`
- `blueprints/recipe_cost_pure.py`
- `blueprints/recipe_cost.py`
- `blueprints/core.py`
- `mcp_server/data/warehouse.py`
- `scripts/rd_center_carl_replay.py` / `rd_center_dev_seed.py` / `rd_center_add_pending.py`
- `templates/recipe_cost/**`

## 独审引用与缺口

| 独审 | 覆盖 | 本候选适用性 |
|---|---|---|
| `ctx_61953c9e0b37` | 原 tip 至约 `4454a30` 的 P0 语义 | **可引用**：配方/发布/成本/门店回读代码与旧候选相同 |
| `ctx_5634afea0d61` | `4454a30..dbc4570` 增量（HTML 回读、frozen 页、pending 工具） | **可引用**：对应文件与旧候选相同 |
| 合入现行基线的 RBAC 适配 | 保留基线 `order_ops`，并入 `rd_research`/`rd_approver`；内置角色 8、权限点 28、role_permissions 60 | **窄缺口**：独审材料未专门覆盖「order_ops ∪ RD」计数合并；**未改**配方批准/冻结/发布语义。需要时可由协调者另派只读增量独审，**不自行改旧独审结论** |

验收口径沿用：A/B/C = V2/V2/V1（重试后）；独立批准冻结并刷新仍有效；采购与供货成本双口径冻结。

## CI

**最终候选未上 GitHub / 缺正式 CI。** 本阶段默认本地证据；未 push、未开 PR。托管 `test` + `agent-framework-reports` 待 Peter/协调者授权后再绑精确 H。
