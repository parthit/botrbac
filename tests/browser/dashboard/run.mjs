// node tests/browser/dashboard/run.mjs
//
// The dashboard in a real Chromium, on the demo site (scripts/demo.py: made-up data, no
// Google). Every page linked from the menu, at desktop and phone width, light and dark:
// it answers 200, logs no error (a blocked script or style counts), has a language, a
// title and one h1, does not scroll sideways, and passes axe's WCAG 2.2 AA rules.
// Then the clicks a person relies on: a file is allowed and removed, a request approved,
// an assistant disconnected and refused from its next call, and a signed-out visitor sent
// to sign in.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { createServer } from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");
const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const axe = readFileSync(require.resolve("axe-core/axe.min.js"), "utf8");
const RULES = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];
const PAGES = [
  "/overview", "/inbox", "/requests", "/files", "/files?tab=allowed", "/files?tab=vault",
  "/connections", "/connections#assistants", "/connections#roles", "/terminal", "/terminal/roles",
  "/terminal/roles/new", "/terminal/activity", "/sharing", "/sharing?tab=by-me",
  "/sharing?tab=with-me", "/activity", "/activity?tab=mailbox", "/settings", "/admin", "/docs",
  "/privacy", "/terms",
];

const port = await new Promise((resolve) => {
  const s = createServer().listen(0, "127.0.0.1", () => {
    const { port } = s.address();
    s.close(() => resolve(port));
  });
});
const base = `http://127.0.0.1:${port}`;
const demo = spawn("uv", ["run", "-q", "python", "scripts/demo.py", "--port", String(port)], {
  cwd: REPO,
  stdio: ["ignore", "pipe", "inherit"],
  detached: true,
});
let said = "";
demo.stdout.on("data", (d) => (said += d));
for (let i = 0; !said.includes("Ctrl+C") && i < 240; i++) await new Promise((r) => setTimeout(r, 250));

let failed = 0;
async function step(name, fn) {
  try {
    await fn();
    console.log("ok   ", name);
  } catch (error) {
    failed++;
    console.log("FAIL ", name, "\n      ", String(error.message).split("\n").slice(0, 6).join("\n       "));
  }
}

const browser = await chromium.launch();
async function signedIn(options) {
  const context = await browser.newContext(options);
  const page = await context.newPage();
  page.problems = [];
  page.on("console", (m) => m.type() === "error" && page.problems.push(m.text()));
  page.on("pageerror", (e) => page.problems.push(String(e)));
  await page.goto(`${base}/auth/login`);
  return page;
}

try {
  assert.match(said, /Ctrl\+C/, "the demo site did not start");
  const token = said.match(/Bearer (\S+)/)[1];

  for (const [name, options] of [
    ["desktop, light", { viewport: { width: 1280, height: 800 }, colorScheme: "light" }],
    ["desktop, dark", { viewport: { width: 1280, height: 800 }, colorScheme: "dark" }],
    ["phone, light", { viewport: { width: 390, height: 844 }, colorScheme: "light" }],
    ["phone, dark", { viewport: { width: 390, height: 844 }, colorScheme: "dark" }],
  ]) {
    const page = await signedIn(options);
    for (const at of PAGES) {
      await step(`${at} (${name})`, async () => {
        page.problems.length = 0;
        // A different address first: going from one #tab to another would not load the page.
        await page.goto("about:blank");
        const answer = await page.goto(base + at);
        assert.equal(answer.status(), 200);
        const seen = await page.evaluate(() => ({
          lang: document.documentElement.lang,
          title: document.title,
          h1: document.querySelectorAll("h1").length,
          sideways: document.documentElement.scrollWidth - innerWidth,
        }));
        assert.ok(seen.lang && seen.title, "no language or title");
        assert.equal(seen.h1, 1, `${seen.h1} h1 headings`);
        assert.ok(seen.sideways <= 0, `scrolls sideways by ${seen.sideways}px`);
        await page.evaluate(axe);
        const wrong = await page.evaluate(async (runOnly) => {
          const { violations } = await window.axe.run(document, { runOnly });
          return violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).slice(0, 3).join(", ")}`);
        }, RULES);
        assert.deepEqual(wrong, []);
        assert.deepEqual(page.problems, []);
      });
    }
    await page.context().close();
  }

  const call = async (name, args = {}) => {
    const r = await fetch(`${base}/mcp`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/json, text/event-stream",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: args } }),
    });
    return { status: r.status, body: await r.text() };
  };
  const page = await signedIn({ viewport: { width: 1280, height: 800 } });
  const row = (name) => page.locator("li, tr, .row").filter({ hasText: name }).last();

  await step("Allow gives an assistant a file, Remove takes it away", async () => {
    await page.goto(`${base}/files`);
    await row("Vendor contracts").getByRole("button", { name: /Allow/ }).click();
    await row("Vendor contracts").getByRole("button", { name: /Remove/ }).waitFor();
    assert.match((await call("search_files", { query: "Vendor" })).body, /Vendor contracts/);
    await row("Vendor contracts").getByRole("button", { name: /Remove/ }).click();
    await page.locator("dialog[open]").getByRole("button", { name: /Remove/ }).click();
    await row("Vendor contracts").getByRole("button", { name: /Allow/ }).waitFor();
    assert.doesNotMatch((await call("search_files", { query: "Vendor" })).body, /Vendor contracts/);
  });

  await step("Approving a request answers it", async () => {
    await page.goto(`${base}/requests`);
    const link = page.locator('a[href^="/requests/"]').first();
    await page.goto(base + (await link.getAttribute("href")));
    await page.getByRole("button", { name: "Approve", exact: true }).click();
    await page.waitForLoadState();
    assert.equal(await page.getByRole("button", { name: "Approve", exact: true }).count(), 0);
  });

  await step("Disconnect refuses the assistant from its next call", async () => {
    assert.equal((await call("list_allowed")).status, 200);
    await page.goto(`${base}/connections#assistants`);
    await page.getByRole("button", { name: /^Disconnect\s+Claude/ }).click();
    await page.locator("dialog[open]").getByRole("button", { name: /Disconnect/ }).click();
    await page.waitForLoadState();
    await page.waitForTimeout(500);
    assert.equal((await call("list_allowed")).status, 401);
  });

  await step("A signed-out visitor is sent to sign in, and back", async () => {
    const guest = await (await browser.newContext()).newPage();
    await guest.goto(`${base}/files`);
    assert.equal(new URL(guest.url()).pathname, "/login");
    assert.equal(new URL(guest.url()).searchParams.get("next"), "/files");
  });
} catch (error) {
  failed++;
  console.log("FAIL ", error.message);
} finally {
  await browser.close();
  process.kill(-demo.pid, "SIGTERM"); // uv and the Python it started
}
console.log(failed ? `${failed} failed` : "all passed");
process.exit(failed ? 1 : 0);
