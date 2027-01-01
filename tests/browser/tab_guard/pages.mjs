// node tests/browser/tab_guard/pages.mjs [--shots]
//
// The whole path a person takes, against the real website running on this computer:
// they add sites to a role on the role page, `botrbac login` connects the computer with
// that role, `botrbac tab-guard install` links the extension, an assistant's tab is
// limited, and what was blocked shows on Terminal › Activity in words, without the
// page's address. With --shots it also saves the pictures docs/tab-guard.md uses.
//
// Playwright keeps a debugger on every page it opens, which is exactly what an
// assistant's extension does, so each tab here counts as one an assistant is using.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import readline from "node:readline";
import { freePort, GUARD, REPO, sleep } from "./browser.mjs";
import { serve } from "./site.mjs";

const { chromium } = createRequire(import.meta.url)("playwright");
const shots = process.argv.includes("--shots") ? path.join(REPO, "docs/images") : null;
const PORT = await freePort();
const MAIL = `http://mail.test:${PORT}/`;
const BANK = `http://bank.test:${PORT}/`;

// ---- the website ---------------------------------------------------------------------
const site = spawn("uv", ["run", "-q", "python", "tests/browser/tab_guard/site_server.py"], {
  cwd: REPO,
  stdio: ["pipe", "pipe", "inherit"],
});
const lines = readline.createInterface({ input: site.stdout })[Symbol.asyncIterator]();
const answer = async () => JSON.parse((await lines.next()).value);
const ask = async (message) => {
  site.stdin.write(JSON.stringify(message) + "\n");
  const got = await answer();
  if (got.error) throw new Error(got.error);
  return got;
};
const { base, cookies } = await answer();

const home = mkdtempSync(path.join(tmpdir(), "tab-guard-home-"));
const profile = mkdtempSync(path.join(tmpdir(), "tab-guard-profile-"));
const env = { ...process.env, BOTRBAC_HOME: home };
const botrbac = (...args) => execFileSync("uv", ["run", "-q", "botrbac", ...args], { cwd: REPO, env }).toString();
const { server } = await serve(PORT);
let ctx;
let failed = 0;
async function step(name, fn) {
  try {
    await fn();
    console.log("ok   ", name);
  } catch (error) {
    failed++;
    console.log("FAIL ", name, "\n      ", String(error.message).split("\n").slice(0, 4).join(" "));
  }
}
const shot = async (target, name, options = {}) => {
  if (shots) await target.screenshot({ path: path.join(shots, name), ...options });
};

try {
  // ---- the person sets the role up on the website and connects the computer --------
  const { role_id } = await ask({
    do: "role",
    name: "Careful in the browser",
    form: { patterns: "*", sites_off: `bank.test`, sites_read: "https://mail.test/inbox" },
  });
  const login = spawn("uv", ["run", "-q", "botrbac", "login", "--server", base], { cwd: REPO, env });
  let said = "";
  login.stdout.on("data", (chunk) => { said += chunk; });
  let code;
  for (let i = 0; i < 100 && !code; i++) {
    await sleep(100);
    code = /Code: (\S+)/.exec(said)?.[1];
  }
  assert.ok(code, "botrbac login printed no code");
  await ask({ do: "approve", code, role_id });
  await new Promise((ok) => login.on("exit", ok));
  await step("botrbac login takes the role from the website", () => {
    assert.match(said, /role Careful in the browser/);
  });
  botrbac("tab-guard", "install", "--dir", profile);

  ctx = await chromium.launchPersistentContext(profile, {
    channel: "chromium",
    headless: true,
    viewport: { width: 1000, height: 600 },
    deviceScaleFactor: shots ? 2 : 1,
    colorScheme: "light",
    args: [
      `--disable-extensions-except=${GUARD}`,
      `--load-extension=${GUARD}`,
      "--host-resolver-rules=MAP *.test 127.0.0.1",
    ],
  });
  await ctx.addCookies(cookies);
  const guard = ctx.serviceWorkers()[0] || (await ctx.waitForEvent("serviceworker"));
  await sleep(1500);

  // ---- the role page ------------------------------------------------------------------
  const web = await ctx.newPage();
  await web.setViewportSize({ width: 1100, height: 900 });
  await web.goto(`${base}/terminal/roles/${role_id}`);
  await step("the role page shows the sites in their own section", async () => {
    assert.equal(await web.inputValue("#sites_off"), "bank.test");
    assert.equal(await web.inputValue("#sites_read"), "mail.test");
    assert.doesNotMatch(await web.inputValue("#patterns"), /site-/);
  });
  await shot(web.locator("#browser"), "tab-guard-role.png");
  await web.goto(`${base}/terminal/roles`);
  await step("the roles list says what the role does to assistants in the browser", async () => {
    const text = await web.locator(`#role-${role_id}`).innerText();
    assert.match(text, /Assistants in the browser, never on: bank\.test/);
    assert.match(text, /Assistants in the browser, look only on: mail\.test/);
  });

  // ---- the assistant's tab ------------------------------------------------------------
  const mail = await ctx.newPage();
  await mail.goto(MAIL);
  await mail.waitForSelector("[data-botrbac-bar]", { timeout: 5000 }).catch(() => {});
  await step("look only: the bar shows and Send sends nothing", async () => {
    assert.equal(await mail.locator("[data-botrbac-bar]").count(), 1);
    await mail.click("#send");
    await sleep(600);
    assert.match(await mail.locator("#result").innerText(), /^Not sent/);
  });
  await shot(mail, "tab-guard-look-only.png");

  const bank = await ctx.newPage();
  await bank.goto(BANK).catch(() => {});
  await sleep(1500);
  await step("a site the role keeps assistants off is taken away", async () => {
    assert.match(bank.url(), /^chrome-extension:\/\/[a-p]{32}\/blocked\.html/);
    assert.match(await bank.locator("body").innerText(), /bank\.test/);
  });
  await shot(bank, "tab-guard-blocked.png");

  const tabId = await guard.evaluate(async (url) => (await chrome.tabs.query({ url }))[0].id, MAIL + "*");
  const popup = await ctx.newPage();
  await popup.setViewportSize({ width: 360, height: 640 });
  await popup.goto(`chrome-extension://${new URL(guard.url()).hostname}/popup.html?tab=${tabId}`);
  // It asks the extension first, which may have to wake up.
  await popup.locator("#source", { hasText: "From the role" }).waitFor({ timeout: 10000 }).catch(() => {});
  await step("the popup names the role the rules come from", async () => {
    const text = await popup.locator("body").innerText();
    assert.match(text, /An assistant is using this tab/);
    assert.match(text, /From the role “Careful in the browser”/);
    // This role has a never-site, and no Chrome policy here holds it.
    assert.match(await popup.locator("#note").innerText(), /never-sites.*run: botrbac chrome-policy$/);
    assert.equal(await popup.locator("#source a").getAttribute("href"), `${base}/terminal/roles`);
  });
  await shot(popup, "tab-guard-popup.png", { fullPage: true });

  // ---- Activity -----------------------------------------------------------------------
  botrbac("sync");
  await web.goto(`${base}/terminal/activity`);
  await step("Activity says what was blocked, and why, without the page's address", async () => {
    const text = await web.locator("main").innerText();
    assert.match(text, /An assistant tried to send or change something on a website/);
    assert.match(text, /An assistant tried to use a website/);
    assert.match(text, /look on mail\.test, not send or change anything/);
    assert.match(text, /keeps assistants in the browser off bank\.test/);
    const html = await web.locator("main").innerHTML();
    for (const part of [`:${PORT}`, "/send", "/inbox"]) {
      const at = html.indexOf(part);
      assert.equal(at, -1, `${part} is on the page: ${html.slice(Math.max(0, at - 80), at + 40)}`);
    }
  });
  await shot(web, "tab-guard-activity.png");

  // ---- the person takes the rules off again: everything is accepted -------------------
  await ask({ do: "role", name: "Careful in the browser", form: { role_id, patterns: "*" } });
  botrbac("sync");
  await guard.evaluate(() => refresh());
  await sleep(1200);
  await step("rules removed on the website: nothing is limited any more", async () => {
    assert.equal(await mail.locator("[data-botrbac-bar]").count(), 0);
    await mail.click("#send");
    await sleep(600);
    assert.match(await mail.locator("#result").innerText(), /^Sent/);
  });
} finally {
  await ctx?.close().catch(() => {});
  server.close();
  site.kill();
  rmSync(home, { recursive: true, force: true });
  rmSync(profile, { recursive: true, force: true });
}
console.log(failed ? `${failed} failed` : "all passed");
process.exit(failed ? 1 : 0);
