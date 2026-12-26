# Notes for coding agents

- Run `scripts/check` before you finish (`uv sync` first). It runs everything CI runs; a failing guard
  test says what to fix.
- Prove the change works, not only that tests pass: follow `.claude/skills/verify/SKILL.md`. It runs the
  real app on made-up data, as a person, an assistant and a coding agent. Check what must be refused too.
- Asked for an outcome, choose the steps yourself and finish the whole job: fix the cause, and the same
  fault elsewhere. Stop and ask before a change to what an assistant can reach, a new dependency, or
  anything on the live site.
- What we defend against, and what we don't: `docs/security.md` ("Threat model in one page"). How pages
  look and read: `docs/development.md`.
- Keep the allowlist check, role checks and security behaviour intact unless the task is explicitly
  about them.
- A change a person will notice gets a line under **Unreleased** in `CHANGELOG.md`; update the `docs/`
  page that describes the behaviour in the same change.
- Setting Bot RBAC up for someone: follow `docs/agent-setup.md` ("Instructions for the agent"); Terminal
  on a computer: `docs/terminal-agent-setup.md`.
