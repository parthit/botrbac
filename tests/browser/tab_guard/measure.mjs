// node tests/browser/tab_guard/measure.mjs
//
// The numbers in docs/tab-guard.md, measured again: what asking Chrome which tabs have a
// debugger costs, and how long an assistant has a tab before the rules hold it. Not a
// test: nothing passes or fails, and a busy computer gives other numbers.
import { readdirSync, readFileSync } from "node:fs";
import { botrbacHome, freePort, launch, sleep } from "./browser.mjs";
import { serve } from "./site.mjs";

const PORT = await freePort();
const MAIL = `http://mail.test:${PORT}/`;
const { server } = await serve(PORT);
const botrbac = botrbacHome();
botrbac.role(["*"]);
const { guard, agent, close, pid } = await launch({ link: botrbac.link });

// CPU time of each of the browser's processes so far, in milliseconds (Linux: 100 ticks a second).
function cpu() {
  const stats = readdirSync("/proc").filter((d) => /^\d+$/.test(d)).flatMap((d) => {
    try {
      const f = readFileSync(`/proc/${d}/stat`, "utf8").replace(/^.*\) /s, "").split(" ");
      return [{ id: Number(d), parent: Number(f[1]), ms: (Number(f[11]) + Number(f[12])) * 10 }];
    } catch {
      return [];
    }
  });
  const ours = new Set([pid]);
  for (let grew = true; grew; ) {
    grew = false;
    for (const s of stats) if (!ours.has(s.id) && ours.has(s.parent)) grew = Boolean(ours.add(s.id));
  }
  return new Map(stats.filter((s) => ours.has(s.id)).map((s) => [s.id, s.ms]));
}
// Percent of one CPU core the browser uses over a few seconds.
async function load(ms = 8000) {
  const [from, at] = [cpu(), Date.now()];
  await sleep(ms);
  let used = 0;
  for (const [id, ms] of cpu()) used += ms - (from.get(id) ?? 0);
  return (used / (Date.now() - at)) * 100;
}
const at = (sorted, p) => sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * p))];
const spread = (list) => {
  const s = [...list].sort((a, b) => a - b);
  return `median ${at(s, 0.5).toFixed(1)}, 90% ${at(s, 0.9).toFixed(1)}, worst ${s.at(-1).toFixed(1)} ms`;
};

async function attachGap(rounds, before) {
  const gaps = [];
  for (let i = 0; i < rounds; i++) {
    const tab = await agent.call((url) => self.agent.open(url), MAIL);
    await sleep(before ?? 1500 + Math.random() * 200);
    await guard.call((id) => {
      self.heldAt = 0;
      const look = async () => {
        while (!guarded.has(id) || guarded.get(id).pending) await new Promise((ok) => setTimeout(ok, 1));
        await ruleWork;
        self.heldAt = performance.timeOrigin + performance.now();
      };
      look();
    }, tab);
    const taken = await agent.call(async (id) => {
      await chrome.debugger.attach({ tabId: id }, "1.3");
      return performance.timeOrigin + performance.now();
    }, tab);
    let heldAt = 0;
    while (!(heldAt = await guard.call(() => self.heldAt))) await sleep(20);
    gaps.push(heldAt - taken);
    await agent.call((id) => chrome.tabs.remove(id), tab);
    await sleep(100);
  }
  return gaps;
}

// How long after taking a tab on a never-site the assistant can still read the page.
async function readGap(rounds) {
  const gaps = [];
  for (let i = 0; i < rounds; i++) {
    const tab = await agent.call((url) => self.agent.open(url), MAIL);
    await sleep(1500 + Math.random() * 200);
    gaps.push(
      await agent.call(async (id) => {
        await chrome.debugger.attach({ tabId: id }, "1.3");
        const taken = performance.now();
        let last = 0;
        for (;;) {
          const text = await self.agent.text(id).catch(() => "");
          if (!text.includes("payslip")) return last;
          last = performance.now() - taken;
        }
      }, tab),
    );
    await agent.call((id) => chrome.tabs.remove(id), tab);
    await sleep(100);
  }
  return gaps;
}

try {
  await sleep(1500);
  let open = 1;
  for (const count of [1, 30, 100]) {
    for (; open < count; open++) await agent.call((url) => self.agent.open(url), MAIL);
    await sleep(6000);
    const took = await guard.call(async () => {
      const out = [];
      for (let i = 0; i < 300; i++) {
        const t = performance.now();
        await chrome.debugger.getTargets();
        out.push(performance.now() - t);
      }
      return out;
    });
    console.log(`${count} tabs: one getTargets ${spread(took)}`);
    botrbac.role(["*"]);
    await guard.call(() => refresh());
    console.log(`  Tab Guard, no rules: ${(await load()).toFixed(1)}% of a core`);
    botrbac.role(["*", "site-read/mail.test"]);
    await guard.call(() => refresh());
    await sleep(1000);
    console.log(`  Tab Guard, watching: ${(await load()).toFixed(1)}% of a core`);
    console.log(`  from an assistant taking a tab to the rules applying: ${spread(await attachGap(40))}`);
    console.log(`  the same for a tab it opened 50 ms before: ${spread(await attachGap(20, 50))}`);
    botrbac.role(["*", "site-off/mail.test"]);
    await guard.call(() => refresh());
    await sleep(500);
    console.log(`  it can still read the page of a never-site for: ${spread(await readGap(20))}`);
  }
} finally {
  close();
  server.close();
  botrbac.remove();
}
process.exit(0);
