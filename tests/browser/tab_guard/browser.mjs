// Starts Chromium with Tab Guard and a stand-in assistant, linked to a throwaway botrbac
// folder, and talks only to the two extensions' service workers over the DevTools
// protocol. It never attaches to a page: a debugger on a page is the very thing the
// guard looks for, so a test tool that attached would set it off.
import { execFileSync, spawn } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
export const REPO = path.resolve(here, "../../..");
export const GUARD = path.join(REPO, "src/botrbac_cli/tab_guard_extension");
export const AGENT = path.join(here, "agent");

function chromium() {
  if (process.env.CHROMIUM) return process.env.CHROMIUM;
  return createRequire(import.meta.url)("playwright").chromium.executablePath();
}

export const sleep = (ms) => new Promise((ok) => setTimeout(ok, ms));

// A botrbac folder of its own, so the test never touches this computer's login.
export function botrbacHome() {
  const home = mkdtempSync(path.join(tmpdir(), "tab-guard-home-"));
  const env = { ...process.env, BOTRBAC_HOME: home };
  const python = (code, ...args) =>
    execFileSync("uv", ["run", "-q", "python", "-c", code, ...args], { cwd: REPO, env, stdio: ["ignore", "pipe", "ignore"] }).toString();
  return {
    home,
    env,
    // The computer's role, as if the website had just sent it.
    role: (patterns, name = "Browser test") =>
      python(
        "import json,sys; from tests.terminal_helpers import cache_policy; cache_policy(json.loads(sys.argv[1]), name=sys.argv[2])",
        JSON.stringify(patterns),
        name,
      ),
    // The audit rows waiting for the website, oldest first.
    rows: () =>
      JSON.parse(
        python(
          "import json; from botrbac_cli.queue import AuditQueue; print(json.dumps([{k: r.get(k) for k in ('tool','decision','reason','role','agent','via')} for r in reversed(AuditQueue().recent(200))]))",
        ),
      ),
    link: (profile) =>
      execFileSync("uv", ["run", "-q", "botrbac", "tab-guard", "install", "--dir", profile], { cwd: REPO, env, stdio: "ignore" }),
    remove: () => rmSync(home, { recursive: true, force: true }),
  };
}

class Worker {
  constructor(ws) {
    this.ws = ws;
    this.next = 1;
    this.waiting = new Map();
    ws.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      const answer = this.waiting.get(message.id);
      this.waiting.delete(message.id);
      if (typeof answer === "function") answer(message);
    });
  }
  // Runs `fn(...args)` in the service worker and returns what it resolves to.
  async call(fn, ...args) {
    const id = this.next++;
    const expression = `(${fn})(...${JSON.stringify(args)})`;
    const answer = new Promise((ok) => this.waiting.set(id, ok));
    this.ws.send(JSON.stringify({ id, method: "Runtime.evaluate", params: { expression, awaitPromise: true, returnByValue: true } }));
    // A tab that crashed never answers: fail here instead of hanging until CI gives up.
    let timer;
    const late = new Promise((_, no) => { timer = setTimeout(() => no(new Error("no answer in 60 seconds (did the tab crash?)")), 60_000); });
    const { result, error } = await Promise.race([answer, late]).finally(() => clearTimeout(timer));
    if (error) throw new Error(error.message);
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || "threw");
    return result.result.value;
  }
}

// `link(profile)` runs before the browser starts, to put the native messaging host's
// manifest into the profile. Without it the extension runs unlinked.
// `flags` are more Chromium switches.
export async function launch({ link, size = "1100,760", flags = [] } = {}) {
  const profile = mkdtempSync(path.join(tmpdir(), "tab-guard-profile-"));
  link?.(profile);
  const child = spawn(chromium(), [
    "--headless=new",
    "--remote-debugging-port=0", // Chromium picks a free one, so browsers can start side by side
    `--user-data-dir=${profile}`,
    `--disable-extensions-except=${GUARD},${AGENT}`,
    `--load-extension=${GUARD},${AGENT}`,
    "--host-resolver-rules=MAP *.test 127.0.0.1,MAP *.test. 127.0.0.1",
    `--window-size=${size}`,
    "--no-first-run",
    "--no-sandbox",
    ...flags,
    "about:blank",
  ], { stdio: "ignore" });

  // ...and writes it to the first line of this file.
  let port;
  const findPort = () => {
    try {
      port = Number(readFileSync(path.join(profile, "DevToolsActivePort"), "utf8").split("\n")[0]) || undefined;
    } catch {} // not there yet
    return port;
  };

  const workers = {};
  const seen = new Set();
  for (let tries = 0; tries < 80 && !(workers.guard && workers.agent); tries++) {
    await sleep(250);
    if (!port && !findPort()) continue;
    const list = await fetch(`http://127.0.0.1:${port}/json/list`).then((r) => r.json()).catch(() => []);
    for (const target of list) {
      if (target.type !== "service_worker" || seen.has(target.id)) continue;
      const ws = new WebSocket(target.webSocketDebuggerUrl);
      // A worker the browser is still starting (or restarting) can refuse: try again.
      const open = await new Promise((ok) => { ws.onopen = () => ok(true); ws.onerror = () => ok(false); });
      if (!open) continue;
      const worker = new Worker(ws);
      // Chromium's own component extensions have workers too, some without `chrome`.
      const name = await worker.call(() => globalThis.chrome?.runtime?.getManifest().name || "").catch(() => "");
      // Asked too early, a worker has no name yet: ask again on the next round.
      if (name) seen.add(target.id);
      worker.id = new URL(target.url).hostname;
      if (name.startsWith("Bot RBAC")) workers.guard = worker;
      else if (name.startsWith("Stand-in")) workers.agent = worker;
      else ws.close();
    }
  }
  const close = () => {
    child.kill();
    setTimeout(() => rmSync(profile, { recursive: true, force: true }), 300);
  };
  if (!workers.guard || !workers.agent) {
    close();
    const missing = ["guard", "agent"].filter((name) => !workers[name]);
    throw new Error(`the extensions did not start (no worker: ${missing.join(", ")})`);
  }
  // Ends Tab Guard's worker the way Chrome does when it wants the memory back.
  const stopGuard = async () => {
    const list = await fetch(`http://127.0.0.1:${port}/json/list`).then((r) => r.json());
    const target = list.find((t) => t.type === "service_worker" && t.url.includes(workers.guard.id));
    await fetch(`http://127.0.0.1:${port}/json/close/${target.id}`);
  };
  // A tab opened the way the address bar or another program does: no page or extension asked.
  // (The browser's own HTTP endpoint; it attaches no debugger.)
  const openTab = async (url) => {
    const reply = await fetch(`http://127.0.0.1:${port}/json/new?${encodeURIComponent(url)}`, { method: "PUT" });
    if (!reply.ok) throw new Error(`no new tab: ${reply.status} ${await reply.text()}`);
  };
  return { ...workers, close, stopGuard, openTab, profile, pid: child.pid };
}

// A port nobody is listening on, so a second run (or anything else) never collides.
// PORT in the environment wins, for a fixed address while debugging.
export async function freePort() {
  if (process.env.PORT) return Number(process.env.PORT);
  const { createServer } = await import("node:net");
  return new Promise((resolve, reject) => {
    const probe = createServer().once("error", reject);
    probe.listen(0, "127.0.0.1", () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}
