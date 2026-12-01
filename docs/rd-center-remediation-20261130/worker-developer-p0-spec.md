# Task: DailyCheck 研发中心 P0 实现（唯一写者）

Placement: this machine (local), the user named Cursor Auto as coordinator and authorized this delivery; you are the sole code writer on the current worktree.

## Role

You are the **developer** (complete result). Own investigation, design refinement, implementation, fixture/tests, author validation. Do not merge, push for release, touch production, or edit other worktrees.

Requested route: Codex `gpt-6.2-sol` effort `high` (developer_complex). Record requested vs effective model if visible.

## Workspace

- Path: `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-center-remediation-20261130`
- Branch: `feat/rd-center-remediation-20261130`
- Baseline HEAD: `26ae90f970575e2a9624a42d79f32be6789d38a1`
- Pytest: `/Users/ericmr/Documents/GitHub/DailyCheck/.venv/bin/python -m pytest …`
- Read first: `docs/rd-center-remediation-20261130/00-reuse-and-baseline.md`, `01-p0-design.md`
- Carl plan: `/Users/ericmr/Documents/Codex/2026-11-19/carl-casper-gelato-rd-2/outputs/DailyCheck-研发中心能力核验与整改方案.md`
- Old candidate **read-only reference only** (do not modify): `/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-mcp-first-phase-20261118` — do **not** treat its acceptance.md as proof for this combo; do **not** wholesale port `rd_recipe_*` MCP unless a tiny pure-layer semantic excerpt is clearly cheaper than reimplementation.

## Constraints

- Dev/test only: synthetic identities, prices, recipes, three mock stores.
- No real business data, no new credentials, no production permission changes, no online systems, no PR/merge/release.
- Do not expand `tests/known_failures.txt`, do not change CI workflows or branch protection.
- Update `docs/ARCHITECTURE.md` in the same commit set if you touch listed subsystems (or leave a clear note if commit deferred to coordinator).
- Headless browser if any web check.
- Commit only if needed for a reviewable local candidate on this branch; message focus on why. Coordinator will handle delivery packaging.

## Acceptance to implement (P0)

### C2 — dual price & missing

- Trace purchase=`unit_cost`, supply=`selling_price`; unit conversion via `gram_per_unit`; freeze snapshot at approve.
- Synthetic: batch cost 40 yuan, usable yield 0.8 kg → **50 yuan/kg** purchase unit cost; separate synthetic supply prices.
- Distinguish: missing price, true zero price, missing conversion, zero yield.
- Missing → show codes + known subtotals; zero yield → **no** usable unit cost.
- After live price change, approved/frozen version recomputes from freeze snapshot.

### C3 — publish validity

- Flow: draft → **approved** (independent from publish) → publish.
- Preview A/B; publish A success, B fail, C out of scope; read back A=V2, B/C=V1; retry only B.
- Reject unapproved and unauthorized; authorized revoke with readable applied version.
- Distinguish write success vs business adoption/SOP (SOP = P1, mark unverified).

### C1 — roles & Carl replay

- Document/enforce matrix: limited RD read (login), cost overview (`report.cost.view`), draft edit (platform admin), approve (platform admin, separate action), publish (platform admin, approved only).
- Prove denies + version conflict (CAS: stale draft overwrite / approve race as feasible).
- State Web trial/sensory coverage (expect none → P1).
- Provide Carl-runnable temp-DB steps + desensitized results under `docs/rd-center-remediation-20261130/`.

### C4 packaging (author side)

- Write `docs/rd-center-remediation-20261130/02-evidence.md` with env, SHA, commands, redacted results, permission matrix, reuse scope, unverified list, P1 schedule (trial, blind tasting, usable yield ops, allergen/FS sign-off, SOP/training, store feedback, revision/retire) with owners: Carl define/accept, Peter check delivery, Eric production auth.

## Suggested code shape (you may refine)

- Additive pure APIs preferred over silent break of all old None→0 callers; wire overview/API/publish to traced path.
- Extend `recipe_versions.status` with `approved` (and keep draft/published/superseded); store `cost_freeze` inside `snapshot_json`.
- `approve_version`, `publish_version` requires approved, `retry_failed_publish`, store recipe readback helpers in `publish_recipe_pure.py`.
- New tests: `tests/test_rd_center_remediation_pure.py`, `tests/test_rd_center_remediation_route.py` (synthetic).
- Script: `scripts/rd_center_carl_replay.py` for temp DB self-serve.

## Done when

1. Targeted pytest for new + touched recipe/publish tests exit 0.
2. Evidence doc + Carl replay steps present.
3. `ruff check` clean on touched Python.
4. Report in `worker_done`: files changed, commands+exit codes, remaining gaps, SHA `git rev-parse HEAD`, whether committed.

Do not wait for Peter between baseline and fix stages.
