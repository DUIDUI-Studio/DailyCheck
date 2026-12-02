/**
 * Headless browser evidence for Carl P1 synth package.
 * Reads passwords only from envelope; never prints them.
 * Usage: node scripts/rd_p1_carl_browser_verify.mjs --envelope PATH --out PATH [--base URL]
 */
import fs from "node:fs";
import { chromium } from "/Users/ericmr/.npm-global/lib/node_modules/playwright/index.mjs";

function arg(name, fallback = null) {
  const i = process.argv.indexOf(name);
  return i >= 0 ? process.argv[i + 1] : fallback;
}

const envelopePath = arg("--envelope");
const outPath = arg("--out", "docs/rd-center-p1-synth-20261201/browser-verify-evidence.json");
const base = arg("--base", "http://127.0.0.1:5108");
if (!envelopePath) {
  console.error("missing --envelope");
  process.exit(2);
}

const env = JSON.parse(fs.readFileSync(envelopePath, "utf8"));
const passwords = env.passwords;
const paths = env.click_paths;
const evidence = { base, paths, checks: {}, ok: false, notes: [] };

async function pickWarehouse(page, warehouseHint) {
  if (!warehouseHint) return;
  const body = await page.locator("body").innerText();
  if (/当前仓库：/.test(body) && body.includes(warehouseHint)) return;
  if (!page.url().includes("select-warehouse")) {
    await page.goto(`${base}/select-warehouse`, { waitUntil: "domcontentloaded" });
  }
  const link = page.getByRole("link", { name: new RegExp(warehouseHint) }).first();
  if (await link.count()) {
    await Promise.all([
      page.waitForNavigation({ waitUntil: "domcontentloaded" }).catch(() => null),
      link.click(),
    ]);
    return;
  }
  const text = page.locator(`text=${warehouseHint}`).first();
  await Promise.all([
    page.waitForNavigation({ waitUntil: "domcontentloaded" }).catch(() => null),
    text.click(),
  ]);
}

async function login(page, username, password, warehouseHint) {
  await page.goto(`${base}/login`, { waitUntil: "domcontentloaded" });
  await page.fill('input[name="username"]', username);
  await page.fill('input[name="password"]', password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "domcontentloaded" }).catch(() => null),
    page.click('button[type="submit"], input[type="submit"]'),
  ]);
  await pickWarehouse(page, warehouseHint);
}

async function logout(page) {
  await page.goto(`${base}/logout`, { waitUntil: "domcontentloaded" }).catch(() => null);
}

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage();
try {
  await login(page, env.usernames.editor, passwords.carl_rd_editor, "合成研发仓");
  await page.goto(`${base}${paths.adoptions_v2}?warehouse_codes=mock_a&warehouse_codes=mock_b&warehouse_codes=mock_c`, {
    waitUntil: "domcontentloaded",
  });
  let text = await page.locator("body").innerText();
  evidence.checks.editor_adoptions = {
    adopted: text.includes("adopted"),
    pending_ack: text.includes("pending_ack"),
    not_in_scope: text.includes("not_in_scope") || text.includes("unauthorized"),
    aggregate_not_fully: text.includes("not_fully_adopted") || text.includes("mixed"),
  };

  await page.goto(`${base}${paths.gap_adoptions}?warehouse_codes=mock_a`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.gap_pending_confirm = {
    pending_confirm: text.includes("pending_confirm"),
    has_reason: /食安|不一致|错配|SOP/.test(text),
  };

  await page.goto(`${base}${paths.trials_v2}`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.trial_50 = {
    has_50: text.includes("50") && (text.includes("元/kg") || text.includes("kg")),
  };

  await page.goto(`${base}${paths.history_v2}`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.history_v2 = {
    sop: text.includes("SOP"),
    superseded: text.includes("superseded"),
    trials: text.includes("TB-P1") || text.includes("trial") || text.includes("试制") || text.includes("ingredients"),
  };

  await page.goto(`${base}${paths.inspections_v2}`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.editor_inspections = {
    sees_a_finding: text.includes("口感偏淡") || text.includes("mock_a"),
    shows_business_v3: /\bV3\b/.test(text),
    avoids_raw_id_as_version_label: !/改版版本[\s\S]{0,40}\b4\b/.test(text),
  };

  await page.goto(`${base}${paths.gene_handoff_v3}`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.gene_handoff_v3 = {
    has_primary_item_id: /主品项 ID/.test(text),
    has_business_v3: text.includes("V3"),
    has_effective: /生效/.test(text) && /\d{4}-\d{2}-\d{2}/.test(text),
    no_cost_or_bom: !/unit_cost|采购批|BOM|成本元/.test(text),
    not_shelf_claim: /不表示已上架|Gene 订货目录/.test(text),
  };

  await page.goto(`${base}${paths.gene_handoff_v2}`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.gene_handoff_v2 = {
    has_retired: /停用/.test(text) && /\d{4}-\d{2}-\d{2}/.test(text),
    status_superseded: text.includes("superseded"),
  };

  await logout(page);
  await login(page, env.usernames.store_a, passwords.carl_store_a, "模拟门店 A");
  await page.goto(`${base}${paths.inspections_v2}`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.store_a_inspections = {
    sees_own: text.includes("口感偏淡") || text.includes("mock_a"),
    shows_v3: /\bV3\b/.test(text),
  };

  await logout(page);
  await login(page, env.usernames.store_b, passwords.carl_store_b, "模拟门店 B");
  await page.goto(`${base}${paths.adoptions_v2}?warehouse_codes=mock_b`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.store_b_not_adopted = {
    pending_ack: text.includes("pending_ack"),
    labeled_fully_adopted_aggregate: /聚合业务采用[：:]\s*adopted\b/.test(
      text.replace(/\n/g, " "),
    ),
  };
  await page.goto(`${base}${paths.inspections_v2}`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.store_b_inspections_isolated = {
    no_a_finding: !text.includes("口感偏淡"),
    no_out_of_scope_false_positive: !text.includes("越范围"),
  };

  await logout(page);
  await login(page, env.usernames.store_c, passwords.carl_store_c, "模拟门店 C");
  const cResp = await page.goto(`${base}${paths.inspections_v2}`, { waitUntil: "domcontentloaded" });
  text = await page.locator("body").innerText();
  evidence.checks.store_c_out_of_scope = {
    status_forbidden: cResp ? cResp.status() === 403 : false,
    has_out_of_scope: text.includes("越范围"),
    no_a_finding: !text.includes("口感偏淡"),
  };

  evidence.ok = Boolean(
    evidence.checks.editor_adoptions.adopted &&
      evidence.checks.editor_adoptions.pending_ack &&
      evidence.checks.gap_pending_confirm.pending_confirm &&
      evidence.checks.trial_50.has_50 &&
      evidence.checks.history_v2.superseded &&
      evidence.checks.editor_inspections.shows_business_v3 &&
      evidence.checks.gene_handoff_v3.has_primary_item_id &&
      evidence.checks.gene_handoff_v3.has_business_v3 &&
      evidence.checks.gene_handoff_v3.has_effective &&
      evidence.checks.gene_handoff_v3.no_cost_or_bom &&
      evidence.checks.gene_handoff_v2.has_retired &&
      evidence.checks.store_a_inspections.sees_own &&
      evidence.checks.store_b_not_adopted.pending_ack &&
      !evidence.checks.store_b_not_adopted.labeled_fully_adopted_aggregate &&
      evidence.checks.store_b_inspections_isolated.no_a_finding &&
      evidence.checks.store_c_out_of_scope.has_out_of_scope &&
      evidence.checks.store_c_out_of_scope.no_a_finding,
  );
} catch (err) {
  evidence.notes.push(String(err && err.stack ? err.stack : err));
  evidence.ok = false;
} finally {
  await browser.close();
}

fs.mkdirSync(outPath.replace(/[^/]+$/, ""), { recursive: true });
fs.writeFileSync(outPath, JSON.stringify(evidence, null, 2) + "\n");
console.log(JSON.stringify({ ok: evidence.ok, out: outPath }));
process.exit(evidence.ok ? 0 : 1);
