# Notes for coding agents

- Run `scripts/check` before you finish (`uv sync` first). It runs everything CI runs; a failing guard
  test says what to fix. In a cloud session a Stop hook runs it for you and sends you back until it
  passes. For a change to `src/` or `api/`, also try it by running it: `.claude/skills/verify/SKILL.md`.
- Keep the allowlist check, role checks and security behaviour intact unless the task is explicitly
  about them, because they are the product: a slip lets an assistant reach files its owner never allowed.
- `.claude/settings.json` denies some commands and edits (docs/development.md says which). If one
  blocks what the task needs, say so instead of finding another way to do it.
- A change a person will notice gets a line under **Unreleased** in `CHANGELOG.md`; update the `docs/`
  page that describes the behaviour in the same change.
- Setting Bot RBAC up for someone: follow `docs/agent-setup.md` ("Instructions for the agent"); Terminal
  on a computer: `docs/terminal-agent-setup.md`.
