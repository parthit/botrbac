// Bot RBAC Tab Guard. Notices when another extension has a debugger on a tab (how AI
// browser extensions click, type and read) and, while it does, holds that tab to the
// website rules on this computer's Bot RBAC role. Until the role has such rules,
// nothing is limited. It never attaches a debugger itself.
//
// The rules come from `botrbac tab-guard host` on this computer (native messaging),
// which checks the role's signature. What this worker blocks, Chrome enforces
// (declarativeNetRequest rules scoped to the one tab); another extension cannot
// remove them.
importScripts("rules.js");
const { NO_RULES, hostOf, covering, siteBlock, readOnly, tabRules } = TabGuardRules;

const HOST = "com.botrbac.tab_guard";
const POLL_MS = 300;
const RULES_EVERY_MS = 30_000;
const REPORT_EVERY_MS = 60_000; // one Activity row a minute for the same rule on a tab
const LOG_MAX = 200;

const guarded = new Map(); // tabId -> { since, notes: Map(ruleId -> note), blocked }
const reported = new Map(); // "tab|kind|family|host" -> when
let rules = NO_RULES;
let status = { linked: false, error: "", role: "", site: "", at: 0 };
let nextRule = 1;
let ready = null;

async function log(kind, detail) {
  const { log = [] } = await chrome.storage.local.get("log");
  log.unshift({ at: Date.now(), kind, ...detail });
  await chrome.storage.local.set({ log: log.slice(0, LOG_MAX) });
}

// Tell botrbac, for Activity. The rule that fired, never the page's address.
function report(tabId, note) {
  const key = [tabId, note.kind, note.family, note.host].join("|");
  if (Date.now() - (reported.get(key) || 0) < REPORT_EVERY_MS) return;
  reported.set(key, Date.now());
  chrome.runtime
    .sendNativeMessage(HOST, { type: "event", kind: note.kind, family: note.family, host: note.host })
    .catch(() => {});
}

async function refresh() {
  const before = JSON.stringify(rules);
  try {
    const reply = await chrome.runtime.sendNativeMessage(HOST, { type: "rules" });
    if (reply?.ok) {
      rules = { ...NO_RULES, ...reply.rules };
      status = { linked: true, error: "", role: reply.role || "", site: reply.site || "", at: Date.now() };
    } else {
      // The saved role cannot be used (logged out, edited, too old). Keep the last
      // rules this worker was given: a broken role must not lift them.
      status = { ...status, linked: true, error: reply?.error || "no answer", at: Date.now() };
    }
  } catch (error) {
    status = { ...status, linked: false, error: String(error?.message || error), at: Date.now() };
  }
  await chrome.storage.local.set({ rules, status });
  // Not linked means no rules can arrive: say so on the icon, on every tab.
  chrome.action.setBadgeText({ text: status.linked ? "" : "!" }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ color: "#b8411b" }).catch(() => {});
  if (JSON.stringify(rules) !== before) await reapply();
}

// One change to Chrome's rules at a time. Two at once for the same tab (a tab being
// taken just as the role changes) would both add rules, and only one set would be
// remembered and removed later.
let ruleWork = Promise.resolve();
const leftover = new Map(); // entry of a released tab whose rules Chrome would not remove -> tabId
function setRules(tabId, entry) {
  const run = ruleWork.then(async () => {
    const live = guarded.get(tabId) === entry;
    const made = live ? tabRules(rules, tabId, nextRule) : [];
    nextRule += made.length;
    try {
      await chrome.declarativeNetRequest.updateSessionRules({
        removeRuleIds: [...entry.notes.keys()],
        addRules: made.map((m) => m.rule),
      });
      entry.notes = new Map(made.map((m) => [m.rule.id, m.note]));
      entry.retry = false;
    } catch (error) {
      // Chrome refused the change (its rule limit, say). Chrome applies a change whole
      // or not at all, so the old rules stand; the next poll tries again.
      entry.retry = live;
      // A tab the assistant has left keeps its rules until they are removed: remember it.
      if (!live && entry.notes.size) leftover.set(entry, tabId);
      console.warn("Tab Guard: rules not applied to tab", tabId, error);
    }
  });
  ruleWork = run;
  return run;
}

async function show(tabId) {
  const entry = guarded.get(tabId);
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab) return;
  const look = entry && !entry.blocked ? readOnly(rules, hostOf(tab.url || "")) : null;
  chrome.action.setBadgeText({ tabId, text: entry ? (look ? "LOOK" : "ON") : "" }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#b8411b" }).catch(() => {});
  if (!hostOf(tab.url || "")) return;
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["guard.js"] });
    await chrome.tabs.sendMessage(tabId, { botrbac: look ? "bar" : "clear" });
  } catch {
    // A page extensions cannot script (the Web Store): no bar there, the rules still hold.
  }
}

async function take(tabId, url) {
  const entry = { since: Date.now(), notes: new Map(), blocked: null };
  guarded.set(tabId, entry);
  await setRules(tabId, entry);
  const host = hostOf(url);
  const block = siteBlock(rules, host);
  if (block) {
    // The page is already loaded, so blocking its requests is not enough: take the tab away.
    entry.blocked = block;
    await log("outside", { tabId, host });
    report(tabId, { kind: "open", ...block });
    const page = chrome.runtime.getURL("blocked.html") + "?from=" + encodeURIComponent(url);
    await chrome.tabs.update(tabId, { url: page }).catch(() => {});
  } else {
    await log("taken", { tabId, host, look: Boolean(readOnly(rules, host)) });
  }
  await show(tabId);
}

async function release(tabId) {
  const entry = guarded.get(tabId);
  if (!entry) return;
  guarded.delete(tabId);
  await setRules(tabId, entry); // no longer in `guarded`: this only removes its rules
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!entry.blocked) await log("released", { tabId, host: hostOf(tab?.url || "") });
  if (tab) await show(tabId);
}

// The role changed: give every tab an assistant has the new rules.
async function reapply() {
  for (const [tabId, entry] of guarded) {
    await setRules(tabId, entry);
    await show(tabId);
  }
}

async function tick() {
  const targets = await chrome.debugger.getTargets();
  const own = chrome.runtime.getURL("");
  const taken = new Map();
  for (const t of targets) {
    if (t.type === "page" && t.attached && t.tabId !== undefined) taken.set(t.tabId, t.url);
  }
  for (const [tabId, url] of taken) {
    if (!guarded.has(tabId) && !url.startsWith(own)) await take(tabId, url);
  }
  for (const [tabId, entry] of [...guarded]) {
    if (!taken.has(tabId)) await release(tabId);
    else if (entry.retry) await setRules(tabId, entry);
  }
  for (const [entry, tabId] of [...leftover]) {
    leftover.delete(entry);
    await setRules(tabId, entry); // puts itself back if Chrome refuses again
  }
}

function start() {
  ready ??= (async () => {
    // Rules from a worker the browser stopped would stay behind with nobody to remove them.
    const old = await chrome.declarativeNetRequest.getSessionRules();
    await chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: old.map((r) => r.id) });
    const kept = await chrome.storage.local.get(["rules", "status"]);
    if (kept.rules) rules = { ...NO_RULES, ...kept.rules };
    if (kept.status) status = kept.status;
    await refresh();
    setInterval(refresh, RULES_EVERY_MS);
    let busy = false;
    setInterval(async () => {
      if (busy) return;
      busy = true;
      try {
        await tick();
      } finally {
        busy = false;
      }
    }, POLL_MS);
  })();
  return ready;
}

// A tab an assistant has, on a new page: it may have been taken somewhere it may not be
// (a link, a redirect), and the bar depends on the site.
chrome.tabs.onUpdated.addListener(async (tabId, change, tab) => {
  const entry = guarded.get(tabId);
  if (!entry || change.status !== "complete") return;
  const url = tab.url || "";
  if (url.startsWith(chrome.runtime.getURL(""))) return;
  const block = siteBlock(rules, hostOf(url));
  if (block) {
    // Also when it was already taken away once and has been sent to another such site.
    entry.blocked = block;
    await log("outside", { tabId, host: hostOf(url) });
    report(tabId, { kind: "open", ...block });
    const page = chrome.runtime.getURL("blocked.html") + "?from=" + encodeURIComponent(url);
    await chrome.tabs.update(tabId, { url: page }).catch(() => {});
    return;
  }
  entry.blocked = null;
  await show(tabId);
});
chrome.tabs.onRemoved.addListener((tabId) => release(tabId));

chrome.declarativeNetRequest.onRuleMatchedDebug?.addListener(({ request, rule }) => {
  const note = guarded.get(request.tabId)?.notes.get(rule.ruleId);
  if (!note) return; // not ours, or the allow rule for listed sites
  const to = hostOf(request.url);
  const from = hostOf(request.initiator || "");
  // A rule listing several sites: name the one this request touched.
  const host = note.host ?? (covering(to, rules[note.family === "site-off" ? "off" : "read"]) || covering(from, rules.read));
  log(note.kind === "write" ? "blocked-write" : "blocked-site", { tabId: request.tabId, host: to, method: request.method });
  report(request.tabId, { ...note, host });
});

chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  if (message?.botrbac !== "state") return false;
  start()
    .then(() => (message.fresh ? refresh() : null))
    .then(() => reply({ rules, status, guarded: [...guarded].map(([tabId, e]) => ({ tabId, since: e.since, blocked: e.blocked })) }));
  return true;
});

// The alarm restarts the worker if the browser stopped it; each poll keeps it awake.
chrome.alarms.create("botrbac-wake", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(start);
chrome.runtime.onStartup.addListener(start);
chrome.runtime.onInstalled.addListener(start);
start();
