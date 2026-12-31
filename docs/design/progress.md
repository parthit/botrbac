# Progress (deleted before the final PR)

Integration branch: `claude/clever-bell-i3yh9p`. Builders work in `/home/user/wt/<name>` on `wip/<name>` (never pushed).
Research: scratchpad `research-events-sdk.md`. ChatGPT's docs host is blocked here.

- [x] Read docs and code, open PRs (268 approvals, 271 demo, 280 blue look: none overlaps; 280 will conflict in app.css)
- [x] Baseline of scripts/check on 44abcd5: all passed. 9613 passed, 59 skipped; wall clock 165 passed; coverage 92.68%; 18m47s
- [x] Design doc
- [x] Store: `incr(by)`, signed key kinds (7fbfd67c)
- [x] Step 1: SDK 2, merged (one known failure until the parts exist: test_every_name_in_code_type_is_in_the_code)
- [ ] Step 2 started: wt/events, wt/tasks, wt/gateway, wt/limits, wt/crypto (branches wip/<same>, demo ports 8101..8105). Merged: gateway, limits, crypto, events (two fixes pending on wip/events), tasks (Events must wire emit/on_waiting + bridge.plans.StepLeases; task.available needs tasks_claim). Test Postgres now lives in /var/lib/postgresql/wt-test (port 5490), start as user postgres
- [ ] Step 3: handoff server, handoff CLI, proof, interface, site+docs
- [ ] Step 4: red teams (access, injection, races+crypto), new user, truth check
- [ ] 14 runs, scripts/check, browser, sandbox, PR

## For the owner at the end
- An invited new person must connect Google Drive before an assistant can accept (server.py `signed_in` = has a stored Drive sign-in; it is also what cuts assistants off on disconnect). Narrow option: mark a connection as handoff-only when it is made and exempt only those. Patch of the page part: scratchpad `consent-without-drive.patch`. Not done on purpose.
- Sandbox tests ran on a stand-in image (Ubuntu base), because deb.debian.org is blocked here; CI builds the real one.
- `developers.openai.com` blocked: ChatGPT not checked.
