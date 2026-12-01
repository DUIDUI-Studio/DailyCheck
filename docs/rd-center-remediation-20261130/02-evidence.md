# Carl P0 差距补齐与本地验证

代码提交 `f60a66478d948c991011af20e642cdd7ca6725bc`

前序业务复核候选 `42eb63efdebcf7e843221686f8892b4aa4a397f2`｜前序证据 `806d42a`

环境 Python 3.12.13、Flask test client、临时 master、两个合成研发仓及 A/B/C 三个临时门店库。

## C1 权限、流程与审计

| 操作 | 允许范围 | 回放证据 |
| --- | --- | --- |
| 查看基料、出品和版本历史 | 当前已授权研发仓内的登录成员 | 200，含用料和已提交出成 |
| 新建、改草稿、提交审批 | 研发仓 `rd_research` 的 `recipe.rd.edit` | 保存 302、回读 200。跨研发仓版本返回 404。过期配方编辑令牌和过期审批令牌均返回 409 |
| 预览目标门店 | 同一研发仓编辑权限及同租户明确仓库绑定 | A、B 返回 200，未授予的 C 返回 403。预览无发布表单且无店库写入 |
| 独立批准 | 研发仓 `rd_approver` 的 `recipe.rd.approve`，待批稿且该版本所有编辑者均与批准人不同 | 仅编辑授权直接批准 403。给同一编辑账号临时加平台全部权限后仍为 409。另一人批准 302，重复批准 409。强制 CSRF 时缺少令牌返回 400 |
| 成本卡片、总览、API 和导出 | 单独的 `report.cost.view` | cost-only 身份可读，编辑仍为 403。研发编辑和批准身份均无成本读权 |
| 发布、重试和撤回 | 平台权限。新发布要求冻结且有独立批准证据 | 研发编辑身份提交发布返回 403，平台对草稿发布返回 409。合成平台账号仅按指定目标执行 |

草稿沿用版本行上持久的编辑者 ID 和保存时间，草稿内追加同一版本的编辑者集合。提交记录人、时间和可用出成，重新编辑使原提交失效。冻结记录含版本 ID、编辑者及其时间、批准者及其时间。研发仓批准审计回读与冻结记录逐字段相等。已有冻结记录仍可历史复算，批准凭据不足的版本须另存并独立批准后才可新发布。

## C2 取价一致性与门店缺价

- 研发基料投料 1,000 g、可用出成 800 g，采购批成本 40、供货批成本 56。单位成本为 50 和 70 元/kg。现价改到 80 和 96 后，已冻结版本的 API、卡片、总览 CSV 和 BOM CSV 保持旧值并显示同一版本、取价时点和完整度。出品引用基料的冻结采购成本为 12，改现价后的卡片与 BOM 行保持 12。
- 采购缺价返回空值，明示供货零价返回 0。CSV 的采购成本留空、完整度标记 `incomplete`。缺换算与零出成阻断单位成本。平台历史试算通过明确标注的 `?historical=1` 入口访问。
- 新门店品项按已配置的主数据价格创建，未配置字段在既有 SQLite NOT NULL 列中保存为空字符串。合成 A 的采购为 `pending`，供货 0 有主数据同步证据，回读为 `configured_zero`。门店 B 的既有两个默认 0 保持原值，回读为 `unknown`。单品周转遇到待补采购价时金额为空。

## C3 门店回读

| 步骤 | A/B/C 仓库所用版本 | 写入证据 |
| --- | --- | --- |
| 初次发布 V1 | 1/1/1 | 三店 BOM 各 1,000 g |
| 继续发布 V2，向 B 注入事务失败 | 2/1/1 | A 实际 1,200 g，B 失败，C 未参与 |
| 仅重试 B | 2/2/1 | 应用审计累计次数 2/2/1，重复重试返回 409 |
| 平台授权撤回 V2 | 1/1/1 | 实际 BOM 恢复至每店 1,000 g，应用审计累计次数 3/3/1 |

门店本地 BOM 漂移返回 `changed_locally`。门店库应用回执证明持久写入及回读。业务采用字段 `business_adoption` 保持 `unverified`。

## 验证与复演

在临时数据库下执行以下定向套件。排除清单中的已知节点，测试返回 0，326 passed、1 deselected。5 条 UTC 现有弃用警告来自登录与限流用例。

```sh
python -m pytest -q -p no:cacheprovider --basetemp "$ISOLATED_TMP/pytest"   --deselect tests/test_recipe_cost_route.py::test_create_item_stores_selling_price   tests/test_{rd_center_remediation*,recipe*,publish_recipe*,publish_item_route,arch_map,route_permission_matrix,csrf,dryrun_middleware,master_db_migrate,users_admin_v2,fulfillment_pure,inventory_value}.py   tests/mcp_server/test_data/test_warehouse.py
```

测试启动时 `DAILYCHECK_DB_DIR` 指向该临时目录的子目录。`python -B -m scripts.rd_center_carl_replay`、改动 Python 文件的 `ruff check --no-cache`、`python -B scripts/arch_map.py --check`、`git diff --check` 均返回 0。内存变异去掉自审条件、将待补价格填 0，分别触发回放断言。

Peter 的交付目录内提供 `Carl-P0-replay-f60a664.tar.gz` 和同名校验说明。归档内 `manifest.json` 绑定代码及证据提交并列出文件哈希。随包锁定 39 项依赖，提供逐值比对的 `expected.json`。复演从解包目录启动真实 Flask 应用的 test client，限定 SQLite 到临时目录。归档生成时在新的 Python 3.12.13 虚拟环境验证安装、输出和清理。随包五个外围文件的部署路径或默认地址已替换为停用值，清单登记两种文件字节的哈希。

## P1 排序

以 Carl 完成 P0 复演验收为起点。Carl 定义和验收，Peter 核对证据，Eric 决定生产授权。

| 批次 | 交付与验收 |
| --- | --- |
| 1 | 门店端实际采用、同版 SOP、过敏原、培训签收的回读。门店库写入与采用分别取证 |
| 2 | 试制批次、盲评、实称出成、修改理由及与配方版本的关联 |
| 3 | 门店抽检、反馈、改版、停用及历史回读 |

技术范围止于本地合成验证和复演包。Carl 的独立复演、正式账号与仓库授权、旧数据归因、真实门店兼容和业务采用仍待验证。P1、推送、PR、托管 CI、生产发布及部署均在本轮范围外。
