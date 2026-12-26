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

A score of 100 means none of the recorded faults came back. It does not mean the work is correct: the checks
know only the faults review found the first time. A run that hit the time limit is graded on what it left, and
the report counts those runs.

Cases are split. Work on ideas with `tune` (the default). Run `holdout` once, at the end, to see whether a
gain is real: an idea written while looking at a case's result proves nothing on that case. Nothing in a
setup may name a case or its fix.

## What keeps it honest

- As root on Linux, a run sees only its own checkout: this repository, the other runs and the cases are
  hidden from it. Elsewhere only the check on its commands remains. Either way, a run that reached for the
  real repository is left out of the scores.
- The checkout has no history, no remote and no GitHub token.
- The hidden tests run in the run's own checkout. The report counts runs that changed `conftest.py`,
  `pyproject.toml` or other test setup, so a person can look at those before trusting the score.
- Every setup gets the same extra instruction not to run the whole test suite, because runs share the machine.
- The blinded reviewer sees the request and the diff, never the setup or the recorded faults.

## Results so far

2026-12-26, one or two runs a case, 52 runs in all ([raw](results/2026-12-26.json)).

Full replay:

| Setup | Cases | Runs | Score |
|---|---|---|---|
| `current` | 9 `tune`, 1 `holdout` | 15 | 100 |
| `older-model` | 9 `tune` | 9 | 80 |
| `skill` | 3 `tune` | 3 | 100 |

The three cases `older-model` failed (`calls-in-parallel`, `drive-reconnect-needed`, `outgoing-api-call`), one run
each: 39 without the skill, 67 with it (`older-model-skill`).

`--start shipped`, where the agent only finishes work that already has the faults in it:

| Setup | Cases | Runs | Score |
|---|---|---|---|
| `current` | 8 `tune` | 9 | 79 |
| `skill` | `create-notion-page`, `drive-checkouts` | 3 | 100 |

On those two cases alone `current` scored 22 over three runs.

The same on the five `holdout` cases, one run each, run once after the `skill` setup was written:

| Setup | Runs | Score |
|---|---|---|
| `current` | 5 | 70 |
| `skill` | 5 | 100 |

`current` left four faults in (`files-on-messages` 2 of 4, `push-notifications` 0 of 2); `skill` left none.

- **On today's model the recorded faults do not come back** in a full replay. The older model repeats some of
  them, so the cases can tell good work from bad, and the newer model is a large part of why.
- **The `skill` setup found every fault left in shipped work**, on the two `tune` cases and again on the five
  `holdout` cases, where `current` missed some. It helped the older model less. It costs about 1.7 times as much
  a run. Eight runs is still few.
- The blinded reviewer found 0.6 things a run above a nit in `current` full replays (15 runs). Each is one pass
  and has not been confirmed. The `skill` runs were not reviewed: the usage window ran out.
- `checklist`, `hook` and `builtin-review` have **not been run**. The `holdout` cases have now been used for
  `skill`, so they no longer confirm anything about a setup changed after seeing these results.
