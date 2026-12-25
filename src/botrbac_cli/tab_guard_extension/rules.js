// What the role's website rules mean for one tab. Shared by the worker and the popup.
// The same decisions as botrbac_cli/tabguard.py and patterns.py.
(() => {
  const NO_RULES = { only: null, off: [], off_all: false, read: [], read_all: false };
  // Every method but these is a write: WebDAV sites change data with MOVE, COPY, PROPPATCH...
  const READS = ["get", "head", "options"];
  const EVERY_TYPE = [
    "main_frame", "sub_frame", "stylesheet", "script", "image", "font", "object",
    "xmlhttprequest", "ping", "csp_report", "media", "websocket", "webtransport",
    "webbundle", "other",
  ];

  // A connection that stays open carries what is sent as well as what is read, and Chrome
  // cannot tell which: look only refuses to open one.
  const LIVE = ["websocket", "webtransport"];
  // Addresses that say they change something when opened (`/unsubscribe?id=7`,
  // `?action=delete`, `?logout=1`). Look only refuses these too: a plain link is a GET like
  // any reading, so this goes by the words and does not claim to know every one.
  // In small groups: Chrome refuses a pattern that is over 2 KB once compiled.
  const VERBS = ["unsubscribe|opt-?out|log-?out|sign-?out", "delete|destroy|remove", "approve|reject|confirm", "accept|decline|vote"];
  const ACTIONS = VERBS.flatMap((words) => [
    `^https?://[^?#]*/(?:${words})(?:\\.php|\\.aspx?|\\.do)?/?(?:[?#]|$)`,
    `[?&](?:${words})=`,
    `[?&](?:action|act|cmd|op|do|method|task)=(?:${words})(?:[&#]|$)`,
  ]);
  // A server on the internet reached by its number has no name for a rule to match. Chrome
  // writes every spelling of an IPv4 address (2130706433, 0x7f.1) as four decimal numbers
  // before it looks. This computer and private networks are left out: a number is the usual
  // way to name a server there. (Spelled as what is public: these patterns have no "not".)
  const NUMBERS = [
    "(?:[1-9]|1[1-9]|[2-9][0-9]|10[1-9]|11[0-9]|12[0-689]|1[345][0-9]|16[0-8]|17[013-9]|18[0-9]|19[013-9]|2[0-9][0-9])\\.[0-9.]+",
    "100\\.(?:[0-9]|[1-5][0-9]|6[0-3]|12[89]|1[3-9][0-9]|2[0-9][0-9])\\.[0-9.]+",
    "169\\.(?:[0-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-35])\\.[0-9.]+",
    "172\\.(?:[0-9]|1[0-5]|3[2-9]|[4-9][0-9]|[12][0-9][0-9])\\.[0-9.]+",
    "192\\.(?:[0-9]|[1-9][0-9]|1[0-57-9][0-9]|16[0-79]|2[0-9][0-9])\\.[0-9.]+",
    "\\[(?:[23][0-9a-f][0-9a-f][0-9a-f]|::ffff|64:ff9b):[0-9a-f:.]*\\]",
  ];
  const isNumber = (host) => NUMBERS.some((n) => new RegExp(`^${n}$`).test(host));
  const NUMBERED = NUMBERS.map((n) => `^(?:https?|wss?)://${n}(?::[0-9]+)?(?:[/?#]|$)`);

  // The website an address belongs to. `chase.com.` is chase.com, and `view-source:` and
  // `blob:` show the site inside them.
  function hostOf(url) {
    try {
      const parsed = new URL(String(url).replace(/^(?:view-source:|blob:)+/i, ""));
      return /^https?:$/.test(parsed.protocol) ? parsed.hostname.replace(/\.+$/, "") : "";
    } catch {
      return "";
    }
  }

  // The listed host that covers `host` (itself or a parent), or "".
  function covering(host, hosts) {
    return hosts.find((h) => host === h || host.endsWith("." + h)) || "";
  }

  // Why an assistant may not use this host: { family, host } naming the rule, or null.
  function siteBlock(rules, host) {
    if (!host) return null; // not a website (a new tab, a browser page)
    if (rules.off_all) return { family: "site-off", host: "*" };
    const off = covering(host, rules.off);
    if (off) return { family: "site-off", host: off };
    if (rules.only) return covering(host, rules.only) ? null : { family: "site", host: "" };
    if (rules.off.length && isNumber(host)) return { family: "site-off", host: "number" };
    return null;
  }

  // The rule that makes this host look-only: { family, host }, or null.
  function readOnly(rules, host) {
    if (!host) return null;
    if (rules.read_all) return { family: "site-read", host: "*" };
    const read = covering(host, rules.read);
    if (read) return { family: "site-read", host: read };
    return rules.read.length && !rules.only && isNumber(host) ? { family: "site-read", host: "number" } : null;
  }

  function limits(rules) {
    return Boolean(rules.only || rules.off.length || rules.off_all || rules.read.length || rules.read_all);
  }

  // The conditions a look-only site adds: [what matches, the rule's name if it is not one of
  // the role's sites]. A write to such a site, a write one of its pages makes anywhere, a
  // connection that stays open, and an address that says it changes something.
  function lookOnly(rules) {
    if (rules.read_all) {
      return [
        [{ resourceTypes: EVERY_TYPE, excludedRequestMethods: READS }, "*"],
        [{ resourceTypes: LIVE }, "*"],
        ...ACTIONS.map((regexFilter) => [{ resourceTypes: EVERY_TYPE, regexFilter }, "*"]),
      ];
    }
    if (!rules.read.length) return [];
    const to = { requestDomains: rules.read };
    const from = { initiatorDomains: rules.read };
    return [
      [{ ...to, resourceTypes: EVERY_TYPE, excludedRequestMethods: READS }],
      [{ ...from, resourceTypes: EVERY_TYPE, excludedRequestMethods: READS }],
      [{ ...to, resourceTypes: LIVE }],
      [{ ...from, resourceTypes: LIVE }],
      ...ACTIONS.map((regexFilter) => [{ ...to, resourceTypes: EVERY_TYPE, regexFilter }]),
      // With a list of the only sites, a number is reached only when it is on the list.
      ...(rules.only ? [] : NUMBERED).map((regexFilter) => [{ resourceTypes: EVERY_TYPE, excludedRequestMethods: READS, regexFilter }, "number"]),
    ];
  }

  // Chrome's own blocking rules for the tabs an assistant has. `scope` says which tabs:
  // { tabIds: [...] }, or { excludedTabIds: [...] } for every tab but those (so a tab
  // that has only just been opened is held before anyone has seen it). A tab id alone
  // means that one tab. Each rule comes with what to log when it fires. A higher
  // priority wins, so a block beats the allow.
  function tabRules(rules, scope, firstId) {
    if (typeof scope === "number") scope = { tabIds: [scope] };
    const out = [];
    let id = firstId;
    const add = (priority, type, condition, note) =>
      out.push({ rule: { id: id++, priority, action: { type }, condition: { ...scope, ...condition } }, note });
    if (rules.off_all) {
      add(3, "block", { resourceTypes: EVERY_TYPE }, { kind: "open", family: "site-off", host: "*" });
    } else {
      if (rules.only) {
        // Every kind of request, not only opening a page: a page on the list that could
        // still fetch from, or load an image from, any other site could carry what it
        // shows out in the address.
        add(1, "block", { resourceTypes: EVERY_TYPE }, { kind: "open", family: "site", host: "" });
        add(2, "allow", { resourceTypes: EVERY_TYPE, requestDomains: rules.only }, null);
      }
      if (rules.off.length) {
        add(3, "block", { resourceTypes: EVERY_TYPE, requestDomains: rules.off }, { kind: "open", family: "site-off" });
        for (const regexFilter of rules.only ? [] : NUMBERED) {
          add(3, "block", { resourceTypes: EVERY_TYPE, regexFilter }, { kind: "open", family: "site-off", host: "number" });
        }
      }
    }
    for (const [condition, host] of lookOnly(rules)) {
      add(4, "block", condition, { kind: "write", family: "site-read", ...(host && { host }) });
    }
    return out;
  }

  // The same limits for requests that belong to no tab (Chrome gives them tab id -1): a
  // site's service worker fetching for its pages is the one that matters, since a page
  // can hand it a request and it sends that on. `hosts` are the sites open in the tabs
  // an assistant has; only their workers are held, and only by those sites' rules.
  function workerRules(rules, hosts, firstId) {
    const out = [];
    if (!hosts.length) return out;
    let id = firstId;
    const add = (condition, note) =>
      out.push({
        rule: { id: id++, priority: 4, action: { type: "block" }, condition: { tabIds: [-1], initiatorDomains: hosts, resourceTypes: EVERY_TYPE, ...condition } },
        note,
      });
    if (rules.off_all) {
      add({}, { kind: "open", family: "site-off", host: "*" });
    } else {
      if (rules.only) add({ excludedRequestDomains: rules.only }, { kind: "open", family: "site", host: "" });
      if (rules.off.length) {
        add({ requestDomains: rules.off }, { kind: "open", family: "site-off" });
        for (const regexFilter of rules.only ? [] : NUMBERED) add({ regexFilter }, { kind: "open", family: "site-off", host: "number" });
      }
    }
    // Only the look-only sites among `hosts` for what one of their own workers sends.
    const look = hosts.filter((h) => covering(h, rules.read));
    for (const [condition, host] of lookOnly(rules)) {
      if (condition.initiatorDomains && !look.length) continue;
      const mine = condition.initiatorDomains ? { ...condition, initiatorDomains: look } : condition;
      add(mine, { kind: "write", family: "site-read", ...(host && { host }) });
    }
    return out;
  }

  // Whether a page may not use WebRTC, which no request rule can stop: the page's site and
  // the site of the tab it is in.
  function noWebrtc(rules, host, tabHost) {
    return Boolean(rules.only || rules.read_all || covering(host, rules.read) || covering(tabHost, rules.read));
  }

  // Chrome's own block on WebRTC for a page and every frame it makes, whichever script asks
  // It names every address and lets redirects through, because the rules above decide those.
  // Only from Chrome 157: with this header, 153 to 156 crash the tab when a script makes a
  // connection in a frame that has not loaded.
  const NO_CALLS_FROM = 157;
  const NO_CALLS = '("*://*:*/*");webrtc=block;redirects=allow';

  // That block, and the mark webrtc.js looks for, on the pages of the tabs known to be an assistant's. Not
  // on a tab that has only just opened: if it is the person's, its page would be left
  // without calls.
  function pageRules(rules, tabIds, firstId, chromeVersion) {
    if (!tabIds.length || rules.off_all) return [];
    const frames = ["main_frame", "sub_frame"];
    const conditions =
      rules.only || rules.read_all
        ? [{ resourceTypes: frames }]
        : rules.read.length
          ? [{ resourceTypes: frames, requestDomains: rules.read }, { resourceTypes: ["sub_frame"], initiatorDomains: rules.read }]
          : [];
    // Added, not set: a site's own Connection-Allowlist comes first and stays in force.
    const responseHeaders = [
      { header: "server-timing", operation: "append", value: "botrbac-held" },
      ...(chromeVersion >= NO_CALLS_FROM ? [{ header: "connection-allowlist", operation: "append", value: NO_CALLS }] : []),
    ];
    return conditions.map((condition, i) => ({
      // Above the allow rule for listed sites, which would switch it off.
      rule: { id: firstId + i, priority: 5, action: { type: "modifyHeaders", responseHeaders }, condition: { tabIds, ...condition } },
      note: null,
    }));
  }

  function describe(rules) {
    const lines = [];
    if (rules.off_all) lines.push("No site: an assistant's tab is taken away everywhere.");
    else {
      if (rules.only) lines.push("Only these sites: " + rules.only.join(", "));
      if (rules.off.length) lines.push("Never these sites: " + rules.off.join(", "));
    }
    if (rules.read_all) lines.push("Look only, on every site: nothing sent or changed.");
    else if (rules.read.length) lines.push("Look only on: " + rules.read.join(", "));
    return lines;
  }

  globalThis.TabGuardRules = { NO_RULES, READS, hostOf, covering, siteBlock, readOnly, limits, tabRules, workerRules, noWebrtc, pageRules, describe };
})();
