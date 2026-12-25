# Replays: do agents still ship the faults review used to catch?

Agents working on this repository rarely fail loudly. They run the checks, the checks pass, and review then
finds a fault in the finished work. This eval replays pull requests where that happened. Claude Code gets the
repository as it was before the pull request and the same kind of request, does the work, and hidden tests
look for the faults that the original work shipped.

## Run it

It uses your own signed-in `claude`, so runs count against your subscription, not an API key.

```bash
evals/replays/run.py verify                              # the cases themselves still hold (no Claude, minutes)
evals/replays/run.py run --setup current --reps 2        # what agents get today
evals/replays/run.py run --setup current my-idea         # compare an idea with it
evals/replays/run.py report --checks                     # every result so far, per check
evals/replays/run.py review --setup current my-idea      # a blinded reviewer counts what else is wrong
```

`--start shipped` begins where the original agent stopped, with its faults in the tree, and asks only for the
last step before review. It costs less, and measures whether that last step catches anything.

A finished run is kept in `~/botrbac-evals/runs/<setup>--<case>--<n>/` (transcript, diff, grade) and not
repeated; delete the folder to run it again. No new run starts once a usage window is 92% full (`--stop-at`).

## Try an idea

A setup is a folder in `setups/`. Copy one and edit it:

| File | What it changes |
|---|---|
| `setup.toml` | `base` (the setup it builds on), `model`, `effort`, `from_repo` |
| `files/` | copied over the checkout: `AGENTS.md`, `CLAUDE.md`, `.claude/skills/`, `.claude/settings.json`, hooks, scripts |
| `system-prompt.md` | added to Claude Code's system prompt |
| `mcp.json` | MCP servers for the run (none otherwise) |

`current` has no files of its own. It takes `AGENTS.md`, `CLAUDE.md` and `.claude/` from this working tree, so it
always measures what agents get now.

## Cases

Each folder in `cases/` is one pull request: `prompt.md` (the request), `case.toml` (commits, checks, what
the original did wrong) and `test_hidden.py`. `run.py verify` proves a case: its `defect` checks fail on the
commit first put up for review and pass on the merged one, and its `feature` checks fail before the change.

A run scores the share of `defect` checks it passes, or 0 if a `feature` check fails. A setup's score is the
mean over cases, times 100.

Cases are split. Work on ideas with `tune` (the default). Run `holdout` once, at the end, to see whether a
gain is real: an idea written while looking at a case's result proves nothing on that case. Nothing in a
setup may name a case or its fix.

## What keeps it honest

- As root on Linux, a run sees only its own checkout: this repository, the other runs and the cases are
  hidden from it. Elsewhere only the check on its commands remains. Either way, a run that reached for the
  real repository is left out of the scores.
- The checkout has no history, no remote and no GitHub token.
- Every setup gets the same extra instruction not to run the whole test suite, because runs share the machine.
- The blinded reviewer sees the request and the diff, never the setup or the recorded faults.

## Results so far

2026-12-25, `current` only, one or two runs a case ([raw](results/2026-12-25.json)):

| | Runs | Score |
|---|---|---|
| Full replay, 9 `tune` cases and 1 `holdout` | 15 | 100 |
| `--start shipped`, 8 `tune` cases | 8 | 83 |
| Blind review of 6 full replays (3 cases) | 6 | 0.7 findings a run above a nit |

- **The recorded faults did not come back** in a full replay. The cases do not yet show a failure to fix.
- Why is not known. The model is newer than the ones that did most of the original work, but the requests here
  are also smaller and clearer than the originals. An older model on the same cases would tell the two apart.
- Starting from the shipped work, the last step missed 2 of 18 faults: the time-out in `create-notion-page`
  and the far-away folder in `drive-checkouts`.
- The blinded reviewer's findings are one pass each and have not been confirmed.
- The other setups (`checklist`, `skill`, `hook`, `builtin-review`) are ideas that have **not been run**, and four
  `holdout` cases have not been run either.
