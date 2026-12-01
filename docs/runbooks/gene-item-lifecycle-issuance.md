# Gene 品项生命周期专属权限签发（去值说明）

本页只写可运营步骤与范围形状，**不写真实用户名、仓外号对照以外的业务密钥或明文 token**。
生产签发与密钥交付留在授权工作记录；公开 PR / 报告使用本去值口径。

与既有 [`gene-order-ops-issuance.md`](gene-order-ops-issuance.md) 并存：订单写走 `order_ops`，品项上架/发布/可订/下架走 `item_ops`。缺货停订/恢复仍用既有 `routing_pause_item` / `routing_restore_item`。

## 操作矩阵（业务）

| 动作 | 入口 | 适用 | 仓要求 | 备注 |
|---|---|---|---|---|
| 列 / 详情主数据 | `item_lifecycle_list` / `detail` | 是 | token 白名单 | 详情绑定仅返回范围内仓 |
| 新建主数据 | `item_lifecycle_create` | 是 | 白名单内全部仓持有 create | **无价格**；未映射前不可订 |
| 更新单位/规格等 | `item_lifecycle_update` | 是 | 同上 update | 拒价格 / status / is_active |
| 唯一来源仓映射 | `item_lifecycle_set_source` | 是 | 履约仓 ∈ 白名单 | fanout + routing；来源 `is_orderable=0` |
| 发布到目标门店 | `item_lifecycle_publish` | 是 | 每个目标门店逐项鉴权 | 空目标拒绝；发布后打开来源可订 |
| 关/开可订 | `item_lifecycle_set_orderable` | 是 | 目标仓 ∈ 白名单 | 只改 `is_orderable` |
| 门店下架 | `item_lifecycle_delist` | 是 | 门店仓 | 只改门店 `is_orderable=0`，**不改 is_active** |
| 确认缺货停订 / 恢复 | `routing_*` | 是（既有） | 既有 Gene 精确策略 | 本单不改；与上架入口分工见上 |
| 全局 canonical 扇出 / 平台主数据页 | 否 | — | — | 不得并入本凭据 |
| 库存调整 / 改价 / 用户管理 | 否 | — | — | 不得并入本凭据 |

目录 / 加购 / 提交三入口一致：有门店上下文时须门店绑定且门店 `is_orderable=1`，并仍受来源仓可订、路由与缺货停订约束。

**订货单位（Issue #144）**：门店订货只接受履约**基础单位**。主数据可维护辅单位/换算率（如 1 盒 = 12 件）作参考，但目录不提供辅单位 pill；加购若提交辅单位名会拒绝并提示按件换算。提交路径同样拒绝单位不一致，不隐式换算。

## Web：旁支角色 `item_ops`

1. 部署含本变更的版本后，执行一次 `flask reseed-builtin-roles`。
2. 将核准主体绑定到操作仓：四门店 + 两履约仓均绑 `item_ops`（可与同主体的 `order_ops` 并存于不同角色绑定行——按仓各绑一次）。
3. 不要改用 `manager`/`admin` 包「顺便」给主数据写权。

## MCP：品项生命周期经典 token

保留既有报表 / 门店只读 / order-ops 凭据不变。另发**经典** agent token：

```text
read-paths:  /api/v1/item-lifecycle,/api/v1/item-lifecycle/*
write-paths: /api/v1/item-lifecycle,/api/v1/item-lifecycle/*
warehouses:  <四店 + 两履约仓 code，显式列表，禁止空=全仓>
```

```bash
flask --app app create-agent-token '<descriptive-name>' \
  --read-paths '/api/v1/item-lifecycle,/api/v1/item-lifecycle/*' \
  --write-paths '/api/v1/item-lifecycle,/api/v1/item-lifecycle/*' \
  --warehouses '<code>,<code>,...' \
  --bound-actor-id '<non-admin-user-id>'
```

约束：

- 写服务拒绝 `allowed_warehouses is None` 与只读令牌。
- **必须** `--bound-actor-id`；缺绑 / 停用 / 管理员 / 不一致 → 拒写。
- **不要**把 `/api/v1/canonical*` 写 path 写进该 token（普通 `canonical_fanout` 未按目标仓逐项鉴权）。
- 审计落在 master.`item_lifecycle_audit`（操作者、动作、品项、仓店、时间）。

## 合成验收（无生产副作用）

现有 fanout **无**无副作用预览；在隔离合成库实走：

1. `item_lifecycle_create` → `set_source`（来源不可订）→ 目录对门店仍不可见。
2. `publish` 到目标店 → 仅目标店目录可见；他店不可见。
3. 目标店加购/提交可走通；他店目录与既有品不受影响。
4. `delist` 后门店不可订，购物车提交明确列出该品；`is_active` 与库存仍在。
5. 旧只读 / order-ops 凭据不能写本域；越权仓 / 价格字段拒绝。

生产授权与真实品项发布由 Peter 在业务验收后沿正式流程安排。
