const $ = (id) => document.getElementById(id);
const lines = (text) => text.split("\n").map((l) => l.trim()).filter(Boolean);
const WORDS = {
  taken: ["ok", "assistant took the tab"],
  released: ["ok", "assistant left the tab"],
  outside: ["block", "tab taken away: site not on the list"],
  "blocked-write": ["block", "write blocked"],
  "blocked-site": ["block", "move to another site blocked"],
};

async function show() {
  const { config = {}, log = [] } = await chrome.storage.local.get(["config", "log"]);
  const mode = config.mode || "read-only";
  document.querySelector(`input[name=mode][value="${mode}"]`).checked = true;
  $("sites").value = (config.sites || []).join("\n");
  $("hide").value = (config.hide || []).join("\n");

  // ?tab=ID shows another tab's state (the popup opened as a page, for screenshots).
  const asked = Number(new URLSearchParams(location.search).get("tab"));
  const [active] = await chrome.tabs.query({ active: true, currentWindow: true });
  const tabId = asked || active?.id;
  const { guarded = [] } = (await chrome.runtime.sendMessage({ botrbac: "state" })) || {};
  const entry = guarded.find((g) => g.tabId === tabId);
  if (entry) {
    $("status").className = "status " + (entry.outside ? "out" : "on");
    $("status-title").textContent = entry.outside ? "Tab taken away from the assistant" : "An assistant is using this tab";
    $("status-text").textContent = entry.outside
      ? "The site is not on the list below."
      : mode === "read-only" ? "Read only: its writes are blocked." : "It can act on the sites below.";
  }

  $("log").replaceChildren(
    ...log.slice(0, 30).map((row) => {
      const [tone, words] = WORDS[row.kind] || ["ok", row.kind];
      const li = document.createElement("li");
      const time = document.createElement("time");
      time.textContent = new Date(row.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      const tag = document.createElement("span");
      tag.className = "tag " + tone;
      tag.textContent = tone === "block" ? "blocked" : "ok";
      const text = document.createElement("span");
      text.textContent = `${row.method ? row.method + " " : ""}${row.host || ""}: ${words}`;
      li.append(time, tag, text);
      return li;
    }),
  );
  if (!log.length) $("log").innerHTML = '<li class="muted">Nothing yet.</li>';
}

$("save").addEventListener("click", async () => {
  const config = {
    mode: document.querySelector("input[name=mode]:checked").value,
    sites: lines($("sites").value).map((s) => s.toLowerCase()),
    hide: lines($("hide").value),
  };
  await chrome.storage.local.set({ config });
  $("saved").textContent = "Saved. Applies the next time an assistant takes a tab.";
});

show();
