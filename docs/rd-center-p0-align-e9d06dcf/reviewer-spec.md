# 独立审查规格 · W2-261201-E9D06DCF

角色：只读独立审查（不得改文件/提交/push/合入）。
候选工作树：`/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p0-pr81-align-e9d06dcf`
H=`c043bdfd24120099bf250505fda8d23cc20bbb30`
B=`539a8738d7912c1ebf3d3f23a86dd5014297038e`
tree=`75a36d5c08d427d6d7c1704362efdbab078b6788`
对照旧 #81 tip=`4a2729729fd88a53ff09280d1015df39aae72d36`

## 必核

1. 相对 B 的 diff 是否仅为预期 P0（配方成本/审批/门店生效版 + RBAC/文档/测试），且未削弱 #75 分类/受限定价与 Gene 入库。
2. `permissions_manifest.py` 是否同时保留 gene_ops/item_ops(#75 描述)/rd_*；ARCHITECTURE RBAC 段是否并集正确。
3. Git 图：单父、B 祖先、不可快进旧 tip 的结论是否成立。
4. 本地证据是否支撑：选测 40 路径、Carl replay、#75/#78 触点回归。

## 输出

- 结论：PASS 或 BLOCKER（附可复现证据）
- 可复用旧验收 / 须补验清单
- 不要修复，只回报
