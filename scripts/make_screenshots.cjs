// The browser half of scripts/make_screenshots.py, which fills in __CONFIG__ and runs this
// with `node - <folder>`. It opens the seeded dashboard in headless Chromium and saves PNGs:
// the stills in <folder>, and the frames of the demo animation in <folder>/demo.
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

const cfg = __CONFIG__;
const out = process.argv[2];

// What the assistant's side of the demo looks like: the tool call it made to /mcp and the
// answer it got, word for word. This page is the only thing here that is not the dashboard.
const assistantPage = (steps) => `<!doctype html><meta charset="utf-8"><style>
  body { margin: 0; background: #f4f0e8; font: 22px/1.5 ui-sans-serif, system-ui, sans-serif; color: #1f1b16; }
  main { max-width: 1100px; margin: 0 auto; padding: 56px 40px; }
  h1 { font-size: 18px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase; color: #6b6257; margin: 0 0 22px; }
  .step { background: #fffcf5; border: 1px solid #d9d0c1; border-radius: 14px; padding: 24px 28px; margin-bottom: 22px; }
  .who { font-size: 19px; font-weight: 600; color: #6b6257; margin-bottom: 8px; }
  pre { margin: 0; font: 20px/1.55 ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap; word-break: break-word; }
  .refused { border-color: #c0431f; } .refused .who { color: #a3360f; }
  .ok { border-color: #2f6b4a; } .ok .who { color: #24583b; }
</style><main><h1>An assistant, connected to Bot RBAC at /mcp</h1>${steps
  .map((s) => `<div class="step ${s.kind}"><div class="who">${s.who}</div><pre>${s.text
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')}</pre></div>`)
  .join('')}</main>`;

const callTool = async (name, args) => {
  const r = await fetch(cfg.base + '/mcp', {
    method: 'POST',
    headers: {
      Accept: 'application/json, text/event-stream',
      'Content-Type': 'application/json',
      Authorization: 'Bearer ' + cfg.claude,
    },
    body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name, arguments: args } }),
  });
  return (await r.json()).result.structuredContent;
};

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({
    viewport: { width: 1280, height: 860 },
    deviceScaleFactor: 2,
    colorScheme: 'light',
    reducedMotion: 'reduce',
  });
  await context.addCookies(cfg.cookies);
  const page = await context.newPage();
  const problems = [];
  page.on('pageerror', (e) => problems.push(`${page.url()}: ${e.message}`));

  const settle = async () => {
    await page.waitForLoadState('networkidle');
    await page.evaluate(() => document.fonts.ready);
    const flash = page.locator('.flash.error:visible');
    if (await flash.count()) throw new Error(`${page.url()} shows: ${await flash.first().innerText()}`);
  };
  const open = async (url) => {
    const r = await page.goto(url.startsWith('http') ? url : cfg.base + url);
    if (!r || r.status() !== 200) throw new Error(`${url} answered ${r && r.status()}`);
    await settle();
  };
  // `bottom` names the last element wanted in the picture; the page below it is left out.
  const still = async (name, bottom, pad = 28) => {
    const box = bottom ? await page.locator(bottom).first().boundingBox() : null;
    const height = box ? Math.ceil(box.y + box.height + pad) : undefined;
    await page.screenshot({
      path: path.join(out, name + '.png'),
      fullPage: true,
      ...(height ? { clip: { x: 0, y: 0, width: page.viewportSize().width, height } } : {}),
    });
  };

  // ---- stills --------------------------------------------------------------------------
  await open('/files');
  await still('files', 'ul.files');
  await open('/inbox');
  await page.locator('a.inbox-row', { hasText: 'Claude asks for' }).first().click();
  await settle();
  await still('request', '.inbox');
  await open('/activity');
  await still('activity', 'li.activity-row >> nth=11', 1); // the 12th row, whatever day it falls on
  await open(cfg.consent_url);
  // Down to the role choice. Below it the page offers optional extras, which are not the core.
  await still('app-role', '#consent-role', 20);
  // For docs/teams.md: who has signed in, and the admin's Google accounts section.
  await open('/admin');
  await still('admin', '#account-ids');
  // For the setup guide's "Connect an assistant": the address to copy and the app cards.
  await open('/connections');
  await page.locator('a[href="#assistants"]').first().click();
  // ui.js moves the tab's id to data-hash-id. Down to the first assistant's card.
  await still('assistants', 'section[data-hash-id="assistants"] .card');
  // For docs/roles.md: a file list's card, with its own address and how to connect it.
  await page.locator('a[href="#roles"]').first().click();
  await still('file-list', '#role-card-planning-only');
  // For docs/sharing.md: the first steps and the invite/join forms.
  await open('/sharing');
  await still('sharing', '#pair-start');
  // For docs/handoffs.md: a handoff before it is sent, on a phone, then a free run with Stop, a
  // shared list, and the Tasks page.
  const openFrom = async (list, link, title = '') => {
    await open(list);
    await open(await page.locator(`main a[href^="${link}"]`, { hasText: title }).first().getAttribute('href'));
  };
  await page.setViewportSize({ width: 390, height: 844 });
  await openFrom('/handoffs', '/handoffs/ho_', 'Prepare the press note');
  await still('handoff-send', 'button[form="send"]');
  await page.setViewportSize({ width: 1000, height: 860 });
  await openFrom('/handoffs', '/handoffs/ho_', 'Finish the launch checklist');
  await still('handoff-free-run', '#hand-talk');
  await openFrom('/sharing?tab=people', '/handoffs/list/');
  await still('shared-list', '#list-work', 0);
  await open('/tasks');
  await still('tasks', 'ul.work');
  await page.setViewportSize({ width: 1280, height: 860 });
  // For "Run it on your computer": what the site shows before its Google settings are set.
  const r = await page.goto(cfg.setup_url);
  if (!r || r.status() !== 503) throw new Error(`setup page answered ${r && r.status()}`);
  await page.waitForLoadState('networkidle');
  await still('setup-incomplete', 'section.setup');

  // ---- the demo: refused, approved, read -----------------------------------------------
  await page.setViewportSize({ width: 1280, height: 760 });
  const timing = {};
  let n = 0;
  const frame = async (ms) => {
    const name = String(++n).padStart(2, '0') + '.png';
    await page.screenshot({ path: path.join(out, 'demo', name) });
    timing[name] = ms;
  };
  const say = async (steps, ms) => {
    await page.setContent(assistantPage(steps));
    await frame(ms);
  };
  const file = cfg.demo_file;
  const ask = { kind: '', who: 'Assistant calls', text: `read_file(file_id="${file.id}")` };
  await say([ask], 1600);
  const refusal = await callTool('read_file', { file_id: file.id });
  if (refusal.error !== 'access_required') throw new Error(JSON.stringify(refusal));
  const no = {
    kind: 'refused',
    who: `Bot RBAC answers: “${file.name}” is not on the list`,
    text: JSON.stringify({ error: refusal.error, approval_url: refusal.approval_url }, null, 2),
  };
  await say([ask, no], 3800);

  await open(refusal.approval_url);
  await frame(3200);
  await page.getByRole('button', { name: /^Approve/ }).first().click();
  await settle();
  await frame(2600);
  await open('/files?tab=allowed');
  await frame(2600);

  const text = await callTool('read_file', { file_id: file.id });
  if (text.error) throw new Error(JSON.stringify(text));
  const body = String(text.text || text.content || '').trim();
  if (!body) throw new Error('the read came back empty: ' + JSON.stringify(text));
  const yes = { kind: 'ok', who: 'Bot RBAC answers: the file', text: body };
  await say([{ ...ask, who: 'Assistant calls again' }, yes], 4200);
  fs.writeFileSync(path.join(out, 'demo', 'frames.json'), JSON.stringify(timing));

  if (problems.length) throw new Error(problems.join('\n'));
  await browser.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
