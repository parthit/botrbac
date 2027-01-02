// node tests/browser/dashboard/run.mjs [desktop|phone]
//
// The dashboard in a real Chromium, on the demo site (scripts/demo.py: made-up data, no
// Google). Every page linked from the menu, the pages an assistant or a computer sends a
// person to (consent, request, device), a new account's empty pages and a copy that offers
// every service, at desktop and phone width, light and dark: it answers 200, logs no error
// (a blocked script or style counts), has a language, a title and one h1, does not scroll
// sideways, cuts off no button or link text, and passes axe's WCAG 2.2 AA rules.
// Then the clicks a person relies on: a file is allowed and removed, a request approved,
// an assistant disconnected and refused from its next call, and a signed-out visitor sent
// to sign in.
//
// Looking at every page keeps four cores busy for a minute, so CI gives the desktop sizes
// one machine, and the phone sizes and the clicks another. Without an argument: all of it.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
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
  "/connections", "/connections#assistants", "/connections#hours", "/connections#roles", "/connect", "/terminal",
  "/tasks", "/tasks?tab=alarms", "/tasks?tab=events",
  "/handoffs", "/handoffs/new",
  "/terminal/roles", "/terminal/roles/new", "/terminal/activity", "/sharing", "/sharing?tab=by-me",
  "/sharing?tab=with-me", "/activity", "/activity?tab=mailbox", "/settings", "/settings/delete",
  "/admin", "/docs", "/device", "/privacy", "/terms",
];
// What a person sees before anything is connected, allowed or asked for.
const NEW_ACCOUNT = [
  "/connect", "/overview", "/inbox", "/requests", "/files", "/files?tab=allowed", "/files?tab=vault",
  "/connections", "/connections#assistants", "/connections#hours", "/connections#roles", "/terminal", "/terminal/activity",
  "/sharing", "/sharing?tab=by-me", "/activity", "/activity?tab=mailbox", "/settings", "/device",
  "/tasks", "/tasks?tab=alarms", "/tasks?tab=events", "/handoffs", "/handoffs/new",
];
// Where the optional services show.
const EVERY_SERVICE = [
  "/overview", "/connect", "/connections", "/connections#assistants", "/files", "/files?tab=allowed",
  "/files?tab=twitter", "/files?tab=gmail", "/files?tab=google_calendar", "/files?tab=outlook",
  "/files?tab=outlook_calendar", "/files?tab=onedrive", "/files?tab=notion", "/settings",
];
const SIGNED_OUT = ["/", "/login", "/docs/connect", "/faq"];
const SIZES = [
  ["desktop, light", { viewport: { width: 1280, height: 800 }, colorScheme: "light" }],
  ["desktop, dark", { viewport: { width: 1280, height: 800 }, colorScheme: "dark" }],
  ["small desktop, light", { viewport: { width: 1000, height: 800 }, colorScheme: "light" }],
  ["phone, light", { viewport: { width: 390, height: 844 }, colorScheme: "light" }],
  ["phone, dark", { viewport: { width: 390, height: 844 }, colorScheme: "dark" }],
  // Between the two, and as small as phones get: only how the page is laid out is new here.
  ["tablet on desktop, layout", { viewport: { width: 820, height: 1100 }, colorScheme: "light" }],
  ["small phone, layout", { viewport: { width: 320, height: 640 }, colorScheme: "light" }],
];
const PART = process.argv[2] ?? "";
assert.ok(["", "desktop", "phone"].includes(PART), `desktop, phone or nothing, not ${PART}`);
const sizes = SIZES.filter(([name]) => name.includes(PART));

const freePort = () =>
  new Promise((resolve) => {
    const s = createServer().listen(0, "127.0.0.1", () => {
      const { port } = s.address();
      s.close(() => resolve(port));
    });
  });
const demos = [];
async function startDemo(...flags) {
  const port = await freePort();
  const child = spawn("uv", ["run", "-q", "python", "scripts/demo.py", "--port", String(port), ...flags], {
    cwd: REPO,
    // One person opens every page at every size here: hundreds a minute, more than anyone may.
    env: { ...process.env, DASHBOARD_RATE_LIMIT: "100000" },
    stdio: ["ignore", "pipe", "inherit"],
    detached: true,
  });
  demos.push(child);
  let said = "";
  child.stdout.on("data", (d) => (said += d));
  for (let i = 0; !said.includes("Ctrl+C") && i < 240; i++) await new Promise((r) => setTimeout(r, 250));
  assert.match(said, /Ctrl\+C/, `the demo site did not start (${flags.join(" ") || "no flags"})`);
  return { base: `http://127.0.0.1:${port}`, said };
}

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
async function visitor(options) {
  const context = await browser.newContext(options);
  const page = await context.newPage();
  page.problems = [];
  page.on("console", (m) => m.type() === "error" && page.problems.push(m.text()));
  page.on("pageerror", (e) => page.problems.push(String(e)));
  return page;
}
async function signedIn(base, options) {
  const page = await visitor(options);
  await page.goto(`${base}/auth/login`);
  return page;
}

// Maya, the other person of the demo. Its "Google" signs in Sam unless told otherwise.
async function asMaya(base, options) {
  const page = await visitor(options);
  const start = await page.context().request.get(`${base}/auth/login`, { maxRedirects: 0 });
  const back = new URL(start.headers().location);
  back.searchParams.set("code", "maya-code");
  await page.goto(back.href);
  return page;
}
const handoff = (page, title) =>
  page.locator(".work h3 a", { hasText: title }).first().getAttribute("href");

// Text of a button, link or summary that its own box, or a box around it, cuts off. Text
// kept for screen readers (a 1px box) is not looked at, nor what a person can scroll to.
function cutOff() {
  const found = [];
  for (const el of document.querySelectorAll("a, button, summary, [role=button], .btn")) {
    if (!el.checkVisibility({ visibilityProperty: true, opacityProperty: true })) continue;
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!node.data.trim() || !node.parentElement.checkVisibility({ visibilityProperty: true })) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const text = range.getBoundingClientRect();
      let lost = 0;
      for (let box = node.parentElement; box && box !== document.body; box = box.parentElement) {
        const style = getComputedStyle(box);
        if (style.display === "inline" || style.display === "contents") continue;
        const edge = box.getBoundingClientRect();
        if (edge.width <= 1 || edge.height <= 1) { lost = 0; break; }
        if (/auto|scroll/.test(style.overflowX + style.overflowY)) break;
        const own = el.contains(box);
        if (own || /hidden|clip/.test(style.overflowX)) lost = Math.max(lost, text.right - edge.right, edge.left - text.left);
        if (/hidden|clip/.test(style.overflowY)) lost = Math.max(lost, text.bottom - edge.bottom, edge.top - text.top);
        if (style.position === "fixed") break;
      }
      if (lost > 1.5) found.push(`"${node.data.trim().slice(0, 60)}" by ${Math.round(lost)}px`);
    }
  }
  return found;
}

// Things that fit and still look broken: tabs on two lines, a button against another, a tick
// box on a line of its own above its words, a tag shown as text.
function outOfPlace() {
  const [GAP, GAP_ABOVE, TOUCH] = [64, 52, 40];
  const found = [];
  const shown = (el) => el.checkVisibility({ visibilityProperty: true, opacityProperty: true });
  const words = (el) => el.textContent.trim().replace(/\s+/g, " ").slice(0, 40);
  for (const bar of document.querySelectorAll("nav.tabs")) {
    const tabs = [...bar.querySelectorAll("a")].filter(shown).map((a) => a.getBoundingClientRect());
    const tops = tabs.map((t) => t.top);
    const room = document.querySelector("main").getBoundingClientRect().width - 32;
    const needed = tabs.reduce((sum, t) => sum + t.width, 0);
    // They wrap on a phone when they have to (app.css), and only then.
    if (needed < room && Math.max(...tops) - Math.min(...tops) > 8) found.push(`tabs "${bar.ariaLabel}" take more than one line`);
  }
  const buttons = [...document.querySelectorAll("main .btn, main button")].filter(shown);
  const boxes = buttons.map((b) => b.getBoundingClientRect());
  for (let i = 0; i < boxes.length; i++) {
    for (let j = i + 1; j < boxes.length; j++) {
      const [a, b] = [boxes[i], boxes[j]];
      if (a.width < 2 || b.width < 2 || buttons[i].contains(buttons[j]) || buttons[j].contains(buttons[i])) continue;
      const apart = Math.max(b.left - a.right, a.left - b.right, b.top - a.bottom, a.top - b.bottom);
      if (apart < 3) found.push(`"${words(buttons[i])}" touches "${words(buttons[j])}"`);
    }
  }
  for (const label of document.querySelectorAll("main label")) {
    const tick = label.querySelector("input[type=radio], input[type=checkbox]");
    if (!tick || !shown(tick) || !shown(label)) continue;
    const range = document.createRange();
    range.selectNodeContents(label);
    const box = tick.getBoundingClientRect();
    const lines = [...range.getClientRects()].filter((line) => line.width > 4 && line.left >= box.right - 1);
    if (box.width > 2 && words(label) && !lines.some((line) => line.top < box.bottom && line.bottom > box.top)) {
      found.push(`the box of "${words(label)}" is not beside it`);
    }
  }
  for (const icon of document.querySelectorAll("main svg")) {
    const text = icon.nextElementSibling;
    if (!text || !words(text) || !shown(icon) || !shown(text) || !/flex/.test(getComputedStyle(icon.parentElement).display)) continue;
    if (!getComputedStyle(icon.parentElement).flexDirection.startsWith("row")) continue;
    const [i, t] = [icon.getBoundingClientRect(), text.getBoundingClientRect()];
    if (i.width > 2 && (t.top >= i.bottom || t.bottom <= i.top)) found.push(`"${words(text)}" is not beside its icon`);
  }
  // Small enough to miss with a thumb. A link in running text is not a button.
  if (matchMedia("(max-width: 1100px)").matches) {
    // The cross on a message, which these pages do not show.
    const cross = document.querySelector("main").appendChild(document.createElement("button"));
    cross.className = "dismiss";
    if (cross.offsetWidth < TOUCH || cross.offsetHeight < TOUCH) found.push("the cross on a message is too small");
    cross.remove();
    for (const [i, b] of buttons.entries()) {
      if (boxes[i].width > 2 && Math.min(boxes[i].width, boxes[i].height) < TOUCH) found.push(`"${words(b) || b.ariaLabel}" is ${Math.round(boxes[i].width)}x${Math.round(boxes[i].height)}`);
    }
  }
  // Tick boxes one per line, or in one row of short ones: never a line that holds only some.
  for (const list of document.querySelectorAll("main fieldset")) {
    if (/grid|flex/.test(getComputedStyle(list).display)) continue; // columns on purpose
    const ticks = [...list.querySelectorAll(":scope > label")].filter((l) => shown(l) && l.querySelector("input[type=checkbox]"));
    const rows = new Set(ticks.map((l) => Math.round(l.getBoundingClientRect().top)));
    if (rows.size > 1 && rows.size < ticks.length) found.push(`"${words(ticks[0])}" and its tick boxes are not one per line`);
  }
  // Room nobody meant: a gap between two things on a page, or above the first in a box, that
  // is far wider than any the design has.
  const boxed = (el) => el.getBoundingClientRect();
  for (const el of document.querySelectorAll("main, main section, main form, main fieldset, main .card, main .roles")) {
    const style = getComputedStyle(el);
    if (!shown(el) || /flex|grid/.test(style.display)) continue;
    const inside = [...el.children].filter((c) => shown(c) && boxed(c).height > 0 && !/absolute|fixed/.test(getComputedStyle(c).position));
    // The home page's bands of colour have room at the top on purpose: only what is added to it counts.
    const meant = el.matches(".home .hero, .home .band") ? parseFloat(style.paddingTop) : 0;
    let edge = boxed(el).top + parseFloat(style.borderTopWidth) + meant;
    inside.forEach((child, i) => {
      const gap = boxed(child).top - edge;
      const most = i ? GAP : GAP_ABOVE;
      if (gap > most && el !== document.querySelector("main")) found.push(`${Math.round(gap)}px of nothing above "${words(child)}"`);
      edge = Math.max(edge, boxed(child).bottom);
    });
  }
  if (/<\/?(?:a|b|br|code|div|p|span|strong|time)\b[^<>]*>/.test(document.querySelector("main")?.innerText ?? "")) found.push("a tag shows as text");
  return found;
}

async function check(page, url, layoutOnly = false) {
  page.problems.length = 0;
  // A different address first: going from one #tab to another would not load the page.
  await page.goto("about:blank");
  const answer = await page.goto(url);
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
  assert.deepEqual(await page.evaluate(cutOff), [], "text is cut off");
  assert.deepEqual(await page.evaluate(outOfPlace), [], "out of place");
  if (!layoutOnly) await page.evaluate(axe);
  const axeRun = async () =>
    layoutOnly ? [] : page.evaluate(async (runOnly) => {
      const { violations } = await window.axe.run(document, { runOnly });
      return violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).slice(0, 3).join(", ")}`);
    }, RULES);
  assert.deepEqual(await axeRun(), []);
  // What a fold holds has to pass too, and fit.
  const folds = await page.evaluate(() => {
    const closed = document.querySelectorAll("main details:not([open])");
    closed.forEach((d) => (d.open = true));
    return closed.length;
  });
  if (folds) {
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "scrolls sideways with every fold open");
    assert.deepEqual(await page.evaluate(cutOff), [], "text is cut off with every fold open");
    assert.deepEqual(await page.evaluate(outOfPlace), [], "out of place with every fold open");
    assert.deepEqual(await axeRun(), []);
  }
  assert.deepEqual(page.problems, []);
}

const RETURN_TO = "https://claude.ai/api/mcp/auth_callback";
const post = async (url, body) =>
  (await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).json();
// The address an assistant opens to ask for access, and the one `botrbac login` prints.
async function consentUrl(base) {
  const { client_id } = await post(`${base}/oauth/register`, {
    client_name: "Claude",
    redirect_uris: [RETURN_TO],
    token_endpoint_auth_method: "none",
    grant_types: ["authorization_code", "refresh_token"],
    response_types: ["code"],
  });
  return `${base}/oauth/authorize?${new URLSearchParams({
    response_type: "code",
    client_id,
    redirect_uri: RETURN_TO,
    code_challenge: createHash("sha256").update("a".repeat(50)).digest("base64url"),
    code_challenge_method: "S256",
    state: "state-from-the-app",
    resource: `${base}/mcp`,
  })}`;
}
const deviceUrl = async (base) =>
  (await post(`${base}/api/terminal/device`, { hostname: "laptop", os: "linux" })).verification_uri_complete;

try {
  const { base, said } = await startDemo();
  const token = said.match(/Bearer (\S+)/)[1];

  const [fresh, every] = await Promise.all([startDemo("--new-account"), startDemo("--every-service")]);

  const consents = [["", base], ["new account, ", fresh.base], ["every service, ", every.base]];
  for (const consent of consents) consent.push(await consentUrl(consent[1]));
  const code = new URL(await deviceUrl(base)).search;
  const click = PART === "desktop" ? () => {} : step;
  // Every size at once, each in its own browser contexts: these steps only look at pages.
  // The steps after them change what the demo holds, so they run one at a time.
  await Promise.all(sizes.map(async ([name, options]) => {
    const look = (page, url) => check(page, url, name.endsWith("layout"));
    for (const [label, site, pages] of [
      ["", base, PAGES], ["new account, ", fresh.base, NEW_ACCOUNT], ["every service, ", every.base, EVERY_SERVICE],
    ]) {
      const page = await signedIn(site, options);
      for (const at of pages) await step(`${at} (${label}${name})`, () => look(page, site + at));
      const [, , consent] = consents.find(([l]) => l === label);
      await step(`consent page (${label}${name})`, async () => {
        await look(page, consent);
        // Without Drive, connecting it comes first and the assistant waits.
        const next = site === fresh.base ? page.locator("#waiting-client") : page.getByRole("button", { name: "Allow" });
        assert.ok(await next.count(), "nothing to go on with");
      });
      if (site === base) {
        await step(`a request (${name})`, async () => {
          await page.goto(`${base}/requests`);
          const at = await page.locator('main a[href^="/requests/"]').first().getAttribute("href");
          await look(page, base + at);
        });
        await step(`each handoff and its pages (${name})`, async () => {
          await page.goto(`${base}/handoffs`);
          const found = await page.locator(".work h3 a").evaluateAll((all) => all.map((a) => a.pathname));
          assert.equal(found.length, 5, "two drafts, one of them code, an offer, a free run and one that is done");
          for (const at of found) await look(page, base + at);
          const run = await page.goto(`${base}/handoffs`).then(() => handoff(page, "Finish the launch checklist"));
          await look(page, `${base}${run}/files`);
          await page.goto(`${base}/sharing?tab=people`);
          const pages = ["with", "list"].map((one) => page.locator(`a[href^="/handoffs/${one}/"]`).getAttribute("href"));
          for (const at of await Promise.all(pages)) await look(page, base + at);
        });
        // What a tap opens is on the screen, wherever the page puts it.
        await step(`an Inbox item opens in view (${name})`, async () => {
          await page.goto(`${base}/inbox`);
          await page.locator("a.inbox-row").first().click();
          await page.waitForLoadState();
          const inView = await page.locator("#inbox-item h2").evaluate((el) => {
            const box = el.getBoundingClientRect();
            return box.top >= 0 && box.bottom <= innerHeight;
          });
          assert.ok(inView, "the item it opened is not on the screen");
        });
        await step(`a computer's code (${name})`, async () => {
          await look(page, `${base}/device${code}`);
          assert.ok(await page.getByRole("button", { name: /Approve/ }).count(), "no Approve button");
        });
      }
      await page.context().close();
    }
    const guest = await visitor(options);
    for (const at of SIGNED_OUT) await step(`${at} (signed out, ${name})`, () => look(guest, base + at));
    await step(`the example on the home page (${name})`, async () => {
      await guest.goto(`${base}/`);
      const box = guest.locator("#example-handoff");
      const press = (label) => box.getByRole("button", { name: label, exact: true }).click();
      const rows = guest.locator(".mock-log li:visible");
      const fits = async () => {
        assert.deepEqual(await guest.evaluate(cutOff), [], "text is cut off");
        assert.deepEqual(await guest.evaluate(outOfPlace), [], "out of place");
        assert.ok(await guest.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "scrolls sideways");
      };
      const asked = [];
      // The browser fetches the tab's icon by itself, when it likes.
      guest.on("request", (r) => r.url().endsWith("/favicon.svg") || asked.push(r.url()));
      await press("Change");
      await fits();
      await box.getByLabel("Limit").selectOption("No limit");
      await press("Cancel");
      assert.match(await box.innerText(), /20 reads/, "Cancel kept the change");
      await press("Change");
      assert.equal(await box.getByLabel("Limit").inputValue(), "20 reads");
      await box.getByLabel("Invoice June").selectOption("Edit");
      await box.getByLabel("Ends").selectOption("7 days");
      await press("Continue");
      assert.match(await box.innerText(), /Invoice June, Edit[^]*After 7 days/);
      await press("Send");
      // It comes in line by line, and Start again stops it halfway.
      await guest.waitForFunction(() => /In progress/.test(document.querySelector("#example-handoff").innerText));
      assert.equal(await rows.count(), 6, "the lines did not come one at a time");
      await press("Start again");
      await guest.waitForTimeout(1500);
      assert.equal(await rows.count(), 4, "a line came after Start again");
      await press("Change");
      await box.getByLabel("Ends").selectOption("7 days");
      await press("Continue");
      await press("Send");
      await rows.nth(7).waitFor();
      await guest.waitForFunction(() => document.querySelector(".mock").getAnimations({ subtree: true }).length === 0);
      await fits();
      assert.match(await box.innerText(), /In progress[^]*After 7 days[^]*Nothing was sent/);
      assert.equal(await rows.count(), 8);
      assert.match(await rows.first().innerText(), /Payroll 2026[^]*Blocked/);
      await press("Start again");
      assert.match(await box.innerText(), /Not sent yet[^]*Invoice June, Read[^]*After 3 days/, "it kept the changes");
      assert.equal(await rows.count(), 4);
      assert.deepEqual(asked, [], "the example asked the server for something");
    });
    await guest.context().close();
  }));

  if (PART !== "desktop") await step("The page for chat apps", () => import("../apps.mjs"));
  if (PART !== "desktop") await step("Without JavaScript the phone's menu still opens", async () => {
    const page = await signedIn(base, { ...SIZES[3][1], javaScriptEnabled: false });
    await page.goto(`${base}/files`);
    const link = page.locator("#site-nav").getByRole("link", { name: "Activity" });
    assert.ok(!(await link.isVisible()), "the menu is open before it is asked for");
    await page.locator("a.nav-menu-link").click();
    assert.ok(await link.isVisible(), "Menu opened nothing");
    await page.context().close();
  });

  await click("A new account goes from Overview to Google in one click, then to Files", async () => {
    const page = await signedIn(fresh.base, SIZES[0][1]);
    await page.goto(`${fresh.base}/overview`);
    assert.equal(await page.locator("#site-nav").getByRole("link", { name: "Connections" }).count(), 1);
    await page.getByRole("button", { name: "Connect Google Drive" }).click();
    await page.waitForURL((url) => url.pathname === "/files");
    await page.context().close();
  });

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
  const page = await signedIn(base, { viewport: { width: 1280, height: 800 } });
  const row = (name) => page.locator("li, tr, .row").filter({ hasText: name }).last();

  await click("Allow gives an assistant a file, Remove takes it away", async () => {
    await page.goto(`${base}/files`);
    await row("Vendor contracts").getByRole("button", { name: /Allow/ }).click();
    await row("Vendor contracts").getByRole("button", { name: /Remove/ }).waitFor();
    assert.match((await call("search_files", { query: "Vendor" })).body, /Vendor contracts/);
    await row("Vendor contracts").getByRole("button", { name: /Remove/ }).click();
    await page.locator("dialog[open]").getByRole("button", { name: /Remove/ }).click();
    await row("Vendor contracts").getByRole("button", { name: /Allow/ }).waitFor();
    assert.doesNotMatch((await call("search_files", { query: "Vendor" })).body, /Vendor contracts/);
  });

  await click("An error about one field is under it, tied to it and has the focus", async () => {
    await page.goto(`${base}/connections#roles`);
    await page.locator("#role-name-new").fill("!!!");
    await page.getByRole("button", { name: "Create file list" }).click();
    const field = page.locator("#role-name-new[aria-invalid='true']");
    await field.waitFor();
    assert.ok(await field.evaluate((e) => e === document.activeElement));
    const about = await field.getAttribute("aria-describedby");
    assert.match(await page.locator(`#${about}`).textContent(), /letters or numbers/);
    await field.press("a");
    assert.equal(await page.locator(".field-error").count(), 0);
  });

  await click("The app's icon shows the Inbox count, and approving a request lowers it", async () => {
    await page.addInitScript(() => {
      Object.defineProperty(navigator, "setAppBadge", { value: async (n) => { window.iconCount = n; } });
    });
    await page.goto(`${base}/requests`);
    const before = await page.evaluate(() => window.iconCount);
    assert.ok(before > 0);
    assert.equal(before, Number(await page.locator("#site-nav .count").first().textContent()));
    const link = page.locator('a[href^="/requests/"]').first();
    await page.goto(base + (await link.getAttribute("href")));
    await page.getByRole("button", { name: "Approve", exact: true }).click();
    await page.waitForLoadState();
    assert.equal(await page.getByRole("button", { name: "Approve", exact: true }).count(), 0);
    await page.goto(`${base}/inbox`);
    assert.equal(await page.evaluate(() => window.iconCount), before - 1);
    const kept = () => caches.open("badge").then((c) => c.match("/badge")).then((r) => r && r.text());
    assert.equal(await page.evaluate(kept), String(before - 1));
  });

  await click("The open Inbox shows a new request by itself, and several are denied at once", async () => {
    const ask = (what) => call("request_access", { description: what, reason: "browser test" });
    const row = (what) => page.locator(".inbox-list li", { hasText: what });
    const box = (what) => row(what).getByRole("checkbox");
    await page.context().grantPermissions(["notifications"], { origin: base });
    await page.goto(`${base}/inbox`);
    await page.evaluate(() => navigator.serviceWorker.register("/sw.js").then(() => navigator.serviceWorker.ready));
    const devtools = await page.context().newCDPSession(page);
    const worker = new Promise((resolve) => devtools.on("ServiceWorker.workerRegistrationUpdated", (e) => e.registrations[0] && resolve(e.registrations[0].registrationId)));
    await devtools.send("ServiceWorker.enable");
    const push = async () => devtools.send("ServiceWorker.deliverPushMessage", { origin: base, registrationId: await worker, data: '{"item":"request:x"}' });
    const count = () => page.locator("#site-nav .count").first().textContent();
    const before = Number((await page.locator("#site-nav .count").count()) ? await count() : 0);

    await ask("Alpha memo");
    await ask("Beta memo");
    assert.equal(await row("Alpha memo").count(), 0);
    await page.evaluate(() => (window.samePage = true));
    await push();
    await row("Beta memo").waitFor();
    assert.equal(Number(await count()), before + 2);

    // A tick, and the bar that goes with it, stay when the next one comes in.
    await box("Alpha memo").check();
    await ask("Gamma memo");
    await push();
    await row("Gamma memo").waitFor();
    assert.ok(await box("Alpha memo").isChecked());
    assert.ok(await page.evaluate(() => window.samePage), "the page was loaded again");
    // Select all takes in the one that just came, and lets go again.
    const all = page.getByRole("checkbox", { name: "Select all" });
    const boxes = await page.locator(".inbox-list .batch-check").count();
    await all.check();
    await page.getByText(`${boxes} requests selected`).waitFor();
    await all.uncheck();
    await box("Alpha memo").check();
    await box("Beta memo").check();
    await page.getByText("2 requests selected").waitFor();
    await page.locator("#batch-requests").getByRole("button", { name: "Deny 2" }).click();
    await page.locator("dialog[open]").getByRole("button", { name: /Deny/ }).click();
    await page.getByText("2 requests denied.").first().waitFor();
    assert.equal(await row("Alpha memo").count(), 0);
    assert.equal(await row("Gamma memo").count(), 1);
    assert.equal(Number(await count()), before + 1);

    // Coming back to a page left open is enough, without a notification.
    await page.clock.install();
    await page.goto(`${base}/inbox`);
    await ask("Delta memo");
    await page.clock.runFor(6000);
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await row("Delta memo").waitFor();
  });

  await click("A free run is live on both sides, and Stop is in reach however the page is scrolled", async () => {
    const phone = { ...SIZES[3][1], hasTouch: true };
    const [sam, maya] = [await signedIn(base, phone), await asMaya(base, phone)];
    await sam.goto(`${base}/handoffs`);
    const at = base + (await handoff(sam, "Finish the launch checklist"));
    await Promise.all([sam.goto(at), maya.goto(at)]);
    const text = '<img src=x onerror="document.title=1">' + "wide".repeat(500) + " \u{1F9FE} \u05e9\u05dc\u05d5\u05dd";
    assert.doesNotMatch((await call("message_handoff", { handoff_id: at.split("/").pop(), kind: "message", text })).body, /isError":true/);
    for (const page of [sam, maya]) {
      await page.locator(".hand-talk li", { hasText: "<img src=x" }).waitFor({ timeout: 15000 });
      assert.equal(await page.locator("main img").count(), 0, "a message became a picture");
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "scrolls sideways");
      const end = await page.locator(".hand-talk").evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
      assert.ok(end < 48, `the conversation did not follow: ${end}px from its end`);
    }
    // Wherever the page is, and on what is left of the screen above a phone's keyboard.
    const stop = sam.getByRole("button", { name: "Stop", exact: true });
    const inView = () => stop.evaluate((el) => {
      const box = el.getBoundingClientRect();
      return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === el;
    });
    for (const height of [844, 400]) {
      await sam.setViewportSize({ width: 390, height });
      for (const part of [0, 0.5, 1]) {
        await sam.evaluate((p) => window.scrollTo({ top: p * document.body.scrollHeight, behavior: "instant" }), part);
        assert.ok(await inView(), `Stop is out of view at ${part} of the page, ${height}px high`);
      }
    }
    await stop.focus();
    await sam.keyboard.press("Enter");
    await sam.locator(".pill", { hasText: "Stopped" }).waitFor();
    // Her open page says so by itself, and has nothing left to press.
    await maya.locator(".pill", { hasText: "Stopped" }).waitFor({ timeout: 20000 });
    assert.equal(await maya.locator('form[action^="/handoffs/"]').count(), 0);
    assert.deepEqual([...sam.problems, ...maya.problems], []);
    await Promise.all([sam.context().close(), maya.context().close()]);
  });

  await click("A handoff is written, read through and sent with the keyboard, and answered", async () => {
    const [sam, maya] = [await signedIn(base, SIZES[3][1]), await asMaya(base, SIZES[3][1])];
    await sam.goto(`${base}/handoffs/new`);
    await sam.getByLabel("Email address").fill("maya@example.com");
    await sam.getByLabel("Title").fill("Count the lines");
    await sam.getByLabel("What to do").fill("In the notes.");
    await sam.getByLabel("Find a file by name").fill("Meeting");
    // Enter in the search box looks for files. It sends nothing and loses nothing.
    await sam.keyboard.press("Enter");
    await sam.waitForLoadState();
    await sam.getByLabel(/^Meeting notes/).waitFor();
    assert.equal(await sam.getByLabel("Title").inputValue(), "Count the lines");
    await sam.getByLabel(/^Meeting notes/).selectOption("Read");
    await sam.getByRole("button", { name: "Continue" }).first().press("Enter");
    await sam.waitForURL(/\/handoffs\/ho_/);
    const shown = await sam.locator("main").innerText();
    for (const part of ["maya@example.com", "Meeting notes.txt", "Read", "Encrypted: our server can open it"]) assert.ok(shown.includes(part), part);
    const at = sam.url();
    assert.equal((await maya.goto(at)).status(), 404, "she sees it before it was sent");
    await sam.getByRole("button", { name: "Send", exact: true }).press("Enter");
    await sam.locator(".pill", { hasText: "Sent" }).waitFor();
    await maya.goto(at);
    await maya.getByRole("button", { name: "Accept" }).click();
    await maya.locator(".pill", { hasText: "In progress" }).waitFor();
    // What someone is writing stays while the page looks for news.
    await sam.locator(".pill", { hasText: "In progress" }).waitFor({ timeout: 40000 });
    await sam.getByRole("button", { name: "Stop", exact: true }).click();
    await sam.locator(".pill", { hasText: "Stopped" }).waitFor();
    await Promise.all([sam.context().close(), maya.context().close()]);
  });

  await click("A shared list: a file is added, words typed stay, and either of the two stops it", async () => {
    const phone = { ...SIZES[3][1], hasTouch: true };
    const [sam, maya] = [await signedIn(base, phone), await asMaya(base, phone)];
    await sam.goto(`${base}/sharing?tab=people`);
    const at = base + (await sam.locator('a[href^="/handoffs/list/"]').getAttribute("href"));
    await Promise.all([sam.goto(at), maya.goto(at)]);
    const asks = (page) => page.getByRole("heading", { name: "A task asks for a file" });
    await asks(sam).waitFor();
    assert.equal(await asks(maya).count(), 0, "she sees what only he decides");
    await sam.getByRole("button", { name: /^Add/ }).press("Enter");
    await sam.getByText("Added for this task.").first().waitFor();
    assert.equal(await asks(sam).count(), 0);

    // Without the tick nothing is saved, and what was typed is still there.
    await sam.getByLabel("Reads").fill("7");
    await sam.getByRole("button", { name: "Save" }).click();
    assert.ok(await sam.getByLabel(/Only put things in it/).evaluate((el) => el.validity.valueMissing));
    assert.equal(await sam.getByLabel("Reads").inputValue(), "7");
    await sam.getByLabel(/Only put things in it/).check();
    await sam.getByRole("button", { name: "Save" }).click();
    await sam.getByText("0 of 7 reads").waitFor();

    await maya.getByRole("button", { name: /^Stop/ }).press("Enter");
    await maya.getByText("Both of you have to turn it on again.").waitFor();
    await sam.reload();
    await sam.getByText("Both of you have to turn it on again.").waitFor();
    assert.equal(await sam.getByRole("button", { name: /^(Stop|Cancel)/ }).count(), 0);
    assert.deepEqual([...sam.problems, ...maya.problems], []);
    await Promise.all([sam.context().close(), maya.context().close()]);
  });

  await click("Disconnect refuses the assistant from its next call", async () => {
    assert.equal((await call("list_allowed")).status, 200);
    await page.goto(`${base}/connections#assistants`);
    await page.getByRole("button", { name: /^Disconnect\s+Claude/ }).click();
    await page.locator("dialog[open]").getByRole("button", { name: /Disconnect/ }).click();
    await page.waitForLoadState();
    await page.waitForTimeout(500);
    assert.equal((await call("list_allowed")).status, 401);
    // Its card goes too, without loading the page again.
    await page.getByRole("button", { name: /^Disconnect\s+Claude/ }).waitFor({ state: "detached" });
  });

  await click("A signed-out visitor is sent to sign in, and back", async () => {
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
  for (const demo of demos) process.kill(-demo.pid, "SIGTERM"); // uv and the Python it started
}
console.log(failed ? `${failed} failed` : "all passed");
process.exit(failed ? 1 : 0);
