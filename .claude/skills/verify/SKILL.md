---
name: verify
description: Prove a Bot RBAC change works by using it as a person and as an assistant, not only by running tests. Use after any change to src/, api/, templates or the CLI, and before saying a change is done.
---

# Verify a change

Tests passing is not the finish line. Run the real app, do what the change is about, and check that
what should be refused still is. Use made-up data only: never botrbac.com, a real account or `.env`.

Pick the parts that match the change, then finish with `scripts/check`.

| Changed | Do |
| --- | --- |
| MCP tools, access levels, allowlist | 1, 2 |
| Dashboard pages, templates, `ui.js`, CSS | 1, 3 |
| `src/botrbac_cli/` | 1, 4 |
| `tab_guard_extension/`, `tabguard.py` | `tests/browser/install`, then `node tests/browser/tab_guard/all.mjs` |
| `vm/`, `src/botrbac_cli/sandbox/` | `docker build -f vm/Dockerfile -t botrbac-vm .`, then `uv run python tests/sandbox/run.py` |
| Events, tasks, limits, alarms, handoffs | `scripts/journeys` (add a run, or a step to one), then 1, 2 |
| Notion, OneDrive, X, Gmail, Google Calendar, Outlook | 1 with `--every-service`. The demo has no real data for these, so say what only a real account can show |

## 1. Start the demo

The real app with a fake Drive and a fake Google sign-in. Everything is lost when it stops.

```bash
W=/tmp/botrbac-verify; mkdir -p $W
uv run python scripts/demo.py --port 8765 > $W/demo.log 2>&1 & echo $! > $W/pid
until grep -q 'Ctrl+C' $W/demo.log; do kill -0 $(cat $W/pid) || break; sleep 1; done; cat $W/demo.log
```

Restart it after changing Python code. `--new-account` shows what a new person sees.
Stop it when done: `kill $(cat /tmp/botrbac-verify/pid)`.

## 2. As an assistant

```bash
T=$(grep -o 'Bearer .*' /tmp/botrbac-verify/demo.log | cut -d' ' -f2)
call() { curl -s http://127.0.0.1:8765/mcp -H "Authorization: Bearer $T" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}"; echo; }
call read_file '{"file_id":"demoDocChecklist0001"}'    # in an allowed folder: the text
call read_file '{"file_id":"demoDocContracts0001"}'    # not allowed: access_required and a link
call trash_file '{"file_id":"demoDocChecklist0001"}'   # Read only: permission denied
```

This assistant is Read only. Call the tool you changed too, once allowed and once refused. More file
ids are at the top of `scripts/make_screenshots.py`.

For a change to access, go all the way round: refused, open the `approval_url` and approve, read it,
remove it under Files, Allowed, and check it is refused again. Remove asks to confirm, and a removal
takes about 2 seconds to count. `/activity` should show each step.

## 3. As a person

Open `http://127.0.0.1:8765/auth/login` in a browser (it signs you in as sam@example.com) and use the
page you changed. Look at it at desktop and phone width, light and dark. Then run the browser test,
which starts its own demo (about 2 minutes):

```bash
tests/browser/install
node tests/browser/dashboard/run.mjs
```

## 4. As a coding agent in Terminal

Always pass `--home`, so the login of the person whose computer this is stays untouched.

```bash
rb() { uv run botrbac --home /tmp/botrbac-verify/home "$@"; }
rb login --server http://127.0.0.1:8765 > /tmp/botrbac-verify/login.log 2>&1 &
sleep 5; cat /tmp/botrbac-verify/login.log
```

Open the link while signed in to the demo and approve it as **Look only**. Then:

```bash
rb status
rb check --agent claude-code --tool Read; echo "exit $?"    # allowed: 0
echo '{"tool_name":"Bash","tool_input":{"command":"rm -rf /tmp/x"}}' \
  | rb check --agent claude-code; echo "exit $?"            # blocked: 2, with the reason
rb log
```

`check` only decides; it never runs the command. For a change to what is blocked, also try a few ways
around it (`tests/test_terminal_redteam_*.py` has examples).

If Bot RBAC guards your own session, it may block some of this. Do not work around it: say which step
you could not run.

## Report

Say what you did and saw, the allowed case and the refused case, and what you could not check. That is
the pull request's "How it was tested". If something surprised you, fix this file in the same change.
