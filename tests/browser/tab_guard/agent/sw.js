// Does what an AI browser extension does: attaches the debugger to a tab, then reads
// and acts through it. The test calls these from outside.
const send = (tabId, method, params = {}) => chrome.debugger.sendCommand({ tabId }, method, params);
const evaluate = async (tabId, expression) =>
  (await send(tabId, "Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true })).result.value;

self.agent = {
  open: async (url) => (await chrome.tabs.create({ url })).id,
  attach: (tabId) => chrome.debugger.attach({ tabId }, "1.3"),
  detach: (tabId) => chrome.debugger.detach({ tabId }),
  text: (tabId) => evaluate(tabId, "document.body.innerText"),
  run: (tabId, expression) => evaluate(tabId, expression),
  goto: async (tabId, url) => (await send(tabId, "Page.navigate", { url })).errorText || "ok",
  click: async (tabId, selector) => {
    // The selector goes in as an argument, never into the code that runs in the page.
    const { result: page } = await send(tabId, "Runtime.evaluate", { expression: "document" });
    const { result } = await send(tabId, "Runtime.callFunctionOn", {
      objectId: page.objectId,
      functionDeclaration:
        "function (selector) { const r = this.querySelector(selector).getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2 }; }",
      arguments: [{ value: selector }],
      returnByValue: true,
    });
    const box = result.value;
    await send(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", ...box });
    await send(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", ...box, button: "left", buttons: 1, clickCount: 1 });
    await send(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", ...box, button: "left", buttons: 0, clickCount: 1 });
  },
  shot: async (tabId) => (await send(tabId, "Page.captureScreenshot", { format: "png" })).data,
  // Without the debugger: what the page says to any extension that may script it.
  plain: async (tabId) =>
    (await chrome.scripting.executeScript({ target: { tabId }, func: () => document.body.innerText }))[0].result,
  url: async (tabId) => (await chrome.tabs.get(tabId)).url,
};
