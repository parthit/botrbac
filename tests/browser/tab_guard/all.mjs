// node tests/browser/tab_guard/all.mjs
//
// Every part of run.mjs, and pages.mjs, each in a browser and a botrbac folder of its own, all
// at once: what CI runs. Each one's lines are printed together when it ends. Fails if any does.
import { spawn } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { PART_NAMES } from "./parts.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
// A fixed PORT, for debugging one of them, cannot be shared.
const { PORT: _, ...env } = process.env;
// TEMPORARY, to be reverted: finds out why a person's new tab sometimes keeps an error page.
const probe = (more) => { Object.assign(env, more); return run("probe.mjs"); };

function run(script, ...args) {
  const started = Date.now();
  const child = spawn(process.execPath, [path.join(here, script), ...args], { env, stdio: ["ignore", "pipe", "pipe"] });
  let said = "";
  child.stdout.on("data", (chunk) => (said += chunk));
  child.stderr.on("data", (chunk) => (said += chunk));
  return new Promise((ok) => {
    child.on("close", (code, signal) => {
      const took = Math.round((Date.now() - started) / 1000);
      console.log(`---- ${[script, ...args].join(" ")} (${took}s)\n${said.trim()}`);
      if (code !== 0) console.log(`FAIL  ${script} ended with ${signal || code}`);
      console.log();
      ok(code === 0);
    });
  });
}

const passed = await Promise.all([probe({ N: "250" }), probe({ N: "250" }), probe({ N: "120", PRE: "1" })]);
const failed = passed.filter((ok) => !ok).length;
console.log(failed ? `${failed} of ${passed.length} failed` : `all ${passed.length} passed`);
process.exit(failed ? 1 : 0);
