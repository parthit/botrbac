const { hostOf, readOnly, describe, limits } = TabGuardRules;
const $ = (id) => document.getElementById(id);
const WORDS = {
  taken: ["ok", "an assistant took the tab"],
  released: ["ok", "the assistant left the tab"],
  opened: ["ok", "a page in the assistant's tab opened this one: held the same way"],
  outside: ["block", "tab taken away: assistants are kept off this site"],
  "blocked-write": ["block", "sending or changing blocked"],
  "blocked-site": ["block", "a site assistants are kept off was blocked"],
};

function item(text) {
  const li = document.createElement("li");
  li.textContent = text;
  return li;
}

async function show() {
  // ?tab=ID shows another tab's state (the popup opened as a page, for screenshots).
  const asked = Number(new URLSearchParams(location.search).get("tab"));
  const [active] = await chrome.tabs.query({ active: true, currentWindow: true });
  const tabId = asked || active?.id;
  const tab = tabId ? await chrome.tabs.get(tabId).catch(() => null) : null;
  const { rules, status, guarded = [] } = await chrome.runtime.sendMessage({ botrbac: "state", fresh: true });
  const { log = [] } = await chrome.storage.local.get("log");

  const entry = guarded.find((g) => g.tabId === tabId);
  if (entry?.blocked) {
    $("status").className = "status out";
    $("status-title").textContent = "Tab taken away from the assistant";
    $("status-text").textContent = "Your role keeps assistants off that site.";
  } else if (entry) {
    const look = readOnly(rules, hostOf(tab?.url || ""));
    $("status").className = "status on";
    $("status-title").textContent =
      entry.opener == null ? "An assistant is using this tab" : "Opened from a tab an assistant is using";
    $("status-text").textContent = look
      ? "Look only: nothing is sent or changed here."
      : "It can act here. Your role does not limit this site.";
  }

  const lines = describe(rules);
  $("rules").replaceChildren(...(lines.length ? lines : ["Nothing is limited yet."]).map(item));
  const source = $("source");
  source.textContent = "";
  if (!status.linked) {
    source.textContent = limits(rules)
      ? "Not linked to botrbac right now; these are the last rules it gave. On this computer run: botrbac tab-guard install"
      : "Not linked to botrbac on this computer. Run: botrbac tab-guard install";
  } else if (status.error) {
    source.textContent = `This computer's role cannot be read (${status.error}). The last rules stay in force.`;
  } else {
    source.append(`From the role “${status.role}”. `);
    if (/^https?:\/\//.test(status.site)) {
      const link = document.createElement("a");
      link.href = status.site + "/terminal/roles";
      link.target = "_blank";
      link.rel = "noreferrer";
      link.textContent = lines.length ? "Change them on the website" : "Add sites or limits on the website";
      source.append(link);
    }
  }

  // What botrbac says is missing on this computer (the Chrome policy for never-sites).
  $("note").textContent = (status.linked && !status.error && status.note) || "";

  $("log").replaceChildren(
    ...log.slice(0, 30).map((row) => {
      const [tone, words] = WORDS[row.kind] || ["ok", row.kind];
      const li = document.createElement("li");
      const time = document.createElement("time");
      time.textContent = new Date(row.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
      const tag = document.createElement("span");
      tag.className = "tag " + tone;
      tag.textContent = tone === "block" ? "blocked" : "ok";
      const text = document.createElement("span");
      text.textContent = `${row.method ? row.method + " " : ""}${row.host || "a browser page"}: ${words}`;
      li.append(time, tag, text);
      return li;
    }),
  );
  if (!log.length) $("log").replaceChildren(Object.assign(item("Nothing yet."), { className: "muted" }));
}

show();
