# Notes for coding agents

- Run `scripts/check` before you finish (`uv sync` first). It runs everything CI runs; a failing guard
  test says what to fix.
- Before you call a change to `src/`, `api/` or `vm/` finished, run the `ship-check` skill
  (`.claude/skills/ship-check/SKILL.md`): review keeps finding faults in work that passed every check.
- Keep the allowlist check, role checks and security behaviour intact unless the task is explicitly
  about them.
- A change a person will notice gets a line under **Unreleased** in `CHANGELOG.md`; update the `docs/`
  page that describes the behaviour in the same change.
- Setting Bot RBAC up for someone: follow `docs/agent-setup.md` ("Instructions for the agent"); Terminal
  on a computer: `docs/terminal-agent-setup.md`.
