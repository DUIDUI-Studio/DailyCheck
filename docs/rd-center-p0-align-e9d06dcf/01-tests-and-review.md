# 本地选测与触点验证 · W2-261201-E9D06DCF

候选 H=`c043bdfd24120099bf250505fda8d23cc20bbb30` · B=`539a8738d7912c1ebf3d3f23a86dd5014297038e`

环境：复用旧隔离 venv  
`/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-center-remediation-20261130/.venv`  
合成目录：`/tmp/rd-p0-pr81-align-e9d06dcf`；网页合成：`/tmp/rd-p0-pr81-synth-e9d06dcf`（端口 **18082**）。  
旧入口保留：`localhost:8080`（wdg-systemd）与旧验收 `18081`（W2-565c7616）。

## 固定选测

```text
python scripts/ci/select_affected_tests.py --base 539a873… --head c043bdf…
→ suite_mode=affected；selected_paths=40
selection_sha256=c64e84f1aa9dae9e6e448b259afc614a2acdc568dfcb8a74408be0be71cf3e42
```

```text
pytest <40 paths> （deselect test_create_item_stores_selling_price）
→ 658 passed, 13 skipped, 1 warning
```

## 定向 / 触点

| 检查 | 结果 |
|---|---|
| Ruff（P0 触及范围） | All checks passed |
| 核心 P0+arch_map | 154 passed |
| Carl replay `python -m scripts.rd_center_carl_replay` | exit 0；C1/C2/C3 口径成立 |
| `scripts/arch_map.py --check` | OK |
| `python -m scripts.mcp_contracts --check` | 51/19/22 OK |
| #75/#78 触点：`test_item_lifecycle_mcp` + inbound + registry | 113 passed |
| 无头浏览器（合成 18082） | `browser-verify-evidence.json` → `ok=true` |

## 可复用 vs 补验

| 证据 | 处置 |
|---|---|
| 旧 #81 CI 46621229571/a1 | 历史参考；**不能**充当新 H 正式 CI |
| 旧 P0 业务语义 / Carl C1–C3 | 可复用口径；本候选已重跑 replay |
| 旧无头浏览器（565C7616） | 可参考；本候选已在独立 18082 合成重跑通过 |
| #75 分类/受限定价与 Gene 入库 | 相对 main 零 diff；本候选补跑 113 触点通过 |
| 正式 GitHub CI / 生产 | **未做**（授权仅本地） |

## 独审

派工：`ctx_12e386ce7ccd` · agent=codex · model=`gpt-6.2-sol` · effort=medium  
工作树：`rd-p0-pr81-align-e9d06dcf-review` · 规格见 `reviewer-spec.md`

## 独审 BLOCKER 处置

`ctx_12e386ce7ccd` 对 `c043bdf` 回报 BLOCKER：空白 `unit_cost` → `cogs_value=null` 与 `calculation-logic.md` float 表述冲突。  
判定：此为旧 #81 已声明的 P0 MCP 语义（PR MCP 影响评估），非相对 main 对齐引入的回归；本候选已：

1. 同步 `calculation-logic.md`（`cogs_value` 改为 `float | null`，并注明空串待采购价）；
2. 增补 `test_inventory_turnover_blank_unit_cost_yields_null_cogs`。

请独审对最终 tip 复核。

### 复审剩余 BLOCKER 处置

`ctx_8877ffefe257`：`items_list`/`items_detail` 的 `unit_cost=""` 未在 #81 MCP 影响中声明。  
本候选已同步 `calculation-logic.md` 两处备注、增补 `test_list_and_get_item_preserve_blank_unit_cost`，并准备 `mcp-impact-draft.json`（更新三项工具）供后续同 H 更新 #81 正文时粘贴。行为本身为 P0 既定语义。
