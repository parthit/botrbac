# Contributing

Bot RBAC is an MCP server and web dashboard that sits between AI assistants and Google Drive (and,
optionally, Notion and OneDrive). A person signs in, ticks the files, folders and pages an assistant may
use, and everything else stays out of reach. The `botrbac` CLI ("Terminal") does the same kind of job for
coding agents on a person's own computer.

Bug reports, documentation fixes and pull requests are all welcome. By taking part you agree to the
[Code of conduct](CODE_OF_CONDUCT.md).

## Ways to help

- **Report a bug or suggest a change.** Open an [issue](https://github.com/parthit/botrbac/issues/new/choose).
  Leave out tokens, `.env` contents and the names or contents of private files.
- **Fix the docs.** If a step in [docs/](docs/) was wrong or unclear when you followed it, a small pull
  request is the best report.
- **Pick up an issue.** Look for the
  [`good first issue`](https://github.com/parthit/botrbac/labels/good%20first%20issue) and
  [`help wanted`](https://github.com/parthit/botrbac/labels/help%20wanted) labels. The "Known debt" section
  of [docs/architecture.md](docs/architecture.md#known-debt) lists larger pieces of work.
- **Before a large change** (a new service, a new tool, anything that changes what an assistant can
  reach), open an issue first so the approach can be agreed before you write it.

## Find your way around

| Path | What is there |
| --- | --- |
| `src/scoped_drive_mcp/` | The server: MCP tools, the allowlist and role checks, the dashboard, the stores |
| `src/botrbac_cli/` | The `botrbac` command (Terminal) |
| `api/index.py` | The Vercel entry point for the Python app |
| `api/blob-sign.mjs` | A small Node.js function that signs Vercel Blob URLs |
| `tests/` | The test suite: a fake Drive (`tests/fake_drive.py`) and an in-memory store, no network |
| `docs/` | User and developer documentation |

The Python package is called `scoped_drive_mcp` (and the distribution `scoped-drive-mcp`) because that
was the project's first name. The product, the CLI and the repository are "Bot RBAC" / `botrbac`. They are
the same project; please do not rename the package in a pull request.

Start with [docs/architecture.md](docs/architecture.md) for how a tool call travels through the role and
allowlist checks, then [docs/development.md](docs/development.md) for a file-by-file layout.
[docs/security.md](docs/security.md) explains what the checks promise.

## Set up locally

You need [uv](https://docs.astral.sh/uv/). It installs Python 3.12 for you.

```bash
uv sync
uv run pytest -q          # no network or Google account needed
```

That is all most changes need: the suite covers the tools, the dashboard pages, the OAuth server and the
CLI against fakes. Try the CLI with `uv run botrbac --help`.

To run the server with the dashboard you also need a Google OAuth client. See
[Run it on your computer](docs/self-hosting.md#run-it-on-your-computer).

Fill in `.env` on your own machine. It is git-ignored. Do not commit secrets, tokens, client JSON, or `.env`.

## Checks

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy                   # type-checks the botrbac CLI (src/botrbac_cli)
```

`uv run pytest` runs everything one test at a time. CI splits it in two to save time, and you can too:

```bash
uv run pytest -q -n auto -m "not wall_clock"   # most of the suite, on all cores
uv run pytest -q -m wall_clock                  # tests that assert a time bound, one at a time
```

Tests marked `wall_clock` (all of `tests/test_extract.py` and a few others) check that a hostile file is
refused within a number of seconds. They measure elapsed time, so they can fail when something else is
using the CPU, including parallel test workers or another test run on the same machine. Do not run them
with `-n`, and if one fails on a busy machine, run it again on its own before suspecting your change.

`mypy` checks only `src/botrbac_cli/` for now (`[tool.mypy]` in `pyproject.toml`). The server package is
not clean yet; `uv run mypy src api` shows what is left, and pull requests that shrink that list are
welcome.

CI also audits the pinned dependencies for known vulnerabilities. To run the same checks locally:

```bash
uvx pip-audit==2.10.1 -r requirements.txt --no-deps --disable-pip
npm audit --audit-level=high
```

`tests/test_store_backends.py` also checks the Postgres and Redis stores against real servers when
`TEST_DATABASE_URL` (e.g. `postgresql://postgres@127.0.0.1:5432/postgres`) and `TEST_REDIS_URL`
(e.g. `redis://127.0.0.1:6379`) are set; without them those cases are skipped. CI sets both. Use
throwaway servers: each test writes under its own random key prefix and nothing is cleaned up.

CI runs these on every pull request and on `main` (`.github/workflows/ci.yml`). Run ruff through `uv run`,
not a globally installed copy: CI uses the version locked in `uv.lock`.

If you change the Node.js signer (`api/blob-sign.mjs`), you need Node.js 22:

```bash
npm ci --ignore-scripts
npm test
node --check api/blob-sign.mjs
```

Keep `@vercel/blob` pinned to an exact version in `package.json`.

After you change dependencies, regenerate the Vercel requirements file and commit it with the change:

```bash
uv export --no-dev --no-hashes --no-emit-project -o requirements.txt
```

## Pull requests

Fork the repository, branch from `main`, and open the pull request against `main`. The pull request
template asks what changed, why, and how you tested it. Add a test for behaviour changes, and update the
docs when behaviour, tools or environment variables change. Small, focused pull requests are reviewed
fastest.

CI (lint, format, tests, the `requirements.txt` check and the Node signer) runs on pull requests from
forks too and needs no secrets. An automated review also comments on pull requests opened from branches
of this repository; it does not run on forks.

Keep the existing allowlist checks, roles and security behaviour intact unless the pull request is
explicitly about that.

## Releasing

For maintainers. Releases are tags on `main`; nothing is published to a package index yet.

1. Choose the version (`X.Y.Z`, [Semantic Versioning](https://semver.org/)). Below 1.0, a breaking change
   bumps the minor version.
2. Set it in both places: `version` in `pyproject.toml` and `__version__` in `src/botrbac_cli/__init__.py`
   (what `botrbac --version` prints). Run `uv lock` so `uv.lock` records it.
3. In [CHANGELOG.md](CHANGELOG.md), rename **Unreleased** to `[X.Y.Z] - YYYY-MM-DD`, start a new empty
   **Unreleased** section, and update the links at the bottom.
4. Open a pull request with those changes and merge it once CI passes.
5. Tag the merge commit on `main` and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.
6. Create a GitHub release from the tag with that version's changelog section as the notes.

Pull requests that change behaviour should add a line under **Unreleased** in the changelog.

## Security

Do not open a public issue for a vulnerability. See [SECURITY.md](SECURITY.md).

## License

By contributing you agree your contribution is licensed under the [MIT License](LICENSE).
