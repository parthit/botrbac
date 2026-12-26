// Bot RBAC Tab Guard. Notices when another extension has a debugger on a tab (how AI
// browser extensions click, type and read) and, while it does, holds that tab to the
// website rules on this computer's Bot RBAC role. Until the role has such rules,
// nothing is limited. It never attaches a debugger itself.
//
// The rules come from `botrbac tab-guard host` on this computer (native messaging),
// which checks the role's signature. What this worker blocks, Chrome enforces
// (declarativeNetRequest rules for the tabs it holds, and for the service workers of
// the sites open in them); another extension cannot remove them.
importScripts("rules.js");
const { NO_RULES, hostOf, covering, siteBlock, readOnly, limits, tabRules, workerRules, noWebrtc, pageRules } = TabGuardRules;

const HOST = "com.botrbac.tab_guard";
// How long an assistant can have a tab before it is held. Chrome has no event for another
// extension attaching a debugger, so this worker asks, often while the role has rules
// (tests/browser/tab_guard/measure.mjs: what that costs). An assistant mostly takes a tab it
// has just opened, moved or grouped, so for a moment after those it asks more often still.
const POLL_MS = 25;
const BUSY_POLL_MS = 5;
const BUSY_MS = 500;
const SWEEP_MS = 100; // between looks for tabs this worker never heard of
const LINGER_MS = 500; // held on after a debugger goes: the assistant may take it again at once
const IDLE_POLL_MS = 500; // while the role limits nothing
const RULES_EVERY_MS = 30_000;
const REPORT_EVERY_MS = 60_000; // one Activity row a minute for the same rule on a tab
const LOG_MAX = 200;
const NEW_TAB_MS = 1500; // how long a new tab is held while it is not known who opened it
const CHROME = Number(/Chrome\/(\d+)/.exec(navigator.userAgent)?.[1] || 0);
const NO_TAB = -1; // chrome.tabs.TAB_ID_NONE: requests that belong to no tab

// Every tab an assistant has, and every tab a page in one of them opened (window.open, a
// link or form with a target, a popup): those are held to the same rules for as long as
// the tab that opened them is, or a page could carry on in a tab of its own. Chrome's
// rules hold every tab that is not in `free` (the person's own tabs), so a tab is held
// from the moment it exists, before this worker has heard of it. A new tab nobody has
// claimed yet is `pending` until Chrome says which tab opened it.
const guarded = new Map(); // tabId -> { since, blocked, opener, pending, hosts: Set, replay }
const free = new Set(); // tabIds that are not held
const openedBy = new Map(); // tabId -> the tab a page opened it from, for every tab Chrome told us of
const reported = new Map(); // "tab|kind|family|host" -> when
let rules = NO_RULES;
let status = { linked: false, error: "", role: "", site: "", note: "", at: 0 };
let live = new Map(); // ruleId -> note, for the rules Chrome has now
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
    if (reply?.ok && reply.rules && typeof reply.rules === "object") {
      rules = { ...NO_RULES, ...reply.rules };
      status = { linked: true, error: "", role: reply.role || "", site: reply.site || "", note: reply.note || "", at: Date.now() };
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

// One change to Chrome's rules at a time, each made from the state as it is when it
// runs. Two at once would both add rules, and only one set would be remembered and
// removed later.
let ruleWork = inherit().catch((error) => console.warn("Tab Guard: could not read its rules", error));
let retry = false;
function sync() {
  const run = ruleWork.then(async () => {
    let made = [];
    if (guarded.size) {
      made.push(...tabRules(rules, { excludedTabIds: [NO_TAB, ...free] }, nextRule));
      const hosts = [...new Set([...guarded.values()].flatMap((e) => [...e.hosts]))];
      made.push(...workerRules(rules, hosts, nextRule + made.length));
      const sure = [...guarded].filter(([, e]) => !e.pending).map(([id]) => id);
      made.push(...pageRules(rules, sure, nextRule + made.length, CHROME));
    }
    nextRule += made.length;
    try {
      const apply = () =>
        chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: [...live.keys()], addRules: made.map((m) => m.rule) });
      await apply().catch((error) => {
        // One pattern (or the page mark) this Chrome does not take would refuse them all: the
        // rules for whole sites, which have neither, still go in.
        console.warn("Tab Guard: rules without patterns only", error);
        made = made.filter((m) => !m.rule.condition.regexFilter && m.rule.action.type !== "modifyHeaders");
        return apply();
      });
      live = new Map(made.map((m) => [m.rule.id, m.note]));
      retry = false;
      watchPages();
      chrome.storage.session.set({ notes: Object.fromEntries(live) }).catch(() => {});
    } catch (error) {
      // Chrome refused the change (its rule limit, say). Chrome applies a change whole
      // or not at all, so the old rules stand; the next poll tries again.
      retry = true;
      console.warn("Tab Guard: rules not applied", error);
    }
  });
  ruleWork = run;
  return run;
}

// webrtc.js runs in new pages only while an assistant has a tab whose pages need it.
let watching = null; // not known yet: an earlier worker may have left it on
let pageWork = Promise.resolve();
function watchPages() {
  pageWork = pageWork
    .then(async () => {
      const want = guarded.size > 0 && !rules.off_all && Boolean(rules.only || rules.read_all || rules.read.length);
      watching ??= (await chrome.scripting.getRegisteredContentScripts({ ids: ["webrtc"] })).length > 0;
      if (want === watching) return;
      if (want) {
        await chrome.scripting.registerContentScripts([
          { id: "webrtc", js: ["webrtc.js"], matches: ["<all_urls>"], allFrames: true, matchOriginAsFallback: true, runAt: "document_start", world: "MAIN", persistAcrossSessions: false },
        ]);
      } else await chrome.scripting.unregisterContentScripts({ ids: ["webrtc"] });
      watching = want;
    })
    .catch((error) => {
      watching = null;
      console.warn("Tab Guard: WebRTC script not changed", error);
    });
}

// The same for a page that is already there, and for one without the mark (a service
// worker made it): as soon as this worker hears of it, which the page's scripts can beat.
function stripWebrtc() {
  for (const name of ["RTCPeerConnection", "webkitRTCPeerConnection"]) {
    try {
      Object.defineProperty(self, name, { get() {}, set() {}, configurable: false });
    } catch {
      // Already taken away.
    }
  }
}
async function strip(tabId, only = null) {
  const entry = guarded.get(tabId);
  if (!entry || entry.pending || !limits(rules)) return;
  const frames = (await chrome.webNavigation.getAllFrames({ tabId }).catch(() => null)) || [];
  const top = hostOf(frames.find((f) => f.frameId === 0)?.url || "");
  for (const { frameId, url } of frames) {
    if ((only !== null && frameId !== only) || !noWebrtc(rules, hostOf(url), top)) continue;
    chrome.scripting
      .executeScript({ target: { tabId, frameIds: [frameId] }, world: "MAIN", injectImmediately: true, func: stripWebrtc })
      .catch(() => {});
  }
}

// The rules a worker the browser stopped left in Chrome. They stay in force until this one
// has looked at the tabs itself and replaced them, so a restart lets nothing through. The
// tabs they leave alone are the ones that were the person's.
async function inherit() {
  const old = await chrome.declarativeNetRequest.getSessionRules().catch(() => []);
  const { notes = {} } = await chrome.storage.session.get("notes").catch(() => ({}));
  live = new Map(old.map((r) => [r.id, notes[r.id] || null]));
  nextRule = Math.max(0, ...live.keys()) + 1;
  const skipped = old.find((r) => r.condition.excludedTabIds)?.condition.excludedTabIds;
  const held = Boolean(skipped);
  for (const tab of await chrome.tabs.query({})) {
    if (!guarded.has(tab.id) && (!held || skipped.includes(tab.id))) free.add(tab.id);
  }
}

// Whether an assistant has a tab right now (not only tabs that one of its pages opened).
const holding = () => [...guarded.values()].some((e) => e.opener === null && !e.pending);
const newEntry = (fields) => ({ since: Date.now(), blocked: null, opener: null, pending: false, hosts: new Set(), held: [], ...fields });

// Tabs opened from an assistant's tab, kept across a restart of this worker.
function save() {
  const held = [...guarded].filter(([, e]) => e.opener !== null && !e.pending).map(([id, e]) => [id, e.opener]);
  chrome.storage.session.set({ held }).catch(() => {});
}

async function show(tabId) {
  const entry = guarded.get(tabId);
  if (entry?.pending) return;
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab) return;
  const look = entry && !entry.blocked ? readOnly(rules, hostOf(tab.url || "")) : null;
  chrome.action.setBadgeText({ tabId, text: entry ? (look ? "LOOK" : "ON") : "" }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#b8411b" }).catch(() => {});
  if (!hostOf(tab.url || "")) return;
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["guard.js"], injectImmediately: true });
    await chrome.tabs.sendMessage(tabId, { botrbac: look ? "bar" : "clear" });
  } catch {
    // A page extensions cannot script (the Web Store): no bar there, the rules still hold.
  }
}

// A held tab on a site it may not be on: take it away. The page is already loaded, so
// blocking its requests is not enough.
async function check(tabId, url) {
  const entry = guarded.get(tabId);
  if (!entry || entry.pending || url.startsWith(chrome.runtime.getURL(""))) return;
  const block = siteBlock(rules, hostOf(url));
  if (block) {
    // Also when it was already taken away once and has been sent to another such site.
    // Only while it is still there: a tab that has since gone on to an allowed page is not
    // pulled back off it, nor one already on its way to another page (that page gets its
    // own check, and the rules keep requests off this site meanwhile).
    const now = await chrome.tabs.get(tabId).catch(() => null);
    if (now?.url !== url || (now.pendingUrl && now.pendingUrl !== url)) return;
    entry.blocked = block;
    const page = chrome.runtime.getURL("blocked.html") + "?from=" + encodeURIComponent(url);
    await chrome.tabs.update(tabId, { url: page }).catch(() => {});
    await log("outside", { tabId, host: hostOf(url) });
    report(tabId, { kind: "open", ...block });
    return;
  }
  entry.blocked = null;
  await show(tabId);
}

async function take(tabId, url) {
  // A tab a page of the assistant's opened may be taken by the assistant itself: it is
  // then held for as long as the assistant has it, not only while its opener is held.
  const entry = guarded.get(tabId) || newEntry();
  Object.assign(entry, { opener: null, pending: false });
  guarded.set(tabId, entry);
  free.delete(tabId);
  const host = hostOf(url);
  if (host) entry.hosts.add(host);
  const block = siteBlock(rules, host);
  let moved = null;
  if (block) {
    // First of all: until the page is gone, the assistant can read it.
    entry.blocked = block;
    const page = chrome.runtime.getURL("blocked.html") + "?from=" + encodeURIComponent(url);
    moved = chrome.tabs.update(tabId, { url: page }).catch(() => {});
  } else strip(tabId);
  await sync();
  save();
  await adopt(tabId);
  if (block) {
    await moved;
    await log("outside", { tabId, host });
    report(tabId, { kind: "open", ...block });
  } else {
    await log("taken", { tabId, host, look: Boolean(readOnly(rules, host)) });
  }
  // Not waited for: a page that never finishes loading must not hold up the next look.
  show(tabId);
}

// A page in a held tab opened this one: hold it too.
async function opened(tabId, opener, url) {
  const entry = guarded.get(tabId) || newEntry();
  const was = entry.opener;
  Object.assign(entry, { opener, pending: false });
  guarded.set(tabId, entry);
  const host = hostOf(url || "");
  if (host) entry.hosts.add(host);
  free.delete(tabId);
  await sync();
  strip(tabId);
  save();
  if (was === opener) return;
  await log("opened", { tabId, host });
  for (const { request, note } of entry.held.splice(0)) record(request, note);
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (tab?.url) await check(tabId, tab.url);
  await adopt(tabId);
}

// Tabs a page in this tab opened before it was held (in the moment before the assistant's
// tab was noticed, say): the page can still reach them, so they are held now too.
async function adopt(tabId) {
  for (const [child, source] of [...openedBy]) {
    if (source === tabId && !guarded.has(child)) await opened(child, tabId, "");
  }
}

// From Chrome 161 a tab an extension opens (chrome.tabs.create) names that extension as what
// asked for its page; before, nothing was named. A frame an extension put in a held page is
// named the same way, so such a tab is not let go at once like the address bar's: it waits
// NEW_TAB_MS for Chrome to say a page opened it.
const byWebPage = (initiator) => Boolean(initiator) && !initiator.startsWith("chrome-extension://");
const settled = new Map(); // tabId -> when a new tab turned out to be the person's own
async function release(tabId, replay = false) {
  const entry = guarded.get(tabId);
  if (!entry) return;
  guarded.delete(tabId);
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (tab) free.add(tabId);
  // What a page in it opened was held because it was: those go too.
  for (const [id, e] of [...guarded]) if (e.opener === tabId) await release(id);
  if (!holding()) for (const [id, e] of [...guarded]) if (e.pending) await release(id);
  await sync();
  save();
  if (entry.pending) {
    // A new tab that no page in a held tab opened. If Chrome refused its first page while
    // it was held, load that page again: when Chrome said who opened it (`replay`), or
    // when no web page asked for it (the address bar, a bookmark, another program, an extension).
    const again = entry.replay;
    const reload = replay || Boolean(again && !byWebPage(again.initiator));
    if (tab && reload) settled.set(tabId, Date.now());
    if (tab && again && reload) await chrome.tabs.update(tabId, { url: again.url }).catch(() => {});
    return;
  }
  if (entry.opener === null && !entry.blocked) await log("released", { tabId, host: hostOf(tab?.url || "") });
  if (tab) await show(tabId);
}

// The role changed: give every tab an assistant has the new rules.
async function reapply() {
  await sync();
  for (const tabId of guarded.keys()) {
    strip(tabId);
    await show(tabId);
  }
}

let swept = 0;
async function tick() {
  const targets = await chrome.debugger.getTargets();
  const own = chrome.runtime.getURL("");
  const taken = new Map();
  for (const t of targets) {
    if (t.type === "page" && t.attached && t.tabId !== undefined) taken.set(t.tabId, t.url);
  }
  for (const [tabId, url] of taken) {
    const entry = guarded.get(tabId);
    const held = entry && entry.opener === null && !entry.pending;
    if (!held && !url.startsWith(own)) await take(tabId, url);
  }
  for (const [tabId, entry] of [...guarded]) {
    if (!guarded.has(tabId)) continue;
    if (taken.has(tabId)) entry.gone = 0;
    if (entry.opener === null && !entry.pending && !taken.has(tabId)) {
      entry.gone ||= Date.now();
      busyUntil = Math.max(busyUntil, Date.now() + LINGER_MS);
      if (Date.now() - entry.gone >= LINGER_MS) await release(tabId);
    }
    // A new tab Chrome never said a held tab opened (a new tab page, a bookmark): the person's.
    else if (entry.pending && Date.now() > entry.until) await release(tabId);
    // Kept across a restart, but what opened it is no longer held.
    else if (entry.opener !== null && !guarded.has(entry.opener)) await release(tabId);
  }
  if (retry) await sync();
  if (Date.now() - swept < SWEEP_MS) return;
  swept = Date.now();
  // A tab this worker never heard of is held by Chrome's rules until it is placed.
  for (const tab of await chrome.tabs.query({})) {
    if (guarded.has(tab.id) || free.has(tab.id)) continue;
    if (holding()) guarded.set(tab.id, newEntry({ pending: true, until: Date.now() + NEW_TAB_MS }));
    else {
      free.add(tab.id);
      if (guarded.size) await sync();
    }
  }
}

let looking = null;
function poll() {
  looking ??= tick()
    .catch((error) => console.warn("Tab Guard: could not look at the tabs", error))
    .finally(() => (looking = null));
  return looking;
}
let timer = null; // set once the worker has started
let busyUntil = 0;
function keepPolling() {
  clearTimeout(timer);
  const wait = !limits(rules) ? IDLE_POLL_MS : Date.now() < busyUntil ? BUSY_POLL_MS : POLL_MS;
  timer = setTimeout(() => poll().finally(keepPolling), wait);
}
// Something that tends to come just before an assistant takes a tab: look now.
function soon() {
  if (timer === null || !limits(rules)) return;
  busyUntil = Date.now() + BUSY_MS;
  poll().finally(keepPolling);
}

function start() {
  ready ??= (async () => {
    const kept = await chrome.storage.local.get(["rules", "status"]);
    if (kept.rules) rules = { ...NO_RULES, ...kept.rules };
    if (kept.status) status = kept.status;
    await ruleWork; // inherit
    // Tabs a page opened before the restart; let go at the first poll if their opener is not held.
    const { held = [] } = await chrome.storage.session.get("held").catch(() => ({}));
    for (const [tabId, opener] of held) {
      if (!free.has(tabId) && !guarded.has(tabId)) guarded.set(tabId, newEntry({ opener }));
    }
    await poll();
    await sync(); // the inherited rules go, or are replaced by today's
    keepPolling();
    // botrbac takes a moment to start: the tabs are held by the last rules meanwhile.
    await refresh();
    setInterval(refresh, RULES_EVERY_MS);
  })().catch((error) => {
    ready = null; // the next alarm tries again
    throw error;
  });
  return ready;
}

// A new tab while an assistant has one. Chrome's rules hold it already (it is not in
// `free`); it stays held until Chrome says what opened it.
chrome.tabs.onCreated.addListener((tab) => {
  soon();
  if (guarded.has(tab.id) || free.has(tab.id)) return;
  if (!holding()) {
    free.add(tab.id);
    return;
  }
  guarded.set(tab.id, newEntry({ pending: true, until: Date.now() + NEW_TAB_MS }));
});

// Chrome names the tab a page opened a new one from: window.open (also with noopener or
// as a popup window), a link or a form with a target.
chrome.webNavigation.onCreatedNavigationTarget.addListener(async ({ sourceTabId, tabId, url }) => {
  openedBy.set(tabId, sourceTabId);
  if (guarded.has(sourceTabId)) await opened(tabId, sourceTabId, url);
  else if (guarded.get(tabId)?.pending) await release(tabId, true);
});

// The sites a held tab has been on, for the rules on their service workers. Every frame
// counts, and a site stays on the list until the tab is let go.
chrome.webNavigation.onBeforeNavigate.addListener(({ tabId, frameId, url }) => {
  if (frameId === 0) soon();
  const entry = guarded.get(tabId);
  const host = hostOf(url);
  if (!entry || !host || entry.hosts.has(host)) return;
  entry.hosts.add(host);
  sync();
});

chrome.webNavigation.onCommitted.addListener(({ tabId, frameId }) => {
  if (frameId === 0) soon();
  strip(tabId, frameId);
});
chrome.tabs.onActivated.addListener(soon);

// A tab an assistant has, on a new page: it may have been taken somewhere it may not be
// (a link, a redirect), and the bar depends on the site.
chrome.tabs.onUpdated.addListener(async (tabId, change, tab) => {
  if (change.status || change.groupId !== undefined) soon();
  if (change.status === "complete") await check(tabId, tab.url || "");
});
chrome.tabs.onReplaced.addListener(async (added, removed) => {
  const entry = guarded.get(removed);
  if (entry) {
    guarded.delete(removed);
    guarded.set(added, entry);
    for (const e of guarded.values()) if (e.opener === removed) e.opener = added;
    save();
  } else if (free.delete(removed)) free.add(added);
  if (guarded.size) await sync();
});
chrome.tabs.onRemoved.addListener(async (tabId) => {
  await release(tabId);
  free.delete(tabId);
  settled.delete(tabId);
  openedBy.delete(tabId);
});

function record(request, note) {
  const to = hostOf(request.url);
  const from = hostOf(request.initiator || "");
  // A rule listing several sites: name the one this request touched.
  const host = note.host ?? (covering(to, rules[note.family === "site-off" ? "off" : "read"]) || covering(from, rules.read));
  log(note.kind === "write" ? "blocked-write" : "blocked-site", { tabId: request.tabId, host: to, method: request.method });
  report(request.tabId, { ...note, host });
}

chrome.declarativeNetRequest.onRuleMatchedDebug?.addListener(({ request, rule }) => {
  const note = live.get(rule.ruleId);
  if (!note) return; // not ours, or the allow rule for listed sites
  let entry = guarded.get(request.tabId);
  const page = request.type === "main_frame" && String(request.method).toLowerCase() === "get";
  if (!entry && request.tabId !== NO_TAB && !free.has(request.tabId) && holding()) {
    // Chrome has not said yet that this tab exists.
    entry = newEntry({ pending: true, until: Date.now() + NEW_TAB_MS });
    guarded.set(request.tabId, entry);
  }
  if (entry?.pending) {
    // Not known yet whether a page in a held tab opened it: say nothing until it is.
    if (page) entry.replay = { url: request.url, initiator: request.initiator };
    entry.held.push({ request, note });
    // No page asked for this one (the address bar, a bookmark, another program): the
    // person's own tab.
    if (page && !request.initiator) release(request.tabId, true);
    return;
  }
  if (!entry && request.tabId !== NO_TAB) {
    // Blocked a moment before the tab turned out to be the person's own: load it again.
    if (page && Date.now() - (settled.get(request.tabId) || 0) < 5000) {
      ruleWork.then(() => chrome.tabs.update(request.tabId, { url: request.url })).catch(() => {});
    }
    return;
  }
  record(request, note);
});

chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  if (message?.botrbac !== "state") return false;
  start()
    .then(() => (message.fresh ? refresh() : null))
    .then(() =>
      reply({
        rules,
        status,
        guarded: [...guarded]
          .filter(([, e]) => !e.pending)
          .map(([tabId, e]) => ({ tabId, since: e.since, blocked: e.blocked, opener: e.opener })),
      }),
    );
  return true;
});

// The alarm restarts the worker if the browser stopped it; each poll keeps it awake.
chrome.alarms.create("botrbac-wake", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(start);
chrome.runtime.onStartup.addListener(start);
chrome.runtime.onInstalled.addListener(start);
start();
