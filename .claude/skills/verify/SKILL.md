---
name: verify
description: Check a change by running Bot RBAC the way someone uses it (the dashboard, /mcp, or the botrbac CLI), with made-up data and no Google account. Use before committing a change to src/ or api/, after scripts/check passes.
---

# Verify a change by running it

`scripts/check` proves the tests pass. This is the other half: use the part that changed, try one
thing that should be refused, and show the output. Everything here works from a fresh clone on
Ubuntu, without a screen, a Google account or a secret.

## Setup

```bash
uv sync
```

## Server, dashboard and MCP tools

Start the real app with the fake Drive and fake Google sign-in (the same app the README screenshots
come from), in the background:

```bash
uv run python scripts/demo_server.py --port 8765 --info /tmp/demo.json &
```

`/tmp/demo.json` has `base`, the signed-in owner's `cookies` and `viewer_token`, a Read only assistant's
bearer for `/mcp`. The owner has allowed the folders "Q1 planning" (`demoFolderPlanning01`) and "Client
briefs" (`demoFolderBriefs0001`) and the sheet "Budget 2027" (`demoSheetBudget00001`). "Payroll 2026"
(`demoSheetPayroll0001`) and everything else in `scripts/make_screenshots.py`'s `demo_drive()` is not
allowed, so it is the thing to try that must fail.

Call a tool as that assistant:

```bash
T=$(python3 -c "import json; print(json.load(open('/tmp/demo.json'))['viewer_token'])")
call() {  # call <tool> '<json arguments>'
  curl -s http://127.0.0.1:8765/mcp -H "Authorization: Bearer $T" \
    -H 'Accept: application/json, text/event-stream' -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}"
}
call list_allowed '{}'
call read_file '{"file_id":"demoSheetPayroll0001"}'   # must be refused
```

For a dashboard change, open the page in headless Chromium with the owner's cookies. Playwright for
Node is installed in cloud sessions (`require('playwright')`, no `playwright install`):

```bash
node -e '
const { chromium } = require("playwright");
const info = require("/tmp/demo.json");
(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext();
  await context.addCookies(info.cookies);
  const page = await context.newPage();
  await page.goto(info.base + "/files");          // the page that changed
  await page.screenshot({ path: "/tmp/verify.png", fullPage: true });
  console.log(await page.title());
  await browser.close();
})();'
```

Look at the screenshot, then stop the server: `pkill -f scripts/demo_server.py`.

## The botrbac CLI (Terminal)

Run it with a throwaway home, so nothing touches real settings or a logged-in account:

```bash
export HOME=$(mktemp -d)
uv run botrbac --help
uv run botrbac <the command that changed>
```

The tests in `tests/test_terminal_*.py` and `tests/terminal_helpers.py` show how a hook call is fed in on
stdin, which is how to try a Terminal check by hand.

## Report

Say what you ran, paste the output (or attach the screenshot), and say what was refused and how.
If something here does not work from a fresh clone, say so instead of working around it.
