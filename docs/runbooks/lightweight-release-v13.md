# 固定发布的 v13 路由适配

首次维护版本由已有授权流程接入。旧发布收尾前，保持旧代码、profile、入口、
原部署状态和既有回执。只有同一共享状态证明旧写入已结束后，才允许固定入口准入。
发布的仓库基线与实际在服基线不同时，执行器继续使用已有文档差异限制。
本适配接受精确的蓝 B 或已结算、已关联且仍从绿端承流的 B。绿 B 接管先在
原锁和同一库上转移 B 到蓝端，再复用绿端做候选预览。

## 安装清单

- 安装审过的通用代码树到 /opt/dailycheck-relay/fixed-authority，安装固定启动器到
  /etc/dailycheck-relay/dailycheck-release-fixed。固定代码树包含引擎、relay、通用
  v13 适配、Python 原生保护端口和保护清单中经过实测的 shell helper。保留原签名入口
  的代码树和 vps.json。
- 新的 root 私有 /etc/dailycheck-relay/lightweight-v13.json 使用共享状态目录、
  受保护 Git seed、在服版本目录、应用权限、预览 UID、运行环境、pipeline helper/tool
  摘要和数据目录身份。注册既有 GitHub 短期角色签发和 Lucy 审批、结果端口的真实摘要。
  继续使用原物理数据盘和外部仓库登记。
- v13_transition 固定 baseline、baseline_color、两个蓝端 unit 的 blue_recipes
  摘要、control_lock_dir、nginx_layout 和 baseline_mcp_order_changes。当前为绿 B 时还需
  green_baseline_recipes，再按固定颜色、端口、路由证明和日志规则推导蓝端 B 配方，
  核对蓝端摘要并保留原蓝 unit。locks 分别登记
  attempt、global、writers 原锁的设备号与 inode 号。使用现场已安装文件读回这些值。
  nginx_layout 使用 relay_v13_linux.nginx_identity 读取，仅允许两组 upstream 的四个权重
  状态变化。
- 验证配置颜色正承流 Web 和 MCP，工作目录是精确 B，真实进程持原 writer 共享租约，
  数据库为 v13，Nginx 活跃颜色、应用路由证明和数据 inode 均一致。若启用 MCP
  出库配置投影，两端进程须使用对应隔离组和同源只读挂载。绿配方使用通用 v13
  写者入口，现有蓝配方继续使用已钉住的 v13 启动器。

## 后续固定发布

首发沿用受保护 profile 的 B、配方和 seed。每次准入把校验通过的 Git 对象保存到
该尝试的 root 私有 `direct.git`，移除对 seed 的 alternates 依赖。后续许可的 B
由部署记录指向确切已结算且回执已关联的前任。执行器使用前任独立对象库核对 B
和根树，再走原匿名直取和当前 CI、审批门禁。临时抓取目录只提供 Git 对象。
首次安装仍需在审核过的固定 profile 中指定含首发 B 的独立受保护 seed。旧入口的
seed 和 profile 可以原样保留。

在原 attempt 与全局控制锁下，VPS 核对前任收据、在服版本和进程、Web/MCP 的实际
承流、已钉住的 systemd 配方、原写者租约、物理库和 schema。从仍承流的前任绿端
生成同版的蓝端配方，并把前任证据与蓝端配方摘要冻结在当前尝试。若最近一次已明确
回退且关联结果，实际承流的蓝端须与该次恢复证据及同一个已结算 B 相符。后续空日志拒绝
可以保留原写者，但每个拒绝都必须与本次准入冻结的写者、按代数相连的前任和原失败
回执一致。拒绝错误前任、未关联回执、配方和路由漂移。

跨发布比较已持久化的稳定证据，包含根树、两路承流、配方与运行身份、审计文件、物理库、
schema 和保护锁。同版服务正常重启后的 PID 和进程启动时间可以变化。单次观察及该次正式结算
仍使用进程连续性证据。早期缺少稳定摘要的记录继续要求原进程证据完全一致。后续发布使用同一 profile 和固定命令。
保留前任的尝试记录、回执及独立对象库，供后续准入和重启复查。

## 固定调用

- dailycheck-release-fixed run 用保护管道递交 {"request_id":"<attempt-id>"}。
- dailycheck-release-fixed drain 用受保护调度执行一轮，无输入。
- dailycheck-release-fixed evidence 用同一请求对象读已确认的终态证据。
  岗位出站桥启用时，从同一受保护会话推进单次发布并收取回执。

首次维护版本切换由另行授权的现场步骤负责。迁移文件改动、v11/v12、
错误颜色、错库、错锁、配方或路由布局漂移均拒绝准入。对账以原 SQLite claim、
共享 relay 状态及原回执为准。合并写入可能已经发生时保留原尝试对账；回退只恢复
B 进程和路由，已在同一 v13 inode 提交的数据保留。

安装后仍须核对现场摘要、systemd 实际配方和作用域、Nginx reload、三把实际锁、
Git 和正式 CI 读口、600 秒连续观察及 Lucy 写回。离线测试使用真实 SQLite、
文件、flock 和阶段判断，systemd 与现场流量由隔离端口模拟。

## 固定切流保护

`switch.sh` 通过固定 profile、authority、启动器、接管回执或 writer 围栏的实际路径识别固定/v13 环境。
writer 状态或继承描述符缺失时，仍必须从固定的受保护代码树进入 v13 门禁。它在写备份、审计、临时配置
和重载 Nginx 前比对原准入记录、profile 摘要、两个继承锁、写者 inode、端口及日志/备份配置。
绿切和蓝回退都要求与原准入尝试及持久阶段一致。旧环境沿用原有锁和布局检查。

## Linux 切换与恢复联测

使用已预装 Python 3.12、pytest、Nginx、curl 和固定 pipeline 工具的 Linux 镜像。
镜像提供独立的 `dc-relay-verify` 账户，其 shell 为 `/usr/sbin/nologin`。
测试在断网容器内启动本机监听并以项目文件搭建临时固定 authority。

```sh
docker run --pull=never --rm --network none --cap-add SYS_PTRACE \
  -e DAILYCHECK_RELAY_SSH_INTEGRATION=1 -e DAILYCHECK_RELAY_V13_LINUX_CHAIN=1 \
  -v "$PWD:/repo:ro" --entrypoint /bin/sh "$LINUX_TEST_IMAGE" -ec '
    authority=/opt/dailycheck-relay/fixed-authority
    test ! -e "$authority"
    mkdir -p "$authority"
    cp -a /repo/scripts /repo/tests /repo/routing_writer_fence.py "$authority/"
    cd "$authority"
    python3 -B -m pytest -q -p no:cacheprovider tests/test_relay_v13_linux_chain.py
  '
```

测试从 `admit_local` 进入 `Server.run_stages` 和真实 `RelayPipeline`，通过固定
`switch.sh` 执行 Nginx 配置检查、重载、实际 Web/MCP HTTP 请求和 access log 落点确认。
预览服务编排、systemd 状态和 journal 由隔离替身提供。正式阶段仍须执行原验证脚本，
v13 预览以原锁内的蓝 B 实际读回替代旧版灰度切换演练。测试切绿后通过实际 HTTP 写入
SQLite，再让探活失败并杀掉回退阶段进程，从持久化状态恢复到蓝 B。检查绿端已提交的行、
物理库 inode、schema、当前与前代回执，以及新旧入口对同一 attempt 锁的两向排斥。连续场景从仅含首发 B
的 seed 开始，使用同一 profile 发布两个不同 H，并验证第二次失败时恢复到第一版 H、
保留在绿端提交的行和原回执，以及恢复后从蓝端继续发布。测试覆盖绿端和回退蓝端
重启、审计 inode 漂移，以及下一次在空日志阶段撤销后仍从原蓝端继续发布的链路。
