// The service worker (templates/sw.js): what a push shows, and the number on the app's icon.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const SOURCE = readFileSync(new URL("../../src/scoped_drive_mcp/templates/sw.js", import.meta.url), "utf8");

function worker({ kept, badges = true, cacheWorks = true, pages = 0, shows = true } = {}) {
  const on = {};
  const seen = { badge: [], shown: [], told: [] };
  const open = Array.from({ length: pages }, () => ({
    postMessage: (m) => void seen.told.push([m, seen.badge.length]),
  }));
  const store = new Map(kept === undefined ? [] : [["/badge", kept]]);
  const cache = {
    match: async (key) => (store.has(key) ? new Response(store.get(key)) : undefined),
    put: async (key, response) => void store.set(key, await response.text()),
  };
  const self = {
    addEventListener: (name, run) => (on[name] = run),
    registration: {
      showNotification: async (title, options) => {
        if (!shows) throw new TypeError("not allowed");
        seen.shown.push(options);
      },
    },
    clients: { matchAll: async () => open },
    navigator: badges ? { setAppBadge: async (n) => void seen.badge.push(n) } : {},
    caches: { open: async () => { if (!cacheWorks) throw new Error("no storage"); return cache; } },
  };
  vm.runInNewContext(SOURCE, { self, Response, Promise, URL });
  const push = async (item) => {
    let done;
    on.push({ data: { json: () => ({ item }) }, waitUntil: (p) => (done = p) });
    await done;
  };
  return { push, seen, store };
}

test("each push adds one to the number the last page left", async () => {
  const w = worker({ kept: "2" });
  await w.push("request:a");
  await w.push("request:b");
  assert.deepEqual(w.seen.badge, [3, 4]);
  assert.equal(w.store.get("/badge"), "4");
});

test("the first push, before any page was opened, shows 1", async () => {
  const w = worker();
  await w.push("request:a");
  assert.deepEqual(w.seen.badge, [1]);
});

test("a browser with no icon number, or no storage, still shows the notification", async () => {
  for (const w of [worker({ badges: false }), worker({ cacheWorks: false })]) {
    await w.push("request:a");
    assert.equal(w.seen.shown.length, 1);
    assert.equal(w.seen.shown[0].body, "An assistant is asking for access");
    assert.deepEqual(w.seen.badge, []);
  }
});

test("open pages are told, after the number is kept, and nothing about what came in", async () => {
  const w = worker({ kept: "2", pages: 2 });
  await w.push("request:secret-id");
  assert.deepEqual(w.seen.told, [["inbox", 1], ["inbox", 1]]);
});

test("open pages are told even when the notification could not be shown", async () => {
  const w = worker({ pages: 1, shows: false });
  await assert.rejects(w.push("request:a"));
  assert.deepEqual(w.seen.told, [["inbox", 0]]);
});
