// The Tab Guard extension's decisions, against the cases botrbac's Python side is held to
// (tests/tab_guard_vectors.json), so the two cannot drift apart.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import "../../src/botrbac_cli/tab_guard_extension/rules.js";

const { siteBlock, readOnly, limits, tabRules, workerRules, noWebrtc, pageRules, hostOf, NO_RULES } = globalThis.TabGuardRules;
const { cases } = JSON.parse(readFileSync(new URL("../tab_guard_vectors.json", import.meta.url)));

for (const c of cases) {
  test(c.name, () => {
    assert.equal(Boolean(siteBlock(c.rules, c.host)), c.blocked, "blocked");
    assert.equal(Boolean(readOnly(c.rules, c.host)), c.look_only, "look only");
  });
}

test("no rules means no Chrome rules for a tab", () => {
  assert.equal(limits(NO_RULES), false);
  assert.deepEqual(tabRules(NO_RULES, { excludedTabIds: [-1, 7] }, 1), []);
});

test("every Chrome rule leaves the person's tabs alone", () => {
  // Rules name the tabs they skip (requests of no tab, and the person's own), so a tab a
  // held page opens is held before anyone knows its id.
  const rules = { only: ["github.com"], off: ["chase.com"], off_all: false, read: ["mail.google.com"], read_all: false };
  const made = tabRules(rules, { excludedTabIds: [-1, 7] }, 100);
  assert.ok(made.length >= 4);
  for (const { rule } of made) {
    assert.deepEqual(rule.condition.excludedTabIds, [-1, 7]);
    assert.equal(rule.condition.tabIds, undefined);
  }
  assert.deepEqual(made.map((m) => m.rule.id), made.map((_, i) => 100 + i));
});

test("held pages are marked for webrtc.js, and only the tabs known to be held", () => {
  assert.deepEqual(pageRules(NO_RULES, [7], 1), []);
  assert.deepEqual(pageRules({ ...NO_RULES, off: ["chase.com"] }, [7], 1), []);
  assert.deepEqual(pageRules({ ...NO_RULES, only: ["a.test"] }, [], 1), []);
  const look = pageRules({ ...NO_RULES, read: ["mail.test"] }, [7], 5, 157);
  assert.deepEqual(look.map((m) => m.rule.id), [5, 6]);
  for (const { rule } of [...look, ...pageRules({ ...NO_RULES, only: ["a.test"] }, [7], 1, 157)]) {
    assert.deepEqual(rule.condition.tabIds, [7]);
    assert.equal(rule.action.type, "modifyHeaders");
    const added = Object.fromEntries(rule.action.responseHeaders.map((h) => [h.header, h]));
    assert.match(added["connection-allowlist"].value, /;webrtc=block/);
    assert.equal(added["connection-allowlist"].operation, "append"); // the site's own one stays
    // The allow rule for listed sites is at 2 and would switch a lower one off.
    assert.equal(rule.priority, 5);
  }
  const rules = { ...NO_RULES, read: ["mail.test"] };
  assert.equal(noWebrtc(rules, "www.mail.test", "other.test"), true);
  assert.equal(noWebrtc(rules, "", "mail.test"), true); // an empty frame in its page
  assert.equal(noWebrtc(rules, "other.test", "other.test"), false);
  assert.equal(noWebrtc({ ...NO_RULES, only: ["a.test"] }, "a.test", "a.test"), true);
});

test("a Chrome that would crash on Connection-Allowlist gets the mark alone", () => {
  for (const version of [121, 156, undefined]) {
    const [{ rule }] = pageRules({ ...NO_RULES, only: ["a.test"] }, [7], 1, version);
    assert.deepEqual(rule.action.responseHeaders.map((h) => h.header), ["server-timing"]);
  }
});

test("a site is the same site however its address is written", () => {
  for (const [url, host] of [
    ["https://chase.com./login", "chase.com"],
    ["https://CHASE.com/", "chase.com"],
    ["view-source:https://chase.com/x", "chase.com"],
    ["blob:https://chase.com/1-2-3", "chase.com"],
    ["https://user@chase.com:8443/", "chase.com"],
    ["https://%63hase.com/", "chase.com"],
    ["http://0x5db8d822/", "93.184.216.34"],
    ["about:blank", ""],
    ["chrome-extension://abc/blocked.html?from=https://chase.com", ""],
    ["", ""],
  ]) assert.equal(hostOf(url), host, url);
});

const matching = (made, url, method) =>
  made.filter(({ rule }) => {
    const c = rule.condition;
    return c.regexFilter && new RegExp(c.regexFilter, "i").test(url) && !(c.excludedRequestMethods || []).includes(method);
  });

test("a public number is caught, a private one is not", () => {
  const made = tabRules({ ...NO_RULES, off: ["chase.com"] }, 1, 1);
  const isPrivate = (a, b) =>
    [0, 10, 127].includes(a) || (a === 100 && b >= 64 && b < 128) || (a === 169 && b === 254) || (a === 172 && b >= 16 && b < 32) || (a === 192 && b === 168);
  for (let a = 0; a < 256; a++) {
    for (let b = 0; b < 256; b++) {
      const host = `${a}.${b}.7.1`;
      assert.equal(Boolean(siteBlock({ ...NO_RULES, off: ["chase.com"] }, host)), !isPrivate(a, b), host);
    }
  }
  for (const url of ["https://93.184.216.34/", "http://93.184.216.34:8080/x", "wss://8.8.8.8/s", "https://[2606:4700::1111]/"])
    assert.ok(matching(made, url, "get").length, url);
  for (const url of ["http://127.0.0.1:3000/", "http://192.168.1.1/", "http://[::1]/", "http://[fd00::1]/", "https://93.184.216.34.example.com/", "https://a.test/?u=https://8.8.8.8/"])
    assert.equal(matching(made, url, "get").length, 0, url);
});

test("look only refuses an address that says it changes something, and only those", () => {
  const made = tabRules({ ...NO_RULES, read_all: true }, 1, 1);
  for (const url of [
    "https://news.test/unsubscribe?u=7", "https://a.test/account/logout", "https://a.test/log-out/", "https://a.test/item.php?action=delete&id=1",
    "https://a.test/?logout=1", "https://a.test/vote?id=3&how=up", "https://a.test/delete.php?id=1", "https://a.test/x?a=1&do=confirm", "https://a.test/a/remove#x",
  ]) assert.ok(matching(made, url, "get").length, url);
  for (const url of [
    "https://a.test/", "https://a.test/search?q=delete", "https://a.test/docs/how-to-delete-a-branch", "https://a.test/remove.svg", "https://a.test/blog/voters",
    "https://a.test/confirmed", "https://a.test/#/delete", "https://a.test/?next=/logout",
  ]) assert.equal(matching(made, url, "get").length, 0, url);
});

test("look only opens no connection that stays open, for a tab and for a worker", () => {
  const rules = { ...NO_RULES, read: ["mail.test"] };
  for (const made of [tabRules(rules, 1, 1), workerRules(rules, ["mail.test"], 1)]) {
    const live = made.filter(({ rule }) => rule.condition.resourceTypes.length === 2 && !rule.condition.excludedRequestMethods);
    assert.equal(live.length, 2);
    for (const { rule } of live) assert.deepEqual(rule.condition.resourceTypes, ["websocket", "webtransport"]);
  }
  assert.equal(workerRules(rules, [], 1).length, 0);
});
