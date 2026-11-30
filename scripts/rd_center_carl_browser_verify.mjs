/**
 * Headless browser verification for Carl gap remediation.
 * Reads passwords only from envelope; never prints them.
 * Usage: node scripts/rd_center_carl_browser_verify.mjs --envelope PATH --out PATH
 */
import fs from "node:fs";
import path from "node:path";
import { chromium } from "/Users/ericmr/.npm-global/lib/node_modules/playwright/index.mjs";

function arg(name, fallback = null) {
  const i = process.argv.indexOf(name);
  return i >= 0 ? process.argv[i + 1] : fallback;
}

const envelopePath = arg("--envelope");
const outPath = arg(
  "--out",
  "docs/rd-center-remediation-20261130/browser-verify-evidence.json",
);
const base = arg("--base", "http://localhost:8080");
if (!envelopePath) {
  console.error("missing --envelope");
  process.exit(2);
}

const env = JSON.parse(fs.readFileSync(envelopePath, "utf8"));
const passwords = env.passwords;
const recipeId = env.recipe_id || 1;
const evidence = {
  base,
  recipe_id: recipeId,
  actors: {},
  notes: [],
  ok: false,
};

async function login(page, username, password) {
  await page.goto(`${base}/login`, { waitUntil: "domcontentloaded" });
  await page.fill('input[name="username"]', username);
  await page.fill('input[name="password"]', password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "domcontentloaded" }).catch(() => null),
    page.click('button[type="submit"], input[type="submit"]'),
  ]);
  // Sticky session may land on a prior storefront; always pin RD warehouse.
  const body = await page.locator("body").innerText();
  if (!/当前仓库：合成研发仓/.test(body)) {
    if (await page.locator("text=切换").count()) {
      await Promise.all([
        page.waitForNavigation({ waitUntil: "domcontentloaded" }).catch(() => null),
        page.locator("text=切换").first().click(),
      ]);
    } else {
      await page.goto(`${base}/select-warehouse`, { waitUntil: "domcontentloaded" });
    }
    const rd = page.getByRole("link", { name: /合成研发仓/ }).first();
    if (await rd.count()) {
      await Promise.all([
        page.waitForNavigation({ waitUntil: "domcontentloaded" }).catch(() => null),
        rd.click(),
      ]);
    } else {
      const pick = page.locator("text=合成研发仓").first();
      await Promise.all([
        page.waitForNavigation({ waitUntil: "domcontentloaded" }).catch(() => null),
        pick.click(),
      ]);
    }
  }
}

async function logout(page) {
  const link = page
    .locator('a[href*="logout"], button:has-text("退出"), a:has-text("退出")')
    .first();
  if (await link.count()) {
    await Promise.all([
      page.waitForNavigation({ waitUntil: "domcontentloaded" }).catch(() => null),
      link.click(),
    ]);
  } else {
    await page.goto(`${base}/logout`, { waitUntil: "domcontentloaded" }).catch(() => null);
  }
}

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage();

try {
  await login(page, env.usernames.editor, passwords.carl_rd_editor);
  await page.goto(`${base}/recipe-cost/ic_recipe/${recipeId}/versions`, {
    waitUntil: "domcontentloaded",
  });
  const editorVersionsHtml = await page.content();
  const hasStoreForm = /回读门店版本|门店应用版本/.test(editorVersionsHtml);
  const editorBody = await page.locator("body").innerText();
  evidence.actors.editor = {
    versions_url: page.url(),
    has_store_form: hasStoreForm,
    no_cost_numbers: !/采购单位成本|门店供货单位成本/.test(editorBody),
  };
  if (!hasStoreForm) throw new Error("editor missing store readback form");

  await Promise.all([
    page.waitForNavigation({ waitUntil: "domcontentloaded" }),
    page.locator('button:has-text("回读门店版本")').click(),
  ]);
  const storeText = await page.locator("body").innerText();
  const abcMatch = storeText.match(/读回序列[^：:]*[：:]\s*([0-9—\-/\s]+)/);
  const abc = abcMatch
    ? abcMatch[1]
        .split(/[\/\s]+/)
        .map((s) => s.trim())
        .filter(Boolean)
        .map((s) => (s === "—" || s === "-" ? null : Number(s)))
    : null;
  evidence.actors.editor.store_versions_path = page.url();
  evidence.actors.editor.store_versions_abc = abc;
  evidence.actors.editor.business_adoption_note = /business_adoption\s*=\s*unverified|业务采用|P1/.test(
    storeText,
  );
  if (!abc || String(abc) !== String([2, 2, 1])) {
    throw new Error(
      `expected A/B/C=2/2/1 got ${JSON.stringify(abc)}; snippet: ${storeText.slice(0, 500)}`,
    );
  }
  await logout(page);

  await login(page, env.usernames.cost, passwords.carl_cost_viewer);
  await page.goto(`${base}/recipe-cost/ic_recipe/${recipeId}/versions`, {
    waitUntil: "domcontentloaded",
  });
  const costLink = page.locator('a:has-text("冻结成本")').first();
  if (!(await costLink.count())) throw new Error("cost viewer missing frozen cost link");
  await Promise.all([
    page.waitForNavigation({ waitUntil: "domcontentloaded" }),
    costLink.click(),
  ]);
  const costText = await page.locator("body").innerText();
  evidence.actors.cost = {
    frozen_page_url: page.url(),
    has_purchase_label: /采购/.test(costText),
    has_supply_label: /门店供货|供货/.test(costText),
    has_freeze_time: /冻结时点|取价/.test(costText),
    sees_50: /50/.test(costText),
    sees_70: /70/.test(costText),
  };
  await page.goto(
    `${base}/recipe-cost/api/cost/ic_recipe/${recipeId}?version_id=2&view=page`,
    { waitUntil: "domcontentloaded" },
  );
  const v2text = await page.locator("body").innerText();
  evidence.actors.cost.v2_page = {
    sees_60: /60/.test(v2text),
    sees_84: /84/.test(v2text),
  };
  await logout(page);

  await login(page, env.usernames.approver, passwords.carl_rd_approver);
  const editResp = await page.goto(`${base}/recipe-cost/ic-recipes/${recipeId}/edit`, {
    waitUntil: "domcontentloaded",
  });
  evidence.actors.approver = { edit_status: editResp.status() };
  await page.goto(`${base}/recipe-cost/ic_recipe/${recipeId}/versions`, {
    waitUntil: "domcontentloaded",
  });
  const approveBtn = page.locator('button:has-text("批准"), input[value*="批准"]').first();
  if (!(await approveBtn.count())) {
    throw new Error("approver missing approve button for pending");
  }
  await Promise.all([
    page.waitForNavigation({ waitUntil: "domcontentloaded" }),
    approveBtn.click(),
  ]);
  const afterApprove = await page.locator("body").innerText();
  evidence.actors.approver.after_approve_url = page.url();
  evidence.actors.approver.after_text_has_status = /已批准|批准|approved|V3/.test(afterApprove);

  evidence.ok = true;
  evidence.notes.push(
    "Store A/B/C=2/2/1 proves config writeback only; business_adoption remains P1.",
  );
  evidence.notes.push(
    "Frozen cost HTML labels are minimal readability; further UX polish deferred.",
  );
} catch (err) {
  evidence.ok = false;
  evidence.error = String(err && err.message ? err.message : err);
  evidence.final_url = page.url();
  try {
    evidence.final_snip = (await page.locator("body").innerText()).slice(0, 800);
  } catch {
    /* ignore */
  }
} finally {
  await browser.close();
}

fs.mkdirSync(path.dirname(outPath), { recursive: true });
fs.writeFileSync(outPath, JSON.stringify(evidence, null, 2) + "\n");
console.log(
  JSON.stringify({
    ok: evidence.ok,
    out: outPath,
    abc: evidence.actors?.editor?.store_versions_abc ?? null,
    error: evidence.error || null,
  }),
);
process.exit(evidence.ok ? 0 : 1);
