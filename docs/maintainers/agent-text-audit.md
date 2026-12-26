# Agent-facing text: audit, enforcement and ablation (2026-12-04)

The question: which written instructions for coding agents earn their place in the context window, and
which can a check replace? The method and rule were pre-registered in
[evals/agent-text/PREREGISTRATION.md](../../evals/agent-text/PREREGISTRATION.md) before any run.

## 1. Inventory

There are no skills, no `.cursor/` rules, no `.cursorrules` and no `.claude/` directory in this
repository. The agent-facing text is listed below. Sizes are bytes at `34480e4`, before this change.

| File | Bytes | Audience | Role for agents |
|---|---:|---|---|
| `AGENTS.md` | 2,259 | agents | root instructions (injected into the system prompt) |
| `llms.txt` | 1,808 | agents using the product; 5 lines for agents on the code | index |
| `CONTRIBUTING.md` | 7,169 | human contributors | commands, PR rules |
| `.github/PULL_REQUEST_TEMPLATE.md` | 960 | humans | checklist |
| `docs/development.md` | 8,687 | developers | hand-kept file-by-file layout |
| `docs/architecture.md` | 15,532 | developers, reviewers | design and trade-offs |
| `docs/security.md` | 68,242 | operators, reviewers | threat model and promises |
| `docs/tools.md` | 18,033 | assistants using the product | tool and role table, error codes |
| `docs/agent-setup.md` | 12,015 | an agent setting up a deployment | runbook (a different task type) |
| `docs/terminal-agent-setup.md` | 14,959 | an agent setting up Terminal | runbook, generated from `templates/terminal_setup.md` (14,721) |
| `AUDIT-2026-12-03.md` (now `docs/audits/AUDIT-2026-12-03.md`) | 21,584 | maintainers | dated report, not instructions |

Out of scope: product docs for people (`README.md`, `docs/self-hosting.md`, `docs/terminal.md`,
`docs/sharing.md`, and the rest of `docs/`). They are not instructions for working on the code.

## 2. Claims, classified

**R** restates code or config (delete). **E** mechanically enforceable (now a check; the prose is
deleted). **J** irreducible judgement (kept only if concise and the eval supports it).

### `AGENTS.md` (every claim)

| # | Claim | Class | Now |
|---|---|---|---|
| 1 | What the project is; Python 3.12, uv, one Vercel function, a Node signer | R | `pyproject.toml`, `vercel.json`, `package.json` |
| 2 | Setting it up for someone → `docs/agent-setup.md` | J | kept: a different task type, and not discoverable |
| 3 | Install: `uv sync` | R | `uv.lock`; folded into "run `scripts/check`" |
| 4 | Test commands; the xdist / wall_clock split | E | `scripts/check`; the conftest hook skips wall_clock tests under `-n` |
| 5 | Lint/format through `uv run` with the locked ruff | E | `scripts/check`, CI |
| 6 | Type check `uv run mypy` | E | `scripts/check`, CI |
| 7 | Node signer commands | E | `scripts/check`, CI |
| 7b | Keep `@vercel/blob` pinned exactly | E | `test_node_dependencies_are_pinned_exactly` |
| 8 | Run locally with `.env` | R | `README.md`, `docs/self-hosting.md` |
| 9 | Regenerate `requirements.txt` after dependency changes | E | `test_requirements_txt_matches_uv_lock` (local) + CI |
| 10 | Terminal CLI docs, generated setup doc | R/E | `test_docs_copy_matches_the_served_instructions` (existing) |
| 11 | Code lives in `src/scoped_drive_mcp/` (old name), layout in `development.md` | R | the tree; module docstrings, enforced by ruff D100 |
| 12 | Never commit `.env`, tokens, Google client JSON | E | `.gitignore` + `test_no_secret_files_are_tracked` |
| 13 | Keep the allowlist, role and security behaviour intact unless the task is about them | J | kept |

### `llms.txt`, "Working on the code"
Three links that duplicate `AGENTS.md` (R). The rest of the file serves assistants that use the
product, so it stays.

### `CONTRIBUTING.md` and the PR template
Human-facing, so they stay. Lines that restate a check (pytest, ruff, `requirements.txt`, npm,
secrets) are now enforced (E). In the template: "a test covers the change", "docs updated", "changelog
line" and "security unchanged" are J.

### `docs/development.md`
The layout block (≈80 lines) is R: each line repeats a module's docstring. Until it is deleted,
`test_development_md_layout_paths_exist` keeps it from naming files that do not exist. The
"Implementation notes" (FastMCP pin, stateless per-request session manager) are J for humans.

### `docs/architecture.md`
- "Where the code is" diagram: R.
- "Nothing below `server.py` imports it": E (`test_nothing_imports_the_composition_root`).
- The CLI shares `patterns.py` and `signing.py` with the server, one way: E
  (`test_botrbac_cli_does_not_import_the_server`).
- Data model, consistency, failure handling, known debt: J (design rationale for people).
- Scorecard: two claims were stale. "No type checker in CI" was false (mypy runs in CI), and
  "1,700 tests" was false (the suite has over 3,000). Corrected. (The scorecard has since been
  removed: a project should not grade itself.)

### `docs/security.md`
A threat model and the promises the server makes. J for people. Where a promise is mechanical, the
suite already pins it (`test_security_audit.py`, `test_hardening.py`, `test_scope.py`, and others).
The eval below measures whether pointing agents at it helps.

### `docs/tools.md`
The role table restates `policy.ROLE_TOOLS` plus `OPT_IN_TOOLS` (R). It stays, because assistants
read it, but `test_tools_md_role_table_matches_policy` now fails when the two differ. Every documented
error code must exist in the code (`test_tools_md_error_codes_exist_in_code`).

### `AUDIT-2026-12-03.md`
A dated report, not instructions. Left as it is. It is flagged here because it sat at the root,
where an agent may read it as current guidance. It has since moved to
[audits/](../audits/README.md), which says what it is: a self-review, not an independent audit.

## 3. What moved into checks

| Rule (was prose) | Enforced by |
|---|---|
| Run ruff, format, mypy, the two pytest parts, the requirements drift check, node checks | `scripts/check` (and `test_check_script_runs_every_ci_command` keeps it equal to CI) |
| Don't run wall_clock tests with `-n` | `tests/conftest.py`: skipped under xdist, with the serial command as the reason |
| Regenerate `requirements.txt` after dependency changes | `test_requirements_txt_matches_uv_lock` (local), CI step |
| Keep `@vercel/blob` pinned exactly | `test_node_dependencies_are_pinned_exactly` |
| Never commit `.env`, tokens, client JSON | `test_no_secret_files_are_tracked` (+ `.gitignore`) |
| `docs/tools.md` lists every tool for the right roles | `test_tools_md_role_table_matches_policy` |
| Error codes in `docs/tools.md` are real | `test_tools_md_error_codes_exist_in_code` |
| Nothing imports `server.py`; the CLI never imports the server | `test_nothing_imports_the_composition_root`, `test_botrbac_cli_does_not_import_the_server` |
| The file-by-file layout | module docstrings, required by ruff `D100` |
| A user-visible change gets a CHANGELOG line (the eval's recurring failure, below) | `scripts/changelog-required`, a CI step on pull requests |

Each guard was checked by breaking what it guards (a row removed from the tools table, a renamed path)
and watching it fail.

## 4. Ablation eval

Pre-registered in [`evals/agent-text/PREREGISTRATION.md`](../../evals/agent-text/PREREGISTRATION.md)
(commit `79fe91f`, before any run). There were 2 real bug-fix tasks from this repository's history,
3 fresh `claude -p` replicates per condition, 18 runs in total. Each run was a git repo with no history,
in a shuffled order, with opaque ids. Scoring was hidden black-box probes plus the suite, lint,
changelog and a check that the agent's own tests fail on the base (0–10), plus a Sonnet judge that saw
only the bug report and the diff (0–10). Harness: `evals/agent-text/harness.py`. Raw results:
`evals/agent-text/results/`.

| Condition | Text in context | Median (pooled, /20) | T1 | T2 | Changelog line | Mean cost | Median turns |
|---|---|---:|---:|---:|---:|---:|---:|
| A: full current | 2.3 KB root + 6 files (≈104 KB) | **18.0** | 18 | 18 | 2/6 | $1.13 | 37 |
| B: domain-only | 1.0 KB root + 3 domain docs (≈92 KB) | **19.5** | 20 | 19 | 6/6 | $1.10 | 39.5 |
| C: minimal root | 0.6 KB root | **20.0** | 20 | 19 | 6/6 | $1.49 | 44 |

**Pre-registered rule:** keep a larger set only if its median beats the smaller one by 2 or more.
B vs C: 19.5 vs 20.0, so B's extra text is **pruned**. A vs C: 18.0 vs 20.0, so A's extra text is
**pruned**. Without the changelog point the order is the same (A 18, B 18.5, C 19), so the decision
does not rest on that one line.

### Which files were opened (transcript audit)

Root text sat in the system prompt in every condition. Beyond that, from every Read, Grep, Glob and
Bash call:

- **A:** `llms.txt` was opened in 2 of 6 runs. `CONTRIBUTING.md`, the PR template,
  `docs/development.md`, `docs/architecture.md` and `docs/security.md` were **never opened**.
- **B:** `docs/architecture.md` and `docs/security.md` were opened in 1 of 6 runs.
  `docs/development.md` was **never opened**.
- **C:** nothing to open. The agents read code and tests instead.
- **Isolation:** no run read another run's files. Three runs (r03, r09, r12) wrote and read their own
  scratch files outside their tree, which is harmless. `claude -p` here loads neither `AGENTS.md` nor
  `CLAUDE.md` (checked with a canary), so root text went in through `--append-system-prompt` in every
  condition.

### Where extra text hurt or helped

- **Hurt: the changelog.** A's 2.3 KB `AGENTS.md` lists commands but not the changelog rule, which
  lived only in `CONTRIBUTING.md` and the PR template. Nobody opened those, and 4 of 6 A runs left the
  changelog out. B and C carry one root line about it and got 12 of 12. Text that is never opened does
  not count; one line in the root does. The rule is now also a CI check.
- **Neutral: domain docs.** B's pointers to the architecture and security docs were opened once, and
  scored at or just below C. The code's docstrings and tests carried what the agents needed.
- **Possible cost of C:** C runs took somewhat more turns and money. That spread comes from two long
  runs (r04, r07), and n = 3 per cell is small. It is reported, not acted on.
- **Probe limit:** T2's P2 ("the stopped read tells the assistant to download") failed in 8 of 9 runs in
  every condition. The agents wrote other actionable notes ("tell your human"). The probe was fixed
  before the runs and is left as registered. It costs every condition equally.

### Applied

- `AGENTS.md`: replaced with condition C's four lines (2,259 → 582 bytes).
- `llms.txt` "Working on the code": cut to one line.
- `docs/development.md`: the ≈80-line hand-kept layout is deleted (never opened, restates docstrings).
  The implementation notes stay.
- `docs/architecture.md` and `docs/security.md` stay for people. Agents are no longer pointed at them.
- `CONTRIBUTING.md` "Checks" and the PR checklist: the lines a check now enforces are gone; the
  judgement items stay.
- Recurring failure (missing changelog line, 4 runs): `scripts/changelog-required` in CI.

## 5. Limits

Two tasks and n = 3 per cell detect only large effects; the 2-point rule is a bias toward less text,
by design. Both tasks are bug fixes in Python server code. Setup runbooks (`docs/agent-setup.md`,
`docs/terminal-agent-setup.md`) were not tested and are kept, because they serve a different task type.
