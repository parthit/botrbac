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

  function hostOf(url) {
    try {
      const parsed = new URL(url);
      return /^https?:$/.test(parsed.protocol) ? parsed.hostname : "";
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
    if (rules.only && !covering(host, rules.only)) return { family: "site", host: "" };
    return null;
  }

  // The rule that makes this host look-only: { family, host }, or null.
  function readOnly(rules, host) {
    if (!host) return null;
    if (rules.read_all) return { family: "site-read", host: "*" };
    const read = covering(host, rules.read);
    return read ? { family: "site-read", host: read } : null;
  }

  function limits(rules) {
    return Boolean(rules.only || rules.off.length || rules.off_all || rules.read.length || rules.read_all);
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
      }
    }
    if (rules.read_all) {
      add(4, "block", { resourceTypes: EVERY_TYPE, excludedRequestMethods: READS }, { kind: "write", family: "site-read", host: "*" });
    } else if (rules.read.length) {
      // A write to a look-only site, and a write a look-only site's page makes anywhere.
      const note = { kind: "write", family: "site-read" };
      add(4, "block", { resourceTypes: EVERY_TYPE, excludedRequestMethods: READS, requestDomains: rules.read }, note);
      add(4, "block", { resourceTypes: EVERY_TYPE, excludedRequestMethods: READS, initiatorDomains: rules.read }, note);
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
      if (rules.off.length) add({ requestDomains: rules.off }, { kind: "open", family: "site-off" });
    }
    if (rules.read_all) {
      add({ excludedRequestMethods: READS }, { kind: "write", family: "site-read", host: "*" });
    } else if (rules.read.length) {
      const note = { kind: "write", family: "site-read" };
      add({ excludedRequestMethods: READS, requestDomains: rules.read }, note);
      // A look-only site's own worker writing anywhere: only the look-only sites among `hosts`.
      const look = hosts.filter((h) => covering(h, rules.read));
      if (look.length) {
        out.push({
          rule: {
            id: id++,
            priority: 4,
            action: { type: "block" },
            condition: { tabIds: [-1], initiatorDomains: look, resourceTypes: EVERY_TYPE, excludedRequestMethods: READS },
          },
          note,
        });
      }
    }
    return out;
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

  globalThis.TabGuardRules = { NO_RULES, READS, hostOf, covering, siteBlock, readOnly, limits, tabRules, workerRules, describe };
})();
