// node test/shots.mjs: the screenshots in mocks/. Playwright keeps a debugger on every
// page it opens, so the guard treats each tab here as taken by an assistant, which is
// the state the pictures show. The "before" picture is taken without the guard.
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { AGENT, GUARD, sleep } from "./browser.mjs";
import { serve } from "./site.mjs";

const { chromium } = createRequire(import.meta.url)("playwright");
const out = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../mocks");
const PORT = 8139;
const { server } = await serve(PORT);
const open = (extensions) =>
  chromium.launchPersistentContext("", {
    channel: "chromium",
    headless: true,
    viewport: { width: 1000, height: 560 },
    deviceScaleFactor: 2,
    args: [
      `--disable-extensions-except=${extensions}`,
      `--load-extension=${extensions}`,
      "--host-resolver-rules=MAP *.test 127.0.0.1",
    ],
  });

let ctx = await open(AGENT);
let page = await ctx.newPage();
await page.goto(`http://mail.test:${PORT}/`);
await page.screenshot({ path: `${out}/1-page-before.png` });
await ctx.close();

ctx = await open(`${GUARD},${AGENT}`);
await sleep(1500);
let guard;
for (const worker of ctx.serviceWorkers()) {
  if ((await worker.evaluate(() => chrome.runtime.getManifest().name)).startsWith("Bot RBAC")) guard = worker;
}
await guard.evaluate(() =>
  chrome.storage.local.set({
    log: [],
    config: { mode: "read-only", sites: ["mail.test"], hide: ["mail.test #payroll", "mail.test .acct"] },
  }),
);
page = await ctx.newPage();
await page.goto(`http://mail.test:${PORT}/`);
await sleep(1500);
await page.click("#send");
await page.evaluate((url) => { location.href = url; }, `http://other.test:${PORT}/`).catch(() => {});
await sleep(800);
await page.goto(`http://mail.test:${PORT}/`);
await sleep(1200);
await page.click("#send");
await sleep(500);
await page.screenshot({ path: `${out}/2-page-guarded.png` });

const away = await ctx.newPage();
await away.goto(`http://other.test:${PORT}/`).catch(() => {});
await sleep(1800);
await away.screenshot({ path: `${out}/4-tab-taken-away.png` });

const tabId = await guard.evaluate(async (url) => (await chrome.tabs.query({ url }))[0].id, `http://mail.test:${PORT}/*`);
const popup = await ctx.newPage();
await popup.setViewportSize({ width: 360, height: 700 });
await popup.goto(`chrome-extension://${new URL(guard.url()).hostname}/popup.html?tab=${tabId}`);
await sleep(400);
await popup.screenshot({ path: `${out}/3-popup.png`, fullPage: true });

const mock = await ctx.newPage();
await mock.setViewportSize({ width: 1000, height: 800 });
await mock.goto("file://" + path.join(out, "site.html"));
await mock.screenshot({ path: `${out}/5-website-mock.png`, fullPage: true });

await ctx.close();
server.close();
console.log("wrote mocks/*.png");
