# Agent-facing text: audit, enforcement and ablation (2026-12-04)

The question: which written instructions for coding agents earn their place in the context window, and
which can a check replace? The method and rule were pre-registered in
[evals/agent-text/PREREGISTRATION.md](../evals/agent-text/PREREGISTRATION.md) before any run.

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
| `AUDIT-2026-12-03.md` | 21,584 | maintainers | dated report, not instructions |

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
  "1,700 tests" was false (the suite has over 3,000). Corrected.

### `docs/security.md`
A threat model and the promises the server makes. J for people. Where a promise is mechanical, the
suite already pins it (`test_security_audit.py`, `test_hardening.py`, `test_scope.py`, and others).
The eval below measures whether pointing agents at it helps.

### `docs/tools.md`
The role table restates `policy.ROLE_TOOLS` plus `OPT_IN_TOOLS` (R). It stays, because assistants
read it, but `test_tools_md_role_table_matches_policy` now fails when the two differ. Every documented
error code must exist in the code (`test_tools_md_error_codes_exist_in_code`).

### `AUDIT-2026-12-03.md`
A dated report, not instructions. Left as it is. It is flagged here because it sits at the root,
where an agent may read it as current guidance.
