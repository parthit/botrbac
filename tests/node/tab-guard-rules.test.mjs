// The Tab Guard extension's decisions, against the cases botrbac's Python side is held to
// (tests/tab_guard_vectors.json), so the two cannot drift apart.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import "../../src/botrbac_cli/tab_guard_extension/rules.js";

const { siteBlock, readOnly, limits, tabRules, NO_RULES } = globalThis.TabGuardRules;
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
