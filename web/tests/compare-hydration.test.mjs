import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { after, before, test } from "node:test";
import { chromium } from "playwright";

const require = createRequire(import.meta.url);
const { models } = JSON.parse(
  await readFile(new URL("../../costs/llm.json", import.meta.url), "utf8"),
);
const selected = models.slice(0, 2);
let server;
let browser;
let origin;

before(async () => {
  server = spawn(
    process.execPath,
    [
      require.resolve("next/dist/bin/next"),
      "start",
      "--hostname",
      "127.0.0.1",
      "--port",
      "0",
    ],
    { cwd: new URL("../", import.meta.url) },
  );
  origin = await new Promise((resolve, reject) => {
    let output = "";
    const timeout = setTimeout(() => reject(new Error(output)), 20_000);
    server.once("error", (error) => {
      clearTimeout(timeout);
      reject(error);
    });
    server.once("exit", () => {
      clearTimeout(timeout);
      reject(new Error(output));
    });
    const collect = (chunk) => {
      output += chunk;
      if (output.includes("Ready")) {
        clearTimeout(timeout);
        resolve(output.match(/http:\/\/127\.0\.0\.1:\d+/)[0]);
      }
    };
    server.stdout.on("data", collect);
    server.stderr.on("data", collect);
  });
  browser = await chromium.launch();
});

after(async () => {
  await browser?.close();
  if (server && server.exitCode === null && server.signalCode === null) {
    server.kill();
    await once(server, "exit");
  }
});

test("includes the comparison picker in the static HTML", async () => {
  const response = await fetch(`${origin}/costs/compare?m=gemini-2.5-pro`);
  assert.equal(response.status, 200);
  const html = await response.text();
  assert.match(html, /<section class="costs-model-picker"/);
  assert.match(html, /<button[^>]*class="add-pill"/);
  const page = await browser.newPage({ javaScriptEnabled: false });
  try {
    await page.goto(`${origin}/costs/compare?m=gemini-2.5-pro`);
    assert.equal(await page.locator(".costs-model-picker").isVisible(), true);
    assert.equal(
      await page.locator("button.add-pill").first().isDisabled(),
      true,
    );
  } finally {
    await page.close();
  }
});

test("a shared selection hydrates with a different browser locale and day", async () => {
  const page = await browser.newPage({ locale: "de-DE" });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    const ids = selected.map((model) => model.model_id).join(",");
    const later = new Date();
    later.setUTCDate(later.getUTCDate() + 1);
    await page.clock.setFixedTime(later);
    await page.goto(`${origin}/costs/compare?m=${encodeURIComponent(ids)}`);
    await page.getByRole("button", { name: "Clear", exact: true }).waitFor();
    assert.match(
      await page.locator(".dispatch-tape").innerText(),
      /2 of 6 slots/,
    );
    assert.deepEqual(
      await page.locator(".compare-model-name").allTextContents(),
      selected.map((model) => model.display_name),
    );
    await page.getByRole("button", { name: "Clear", exact: true }).click();
    await page.getByText("No models selected", { exact: true }).waitFor();
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("a comparison opened after the build day hydrates without stale date text", async () => {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    const later = new Date(Date.now() + 7 * 24 * 60 * 60 * 1000);
    await page.clock.setFixedTime(later);
    await page.goto(`${origin}/costs/compare`);
    await page.getByText("No models selected", { exact: true }).waitFor();
    assert.ok(
      (await page.locator(".dispatch-tape").innerText()).includes(
        later.toISOString().slice(0, 10),
      ),
    );
    await page.locator("button.add-pill").first().click();
    await page.getByRole("button", { name: "Clear", exact: true }).waitFor();
    assert.match(
      await page.locator(".dispatch-tape").innerText(),
      /1 of 6 slots/,
    );
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("the costs tables opened days after the build hydrate and count stale days from the browser's clock", async () => {
  const page = await browser.newPage({
    locale: "de-DE",
    timezoneId: "Europe/Berlin",
  });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    // Late enough that every price reads stale in the browser, whatever the
    // built HTML showed.
    const later = new Date(Date.now() + 60 * 24 * 60 * 60 * 1000);
    await page.clock.setFixedTime(later);
    await page.goto(`${origin}/costs`, { waitUntil: "networkidle" });
    const oldest = models.reduce((a, b) =>
      a.last_verified < b.last_verified ? a : b,
    );
    const days = Math.floor(
      (later.getTime() - Date.parse(`${oldest.last_verified}T00:00:00Z`)) /
        (24 * 60 * 60 * 1000),
    );
    await page
      .getByText(`Stale ${days}d`, { exact: true })
      .first()
      .waitFor({ timeout: 3000 });
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("a shared comparison page opened days after the build shows the browser's date", async () => {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    const later = new Date(Date.now() + 60 * 24 * 60 * 60 * 1000);
    await page.clock.setFixedTime(later);
    await page.goto(`${origin}/costs/compare`);
    const pair = await page
      .locator(".costs-popular a[href^='/costs/compare/']")
      .first()
      .getAttribute("href");
    await page.goto(`${origin}${pair}`, { waitUntil: "networkidle" });
    await page
      .locator(".dispatch-tape", { hasText: later.toISOString().slice(0, 10) })
      .waitFor({ timeout: 3000 });
    await page.locator(".stale-pill").first().waitFor({ timeout: 3000 });
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("products sharing a provider model ID can be added, shared and removed independently", async () => {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    await page.goto(`${origin}/costs/compare`);
    const realtime = page.locator(
      'button.add-pill[data-model-key="stt:AssemblyAI:universal-3-5-pro:streaming-realtime"]',
    );
    await realtime.click();
    assert.deepEqual(
      await page.locator(".compare-model-name").allTextContents(),
      ["Universal-3.5 Pro Realtime"],
    );
    assert.match(await page.locator(".compare-table").innerText(), /0\.007500/);
    assert.equal(await realtime.count(), 0);
    await page
      .locator(
        'button.add-pill[data-model-key="stt:AssemblyAI:universal-3-5-pro:batch-standard"]',
      )
      .click();
    assert.deepEqual(
      await page.locator(".compare-model-name").allTextContents(),
      ["Universal-3.5 Pro Realtime", "Universal-3.5 Pro"],
    );
    const shared = page.url();
    await page.goto(shared);
    await page
      .getByRole("link", {
        name: "Remove Universal-3.5 Pro Realtime from comparison",
        exact: true,
      })
      .waitFor();
    assert.deepEqual(
      await page.locator(".compare-model-name").allTextContents(),
      ["Universal-3.5 Pro Realtime", "Universal-3.5 Pro"],
    );
    await page
      .getByRole("link", {
        name: "Remove Universal-3.5 Pro Realtime from comparison",
        exact: true,
      })
      .click();
    await page
      .getByRole("link", {
        name: "Remove Universal-3.5 Pro from comparison",
        exact: true,
      })
      .waitFor();
    assert.deepEqual(
      await page.locator(".compare-model-name").allTextContents(),
      ["Universal-3.5 Pro"],
    );
    await page
      .getByRole("link", {
        name: "Remove Universal-3.5 Pro from comparison",
        exact: true,
      })
      .click();
    await page.getByText("No models selected", { exact: true }).waitFor();
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("legacy bare model IDs still select the original product", async () => {
  const page = await browser.newPage();
  try {
    await page.goto(`${origin}/costs/compare?m=universal-3-5-pro`);
    await page
      .getByRole("link", {
        name: "Remove Universal-3.5 Pro from comparison",
        exact: true,
      })
      .waitFor();
    assert.deepEqual(
      await page.locator(".compare-model-name").allTextContents(),
      ["Universal-3.5 Pro"],
    );
  } finally {
    await page.close();
  }
});

test("an older mode link still resolves the sole product for that provider ID", async () => {
  const page = await browser.newPage();
  try {
    const outdated = "stt:Speechmatics:oak-1:batch-standard";
    await page.goto(
      `${origin}/costs/compare?m=${encodeURIComponent(outdated)}`,
    );
    await page
      .getByRole("button", { name: "Clear", exact: true })
      .waitFor({ timeout: 3000 });
    assert.deepEqual(
      await page.locator(".compare-model-name").allTextContents(),
      ["Speechmatics Oak 1 Medical"],
    );
    const current = new URL(page.url()).searchParams.get("m");
    assert.equal(current, "stt:Speechmatics:oak-1:streaming-realtime");
  } finally {
    await page.close();
  }
});

test("does not guess a product when a stale mode link could match either variant", async () => {
  const page = await browser.newPage();
  try {
    const ambiguous = "stt:AssemblyAI:universal-3-5-pro:streaming-standard";
    await page.goto(
      `${origin}/costs/compare?m=${encodeURIComponent(ambiguous)}`,
    );
    await page.waitForURL(`${origin}/costs/compare`);
    assert.equal(await page.locator(".compare-model-name").count(), 0);
  } finally {
    await page.close();
  }
});

test("shows the staleness warning during the 30th day", async () => {
  const page = await browser.newPage();
  try {
    const model = selected[0];
    const thirtyAndAHalfDays = 30.5 * 24 * 60 * 60 * 1000;
    await page.clock.setFixedTime(
      new Date(Date.parse(model.last_verified) + thirtyAndAHalfDays),
    );
    await page.goto(
      `${origin}/costs/compare?m=${encodeURIComponent(model.model_id)}`,
    );
    await page
      .getByText("Stale 30d", { exact: true })
      .waitFor({ timeout: 3000 });
  } finally {
    await page.close();
  }
});

test("the costs table comparison link selects the Realtime product", async () => {
  const page = await browser.newPage();
  try {
    await page.goto(`${origin}/costs`);
    await page
      .locator(
        'a.compare-link[href*="universal-3-5-pro"][href*="streaming-realtime"]',
      )
      .click();
    await page
      .getByRole("link", {
        name: "Remove Universal-3.5 Pro Realtime from comparison",
        exact: true,
      })
      .waitFor();
    assert.deepEqual(
      await page.locator(".compare-model-name").allTextContents(),
      ["Universal-3.5 Pro Realtime"],
    );
  } finally {
    await page.close();
  }
});
