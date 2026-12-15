# Notes for coding agents

- Run `scripts/check` before you finish (`uv sync` first). It runs everything CI runs; a failing guard
  test says what to fix.
- Keep the allowlist check, role checks and security behaviour intact unless the task is explicitly
  about them.
- A change a person will notice gets a line under **Unreleased** in `CHANGELOG.md`; update the `docs/`
  page that describes the behaviour in the same change.
- Setting Bot RBAC up for someone: follow `docs/agent-setup.md` ("Instructions for the agent"); Terminal
  on a computer: `docs/terminal-agent-setup.md`.

## Domain
- Code: `src/scoped_drive_mcp/` (the package keeps its original name; do not rename it) and the
  `botrbac` CLI in `src/botrbac_cli/`. File-by-file layout: [docs/development.md](docs/development.md).
- How a tool call travels through the role and allowlist checks, the data model and failure handling:
  [docs/architecture.md](docs/architecture.md).
- What the checks promise (threat model): [docs/security.md](docs/security.md).
