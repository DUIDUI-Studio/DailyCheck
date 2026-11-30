# P0 初始设计（本隔离工作树）

Carl 复核后的权限、价格证据与 P1 排序见 [当前验收矩阵](02-evidence.md)。下文保留前序候选设计记录。

依据 Carl 方案 A-a117eb15… 与验收 C1–C3。不移植旧 MCP `rd_*` 整树。

## 目标行为

### C2 成本（pure 优先，路由暴露读模型）

1. **双价**：采购=`items.unit_cost`，供货=`items.selling_price`；计价单位=库存单位，克→库存靠 `gram_per_unit`。
2. **缺项结构**：行/配方结果含 `missing: list[str]` 与 `known_subtotal_*`；缺价、缺换算、零出成、不完整 BOM 分码。
3. **真零价**：`unit_cost`/`selling_price` 字面 `0` 可计算；`NULL` 记 `missing_price`，**不得**当 0 并入完整单位成本。
4. **零出成 / 可用出成**：`usable_yield`（kg 或 g，合成验收用 kg）缺省可回退 `output_qty`（克→kg）；出成≤0 时 **不** 产出 `unit_cost_per_kg`；批成本仍可回显 known 小计。
5. **冻结**：批准时把 BOM + 取价快照写入 `recipe_versions.snapshot_json`（扩展 `price_snapshot` / `cost_freeze`）；日后现价变更后，按快照复算旧版。

合成正例：投料 1 kg、批采购成本 40、可用出成 0.8 kg → 采购单位成本 **50 元/kg**；供货另组合成价平行验算。

### C3 发布

1. **门闸**：`draft` → `approved`（独立批准人）→ 可发布；未批准拒绝。
2. **预览**：目标店、差异摘要、权限脱敏字段。
3. **逐店**：保留 success/failed；**重试仅失败店**；范围外店不写。
4. **回读**：按店读仓内现行配方（name/id + 来源 version_id）；区分「发布写入成功」与「业务签收/SOP」（后者 P1，标注未验证）。
5. **撤回**：授权撤回后可读回恢复目标版本（最小：标记发布事件 revoked + 可选再推旧版）。

### C1 权限矩阵（现行角色映射，合成验证）

| 动作 | 现行基线 | P0 |
|---|---|---|
| 受限研发读（列表/详情/版本，无成本） | 登录 + RD 仓 | 保持；staff 无 `report.cost.view` 不可见金额 |
| 成本总览 | `report.cost.view` | 保持 |
| 草稿修改 | 平台超管 | 保持（本轮不扩生产角色）；合成用 admin 与 staff 对照 |
| 独立批准 | **无** | 新增 `approved` 状态 + 平台超管批准路由（与发布分离） |
| 逐店发布 | 平台超管直发 draft | 仅 `approved` 可发 |

试制/感官：Web **无**；旧 MCP 候选亦非完整业务试制台账 → P1。

## 文件计划

- `blueprints/recipe_cost_pure.py` — 缺项/真零/出成单位成本
- `blueprints/publish_recipe_pure.py` — approve、retry_failed、readback helpers
- `blueprints/recipe_cost.py` — 路由接线 + 预览/批准/重试/回读
- `db` / migration 若需新列：优先塞进现有 `recipe_versions.status` 扩展值与 snapshot JSON，避免无必要 schema
- `tests/test_rd_center_remediation_*.py` — 合成 C1–C3
- `docs/rd-center-remediation-20261130/` — Carl 重演、权限矩阵、P1 排期、证据

## 非目标（本轮）

- 上线 `rd_recipe_*` MCP、生产权限变更、真实价格权威源、merge/PR（待 Eric 批准后再走）
- 过敏原/SOP 签收等 P1
