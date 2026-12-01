# 升级与回退要点

相对在服基线 `0c39f0f` 的 P0 变化面：

## 数据 / 迁移

- **无强制破坏性 schema 迁移**专属于 RD P0：批准/冻结主要扩展 `recipe_versions.status` 与 `snapshot_json`（价格快照 / cost_freeze），沿用既有版本表。
- master 启动播种（`INSERT OR IGNORE`）新增：
  - 权限点 `recipe.rd.edit` / `recipe.rd.approve`
  - 内置角色 `rd_research` / `rd_approver`
- 与现行基线共存：`order_ops` 旁支保留；升级后内置角色包为 8 个，权限目录 28 点。
- 已有冻结记录可历史复算；缺独立批准证据的版本须另存并独立批准后才能新发布（旧行为 + P0 门闸）。

## 权限 / 角色初始化

- 存量库：启动 `init_master_db` 幂等补种 RD 点与角色；**不**改写已有 `role_permissions` 行（改包需显式 `reseed-builtin-roles`）。
- 管理 UI `VALID_ROLES` 随 `BUILTIN_ROLE_CODES` 自动接纳 RD 旁支与 `order_ops`。
- 生产授权（谁拿到 `rd_research` / `rd_approver`、试点店、正式读/成本边界）属 **Eric 待决**，本候选不授予真实业务权限。

## 行为门闸（相对旧 Web）

- 草稿 → **独立批准冻结** → 才可发布；平台直发 draft → 409。
- 预览/发布目标店受授权仓库绑定约束；重试仅失败店；撤回可恢复目标版本。
- 门店回读区分「发布写入成功」与 `business_adoption=unverified`。

## 回退

- 应用回退：切回 B=`0c39f0f`（或上一在服 SHA）即可去掉 P0 路由/模板行为。
- 数据兼容：已写入的 `approved`/冻结快照与 RD 角色行在回退后一般保留为无害冗余；旧代码不读新状态值时，草稿/历史版本仍可读，**新批准门闸与 RD 角色绑定停止生效**。
- 不建议在未拍板前对生产库做破坏性清理；试点范围由 Eric 决定。

## 非本包事项

- 不切换共享 wdg-systemd / 共享 dev 挂载做中途联调。
- 不部署、不 merge、不改生产权限。
