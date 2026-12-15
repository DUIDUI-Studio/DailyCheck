# 固定发布接管的安装与预检

本手册衔接 v13 固定发布。接管沿用已批准候选的发布尝试，由
`relay_v13.V13.initial` 调用既有状态机执行。预检安装入口只发布独立的代码树、配置和启动器。
绿端回收、蓝端启动、切流、候选预览、结算和回退均沿用 v13 发布流程。固定 authority 或 profile
开始落盘后，切流门禁即要求完整的 v13 保护条件。安装中断时按原安装读回对账。

## 从现场证据生成待审核输入

在独立部署授权下，以 Linux root、`python -I -B` 调用固定模块的 `draft` 子命令。
它从受保护的旧 `vps.json`、原 attempt/global/writer 锁、正式 linked 回执和当前绿
Web/MCP 取证。新 B 取自已结算且实际承流的提交。旧 profile 的 `runtime_base`、
`baseline_blue` 和 `pr105_transition.green_recipes` 是上一轮基线资料。当前绿 unit
必须匹配 linked 尝试的 `pr105_green_recipes`，退役蓝 unit 必须匹配旧 profile 的
`blue_recipes` 且确已停机。蓝 B 配方由当前绿配方按 v13 规则推导。

首装预检按已结算绿配方和实际进程读回发货导出设置。启用时，源目录须由 root 持有，
权限为 `0700`，或为 `0710` 且属组为应用主组。Web 与 MCP 各用一份 root 所有、单硬链接、
`0440` 的配置及不同的专用组。启用 MCP 投影时两份配置的内容须一致。预检核对两端
独立的只读挂载及源文件 inode、Web 组、MCP 的应用主组及唯一投影附加组。旧 MCP
订单开关由已结算版本的发布白名单确定，并与当前 MCP 环境及 unit 对照。审计、物理库、
路由和原写锁同时读回。

审核方提供 authority 的完整 commit/tree、受保护 Git 库，以及独立批准的首维护
`baseline_manifest` 和规范 JSON SHA-256。还需提供一份小型 root 私有 site-inputs
文件及其原始字节 SHA-256，包含：

- 独立 `seed`、`worker_state`、`worker_binding` 和 `release_permit_directory` 路径。
- `installation_id`、`release_workflow_id`、`release_actor_id` 和 `report_actor_id`。从既有触发身份的受信配置独立核实数字 actor ID，并与 Mac 的 `issuer.json.actor_id` 对照。报告 Bot 的数字 ID 单独核实。请求 workflow blob 从已批准维护 main 的 Git 树取证。
- `auth`、`release_approval_checker`、`release_result_receiver` 的受保护可执行路径和各自
  `*_sha256`。生成草案只核对可执行文件的 pin 和权限，端口的功能验收由现场另行执行。
- 如旧 profile 没有 `verification_uid` 或 `admin_audit_log`，提供对应预览 UID 或
  审计路径。已有值须一致。MCP 的 order-change 状态从旧 profile 的发布白名单和当前 B
  推导，并按实际绿 MCP 环境读回。旧 profile 已登记的外部仓库数据库和匿名
  Git 代理随保护配置保留。

```text
python -I -B -c 'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module("scripts.prod_agent.lightweight_release_handover",run_name="__main__")' <reviewed-installer-root> draft --repo <protected-authority-git> --authority-commit <reviewed-commit> --authority-tree <reviewed-tree> --site-inputs <protected-site-inputs> --site-inputs-sha256 <site-input-digest> --baseline-manifest <reviewed-baseline-manifest> --baseline-sha256 <approved-baseline-digest>
```

草案从审定的 Git 对象展开固定入口、Python 传递导入、动态阶段和完整 helper 闭包，并为每个
blob 记录 SHA-256。候选 Git 树和安装闭包均带有 `scripts/__init__.py`，
固定入口用 `-I -B` 从已审核根目录导入该包。它在短期私有目录导入经过审核的代码，核对固定启动器的 Python、
实际 `control_python` 与 JWT/cryptography、应用 Python、原有工具 pin 以及绝对路径的
系统命令。配置、服务、路由、数据库和旧 seed 保持现场原状。输出是一份
`kind=review_draft` JSON，包含候选 profile、version 2 安装清单及服务证据。草案摘要供核对，
安装授权仍须独立签发。

审核后可把 stdout 的 `profile` 与 `manifest` 直接提取为规范 JSON 字节。以下脚本在
已准备的 root 私有目录中创建两个新文件，保留原始键值和摘要。审核方把批准的
`manifest.json` 字节摘要交给后续安装步骤。

```sh
python3 -I -B - '<review-draft.json>' '<private-review-directory>' <<'PYTHON'
import hashlib
import json
import os
import sys
from pathlib import Path

packet = json.loads(Path(sys.argv[1]).read_bytes())
root = Path(sys.argv[2])
assert packet["kind"] == "review_draft"
artifacts = {
    name: json.dumps(packet[name], sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    for name in ("profile", "manifest")
}
assert hashlib.sha256(artifacts["profile"]).hexdigest() == packet["manifest"]["profile_sha256"]
assert hashlib.sha256(artifacts["manifest"]).hexdigest() == packet["manifest_sha256"]
for name, raw in artifacts.items():
    fd = os.open(root / (name + ".json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(raw)
PYTHON
```

### 独立私有 Git seed

先用经过审核且包含完整历史的本地对象库，或经过审核的自包含 Git bundle，准备一个与旧
共享 seed 分开的 root 私有 bare 库。已有合格独立库可以直接作为 `site-inputs.seed`。
下例针对尚未创建的目标目录。bundle 必须声明包含所需两端的 ref；按实际审核的 ref 填入。

```sh
install -d -m 0700 "$NEW_SEED"
git init --bare "$NEW_SEED"
git -C "$NEW_SEED" bundle verify "$REVIEWED_BUNDLE"
git -C "$NEW_SEED" fetch --no-tags "$REVIEWED_BUNDLE" \
  "$REVIEWED_SERVING_REF:refs/handover/serving" "$REVIEWED_MAIN_REF:refs/handover/main"
git -C "$NEW_SEED" cat-file -t "$SERVING_SHA"
git -C "$NEW_SEED" cat-file -t "$MAINTENANCE_MAIN_SHA"
git -C "$NEW_SEED" merge-base --is-ancestor "$SERVING_SHA" "$MAINTENANCE_MAIN_SHA"
```

两次 `cat-file` 都应返回 `commit`。工具再核对 bare 路径、无浅历史、无 alternates、
运行树、审核的维护 main 树、可达对象和完整差异摘要。远端 ref 可达只证明 Git 服务响应；
草案需要本地独立 seed 实际持有两端对象。旧共享 seed 不参与初始化或补对象。

## 固定接口

从已审核且独立的安装工具代码树，通过部署管理端以 Linux root 和 `python -I -B` 调用：

```text
python -I -B -c 'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module("scripts.prod_agent.lightweight_release_handover",run_name="__main__")' <reviewed-installer-root> <inspect|prepare|readback> --repo <protected-git> --manifest <approved-install-manifest> --manifest-sha256 <approved-digest> --profile <approved-profile>
```

- `inspect` 只接受独立批准的 version 2 清单与精确 profile，在原 attempt、global、writer 锁下读回。核对原部署目标、source binding、
  linked 回执、空闲部署围栏、精确 Git 树、绿 Web/MCP 和持有旧租约的实际进程、已停蓝端、
  原物理库及 v13 schema、绿到蓝预期配方和 Nginx 路由。记录 `inspection_sha256`。
- `prepare` 接收同样的输入并额外要求 `--inspection-sha256`。逐步复核现场证据后发布
  固定 authority、私有 profile 和固定启动器。用固定启动器的隔离方式验证模块可导入后，
  才发布 profile 和启动器。启动器最后发布。已发布文件必须精确匹配，
  路径冲突直接报错。工具不覆盖原入口，也不改动 unit、Nginx 或数据库。
- `readback` 证明三个安装产物和原绿 B 状态，用于首个候选进入前。它重复检查 Git blobs、
  模式和完整目录。候选进入后使用原固定入口的 `evidence` 及原 relay 状态读回该尝试。
- 首个已授权候选走固定启动器的 `run` 或 `drain`。由既有 `V13._handover` 在同一
  尝试内关闭绿写入、回收原绿 Web/MCP、取得原 writer 锁的独占租约、启动同一 B 的蓝端、
  正式读回蓝 Web/MCP，再进行候选阶段。后续发布沿用已安装的 profile，实际 B 从已结算
  且回执已关联的前任和它的独立 Git 对象库取得。首装草案不随每次发布重生成。

## 首次维护 main 与在服 B 的证明

由评审使用 `maintenance_manifest(repo, runtime_base, main_base)` 从本地真实 Git
对象生成清单。清单固定两端完整 commit、根树、每个变化路径及两侧 blob、文件模式、
内容 SHA-256 和完整变更摘要。路径限定在发布控制代码、发布相关测试和文档，应用路径、
未知路径、链接及子模块均拒绝。生成的清单需要独立批准并固定其
`relay_protocol.digest(manifest)`。

若差异包含固定发布请求的 CI 接入，清单仅接受下面这一组七文件变动。两个 CI job 的
`CI_PRODUCER_MANIFEST_BLOB` 都要指向各自提交中的实际 producer manifest。CI
工作流只允许修改这两处 pin，producer manifest 只允许更新选择器 blob。新增请求
工作流和它的测试、选择器与选择器测试、架构说明的实际 blob 都进入同一批准清单。
主运行配置继续分别固定 `workflow_blob_sha` 和 `producer_manifest_blob_sha`；
请求入口的 blob 单独固定。临近路径和不完整组合均拒绝。

```text
.github/workflows/ci.yml
.github/workflows/dailycheck-release-request.yml
docs/ARCHITECTURE.md
scripts/ci/producer_manifest.json
scripts/ci/select_affected_tests.py
tests/test_dailycheck_release_request_workflow.py
tests/test_select_affected_tests.py
```

从本树目录可用下列命令离线输出同一清单和摘要。用保护流程确认的完整 SHA 和独立批准
的清单摘要替换参数。可用该 main 的 Git 归档独立跑工作流契约和选择器测试。

```sh
python3 -B - '<serving-commit>' '<main-commit>' '<approved-manifest-sha256>' <<'PYTHON'
import sys
from pathlib import Path

from scripts.prod_agent.lightweight_release_handover_baseline import (
    maintenance_manifest, verify_maintenance_baseline,
)
from scripts.prod_agent.relay_protocol import canonical, digest

serving, main, approved = sys.argv[1:]
repo = Path.cwd()
manifest = maintenance_manifest(repo, serving, main)
verify_maintenance_baseline(repo, serving, main, manifest, approved_sha256=approved)
print(canonical(manifest).decode())
print(digest(manifest))
PYTHON
```

需要接管该维护 main 时，在已审核且独立钉住的 v13 profile 中设置可选字段
`first_maintenance_baseline`。它包含完整 `manifest` 和独立核准的
`approved_sha256`。安装预检使用受保护离线 Git 对象复算这份批准。执行器的
`_fetch()` 在原候选入口验证之后，用实际在服 B 和候选的精确 base 重算并比对。
仅绿端接管配置中绑定的同一对提交可使用此批准。普通基线仍只接受原来三个文档路径
`docs/DEV_ENV.md`、`README.md`、`CHANGELOG.md` 的差异。缺失、漂移、额外文件、内容
不符或历史分叉均拒绝。独立发布批准、CI、来源校验、无迁移和 v13 路由门禁继续生效。

## 失败与恢复

- 安装中断时保持固定调度暂停。用原清单和 profile 重跑 `inspect` 并核对当前证据，
  然后用对应摘要重跑 `prepare`。工具从已落盘且精确匹配的产物继续。出现陌生产物、
  锁、库或服务证据漂移时保留证据，请安装方按原授权对账。
- 进入候选后，保留原请求、共享状态、SQLite claim 和现场回执。在途时读同一尝试。
  `staging` 且日志尚未开始时，固定执行器根据原授权续跑原尝试，或者通过
  `recover_v13` 对账；进入候选阶段后的失败沿 v13 回到同版 B 蓝。
  `rollback_started` 续跑已记录的回退。可能已写入远端时走原对账路径。
  遇到持续的 writer、路由或 live readback 分歧，保存现有进度并走固定执行器的现场处置。
- 现场验收包括精确安装回读、原数据库与锁 inode、绿 writer 回收、蓝 Web/MCP 落点、
  首次维护差异证明与实际调用、断点重入和候选回退。随后按既有发布流程核对连续观察和
  linked 终态。隔离测试覆盖安装重入和差异证明，现场验证需走实际授权。

## 已接管 VPS 的固定包升级

已完成首次接管和 Worker 切换的主机使用独立的
`scripts.prod_agent.lightweight_release_authority_upgrade` 工具。现有安装器只向空位置发布，
Worker 切换工具只处理 SSH 入口。升级工具只原子交换固定 authority 目录，保留旧包目录供
比对。固定 profile、现有 SSH 强制命令、批准和回写端口、锁 inode、请求记录和部署状态
沿用原件。Mac 继续使用现有桥接包。

从独立批准、root 控制的工具树，以 Linux root 和 `/usr/bin/python3 -I -B` 调用。
受保护的本地 Git 库需要实际持有现装和新候选两个提交及根树。准备现装 version 2 安装清单
及其原批准摘要、以及已提交的 Worker 切换回执摘要。先使用 `draft`、`--new-commit`
和 `--new-tree` 生成新安装清单。其 stdout 中的 `manifest` 应按规范 JSON 原样保存为
root 私有文件，由既有审批方核对并批准其 SHA-256。草案期间源树和安装内容不变。

```sh
/usr/bin/python3 -I -B -c 'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module("scripts.prod_agent.lightweight_release_authority_upgrade",run_name="__main__")' \
  '<reviewed-tool-root>' '<inspect|apply|readback>' --repo '<protected-local-git>' \
  --old-manifest '<installed-manifest>' --old-sha256 '<approved-old-sha256>' \
  --new-manifest '<reviewed-new-manifest>' --new-sha256 '<approved-new-sha256>' \
  --ingress-receipt-sha256 '<committed-worker-receipt-sha256>'
```

先在现有派发端短时停止发起新的 Worker 会话，让在途尝试和回写结束并取得原 ACK。
Web/MCP 和写入继续服务。待 `inspect` 通过，把批准的 `inspection_sha256` 作为
`apply --inspection-sha256` 的附加输入。工具复用 engine、attempt 和 global 独占锁及
writer 共享锁，验证终态、回写、当前路由、物理库、停订投影和确切旧/新 Git 闭包。profile、
helper pin 或启动器发生变化时拒绝此升级方式。用 `readback` 确认新包在原路径、旧包在同
父目录下的 `.fixed-authority-<approved-new-sha256>`，并复验固定解释器、启动器和进程边界，
然后恢复现有派发。`apply` 的最后一次边界核验在回退保护内。核验失败时换回已验证的旧包。
若命令中断或调用端未收到响应，先执行独立的 `readback` 确认交换结果。
读回未确认新包时，执行 `inspect` 核对原包和暂存包，核验通过后才可按批准的摘要重试。
交换需要同一文件系统支持 Linux `renameat2(RENAME_EXCHANGE)`。
