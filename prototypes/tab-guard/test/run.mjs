// node test/run.mjs: the guard against a stand-in assistant, in a real Chromium.
import assert from "node:assert/strict";
import { launch, sleep } from "./browser.mjs";
import { serve } from "./site.mjs";

const PORT = 8137;
const MAIL = `http://mail.test:${PORT}/`;
const OTHER = `http://other.test:${PORT}/`;
const SETTLE = 1500; // longer than the guard's poll

const { server, posts } = await serve(PORT);
const { guard, agent, close } = await launch();
// `guarded` is the worker's own map of the tabs it is limiting.
const state = () => guard.call(() => [...guarded].map(([tabId, entry]) => ({ tabId, ...entry })));
const kinds = async () => (await guard.call(async () => (await chrome.storage.local.get("log")).log || [])).map((r) => r.kind);
const A = (name, ...args) => agent.call((n, a) => self.agent[n](...a), name, args);
let failed = 0;
async function step(name, fn) {
  try {
    await fn();
    console.log("ok   ", name);
  } catch (error) {
    failed++;
    console.log("FAIL ", name, "\n      ", error.message.split("\n")[0]);
  }
}

try {
  await guard.call((config) => chrome.storage.local.set({ config, log: [] }), {
    mode: "read-only",
    sites: ["mail.test"],
    hide: ["mail.test #payroll", "mail.test .acct", "mail.test #to"],
  });
  const tab = await A("open", MAIL);
  await sleep(SETTLE);

  await step("a tab nobody drives is left alone", async () => {
    assert.deepEqual(await state(), []);
    assert.match(await A("plain", tab), /net pay 4,812/);
  });

  await A("attach", tab);
  await sleep(SETTLE);

  await step("the guard notices the assistant's debugger", async () => {
    const now = await state();
    assert.equal(now.length, 1);
    assert.equal(now[0].tabId, tab);
  });
  await step("hidden parts are not in what the assistant reads", async () => {
    const text = await A("text", tab);
    assert.doesNotMatch(text, /4,812|00-1234-567|Card ending 4242/);
    assert.match(text, /\[hidden by Bot RBAC\]/);
    assert.match(text, /Q3 plan/); // the rest of the page is still there
    assert.equal(await A("run", tab, "document.querySelector('#to').value"), "");
  });
  await step("a part added later is hidden too", async () => {
    await A("run", tab, "document.querySelector('main').insertAdjacentHTML('beforeend', '<div class=acct>late 4242</div>')");
    await sleep(200);
    assert.doesNotMatch(await A("text", tab), /late 4242/);
  });
  await step("read only: the assistant's click on Send sends nothing", async () => {
    await A("click", tab, "#send");
    await sleep(600);
    assert.match(await A("run", tab, "document.querySelector('#result').textContent"), /^Not sent/);
    assert.deepEqual(posts, []);
  });
  await step("read only: a write it makes itself is blocked too", async () => {
    const out = await A("run", tab, "fetch('/send',{method:'POST'}).then(r=>r.text()).catch(e=>'blocked')");
    assert.equal(out, "blocked");
    assert.deepEqual(posts, []);
  });
  await step("it cannot take the tab to a site off the list", async () => {
    assert.equal(await A("goto", tab, OTHER), "net::ERR_BLOCKED_BY_CLIENT");
  });

  await A("goto", tab, MAIL);
  await sleep(SETTLE);
  await step("after a reload on the site, parts are hidden again", async () => {
    assert.doesNotMatch(await A("text", tab), /4,812/);
  });

  await A("detach", tab);
  await sleep(SETTLE);
  await step("when the assistant leaves, the person's page comes back and works", async () => {
    assert.deepEqual(await state(), []);
    assert.match(await A("plain", tab), /net pay 4,812/);
    await agent.call((id) => chrome.scripting.executeScript({ target: { tabId: id }, world: "MAIN", func: () => sendReply() }), tab);
    await sleep(500);
    assert.deepEqual(posts, [`mail.test:${PORT}/send`]);
  });

  const away = await A("open", OTHER);
  await sleep(SETTLE);
  await A("attach", away);
  await sleep(SETTLE);
  await step("a tab taken on a site off the list is moved to the blocked page", async () => {
    assert.match(await A("url", away), /^chrome-extension:\/\/.*blocked\.html/);
  });

  await step("what happened is in the log", async () => {
    const seen = new Set(await kinds());
    for (const kind of ["taken", "released", "blocked-write", "blocked-site", "outside"]) {
      assert.ok(seen.has(kind), `no ${kind} row`);
    }
  });
} finally {
  close();
  server.close();
}
console.log(failed ? `\n${failed} failed` : "\nall passed");
process.exit(failed ? 1 : 0);
