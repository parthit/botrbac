// Runs in a guarded tab, in the extension's own world: shows the banner and swaps
// hidden parts for a placeholder. The originals stay here and go back on release.
(() => {
  if (globalThis.__botrbacGuard) return;
  globalThis.__botrbacGuard = true;
  const PLACEHOLDER = "[hidden by Bot RBAC]";
  const saved = new Map(); // element -> { nodes, value }
  let selectors = [];
  let observer = null;
  let bar = null;

  function hide(el) {
    if (saved.has(el)) return;
    if ("value" in el && el.matches("input, textarea, select")) {
      saved.set(el, { value: el.value });
      el.value = "";
      el.placeholder = PLACEHOLDER;
      el.disabled = true;
    } else {
      saved.set(el, { nodes: [...el.childNodes] });
      el.replaceChildren(document.createTextNode(PLACEHOLDER));
    }
    el.setAttribute("data-botrbac-hidden", "");
  }

  function sweep() {
    for (const selector of selectors) {
      let found = [];
      try {
        found = document.querySelectorAll(selector);
      } catch {
        continue; // not a selector: skip the line
      }
      found.forEach(hide);
    }
    if (bar) bar.count.textContent = saved.size ? ` · ${saved.size} part${saved.size > 1 ? "s" : ""} hidden` : "";
  }

  function showBar(mode) {
    if (bar) bar.host.remove();
    const host = document.createElement("div");
    host.setAttribute("data-botrbac-bar", "");
    const root = host.attachShadow({ mode: "closed" });
    root.innerHTML = `<style>
      .bar{position:fixed;z-index:2147483647;top:0;left:0;right:0;font:13px/1.4 system-ui,sans-serif;
        background:#1e1915;color:#fffaf0;padding:6px 12px;display:flex;gap:8px;align-items:center}
      .dot{width:8px;height:8px;border-radius:50%;background:#e2562a;flex:none}
      b{font-weight:600}</style>
      <div class="bar"><span class="dot"></span><span><b>Bot RBAC</b> · An assistant is using this tab · <b class="mode"></b><span class="count"></span></span></div>`;
    root.querySelector(".mode").textContent = mode === "read-only" ? "Read only" : "Can act";
    document.documentElement.append(host);
    bar = { host, count: root.querySelector(".count") };
  }

  function guard(message) {
    selectors = message.selectors || [];
    showBar(message.mode);
    sweep();
    observer?.disconnect();
    observer = new MutationObserver(() => sweep());
    observer.observe(document.documentElement, { childList: true, subtree: true });
  }

  function release() {
    observer?.disconnect();
    observer = null;
    for (const [el, was] of saved) {
      if ("value" in was) {
        el.value = was.value;
        el.disabled = false;
        el.removeAttribute("placeholder");
      } else {
        el.replaceChildren(...was.nodes);
      }
      el.removeAttribute("data-botrbac-hidden");
    }
    saved.clear();
    bar?.host.remove();
    bar = null;
  }

  chrome.runtime.onMessage.addListener((message) => {
    if (message?.botrbac === "guard") guard(message);
    if (message?.botrbac === "release") release();
  });
})();
