// Runs in a tab an assistant has, in the extension's own world: the bar that says the
// tab is look-only. The blocking itself is Chrome's, not this script's.
(() => {
  if (globalThis.__botrbacGuard) return;
  globalThis.__botrbacGuard = true;
  let host = null;

  function clear() {
    host?.remove();
    host = null;
  }

  function bar() {
    clear();
    host = document.createElement("div");
    host.setAttribute("data-botrbac-bar", "");
    const root = host.attachShadow({ mode: "closed" });
    root.innerHTML = `<style>
      .bar{position:fixed;z-index:2147483647;top:0;left:0;right:0;font:13px/1.4 system-ui,sans-serif;
        background:#1e1915;color:#fffaf0;padding:6px 12px;display:flex;gap:8px;align-items:center}
      .dot{width:8px;height:8px;border-radius:50%;background:#e2562a;flex:none}
      b{font-weight:600}</style>
      <div class="bar" role="status"><span class="dot"></span><span><b>Bot RBAC</b> · An assistant is using this tab · <b>Look only</b>: nothing is sent or changed here</span></div>`;
    document.documentElement.append(host);
  }

  chrome.runtime.onMessage.addListener((message) => {
    if (message?.botrbac === "bar") bar();
    if (message?.botrbac === "clear") clear();
  });
})();
