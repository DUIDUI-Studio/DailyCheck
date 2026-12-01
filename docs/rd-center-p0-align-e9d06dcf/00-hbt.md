# PR #81 本地对齐候选 · H / B / tree

工单：W2-261201-E9D06DCF（#81 本地对齐）· 复用旧准备单 W2-261201-565C7616 工程与验收证据  
授权：Peter → DailyCheck PM；Carl 回执引用 A-bc4d60343949433eafc217990b16967b  
日期：2026-12-01 · 角色：项目经理（协调 + 本地工程交付）  
工作树：`/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-p0-pr81-align-e9d06dcf`  
分支：`local/rd-p0-pr81-align-e9d06dcf`  
会话：`orca_session_id:efba84a9-cd30-4143-99de-214343c36a91`（Cursor native）  
模型：Cursor Auto（本会话启动时未暴露独立 model 字段；路由按全局 `orca-model-routing`）

| 项 | 值 |
|---|---|
| 新基线 B | `539a8738d7912c1ebf3d3f23a86dd5014297038e`（当前 GitHub main） |
| tree(B) | `git rev-parse 539a873^{tree}` |
| 旧 #81 H | `4a2729729fd88a53ff09280d1015df39aae72d36` |
| 旧 B | `31c759e590df18bab7f15dc097f3783e0f2c56ea` |
| 旧 tree | `f686f5afc8260a4ad4afbd42feea3ab5a71da00f` |
| 旧 CI（历史） | run `46621229571` / attempt a1 |
| 新候选 H | `c043bdfd24120099bf250505fda8d23cc20bbb30` |
| 新 tree | `75a36d5c08d427d6d7c1704362efdbab078b6788` |
| 父链 | `c043bdf` ← 单父 `539a873`（main） |
| 公开来源 | Issue #80（沿用） |
| PR | #81 draft（远端头仍为旧 H；本阶段不 push） |

## 祖先与门禁

| 检查 | 结果 |
|---|---|
| 旧 B 是旧 H 祖先 | 是 |
| 旧 B 是新 main 祖先 | 是 |
| 新 B=`539a873` 是新 H 祖先 | 是 |
| 新 H 单父 | 是（满足 `candidate_binding` native H） |
| 旧 H 是新 H 祖先（可普通快进） | **否** |
| 合并 tip（旧 H + 新 main） | 可快进且 B 为祖先，但双父 → `native H must have exactly one parent` |

结论：在「正式 CI 单父 tip」与「发布 Git 要求 B⊆ancestors(H)」同时成立时，**无法**对旧远端 `feat/issue-80-rd-p0-4a27297` 做普通快进；需非快进更新（须 Eric 授权的 force-with-lease）或另议历史保全标签。

## 冲突与并集

- 唯一内容冲突：`docs/ARCHITECTURE.md` RBAC 模型段 → 已并集为 33 点 / 10 包，保留 #75 受限定价表述 + RD 旁支。
- `permissions_manifest.py` 自动合并：目录描述含 #75；`rd_research`/`rd_approver` 与 `gene_ops`/`item_ops` 并存；33/10/契约完整。
- `mcp_server/service/item_lifecycle.py` 与 Gene 入库相关路径相对新 main **零 diff**（不回退 #78）。

## 范围

- 仅本地候选；不 push、不改远端草稿 PR、不触发正式 CI、不动生产/签名入口。
- 旧工作树 `rd-p0-replay-565c7616` 与旧 dev 入口 `localhost:8080`（wdg-systemd）保留。
