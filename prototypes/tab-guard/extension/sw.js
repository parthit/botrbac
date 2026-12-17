// Bot RBAC Tab Guard (prototype). Notices when another extension has a debugger on a
// tab (how AI browser extensions click, type and read) and, while it does, limits
// that tab: the browser blocks its writes and its moves to other sites, parts of the
// page are hidden, and what happened is logged. It never attaches a debugger itself.

const DEFAULTS = {
  mode: "read-only", // "read-only": no POST/PUT/PATCH/DELETE. "act": writes allowed.
  sites: [], // hosts the assistant may use (subdomains included). Empty: any site.
  hide: [], // "host selector" lines: parts of a page the assistant does not get.
};
const WRITES = ["post", "put", "patch", "delete"];
const POLL_MS = 400;
const LOG_MAX = 200;

const guarded = new Map(); // tabId -> { since, ruleIds, outside }
let nextRule = 1;
let ready = null;

async function config() {
  const { config = {} } = await chrome.storage.local.get("config");
  return { ...DEFAULTS, ...config };
}

function hostOf(url) {
  try {
    return new URL(url).hostname;
  } catch {
    return "";
  }
}

function inSites(host, sites) {
  return !sites.length || sites.some((s) => host === s || host.endsWith("." + s));
}

async function log(kind, detail) {
  const { log = [] } = await chrome.storage.local.get("log");
  log.unshift({ at: Date.now(), kind, ...detail });
  await chrome.storage.local.set({ log: log.slice(0, LOG_MAX) });
}

function rulesFor(tabId, cfg) {
  const rules = [];
  const add = (priority, action, condition) =>
    rules.push({ id: nextRule++, priority, action: { type: action }, condition: { tabIds: [tabId], ...condition } });
  if (cfg.sites.length) {
    // The tab may not go to, or frame, a site outside the list.
    add(1, "block", { resourceTypes: ["main_frame", "sub_frame"] });
    add(2, "allow", { resourceTypes: ["main_frame", "sub_frame"], requestDomains: cfg.sites });
  }
  if (cfg.mode === "read-only") add(3, "block", { requestMethods: WRITES });
  return rules;
}

async function tell(tabId, cfg, on, outside = false) {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab || !/^https?:/.test(tab.url || "")) return;
  const host = hostOf(tab.url);
  const selectors = cfg.hide
    .map((line) => line.trim().split(/\s+(.*)/))
    .filter(([h, sel]) => sel && (host === h || host.endsWith("." + h)))
    .map(([, sel]) => sel);
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["guard.js"] });
    await chrome.tabs.sendMessage(tabId, { botrbac: on ? "guard" : "release", mode: cfg.mode, selectors, outside });
  } catch {
    // A page extensions cannot script (the Web Store, chrome://): nothing to hide there.
  }
}

async function take(tabId, url) {
  const cfg = await config();
  const host = hostOf(url);
  const outside = !inSites(host, cfg.sites);
  const rules = rulesFor(tabId, cfg);
  await chrome.declarativeNetRequest.updateSessionRules({ addRules: rules });
  const blockIds = rules.filter((r) => r.action.type === "block").map((r) => r.id);
  guarded.set(tabId, { since: Date.now(), ruleIds: rules.map((r) => r.id), blockIds, outside });
  chrome.action.setBadgeText({ tabId, text: cfg.mode === "read-only" ? "RO" : "ON" }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ tabId, color: outside ? "#8a3418" : "#b8411b" }).catch(() => {});
  if (outside) {
    // The page is already loaded, so hiding parts is not enough: take the tab away.
    await log("outside", { tabId, host });
    const back = chrome.runtime.getURL("blocked.html") + "?from=" + encodeURIComponent(url);
    await chrome.tabs.update(tabId, { url: back }).catch(() => {});
    return;
  }
  await log("taken", { tabId, host, mode: cfg.mode });
  await tell(tabId, cfg, true);
}

async function release(tabId) {
  const entry = guarded.get(tabId);
  if (!entry) return;
  guarded.delete(tabId);
  await chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: entry.ruleIds });
  chrome.action.setBadgeText({ tabId, text: "" }).catch(() => {});
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  await log("released", { tabId, host: hostOf(tab?.url || "") });
  if (tab) await tell(tabId, await config(), false);
}

async function tick() {
  const targets = await chrome.debugger.getTargets();
  const taken = new Map();
  for (const t of targets) {
    if (t.type === "page" && t.attached && t.tabId !== undefined) taken.set(t.tabId, t.url);
  }
  for (const [tabId, url] of taken) {
    if (!guarded.has(tabId) && !url.startsWith(chrome.runtime.getURL(""))) await take(tabId, url);
  }
  for (const tabId of [...guarded.keys()]) {
    if (!taken.has(tabId)) await release(tabId);
  }
}

function start() {
  ready ??= (async () => {
    // Rules from a worker that was stopped would stay behind with nobody to remove them.
    const old = await chrome.declarativeNetRequest.getSessionRules();
    await chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: old.map((r) => r.id) });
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

// A guarded tab that loads a new page needs its banner and hidden parts again.
chrome.tabs.onUpdated.addListener(async (tabId, change) => {
  if (change.status === "complete" && guarded.has(tabId)) await tell(tabId, await config(), true);
});
chrome.tabs.onRemoved.addListener((tabId) => release(tabId));

chrome.declarativeNetRequest.onRuleMatchedDebug?.addListener(({ request, rule }) => {
  if (!guarded.has(request.tabId)) return;
  // The allow rule for listed sites matches too; only a block is worth a row.
  if (!guarded.get(request.tabId).blockIds.includes(rule.ruleId)) return;
  const write = WRITES.includes(request.method.toLowerCase());
  log(write ? "blocked-write" : "blocked-site", {
    tabId: request.tabId,
    host: hostOf(request.url),
    method: request.method,
    from: hostOf(request.initiator || ""),
  });
});

chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  if (message?.botrbac !== "state") return false;
  start().then(() => reply({ guarded: [...guarded].map(([tabId, e]) => ({ tabId, ...e })) }));
  return true;
});

// The alarm restarts the worker if the browser stopped it; each poll keeps it awake.
chrome.alarms.create("botrbac-wake", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(start);
chrome.runtime.onStartup.addListener(start);
chrome.runtime.onInstalled.addListener(start);
start();
