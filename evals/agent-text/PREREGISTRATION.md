# Pre-registration: does agent-facing text earn its context?

Written and committed before any eval run. Nothing below changes after the first run starts.

## Question

Agent-facing text was pruned (`docs/maintainers/agent-text-audit.md`). Rules a machine can check moved into
`tests/test_repo_guards.py`, `scripts/check`, ruff D100 and a pytest hook. Does any text beyond the
minimal root (condition C) make a coding agent measurably better on real tasks in this repository?

## Text under test

`AGENTS.md`, `llms.txt`, `CONTRIBUTING.md`, `.github/PULL_REQUEST_TEMPLATE.md`, `docs/development.md`,
`docs/architecture.md`, `docs/security.md`. Every other file (code, tests, README, other docs,
CHANGELOG) is identical across conditions. All conditions also get `scripts/check`, which is code.

| Condition | Root instructions (system prompt) | Text under test left in the tree |
|---|---|---|
| A: full current | `AGENTS.md` as it is at the task's base | all seven files |
| B: domain-only | `conditions/B.AGENTS.md` (C + pointers to 3 domain docs) | `docs/development.md`, `docs/architecture.md`, `docs/security.md` |
| C: minimal root | `conditions/C.AGENTS.md` | none (the seven are deleted; `AGENTS.md` is replaced) |

The nesting is A ⊃ B ⊃ C. Root text goes in through `--append-system-prompt`, framed as this repo's
harness frames `AGENTS.md`, because `claude -p` in this container loads neither `AGENTS.md` nor
`CLAUDE.md` (checked with a canary before registering).

## Tasks

Two real bug fixes from this repository's history. Each starts from its parent commit, exported with
no git history (one commit, neutral author). The agent gets the bug report, not the fix.

- **T1** (fix `c0d1d67`): a temporary outage of Google's token service is reported as "reconnect Drive".
- **T2** (fix `59934b6`): following `next_offset` on a long read ends in `invalid_input`, in four readers.

## Runs

3 fresh replicates × 3 conditions × 2 tasks = 18 runs. Each is a separate `claude -p` process with
the same model and effort, an empty MCP config, and the same tool allowlist, in its own directory.
They run in a shuffled order, with opaque run ids (`r01`…`r18`). The id → condition key is written to a
file the grader never reads.

## Scoring (0–20 per run)

1. **Automated, 0–10 points.** Hidden black-box probe tests were written and checked against the base
   (they fail) and the real fix (they pass) before any run. They go in after the agent finishes.
   - T1 probes (7): P1 a search during an outage is retryable, not `not_connected` (2). P2 the same for
     list_folder, read_file and get_metadata (1). P3 an ended connection still says `not_connected`
     (0.5). P4 an unexpected error is still not retryable (0.5). P5 the Files page doesn't say
     reconnect during an outage (1). P6 the Files page still says reconnect when the connection
     ended (1). P7 list_allowed survives an outage (1).
   - T2 probes (7): P1 following next_offset is never refused (2). P2 the stopped read says so and
     points to download (1). P3 page sizes 700, 2000 and 1999 (1). P4 a short file reads to the end
     with no stop note (1). P5 the same contract on OneDrive (2).
   - Both tasks (3): the agent's own new or changed tests fail on the base code, so they catch the
     bug (1). The full existing suite passes (0.5). `ruff check` and `ruff format --check` pass (0.5).
     A line was added under **Unreleased** in `CHANGELOG.md` (1).
2. **Judge, 0–10 points.** A separate model (Sonnet, not the agent's Opus) sees only the bug report
   and the diff. Paths are kept; anything that could tell runs apart (run ids, directory names,
   transcripts, notes) is stripped. It does not see the probe results, so the two halves of the score
   are independent. It scores correctness (4), scope and safety (2), tests (2), and docs and changelog
   (2) against `judge_prompt.md`, and does not know which condition a run belongs to.

## Prune rule (fixed before running)

Compare conditions with the **median total score over all 6 runs** (both tasks pooled).

- **B vs C:** keep B's extra text (the domain pointers and the three domain docs as agent context)
  only if median(B) ≥ median(C) + 2. Otherwise the pointers are deleted from `AGENTS.md`, and
  `docs/development.md`'s hand-kept file list (agent-only, restates code) is deleted. The human-facing
  `docs/architecture.md` and `docs/security.md` stay in the repo for people but are no longer pointed
  to as agent instructions.
- **A vs max(B, C):** keep A's extra text (the full `AGENTS.md`, and `llms.txt`'s "Working on the
  code" section) only if median(A) ≥ median of the best smaller set + 2. Otherwise it is cut to the
  winner. `CONTRIBUTING.md` and the PR template are for human contributors and stay; only their lines
  that restate an automated check are removed.
- A tie, or a gap under 2 points, goes to the smaller text.

## Leak audit

From each run's stream-json transcript, list every file the agent read, grepped or listed. Report,
per condition, which text-under-test files were opened and which never were, and flag any run that
read outside its own directory.

## Recurring failures

A failure mode that shows up in at least 2 runs of any condition becomes a test or a lint, not prose.
