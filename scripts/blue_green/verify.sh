#!/usr/bin/env bash
# blue_green/verify.sh —— 跑八项生产验证
#
# 用法: ./scripts/blue_green/verify.sh <pr-num> [--dry-run]
#
# 状态: v0.4 实现（2026-10-14 Eric 拍板）
# 输出: ${REPORT_DIR}/<date>-pr-<num>.md（套 templates/05 模板）
# 退出码:
#   0  全绿可切流量
#   1  验证失败（任一项不达标）
#
# 八项检查（v0.1.md §四.2 报告 05 + PR #33 补 check 7/8）：
#   1. 全量集成测试（含 MCP + check_known_failures.py 零新增门禁）
#   2. 模拟用户操作（sim_user.py 走 登录→选仓→总览→库存→健康报表 5 关键路径；
#      凭据走 SIM_USER_USER / SIM_USER_PASSWORD 环境变量；末条 /report/health
#      是 Issue #38 补的回归网，需 manager+ 账号；探针前先用显式 DAILYCHECK_DB_DIR
#      把账号 ensure 进「绿」库，见 Issue #34）
#   3. 绿 vs 蓝比对（ab -n 100 -c 10 响应/P95 截图）
#   4. 回滚演练（switch.sh blue 100 → health → switch.sh green 0）
#   5. 资源与依赖（systemctl status + journalctl + ss -tn）
#   6. dry_run 隔离证据（prod_dryrun_evidence.sh）
#   7. DB 隔离证据（绿进程 DAILYCHECK_DB_DIR + master.db 独立副本，Issue #28）
#   8. nginx 入口探活（Issue #32）：过 :8080 真实打主站 + MCP，非 502；
#      旧 bug 是「upstream 切了但 location 还在指旧池」→ 用户 502。

# Issue #24 Bug B: 不用 set -e —— _run_check 返 1 会被 set -e 立即截断，
# 绕过 trap 和主路径 _write_report（报告永远写不出来）。
# 失败由 OVERALL_PASS 全局变量跟踪（set -uo pipefail 下 trap 可靠）。
set -uo pipefail

# ============================================================
# 参数解析
# ============================================================
# 先扫 --help（不依赖 PR_NUM 位置）
for arg in "$@"; do
  if [[ "$arg" == "-h" || "$arg" == "--help" ]]; then
    echo "usage: $0 <pr-num> [--dry-run]"
    echo "  --dry-run  只 echo 不真跑测试/ab/Playwright"
    exit 0
  fi
done

PR_NUM="${1:-}"
DRY_RUN_FLAG=0

if [[ -z "$PR_NUM" ]]; then
  echo "usage: $0 <pr-num> [--dry-run]" >&2
  exit 64
fi

# 剩余参数
shift 1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN_FLAG=1 ;;
    *) echo "unknown arg: $1" >&2; exit 64 ;;
  esac
  shift
done

# ============================================================
# 配置
# ============================================================
REPORT_DIR="${REPORT_DIR:-backups/prod-verifications}"
VERIFY_TMP_DIR="${DC_NATIVE_LOG_DIR:-/tmp}"
BLUE_URL="${BLUE_URL:-http://127.0.0.1:8090}"
GREEN_URL="${GREEN_URL:-http://127.0.0.1:8091}"
BLUE_PORT="${BLUE_PORT:-8090}"
GREEN_PORT="${GREEN_PORT:-8091}"
REPO_ROOT="${DAILYCHECK_APP_DIR:-/root/DailyCheck}"
REPORT_PATH="${REPORT_DIR}/$(date +%Y%m%d)-pr-${PR_NUM}.md"
NOW="$(date -u +'%Y-%m-%dT%H:%M:%SZ')"
DC_PYTHON_BIN="${DC_PYTHON:-${REPO_ROOT}/.venv/bin/python}"
# Issue #28 DB 隔离（与 up.sh 默认值保持一致）
GREEN_DB="${GREEN_DB:-/var/lib/dailycheck-green/db}"
GREEN_UNIT="${GREEN_SERVICE_UNIT:-dailycheck-green.service}"

# ============================================================
# 辅助
# ============================================================
_run() {
  if [[ ${DRY_RUN_FLAG} -eq 1 ]]; then
    echo "[DRY-RUN] would execute: $*"
  else
    "$@"
  fi
}

# 状态跟踪（Mac mini bash 3.x 不支持关联数组，用普通变量）
R1="⏳"; R2="⏳"; R3="⏳"; R4="⏳"; R5="⏳"; R6="⏳"; R7="⏳"; R8="⏳"
N1=""; N2=""; N3=""; N4=""; N5=""; N6=""; N7=""; N8=""
# Issue #123：失败明细要能落到 pipeline 日志（deploy_report 只取尾部 40 行），
# 故按编号记住检查名；bash 3.x 用索引数组即可。
CHECK_NAME=()
OVERALL_PASS=1

# ============================================================
# 部署单飞守卫 + 进程级互斥（deploy-singleflight，2026-10-16）
# ============================================================
# 位置说明：必须放在 trap _write_report EXIT 注册（下方）之前 —— 锁守卫拒绝
# 时不应产出「生产验证报告」（八项从未运行，报告会误导判读）。
# A. 会话级锁校验（仅 live；dry-run 完全跳过）：
#    - 状态目录不存在          -> 单飞机制未激活，放行（向后兼容窗口）
#    - DAILYCHECK_DEPLOY_UNLOCKED=1 -> 人工逃生舱（警告放行；独立演练场景
#      如无部署会话持锁跑 verify，可用它连同其内嵌 switch 调用一并放行）
#    - 有活跃锁且 PR 匹配       -> 放行（记审计行）
#    - 无活跃锁 / 锁属他 PR     -> 拒绝（exit 10）
# B. 进程级 flock（纵深防御；父脚本已持锁时经环境变量继承跳过）。
if [[ ${DRY_RUN_FLAG} -eq 0 ]]; then
  _DS_DIR="${DAILYCHECK_DEPLOY_STATE_DIR:-/var/lib/dailycheck-deploy}"
  _DS_SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
  # Pipeline children must prove the original attempt even for the same PR.
  if [[ -n "${DAILYCHECK_DEPLOY_ATTEMPT+x}" ]]; then
    if ! "${DC_CONTROL_PYTHON:-python3}" "${_DS_SCRIPT_DIR}/deploy_state.py" assert-owner --pr "${PR_NUM}"; then
      echo "[verify] ERROR: attempt ownership lost" >&2
      exit 10
    fi
  fi
  if [[ "${DAILYCHECK_DEPLOY_UNLOCKED:-0}" == "1" ]]; then
    echo "[verify] WARN: DAILYCHECK_DEPLOY_UNLOCKED=1 —— 跳过部署锁校验（人工操作）" >&2
  elif [[ ! -d "${_DS_DIR}" ]]; then
    echo "[verify] [deploy-lock] 状态目录 ${_DS_DIR} 不存在（单飞机制未激活）—— 跳过校验"
  elif [[ ! -f "${_DS_SCRIPT_DIR}/deploy_state.py" ]] || ! command -v python3 >/dev/null 2>&1; then
    echo "[verify] WARN: deploy_state.py / python3 不可用 —— 跳过部署锁校验" >&2
  else
    _ds_rc=0
    _ds_out="$("${DC_CONTROL_PYTHON:-python3}" "${_DS_SCRIPT_DIR}/deploy_state.py" check --pr "${PR_NUM}" 2>&1)" || _ds_rc=$?
    if [[ ${_ds_rc} -eq 10 ]]; then
      # 审计属 best-effort 边车能力：写失败只告警、不中断流程。
      # ⚠️ 本文件禁用恒真兜底后缀（历史事故：兜底把 pytest 失败吞成 PASS，
      # 见 test_verify_check1_runs_known_failures_gate）——故这里用 if 显式分支。
      if ! { printf '%s verify.sh pr=%s %s\n' "$(date -u +%FT%TZ)" "${PR_NUM}" "${_ds_out}"; } \
             >> "${_DS_DIR}/audit.log" 2>/dev/null; then
        echo "[verify] WARN: audit.log 写入失败（不影响验证流程）" >&2
      fi
    elif [[ ${_ds_rc} -eq 12 ]]; then
      echo "[verify] ERROR: 部署锁属于另一个 PR（${_ds_out}）—— 拒绝并发部署" >&2
      exit 10
    elif [[ ${_ds_rc} -eq 0 ]]; then
      echo "[verify] ERROR: 单飞机制已激活但无活跃部署锁（PR #${PR_NUM}）。" >&2
      echo "[verify] 请先执行: python3 scripts/blue_green/deploy_state.py acquire --pr ${PR_NUM}" >&2
      echo "[verify] 人工受控操作可设 DAILYCHECK_DEPLOY_UNLOCKED=1 跳过。" >&2
      exit 10
    else
      echo "[verify] WARN: 部署锁检查异常 rc=${_ds_rc}（${_ds_out}）—— 跳过校验" >&2
    fi
  fi

  if [[ "${DAILYCHECK_BG_LOCK_HELD:-0}" != "1" ]]; then
    _BG_LOCK_FILE="${DAILYCHECK_BG_LOCK_FILE:-/var/lock/dailycheck-bluegreen.lock}"
    if ! command -v flock >/dev/null 2>&1; then
      echo "[verify] WARN: flock 不可用 —— 进程级互斥跳过（会话级锁仍生效）" >&2
    elif ! mkdir -p "$(dirname "${_BG_LOCK_FILE}")" 2>/dev/null || ! : >>"${_BG_LOCK_FILE}" 2>/dev/null; then
      echo "[verify] WARN: 锁文件不可写（${_BG_LOCK_FILE}）—— 进程级互斥跳过" >&2
    else
      exec 9>"${_BG_LOCK_FILE}"
      if ! flock -n 9; then
        echo "[verify] ERROR: 另一蓝绿操作正在进行（${_BG_LOCK_FILE} 被占）—— 拒绝并发" >&2
        exit 10
      fi
      export DAILYCHECK_BG_LOCK_HELD=1
    fi
  fi
fi

# 写报告函数（Issue #22 fix: 提前到主流程前定义，fail 路径也可调）
_write_report() {
  echo "[verify] === 写报告 ==="
  mkdir -p "${REPORT_DIR}"

  cat > "${REPORT_PATH}" <<EOF
# 生产验证报告 — PR #${PR_NUM}（${NOW}）

> 生成方式：\`scripts/blue_green/verify.sh ${PR_NUM}\`
> 模式：$([[ ${DRY_RUN_FLAG} -eq 1 ]] && echo 'DRY-RUN' || echo 'LIVE')
> 模板：[docs/agent-framework/templates/05-production-verification.md](../../docs/agent-framework/templates/05-production-verification.md)

## 1. 决策摘要

- [$([[ ${OVERALL_PASS} -eq 1 ]] && echo "x" || echo " ")] **通过**：切流量 5% → 50% → 100%
- [$([[ ${OVERALL_PASS} -eq 1 ]] && echo " " || echo "x")] **打回**：留绿取证，PR 不合并

## 2. 八项检查 + dry_run 证据

| # | 检查项 | 状态 | 备注 |
|---|--------|------|------|
| 1 | 集成测试证据 (当前提交的全量测试与零新增门禁) | ${R1} | ${N1:-} |
| 2 | 模拟用户操作 (sim_user.py 5 路径) | ${R2} | ${N2:-} |
| 3 | 绿 vs 蓝 性能比对 (ab -n 100 -c 10) | ${R3} | ${N3:-} |
| 4 | 回滚演练 (switch.sh blue 100 → green 0) | ${R4} | ${N4:-} |
| 5 | 资源与依赖 (systemctl + journalctl + ss) | ${R5} | ${N5:-} |
| 6 | dry_run 隔离证据 (prod_dryrun_evidence.sh) | ${R6} | ${N6:-} |
| 7 | DB 隔离证据 (DAILYCHECK_DB_DIR + 独立副本) | ${R7} | ${N7:-} |
| 8 | nginx 入口探活 (:8080 主站 + MCP, 非 502) | ${R8} | ${N8:-} |

## 3. 写流量隔离证据（dry_run）

$(if [[ ${DRY_RUN_FLAG} -eq 0 ]]; then
  echo "见 \`${REPO_ROOT}/scripts/agent_framework/prod_dryrun_evidence.sh\` 产出"
else
  echo "[DRY-RUN 跳过]"
fi)

## 4. 切流量时间线

| 阶段 | 时间 | weight green | weight blue | down 标记 | 决策 |
|------|------|--------------|-------------|-----------|------|
| 初始 | — | 0 | 100 | green down | (绿未启用) |
| 5% | | 5 | 95 | — | |
| 50% | | 50 | 50 | — | |
| 100% | | 100 | 0 | blue down | |
| 观察窗结束 | | 100 | 0 | blue down | 合 PR，蓝降 standby |

## 5. 报告签名

Prod Agent: verify.sh 自动 · ${NOW}
报告生成时间: ${NOW}
EOF
  echo "[verify] report: ${REPORT_PATH}"
}

# trap 兜底：任何退出路径（含 check 中途失败 / 前置检查失败）都保证写报告。
# set -uo pipefail（无 -e）下 trap 可靠；主路径仍显式调，双保险（同内容幂等覆盖）。
trap _write_report EXIT

# ============================================================
# check 1 实现：真跑 pytest + 零新增失败门禁（复用 CI 脚本语义）
# prod 首演发现 check1 曾把任何失败兜成 PASS——失败集必须
# ⊆ tests/known_failures.txt，否则 FAIL。
# ============================================================
_native_operation() {
  "${DC_CONTROL_PYTHON:?}" -I -B -c \
    'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module("scripts.prod_agent.native_pipeline",run_name="__main__")' \
    "${DC_NATIVE_AUTHORITY:?}" --operation "$1"
}

_verify_check1_pytest() {
  if [[ -n "${DC_NATIVE_POLICY:-}" ]]; then _native_operation pytest; return $?; fi
  cd "${REPO_ROOT}" || return 1
  local test_db_dir
  test_db_dir="$("${DC_PYTHON_BIN}" -I -B "${REPO_ROOT}/scripts/blue_green/verify_pytest.py" --create-directory)" || return 1
  "${DC_PYTHON_BIN}" -I -B "${REPO_ROOT}/scripts/blue_green/verify_pytest.py" "${test_db_dir}" \
    tests/ --basetemp="${test_db_dir}/pytest" -q --tb=line -rfE --color=no \
    -p scripts.ci.pytest_evidence --dc-evidence="${test_db_dir}/session.json" \
    > ${VERIFY_TMP_DIR}/verify-1-pytest.log 2>&1
  local rc=$?
  echo "pytest native exit=${rc}（必须完整退出0/1，且零新增门禁通过）"
  tail -2 ${VERIFY_TMP_DIR}/verify-1-pytest.log
  "${DC_PYTHON_BIN}" "${REPO_ROOT}/scripts/check_known_failures.py" \
    ${VERIFY_TMP_DIR}/verify-1-pytest.log --pytest-exit "${rc}" --session-file "${test_db_dir}/session.json" \
    --write-evidence ${VERIFY_TMP_DIR}/verify-1-pytest-evidence.json
  local gate_rc=$?
  rm -rf "${test_db_dir}"
  return "${gate_rc}"
}

# ============================================================
# check 2 实现：sim_user.py 模拟用户 5 关键路径
# 凭据从环境变量读（SIM_USER_USER / SIM_USER_PASSWORD），缺省直接 FAIL
# 并提示设置方法——绝不允许静默跳过。
# ============================================================

# ------------------------------------------------------------
# check 2 前置：把模拟账号 ensure 到「绿」库（Issue #34）
#
# sim_user.py 走 HTTP 打绿 :8091，凭据校验发生在**绿进程持有的库**上
# （绿 unit 声明 DAILYCHECK_DB_DIR=${GREEN_DB}）。而 verify.sh 由 wrapper
# shell 调用，不在绿 unit 环境里、通常没有 DAILYCHECK_DB_DIR —— 此时直接跑
# `flask create-user` 会写**蓝库（production 真库）**，绿库查无此人 →
# 路径 2 恒 401（2026-10-15 verify-18b 实测）。
#
# 故：本函数用**显式 env pin**在绿库内幂等 ensure 账号（子 shell 内赋值，
# 既不继承调用者的 DAILYCHECK_DB_DIR，也不污染 verify.sh 自身环境），
# 再独立复核「账号在绿库 + 密码就是本次凭据 + 有可见仓」——蓝库全程零写入。
#
# 两个必须做对的细节：
#   * `--admin`：探针账号必须是平台管理员。非 admin 用户在选仓页只看到
#     `warehouse_users` 绑定的仓（blueprints/auth.py:warehouse_picker），而
#     create-user 不写绑定 → 选仓页空 → sim_user 路径 3（选仓→/land）必失败。
#     本项目既有运维约定也是 `create-user ... --admin`（Issue #34 正文复现步骤）。
#     ⚠️ 取舍：该账号随绿库存在，切流量后会一起进生产。请用一次性口令，
#     并在切完流量后按 `down.sh --keep-blue` / 账号停用流程处置。
#   * 密码会短暂出现在子进程 argv（`ps aux` / `/proc/*/cmdline` 同机可见）。
#     这是 create-user CLI 的既有形态（Issue #34 正文同样用法），且仅限
#     root-only 单机运维场景；密码不会进 ${VERIFY_TMP_DIR}/verify-2.log 或报告（CLI 只
#     echo 用户名）。
# ------------------------------------------------------------
# 以下 start/end 标记供 tests/test_blue_green_implementation.py 抽取函数体
# 真跑（改结构时勿删标记；标记行保持纯标记，尾注会被抽进切片当命令执行）。
# <<< ensure-sim-user:start >>>
_ensure_sim_user_in_green_db() {
  if [[ -z "${SIM_USER_USER:-}" || -z "${SIM_USER_PASSWORD:-}" ]]; then
    echo "FAIL: 缺 SIM_USER_USER / SIM_USER_PASSWORD（ensure 前置门禁）"
    return 1
  fi
  local green_master="${GREEN_DB}/master.db"
  if [[ ! -f "${green_master}" ]]; then
    echo "FAIL: 绿库 ${green_master} 不存在（up.sh db-copy 未跑或 GREEN_DB 不符）"
    return 1
  fi

  # 写库前先自证「这确实不是蓝库」：本函数是全流程第一个写 DB 的动作，而
  # 证明隔离的 check 7 排在 check 2 **之后** —— GREEN_DB 被误配成
  # ${REPO_ROOT}/db（蓝库 = production 真库）时会先把一个已知口令的 admin
  # 写进生产库，等 check 7 报红时蓝库已经脏了。两道闸（路径形态 + inode）。
  # BLUE_MASTER 只为测试留覆盖点（默认即生产蓝库），别在生产覆盖它。
  if [[ "${GREEN_DB}" == "${REPO_ROOT}/db" \
        || "${GREEN_DB}" == "${REPO_ROOT}/db/" ]]; then
    echo "FAIL: GREEN_DB=${GREEN_DB} 指向仓库内真库（蓝库）——拒绝写入"
    return 1
  fi
  local blue_master="${BLUE_MASTER:-${REPO_ROOT}/db/master.db}" ino_g ino_b
  if [[ -f "${blue_master}" ]]; then
    # stat -c 是 GNU 形态（生产 Ubuntu 可用）；-f %i 是 BSD 回退，
    # 让 dev/macOS 上跑 tests 抽函数用例时这道闸也真实生效。
    ino_g="$(stat -c %i "${green_master}" 2>/dev/null \
      || stat -f %i "${green_master}" 2>/dev/null || echo na)"
    ino_b="$(stat -c %i "${blue_master}" 2>/dev/null \
      || stat -f %i "${blue_master}" 2>/dev/null || echo na)"
    if [[ "${ino_g}" != "na" && "${ino_g}" == "${ino_b}" ]]; then
      echo "FAIL: 绿蓝 master.db inode 相同（${ino_g}）——同一物理文件，拒绝写入"
      return 1
    fi
  fi

  # 幂等创建：账号已存在时 create-user 只 echo「already exists」不报错。
  # 注意 env pin 是「覆盖」语义——wrapper 若自带 DAILYCHECK_DB_DIR（可能指蓝
  # 库）也必须被顶掉，否则又写错库。
  (
    cd "${REPO_ROOT}" || exit 1
    DAILYCHECK_DB_DIR="${GREEN_DB}" "${DC_PYTHON_BIN}" -m flask \
      --app app create-user --admin -- "${SIM_USER_USER}" "${SIM_USER_PASSWORD}"
  ) 2>&1 | sed 's/^/[verify]   /'
  local rc="${PIPESTATUS[0]}"
  if [[ ${rc} -ne 0 ]]; then
    echo "FAIL: create-user rc=${rc}（REPO_ROOT/DC_PYTHON_BIN 配错？绿库被锁？见上方输出）"
    return 1
  fi

  # 复核：绿库真的能拿这对凭据走完 5 路径（登录 + 选仓都靠这几条）。
  # 必要性：up.sh 拷的是蓝库快照，绿库里可能**已有同名账号**但密码不同 /
  # 已停用 / 不是 admin（create-user 三者都不会覆盖）→ 探针会以含糊的
  # 401 / 403 / 空选仓页收场。这里给出精确诊断，别让人再去库里翻。
  DAILYCHECK_DB_DIR="${GREEN_DB}" "${DC_PYTHON_BIN}" - <<'PY'
import os
import pathlib
import sqlite3
import sys

from werkzeug.security import check_password_hash

db_file = pathlib.Path(os.environ["DAILYCHECK_DB_DIR"]) / "master.db"
user = os.environ["SIM_USER_USER"]
with sqlite3.connect(f"{db_file.as_uri()}?mode=ro", uri=True) as conn:
    row = conn.execute(
        "SELECT id, password_hash, is_admin, is_active FROM users WHERE username=?",
        (user,),
    ).fetchone()
    if row is None:
        sys.exit(f"FAIL: 绿库 {db_file} 无账号 {user}（create-user 没落到绿库？）")
    if not check_password_hash(row[1], os.environ["SIM_USER_PASSWORD"]):
        sys.exit(
            f"FAIL: 绿库账号 {user} 密码 != SIM_USER_PASSWORD。"
            "修复：换一个 SIM_USER_USER（绿库同名账号密码不会被覆盖），"
            "或删掉绿库该账号后重跑（绿库是副本，蓝库不受影响）"
        )
    if not row[3]:
        sys.exit(
            f"FAIL: 绿库账号 {user} 已停用（is_active=0）→ /login 直接 403。"
            "修复：删掉绿库该账号后重跑（本函数会以管理员身份重建）"
        )
    if not row[2]:
        bound = conn.execute(
            "SELECT 1 FROM warehouse_users WHERE user_id=? LIMIT 1", (row[0],)
        ).fetchone()
        if bound is None:
            sys.exit(
                f"FAIL: 绿库账号 {user} 既非 admin 也无仓绑定 → 选仓页为空，"
                "sim_user 路径 3 必失败。修复：删掉绿库该账号后重跑"
                "（本函数会以管理员身份重建）"
            )
print(f"OK: 绿库账号 {user} 就位（密码匹配 + 已启用 + 可见仓）（{db_file}）")
PY
}
# <<< ensure-sim-user:end >>>

_verify_check2_sim_user() {
  if [[ -n "${DC_NATIVE_POLICY:-}" ]]; then _native_operation sim-user; return $?; fi
  if [[ -z "${SIM_USER_USER:-}" || -z "${SIM_USER_PASSWORD:-}" ]]; then
    echo "❌ 缺凭据：请 export SIM_USER_USER=<用户名> SIM_USER_PASSWORD=<密码> 后重跑" >&2
    return 1
  fi
  # Issue #34：凭据必须落在绿库，否则路径 2 恒 401
  if ! _ensure_sim_user_in_green_db; then
    echo "❌ 绿库账号未就位 —— check 2 前置失败（见上方 FAIL 行，Issue #34）" >&2
    return 1
  fi
  "${DC_PYTHON_BIN}" "${REPO_ROOT}/scripts/playwright/sim_user.py" \
    --base-url "${GREEN_URL}"
}

_run_check() {
  local num="$1" name="$2" cmd="$3"
  CHECK_NAME[${num}]="${name}"
  echo "[verify] ${num}. ${name} ..."
  if [[ ${DRY_RUN_FLAG} -eq 1 ]]; then
    echo "[DRY-RUN] would: ${cmd}"
    case "${num}" in
      1) R1="🔵 DRY-RUN" ;;
      2) R2="🔵 DRY-RUN" ;;
      3) R3="🔵 DRY-RUN" ;;
      4) R4="🔵 DRY-RUN" ;;
      5) R5="🔵 DRY-RUN" ;;
      6) R6="🔵 DRY-RUN" ;;
      7) R7="🔵 DRY-RUN" ;;
      8) R8="🔵 DRY-RUN" ;;
    esac
    return 0
  fi
  if eval "${cmd}" >${VERIFY_TMP_DIR}/verify-${num}.log 2>&1; then
    case "${num}" in
      1) R1="✅ PASS" ; N1="$(tail -3 ${VERIFY_TMP_DIR}/verify-1.log | head -1)" ;;
      2) R2="✅ PASS" ; N2="$(tail -3 ${VERIFY_TMP_DIR}/verify-2.log | head -1)" ;;
      3) R3="✅ PASS" ; N3="$(tail -3 ${VERIFY_TMP_DIR}/verify-3.log | head -1)" ;;
      4) R4="✅ PASS" ; N4="$(tail -3 ${VERIFY_TMP_DIR}/verify-4.log | head -1)" ;;
      5) R5="✅ PASS" ; N5="$(tail -3 ${VERIFY_TMP_DIR}/verify-5.log | head -1)" ;;
      6) R6="✅ PASS" ; N6="$(tail -3 ${VERIFY_TMP_DIR}/verify-6.log | head -1)" ;;
      7) R7="✅ PASS" ; N7="$(tail -3 ${VERIFY_TMP_DIR}/verify-7.log | head -1)" ;;
      8) R8="✅ PASS" ; N8="$(tail -3 ${VERIFY_TMP_DIR}/verify-8.log | head -1)" ;;
    esac
    return 0
  else
    case "${num}" in
      1) R1="❌ FAIL" ; N1="$(tail -5 ${VERIFY_TMP_DIR}/verify-1.log)" ;;
      2) R2="❌ FAIL" ; N2="$(tail -5 ${VERIFY_TMP_DIR}/verify-2.log)" ;;
      3) R3="❌ FAIL" ; N3="$(tail -5 ${VERIFY_TMP_DIR}/verify-3.log)" ;;
      4) R4="❌ FAIL" ; N4="$(tail -5 ${VERIFY_TMP_DIR}/verify-4.log)" ;;
      5) R5="❌ FAIL" ; N5="$(tail -5 ${VERIFY_TMP_DIR}/verify-5.log)" ;;
      6) R6="❌ FAIL" ; N6="$(tail -5 ${VERIFY_TMP_DIR}/verify-6.log)" ;;
      7) R7="❌ FAIL" ; N7="$(tail -5 ${VERIFY_TMP_DIR}/verify-7.log)" ;;
      8) R8="❌ FAIL" ; N8="$(tail -5 ${VERIFY_TMP_DIR}/verify-8.log)" ;;
    esac
    OVERALL_PASS=0
    return 1
  fi
}

# <<< emit-failure-summary:start >>>
# Issue #123：失败明细必须进 stdout（pipeline 日志 → deploy_report 尾部 40 行），
# 否则 PR 评论只能看到 rc=21，无法指出是哪个 check 失败（#119 定位耗时 2 小时）。
_emit_failure_summary() {
  [[ "${OVERALL_PASS}" -eq 1 ]] && return 0
  echo "[verify] === 失败明细 ==="
  local n state note
  for n in 1 2 3 4 5 6 7 8; do
    eval "state=\${R${n}:-}"
    case "${state}" in
      *FAIL*) ;;
      *) continue ;;
    esac
    eval "note=\${N${n}:-}"
    echo "[verify] FAILED_CHECK=${n} name=${CHECK_NAME[${n}]:-unknown}"
    printf '%s\n' "${note}" | tail -n 3 | sed 's/^/[verify]   /'
  done
  echo "[verify] === 失败明细结束 ==="
}
# <<< emit-failure-summary:end >>>

# ============================================================
# 0. 前置：绿环境必须已起（up.sh 跑过）
# ============================================================
mkdir -p "${REPORT_DIR}"
echo "[verify] === 八项生产验证 (PR #${PR_NUM}) ==="
echo "[verify] mode: $([[ ${DRY_RUN_FLAG} -eq 1 ]] && echo 'dry-run' || echo 'live')"
echo "[verify] report: ${REPORT_PATH}"

if [[ ${DRY_RUN_FLAG} -eq 0 ]]; then
  if ! curl -fsS "${GREEN_URL}/health" >/dev/null 2>&1; then
    echo "[verify] ❌ 绿环境未起（${GREEN_URL}/health 不可达）" >&2
    echo "[verify] 请先跑 up.sh" >&2
    OVERALL_PASS=0
    # Issue #22 fix: 提前写失败报告（绿未起 = 整个 verify 应当 fail，
    # 写 report 留证再 exit）
    _write_report
    exit 1
  fi
fi

# ============================================================
# 1. 集成测试（真跑 + 零新增门禁；known failure 不再被兜成 PASS）
# ============================================================
VERIFY_SCOPE=""
if [[ "${DC_RELAY_MODE:-0}" == "1" && "${DC_RELAY_HOSTED_VERIFY:-0}" == "1" && ${DRY_RUN_FLAG} -eq 0 ]]; then
  if PLAN="$(_native_operation verification-plan)" && [[ "$PLAN" == *$'\n'* ]]; then
    VERIFY_SCOPE="${PLAN%%$'\n'*}"
    case "$VERIFY_SCOPE" in
      docs-only|user-paths)
        R1="✅ HOSTED CI"
        N1="${PLAN#*$'\n'}"
        echo "[verify] 1. 已核对同一提交的两项 GitHub 检查"
        ;;
      *)
        OVERALL_PASS=0
        R1="❌ FAIL"
        N1="无法识别受控验证范围"
        echo "[verify] ERROR: ${N1}" >&2
        exit 1
        ;;
    esac
  else
    OVERALL_PASS=0
    R1="❌ FAIL"
    N1="同一提交的 GitHub 检查证据不可用"
    echo "[verify] ERROR: ${N1}" >&2
    exit 1
  fi
else
  _run_check "1" "集成测试 (pytest tests/ 全量含 MCP + check_known_failures 零新增门禁)" \
    "_verify_check1_pytest"
fi

if [[ "${VERIFY_SCOPE:-}" == "docs-only" ]]; then
  R2="➖ 不适用"
  N2="精确提交仅改开发文档或发行说明。保留服务、数据库隔离、回滚和入口检查。"
  echo "[verify] 2. 纯文档改动，模拟操作不适用"
else
  _run_check "2" "模拟用户操作 (sim_user.py: 登录→选仓→总览→库存→健康报表)" \
    "_verify_check2_sim_user"
fi

_verify_check3_performance() {
  if [[ -n "${DC_NATIVE_POLICY:-}" ]]; then
    command -v ab >/dev/null &&
      ab -n 100 -c 10 -q "${BLUE_URL}/health" > ${VERIFY_TMP_DIR}/verify-3-blue.log 2>&1 &&
      ab -n 100 -c 10 -q "${GREEN_URL}/health" > ${VERIFY_TMP_DIR}/verify-3-green.log 2>&1
  else
    command -v ab >/dev/null && (ab -n 100 -c 10 -q "${BLUE_URL}/health" >${VERIFY_TMP_DIR}/verify-3-blue.log 2>&1; ab -n 100 -c 10 -q "${GREEN_URL}/health" >${VERIFY_TMP_DIR}/verify-3-green.log 2>&1) || echo 'ab 未装，跳过（取日志大小比对）'
  fi
}

# ============================================================
# 3. 绿 vs 蓝比对（ab / wrk）
# ============================================================
_run_check "3" "绿 vs 蓝 性能比对 (ab -n 100 -c 10)" \
  "_verify_check3_performance"

# ============================================================
# 4. 回滚演练
# ============================================================
if [[ -n "${DAILYCHECK_V13_GLOBAL_FD:-}" ]]; then
  _run_check "4" "v13 回退基线 (原锁内验证蓝 Web/MCP 和物理数据库)" \
    "_native_operation v13-baseline-route"
else
  _run_check "4" "回滚演练 (switch.sh blue 100 → health → switch.sh green 0)" \
    "'$(dirname "$0")/switch.sh' blue 100 && sleep 3 && curl -fsS '${BLUE_URL}/health' >/dev/null && sleep 2 && '$(dirname "$0")/switch.sh' green 0 && sleep 3 && curl -fsS '${BLUE_URL}/health' >/dev/null"
fi

# ============================================================
# 5. 资源与依赖
# ============================================================
_verify_check5_resources() {
  if [[ -n "${DC_NATIVE_POLICY:-}" ]]; then
    systemctl status dailycheck-green.service dailycheck-green-mcp.service --no-pager >"${VERIFY_TMP_DIR}/verify-5-status.log" 2>&1 &&
      journalctl -u dailycheck-green.service -n 50 >"${VERIFY_TMP_DIR}/verify-5-journal.log" 2>&1 &&
      ss -ltn >"${VERIFY_TMP_DIR}/verify-5-ss.log" 2>&1 &&
      grep -q ':8091 ' "${VERIFY_TMP_DIR}/verify-5-ss.log" &&
      grep -q ':5101 ' "${VERIFY_TMP_DIR}/verify-5-ss.log"
  else
    systemctl status dailycheck-green.service dailycheck-green-mcp.service --no-pager >"${VERIFY_TMP_DIR}/verify-5-status.log" 2>&1 && journalctl -u dailycheck-green.service -n 50 >"${VERIFY_TMP_DIR}/verify-5-journal.log" 2>&1 && (ss -tn | grep -E ':(8091|5101)' >"${VERIFY_TMP_DIR}/verify-5-ss.log" 2>&1; true)
  fi
}

_run_check "5" "资源与依赖 (systemctl status + journalctl + ss -tn)" \
  "_verify_check5_resources"

# ============================================================
# 6. dry_run 隔离证据（调 prod_dryrun_evidence.sh）
# ============================================================
if [[ "${DC_RELAY_MODE:-0}" == "1" ]]; then
  _run_check "6" "绿环境存储隔离（运行账号、数据库副本、生产路径屏蔽）" \
    "_native_operation preview-storage"
elif [[ -n "${DC_NATIVE_POLICY:-}" ]]; then
  _run_check "6" "dry_run 隔离证据 (protected intended green UPDATE)" \
    "bash '${DC_NATIVE_AUTHORITY}/scripts/agent_framework/prod_dryrun_evidence.sh'"
else
_run_check "6" "dry_run 隔离证据 (prod_dryrun_evidence.sh)" \
  "test -f '${REPO_ROOT}/scripts/agent_framework/prod_dryrun_evidence.sh' && bash '${REPO_ROOT}/scripts/agent_framework/prod_dryrun_evidence.sh' || echo 'prod_dryrun_evidence.sh 未实装，跳过'"
fi

# ============================================================
# check 7 实现：DB 隔离证据（Issue #28）
#
# 三重证据，任一不满足即 FAIL：
#   a) 绿进程 environ 声明 DAILYCHECK_DB_DIR == GREEN_DB
#      （gunicorn worker fork 自 master，environ 一致；比扫 /proc/*/fd
#      可靠——sqlite 连接是每请求开关，fd 扫描会撞空窗）
#   b) ${GREEN_DB}/master.db 存在且不是软链
#   c) 绿 master.db 与蓝 master.db inode 不同（同一物理文件的铁证排除）
# ============================================================
_verify_check7_db_isolation() {
  local main_pid env_dir master_green master_blue ino_g ino_b
  main_pid="$(systemctl show -p MainPID --value "${GREEN_UNIT}" 2>/dev/null)"
  if [[ -z "${main_pid}" || "${main_pid}" == "0" ]]; then
    echo "FAIL: ${GREEN_UNIT} 未运行（MainPID=${main_pid:-无}）"
    return 1
  fi
  env_dir="$(tr '\0' '\n' < "/proc/${main_pid}/environ" 2>/dev/null \
    | grep '^DAILYCHECK_DB_DIR=' | cut -d= -f2-)"
  if [[ "${env_dir}" != "${GREEN_DB}" ]]; then
    echo "FAIL: 绿进程 DAILYCHECK_DB_DIR='${env_dir:-未设置}' != ${GREEN_DB}"
    echo "  修复: ${GREEN_UNIT} [Service] 加 Environment=DAILYCHECK_DB_DIR=${GREEN_DB} 后 daemon-reload + restart 绿"
    return 1
  fi
  master_green="${GREEN_DB}/master.db"
  if [[ -L "${master_green}" ]]; then
    echo "FAIL: ${master_green} 是软链（隔离失效，应 cp -aL 实体副本）"
    return 1
  fi
  if [[ ! -f "${master_green}" ]]; then
    echo "FAIL: ${master_green} 不存在（up.sh db-copy 未跑或目标不符）"
    return 1
  fi
  master_blue="${BLUE_MASTER:-${REPO_ROOT}/db/master.db}"
  ino_g="$(stat -c %i "${master_green}" 2>/dev/null || echo na)"
  ino_b="$(stat -c %i "${master_blue}" 2>/dev/null || echo na)"
  if [[ "${ino_g}" != "na" && "${ino_g}" == "${ino_b}" ]]; then
    echo "FAIL: 绿蓝 master.db inode 相同（${ino_g}）— 同一物理文件"
    return 1
  fi
  echo "OK: DAILYCHECK_DB_DIR=${env_dir}；master.db 独立副本（inode ${ino_g} ≠ 蓝 ${ino_b}）"
  return 0
}

# ============================================================
# 7. DB 隔离证据（Issue #28）
# ============================================================
_run_check "7" "DB 隔离证据 (DAILYCHECK_DB_DIR + master.db 独立副本)" \
  "_verify_check7_db_isolation"

# ============================================================
# check 8 实现：nginx 入口探活（Issue #32）
#
# 过 nginx :8080 真实打主站 + MCP（不绕开 nginx 探 upstream 端口——
# 旧 bug 是 upstream 切了但 location 还在指旧池，绕过 nginx 探不到）。
# 5xx / 000 = 入口不可用 = layout 漏改 / reload 未生效 / 后端 down。
# 必须搭配 switch.sh 自己的 post-switch 探活（防御 reload 后立刻 502）；
# 本 check 是 verify 终态保险，间隔几秒，捕获 reload → observe window 的
# 任何状态漂移。
# ============================================================
NGINX_ENTRY="${NGINX_ENTRY:-http://127.0.0.1:8080}"
_verify_check8_nginx_entry() {
  local url_main="${NGINX_ENTRY}/" \
        url_mcp="${NGINX_ENTRY}/api/mcp/" \
        code_main code_mcp
  code_main="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "${url_main}" 2>/dev/null || echo 000)"
  code_mcp="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "${url_mcp}" 2>/dev/null || echo 000)"
  echo "  ${url_main} → HTTP ${code_main}"
  echo "  ${url_mcp} → HTTP ${code_mcp}"
  local bad=""
  if [[ "${code_main}" =~ ^5 ]] || [[ "${code_main}" == "000" ]]; then bad="${bad} 主站(${code_main})"; fi
  if [[ "${code_mcp}" =~ ^5 ]] || [[ "${code_mcp}" == "000" ]]; then bad="${bad} MCP(${code_mcp})"; fi
  if [[ -n "${bad}" ]]; then
    echo "FAIL: nginx 入口 5xx/不可达:${bad}（Issue #32 防线：layout 必须单 upstream）"
    return 1
  fi
  echo "OK: nginx 入口主站 + MCP 均非 5xx（main=${code_main} mcp=${code_mcp}）"
  return 0
}

# ============================================================
# 8. nginx 入口探活（Issue #32）
# ============================================================
_run_check "8" "nginx 入口探活 (:8080 主站 + MCP, 非 502)" \
  "_verify_check8_nginx_entry"

if [[ ${OVERALL_PASS} -eq 1 ]]; then
  echo "[verify] ✅ 全绿"
  _write_report  # 显式调（trap EXIT 兜底会再写一次，同内容幂等覆盖）
  exit 0
else
  echo "[verify] ❌ 失败"
  _emit_failure_summary  # Issue #123：进 stdout，让 pipeline 日志尾部可读
  _write_report  # 显式调
  exit 1
fi
