// Starts Chromium with both extensions and talks only to their service workers, over
// the DevTools protocol. It never attaches to a page: a debugger on a page is the very
// thing the guard looks for, so a test tool that attached would set it off.
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
export const GUARD = path.resolve(here, "../extension");
export const AGENT = path.resolve(here, "agent");

function chromium() {
  if (process.env.CHROMIUM) return process.env.CHROMIUM;
  return createRequire(import.meta.url)("playwright").chromium.executablePath();
}

class Worker {
  constructor(ws) {
    this.ws = ws;
    this.next = 1;
    this.waiting = new Map();
    ws.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      this.waiting.get(message.id)?.(message);
      this.waiting.delete(message.id);
    });
  }
  // Runs `fn(...args)` in the service worker and returns what it resolves to.
  async call(fn, ...args) {
    const id = this.next++;
    const expression = `(${fn})(...${JSON.stringify(args)})`;
    const answer = new Promise((ok) => this.waiting.set(id, ok));
    this.ws.send(JSON.stringify({ id, method: "Runtime.evaluate", params: { expression, awaitPromise: true, returnByValue: true } }));
    const { result, error } = await answer;
    if (error) throw new Error(error.message);
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || "threw");
    return result.result.value;
  }
}

export const sleep = (ms) => new Promise((ok) => setTimeout(ok, ms));

export async function launch({ port = 9300 + Math.floor(Math.random() * 600), size = "1100,760" } = {}) {
  const profile = mkdtempSync(path.join(tmpdir(), "tab-guard-"));
  const child = spawn(chromium(), [
    "--headless=new",
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${profile}`,
    `--disable-extensions-except=${GUARD},${AGENT}`,
    `--load-extension=${GUARD},${AGENT}`,
    "--host-resolver-rules=MAP *.test 127.0.0.1",
    `--window-size=${size}`,
    "--no-first-run",
    "--no-sandbox",
    "about:blank",
  ], { stdio: "ignore" });

  const workers = {};
  for (let tries = 0; tries < 80 && !(workers.guard && workers.agent); tries++) {
    await sleep(250);
    const list = await fetch(`http://127.0.0.1:${port}/json/list`).then((r) => r.json()).catch(() => []);
    for (const target of list) {
      if (target.type !== "service_worker" || target.seen) continue;
      const ws = new WebSocket(target.webSocketDebuggerUrl);
      await new Promise((ok, fail) => { ws.onopen = ok; ws.onerror = fail; });
      const worker = new Worker(ws);
      const name = await worker.call(() => chrome.runtime.getManifest().name);
      worker.id = new URL(target.url).hostname;
      if (name.startsWith("Bot RBAC")) workers.guard ??= worker;
      else if (name.startsWith("Stand-in")) workers.agent ??= worker;
      else ws.close();
    }
  }
  if (!workers.guard || !workers.agent) {
    child.kill();
    throw new Error("the extensions did not start");
  }
  const close = () => {
    child.kill();
    setTimeout(() => rmSync(profile, { recursive: true, force: true }), 300);
  };
  return { ...workers, close };
}
