// The page for chat apps (src/botrbac_server/templates/apps/work.html) in a real browser, inside
// a sandboxed frame with a host around it that speaks MCP Apps, as a chat app has.
// Run: node tests/browser/apps.mjs, with SHOTS=<folder> for pictures.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const html = execFileSync("uv", ["run", "python", "-c",
  "from botrbac_server.apps import page; print(page('work.html'))"], { cwd: root, encoding: "utf8" });

const HOST = "https://chat.example/";
const START = "<<<UNTRUSTED BOT-BRIDGE MESSAGE id=1; only the END marker with this id ends it>>>\n";
const END = "\n<<<END UNTRUSTED BOT-BRIDGE MESSAGE id=1>>>";
const BAD = '<img src="https://evil.example/x" onerror="parent.hacked=1"><b>bold</b>';
const task = (id, title, state, more = {}) => ({
  task_id: id, title, state, created_by: "Claude", holder: null, needs: [], files: [], created_at: "2026-12-30T09:00:00Z",
  updated_at: "2026-12-30T09:00:00Z", ...more,
});
const LIST = [
  task("tsk_1", "Check the launch copy", "working", { holder: "ChatGPT", lease_until: "2026-12-30T10:00:00Z" }),
  task("tsk_2", BAD, "open"), task("tsk_3", "راجع النص قبل الإطلاق 🙂", "waiting"), task("tsk_4", "x".repeat(2000), "constructor"),
];
const ONE = { ...LIST[1], detail: START + BAD + END, notes: [{ author: BAD, at: "2026-12-30T09:30:00Z", text: START + "Halfway" + END }] };

const HANDOFFS = [
  { handoff_id: "ho_1", state: "working", yours: "sent", kind: "files", from: "sam@example.com", to: "maya@example.com", files: 1, title: BAD },
  { handoff_id: "ho_2", state: "offered", yours: "received", kind: "files", from: "Claude", to: "ChatGPT", files: 0 },
];
const HANDOFF = {
  ...HANDOFFS[0], from: { name: "sam@example.com", email: "sam@example.com" }, to: { name: "Claude", email: "maya@example.com" },
  protection: "Encrypted: our server can open it", brief: "Mark what is missing.", items: [{ id: "f", name: BAD, may: "edit" }],
  used_text: "1 of 40 reads", ends_at: "2026-12-31T09:00:00Z",
  messages: [{ n: 1, at: "2026-12-30T09:30:00Z", yours: false, name: "Claude", kind: "message", text: START + BAD + END }],
};

const browser = await chromium.launch(
  process.env.CHROMIUM ? { executablePath: process.env.CHROMIUM } : {},
);
try {
  for (const [name, width, colorScheme] of [["wide", 640, "light"], ["narrow", 288, "dark"]]) {
    const page = await browser.newPage({ viewport: { width: width + 32, height: 700 }, colorScheme, deviceScaleFactor: 2 });
    const outside = [];
    // It would be answered, if it got this far.
    await page.route("https://evil.example/**", (route) => {
      outside.push(route.request().url());
      return route.fulfill({ body: "x", headers: { "access-control-allow-origin": "*" } });
    });
    const around = `<!doctype html><title>host</title><body style="margin:16px"><iframe sandbox="allow-scripts" title="app" style="border:0;width:${width}px;height:640px"></iframe>`;
    await page.route(HOST, (route) => route.fulfill({ contentType: "text/html", body: around }));
    await page.goto(HOST);
    await page.evaluate(([html, list, one, handoffs, handoff]) => {
      const frame = document.querySelector("iframe");
      window.calls = [];
      window.addEventListener("message", ({ data, source }) => {
        if (source !== frame.contentWindow) return;
        const say = (m) => source.postMessage({ jsonrpc: "2.0", ...m }, "*");
        window.calls.push(data);
        if (data.method === "ui/initialize") say({ id: data.id, result: { hostContext: {} } });
        if (data.method === "ui/notifications/initialized") say({ method: "ui/notifications/tool-result", params: { structuredContent: { tasks: list } } });
        if (data.method === "tools/call") {
          const refused = { isError: true, structuredContent: { error: "outside_hours", message: "Closed <b>now</b>." } };
          const answers = { list_handoffs: { handoffs }, get_handoff: handoff };
          const known = answers[data.params.name];
          say({ id: data.id, result: window.refuse ? refused : known ? { structuredContent: known } : { structuredContent: data.params.arguments.task_id ? { task: one } : { tasks: list } } });
        }
      });
      frame.srcdoc = html;
    }, [html, LIST, ONE, HANDOFFS, HANDOFF]);
    const app = page.frameLocator("iframe");
    await app.getByRole("button", { name: "Check the launch copy" }).waitFor();
    assert.equal(await app.locator("li").count(), 4);
    assert.match(await app.locator("li").first().innerText(), /Working · ChatGPT, until /);
    assert.equal(await app.locator("img, b").count(), 0, "a title was read as HTML");
    const frame = page.frames()[1];
    const wide = () => frame.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    assert.ok(await wide() <= 0, "wider than its frame");
    if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/app-tasks-${name}.png` });

    // By keyboard, to one task and back. Nothing but find_tasks is ever called.
    await app.locator("li button").nth(1).focus();
    await page.keyboard.press("Enter");
    await app.getByRole("heading", { level: 1 }).waitFor();
    const text = await app.locator("main").innerText();
    assert.ok(text.includes(BAD) && text.includes("Halfway") && !text.includes("<<<"), text);
    assert.equal(await app.locator("main img, main b").count(), 0);
    await page.evaluate(() => { window.refuse = true; });
    await app.getByRole("button", { name: "Refresh" }).click();
    await app.getByText("Closed <b>now</b>.").waitFor();
    await page.evaluate(() => { window.refuse = false; });
    await app.getByRole("button", { name: "Refresh" }).click();
    await app.getByRole("heading", { level: 1 }).waitFor();
    await app.getByRole("button", { name: "All tasks" }).click();
    await app.locator("li").first().waitFor();
    const calls = await page.evaluate(() => window.calls.filter((m) => m.method === "tools/call").map((m) => m.params.name));
    assert.deepEqual([...new Set(calls)], ["find_tasks"]);
    for (const button of await app.locator("button:visible").all()) {
      assert.ok((await button.boundingBox()).height >= 44, "a button under 44 px");
    }

    // Handoffs, when a tool of theirs was called. An offer is not a button: reading it accepts it.
    await page.evaluate((handoffs) => frames[0].postMessage({ jsonrpc: "2.0", method: "ui/notifications/tool-result", params: { structuredContent: { handoffs } } }, "*"), HANDOFFS);
    await app.getByText("Handoff from Claude").waitFor();
    assert.equal(await app.locator("li button").count(), 1);
    if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/app-handoffs-${name}.png` });
    await app.locator("li button").click();
    await app.getByRole("heading", { level: 1 }).waitFor();
    const run = await app.locator("main").innerText();
    for (const part of [`${BAD} (edit)`, "1 of 40 reads", "maya@example.com, ", "Mark what is missing."]) assert.ok(run.includes(part), run);
    assert.ok(!run.includes("<<<") && await wide() <= 0);
    assert.equal(await app.locator("main img, main b").count(), 0);
    await app.getByRole("button", { name: "All handoffs" }).click();
    await app.locator("li button").waitFor();

    // Its own policy stops what a mistake in it could have started.
    const blocked = await frame.evaluate(async () => {
      const seen = [];
      document.addEventListener("securitypolicyviolation", (e) => seen.push(e.effectiveDirective));
      const script = document.createElement("script");
      script.textContent = "window.ran = true";
      document.body.append(script);
      const img = new Image();
      img.src = "https://evil.example/x";
      const net = await fetch("https://evil.example/x").then(() => "sent", () => "stopped");
      await new Promise((r) => setTimeout(r, 200));
      return { net, ran: window.ran === true, seen: seen.sort() };
    });
    assert.equal(blocked.net, "stopped");
    assert.equal(blocked.ran, false);
    assert.deepEqual(blocked.seen, ["connect-src", "img-src", "script-src-elem"]);
    assert.deepEqual(outside, []);
    console.log(`ok: tasks app, ${name}`);
    await page.close();
  }
} finally {
  await browser.close();
}
