# Task: Carl P0 验收差距补齐（唯一写者）

Placement: this machine (local). Sole writer on current worktree.

## Role

Developer complete-result. Route: Codex `gpt-6.2-sol` / `high`. Record requested vs effective if visible.

## Context

- Worktree: `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-center-remediation-20261130`
- Branch: `feat/rd-center-remediation-20261130`
- Prior candidate reviewed: `42eb63e`; packaging: `806d42a` (current HEAD at start)
- Carl feedback (authoritative gaps): `/Users/ericmr/Documents/Codex/2026-11-19/carl-casper-gelato-rd-2/work/dailycheck-rd-p0-carl-review.md`
- Peter dispatch text also in `…/outputs/DailyCheck-研发中心整改实施-20261130/ORCA-Carl复核差距与复演包-20261130.md`
- Do **not** modify Carl’s workspace/permissions/config. Do **not** open PR, hosted CI, or deploy. Synthetic only.

## Must fix (P0)

### 1) Minimal RD permissions + anti self-approve

- RD-warehouse-scoped **research staff** can: read recipes/history, create/edit drafts, record materials & yield, **submit for approval**, limited store **preview**.
- Cost viewing remains separately gated (`report.cost.view`).
- **Approve** is a different authorized actor; **server rejects** if approver == this version’s editor (use durable editor id on the draft/version, not only session).
- Audit retains version id, editor id+time, approver id+time.
- Cross-warehouse reject; stale edit CAS keep/strengthen.
- Carl has **no production publish**. Synthetic publish role (if tested) may only publish **independently approved frozen** versions to **granted** stores.
- Prove with synthetic tests: limited role save/readback, stale conflict, cross-wh reject, self-approve reject, other person approve success.

Prefer additive permission codes (e.g. `recipe.rd.edit`, `recipe.rd.approve`, optional `recipe.rd.publish`) wired in `permissions_manifest.py` ROLE_PACKAGES + ROUTE_MATRIX; update package size contracts/tests. Keep platform-admin supersets working.

### 2) Cost presentation alignment + store missing price

- Daily cost **cards** and **BOM CSV exports** must use the **same** traced/frozen semantics as overview/API for the same version: show version, price time/completeness.
- Legacy None→0 cumulative path only behind an explicitly labeled **historical** entry if still needed.
- When creating **new** store items during publish: **must not** turn missing price into effective zero; allow true zero only with configuration evidence; legacy rows that already store 0 and cannot be attributed stay as-is with **unknown** annotation where readback applies.
- Keep proven dual-price, freeze recompute, missing unit / zero yield, A/B/C publish → retry B only → revoke, C unchanged evidence (extend Carl replay).

### 3) P1 order (docs only, do not implement P1)

Update evidence/P1 schedule to Carl’s order:
1. Store actual adoption + same-version SOP + allergen + training sign-off readback
2. Then trial / blind / weigh / version link
3. Then spot-check / feedback / revise / retire  
Warehouse write receipt ≠ business adoption (keep separate).

### 4) Portable Carl replay pack

Build a **minimal archive** Carl can run from his bound workspace (no need to read this git worktree path):

- Bind **new code commit SHA** + **evidence commit SHA**
- Real candidate code + temp DB (not a fake rule simulator)
- Dependency versions, start/cleanup commands, expected JSON/output
- No credentials, private env, real data, production paths, opaque binaries
- Place under Peter outputs:  
  `/Users/ericmr/Documents/Codex/2026-11-18/users-ericmr-documents-codex-2026-11-18-task-4-lucy-role-lab-business-analyst/outputs/DailyCheck-研发中心整改实施-20261130/`
  with a short README (manifest, SHA256 of archive, unpack-to-tmpdir steps, required installed runtime e.g. Python 3.12 + listed deps)
- Prefer: export a clean tree/tarball of needed modules + `scripts/rd_center_carl_replay.py` (updated) + requirements pin snippet, OR a self-contained pack script that copies from the committed SHA.

Also update in-repo `docs/rd-center-remediation-20261130/02-evidence.md` (and settlement note) for the new SHA and matrix.

## Verification

- Extend `scripts/rd_center_carl_replay.py` + tests for new permission/cost/store-price behaviors.
- Targeted pytest (reuse prior deselect of known_failures selling_price node if still required) exit 0.
- Ruff on touched py; arch map if routes change; ARCHITECTURE.md same-commit if subsystems touched.
- Commit on this branch with clear why-message. Do not push.

## Done report

`worker_done` with: SHAs, files, commands+exits, pack path + archive sha256, remaining unverified business/prod scope, model effective unknown if unverified.
