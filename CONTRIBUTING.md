# Contributing

Bot RBAC is an MCP server and web dashboard that sits between AI assistants and Google Drive (and,
optionally, Notion, OneDrive, Gmail, Google Calendar, Outlook and X). A person signs in, ticks the files, folders and pages an assistant may
use, and everything else stays out of reach. The `botrbac` CLI ("Terminal") does the same kind of job for
coding agents on a person's own computer.

Bug reports, documentation fixes and pull requests are all welcome. By taking part you agree to the
[Code of conduct](CODE_OF_CONDUCT.md).

## How the code is written

Most commits are written with AI coding agents under the maintainer's direction. The maintainer decides
what gets built, and merges it. CI runs the test suite, lint, a type check and a dependency audit on every
pull request and every push to `main`, and an automated review comments on pull requests. The self-reviews
in [docs/audits/](docs/audits/README.md) were done with agents too, and are not independent audits.

Contributions written by hand or with an agent are equally welcome. Either way, you are responsible
for what you submit: read it, run `scripts/check`, and say in the pull request how you tested it.

## Ways to help

- **Report a bug or suggest a change.** Open an [issue](https://github.com/parthit/botrbac/issues/new/choose).
  Leave out tokens, `.env` contents and the names or contents of private files.
- **Fix the docs.** If a step in [docs/](docs/) was wrong or unclear when you followed it, a small pull
  request is the best report.
- **Pick up a starter task.** [docs/good-first-issues.md](docs/good-first-issues.md) lists small,
  well-scoped ones, each with the files to look at and how to know it is done. The
  [`good first issue`](https://github.com/parthit/botrbac/labels/good%20first%20issue) and
  [`help wanted`](https://github.com/parthit/botrbac/labels/help%20wanted) labels are for issues filed
  from that list; they may be empty. The "Known debt" section
  of [docs/architecture.md](docs/architecture.md#known-debt) lists larger pieces of work.
- **Before a large change** (a new service, a new tool, anything that changes what an assistant can
  reach), open an issue first so the approach can be agreed before you write it.

## Find your way around

| Path | What is there |
| --- | --- |
| `src/botrbac_server/` | The server: MCP tools, the allowlist and role checks, the dashboard, the stores |
| `src/botrbac_server/notion/`, `onedrive/`, `twitter/`, `gmail/`, `google_calendar/`, `outlook/`, `bridge/` | The optional features, a package each: Notion, OneDrive, X, Gmail, Google Calendar, Outlook, and pairing with the mailbox |
| `src/botrbac_cli/` | The `botrbac` command (Terminal) |
| `src/botrbac_cli/sandbox/` | The sandbox VM (`botrbac vm`), experimental |
| `src/botrbac_cli/tab_guard_extension/`, `tabguard.py` | The Tab Guard Chrome extension and its link to `botrbac` ([docs/tab-guard.md](docs/tab-guard.md#changing-the-extension)) |
| `api/index.py` | The Vercel entry point for the Python app |
| `api/blob-sign.mjs` | A small Node.js function that signs Vercel Blob URLs |
| `tests/` | The test suite: a fake Drive (`tests/fake_drive.py`) and an in-memory store, no network |
| `docs/` | User and developer documentation |

The product, the CLI, the repository and the distribution are "Bot RBAC" / `botrbac`. The project's first
name was `scoped-drive-mcp`: the distribution had it before 0.2.0 (installs made then are listed under that
name, and the Terminal hook keeps refusing an agent's attempt to uninstall either), and the server's import
package was `scoped_drive_mcp` up to 0.5.0. Older audits, changelog entries and `evals/` cases still say so.

Start with [docs/architecture.md](docs/architecture.md) for how a tool call travels through the role and
allowlist checks. Each module's docstring says what it is for.

A page's address does not always name its module. The route table in
`src/botrbac_server/dashboard.py` says which function serves each address (for example `/files` is
`files_page` in `pages/settings.py`); the Terminal pages and `/api/terminal/*` are registered in
`src/botrbac_server/terminal/feature.py`, and the public pages (`/docs`, `/privacy`) in `site_pages.py`. A tab inside a dashboard page is a query
string served by that page's one handler (`/files?tab=allowed`); each Terminal page is an address of its
own (`/terminal/roles`, `/terminal/activity`), because the Terminal feature adds its routes separately.
[docs/security.md](docs/security.md) explains what the checks promise.

## Set up locally

You need [uv](https://docs.astral.sh/uv/). It installs Python 3.12 for you (`.python-version`, the
version the hosted site runs; the package also supports 3.13 and 3.14, which CI tests).

```bash
uv sync
uv run pytest -q -n auto  # no network or Google account needed
```

That is all most changes need: the suite covers the tools, the dashboard pages, the OAuth server and the
CLI against fakes. Try the CLI with `uv run botrbac --help`.

**See the dashboard without a Google account:**

```bash
uv run python scripts/demo.py      # prints a sign-in address; open it (--port 9000 for another port)
```

It runs the real app with an in-memory store, the fake Drive and a fake Google sign-in, seeded with a few
days of made-up use, and prints a bearer token for `/mcp`.

**See three agents under different roles:**

```bash
uv run python examples/multi-agent-demo/run.py
```

A reviewer, a fixer and a deployer share a sample project. Each refused call is a real `botrbac check`.
See [examples/multi-agent-demo/README.md](examples/multi-agent-demo/README.md). Google's file picker needs a real Google account, so the
demo leaves it out (there is no **Add from Google Drive**); allow and remove files with the buttons in the
Files page's list. To run the real server against Google
(`uv run botrbac serve`) you need a Google OAuth client: see
[Run it on your computer](docs/self-hosting.md#run-it-on-your-computer).

**Commands in the docs.** In a checkout, run the command as `uv run botrbac …` (uv puts it on the path
for that one command). Pages about an installed package (Terminal, `pipx` or `uv tool install`) write
plain `botrbac …`. Scripts in `scripts/` that are Python run as `uv run python scripts/<name>.py`; the
shell ones (`scripts/check`, `scripts/smoke-install`) run as they are.

Fill in `.env` on your own machine. It is git-ignored. Do not commit secrets, tokens, client JSON, or `.env`.

## Your first change

1. **Find the place.** The table above, or `grep` for a word you see on the page or in the tool's answer.
   Each module starts with a docstring that says what it is for.
2. **Change it, and add or change a test** next to the existing ones (`tests/test_<area>.py`). Run just
   that file while you work: `uv run pytest -q tests/test_<area>.py`.
3. **Run everything CI runs:** `scripts/check`. Fix formatting with `uv run ruff format .` and simple lint
   with `uv run ruff check --fix .`.
4. **Write it down.** A change a person will notice gets a line under **Unreleased** in
   [CHANGELOG.md](CHANGELOG.md) (CI fails without one when `src/` or `api/` changed), and the `docs/` page
   that describes the behaviour is updated in the same change.
5. **Open a pull request** against `main` and fill in the template.

### Adding an MCP tool

1. **Write it** in the group's file under `src/botrbac_server/tools/` (Drive tools in `drive.py`,
   mailbox tools in `mailbox.py`, and so on), inside that file's `register()`, as `@mcp.tool(...)` over
   `@guarded("<tool name>")`. `guarded` is `policy.require` with the "ask for access" handlers filled
   in, passed to `register()` by `server.create_mcp`; groups that take no `guarded` import `require`
   from `policy` and use `@require("<tool name>")`. Either one checks the caller's level and writes
   the audit row. A tool without it, or wrapped for another name, is refused at registration.
2. **Reach files only through `DriveService`** (or the OneDrive/Notion client the group already uses),
   so the allowlist check runs on every call. Never call Google's client from a tool.
3. **Give it a level** in `src/botrbac_server/policy.py`: add the name to `VIEWER_TOOLS` (read),
   `EDITOR_TOOLS` (write) or `ADMIN_TOOLS` (trash). Each level includes the one below it. If a
   connection's switch on the consent page should turn it off, add it to that entry of
   `FEATURE_TOOLS`; if a named file list (role) may use it, to `AGENT_ROLE_TOOLS`.
4. **Document it** with a row in [docs/tools.md](docs/tools.md). A guard test compares that table
   with the levels in `policy.py` and names what is out of step. Give it the words people see:
   `_TOOL_TEXT` in `humanize.py` (its Activity line; a test checks every tool has one), and, for a tool
   on files, `actions` in `rendering.py` (the approval page) and `tool_label` there. A tool that calls
   Google Drive also goes in `_DRIVE_TOOLS` in `observability.py`, so its metrics count it as Drive.
5. **Test it.** `tests/test_policy.py` holds the tools each level should see (`VIEWER_EXPECTED`, which the
   editor and admin sets in `EXPECTED` build on) and calls every tool in `VALID_ARGS` as each level:
   add the tool to the right set and its arguments to `VALID_ARGS`, and the allowed and refused calls
   are tested for you. A few tests pin the tools on purpose, so that none is added by accident; update
   them in the same change (each failure says what it expected):
   - the number of tools per level in `tests/test_app.py`, in three places: the `count` of each level
     in the parametrized test, and the counts in `test_principal_does_not_leak_between_requests` and
     `test_starlette_testclient_with_lifespan`; and the admin's count
     and the viewer's tool names in `tests/test_mcp_oauth.py`;
   - the size budget of `tools/list` in `tests/test_speed_1214.py`. It sits just above today's size on
     purpose, so a new tool normally raises it: by about the size your tool adds, said in the commit;
   - the number of tools and the size with everything set up, and the rules for a tool's title, description
     and arguments, in `tests/test_tool_surface.py`. A tool that needs something set up first (a connected
     service, a pairing) also goes in a feature in `tool_listing.py`, so it is not listed before then.

   While you work, these five files cover the tool lists in about half a minute, not the full run's minutes:
   `uv run pytest -q tests/test_policy.py tests/test_app.py tests/test_mcp_oauth.py tests/test_speed_1214.py
   tests/test_tool_surface.py`.

   Put tests for what the tool returns in the test file for its area (`tests/test_<area>.py`); files
   named after a review (`test_audit_1207_*.py`, `test_*_review_fixes.py`, `test_speed_1214.py`) are older
   and take no new tests.

## Checks

```bash
scripts/check     # everything CI's "Lint and test" check covers (about 5 minutes; the tests alone, about 2)
```

| Step | Command it runs | Notes |
| --- | --- | --- |
| Lint and format | `uv run ruff check .`, `uv run ruff format --check .` | |
| Types | `uv run mypy` | All of `src` and `api`: the server and the `botrbac` CLI |
| Tests, in parallel, with coverage | `uv run pytest -q -n auto -m "not wall_clock" --cov` | Fails below `fail_under` in `pyproject.toml` |
| Timing tests, one at a time | `uv run pytest -q -m wall_clock`, given the files that name the marker | They assert a time bound. If one fails on a busy machine, rerun it alone before you suspect your change |
| Lock file drift | `uv export … -o requirements.txt` then `git diff --exit-code requirements.txt` | |
| Node signer | `npm ci`, `node --check`, `npm test` | Only when npm is installed; CI always runs it |

Day to day, `uv run pytest -q -n auto` runs the whole suite fastest (the timing tests are then skipped
with the command that runs them).

CI runs the parallel tests in shares, each a job with some of the files: `scripts/test-shard 2/3` prints
the second of three. Python 3.14 measures coverage there, where `coverage.py` needs far less time than on
3.12, and "Lint and test" adds up what its shares measured.

The parallel part also measures line and branch coverage of `src/` (`--cov`, with `branch = true`
in `pyproject.toml`) and fails when the two together are below `fail_under` there. The serial `wall_clock` part is not measured, so code that only it reaches (all of
`tests/test_extract.py`) needs a test outside it to count. The Postgres and Redis backends are tested
only when `TEST_DATABASE_URL` and `TEST_REDIS_URL` are set, as CI does, so the local total is a little
lower than CI's; the threshold leaves room for that. `--cov-report=term-missing` lists the lines, and
the branches never taken as `from->to` line numbers.

The README's screenshots and demo animation come from the real dashboard with made-up data. After a
change to a page they show, regenerate them: `uv run python scripts/make_screenshots.py` (the top of the
script says what it needs).

These rules are tests (`tests/test_repo_guards.py`): `requirements.txt` matches `uv.lock`, npm dependencies are pinned exactly, no secret files are tracked, and
`docs/tools.md` matches the role map. A failing test says what to do.

**Adding a dependency.** The package has two lists in `pyproject.toml`, and which one a package goes in
decides who has to install it. `dependencies` is what every install of `botrbac` gets: only what
`src/botrbac_cli` imports. Everything `src/botrbac_server` needs goes in the `server` extra
(`uv add --optional server <package>`). `tests/test_packaging_split.py` fails when an import is on the
wrong side. `uv sync` installs both, through the `site` dependency group, which is also how the hosted
site gets the server's packages; leave that group as it is.

CI also runs, beyond `scripts/check`: the tests on Python 3.13 and 3.14, the built wheel installed and run on
Linux (`scripts/smoke-install`), the dashboard and Tab Guard in Chromium, and the sandbox image in
Docker. On `main` and weekly, `macos.yml` runs the CLI tests and that install on a Mac. To build and try the
wheel here:
`uv build && python3 scripts/release.py wheel dist/*.whl && scripts/smoke-install dist/*.whl`.

`tests/test_store_backends.py` also runs the Postgres and Redis stores against real servers when
`TEST_DATABASE_URL` (e.g. `postgresql://postgres@127.0.0.1:5432/postgres`) and `TEST_REDIS_URL`
(e.g. `redis://127.0.0.1:6379`) are set. Without them those cases are skipped; CI sets both. Use
throwaway servers: each test writes under its own random key prefix, and nothing is cleaned up.

CI also audits the pinned dependencies (`uvx pip-audit==2.10.1 -r requirements.txt --no-deps
--disable-pip`, `npm audit --audit-level=high`).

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

For maintainers. Merging a release pull request tags it `vX.Y.Z` and runs the release workflow, which
publishes `botrbac` to PyPI and creates the GitHub release. 0.3.0 was its first release on PyPI.
[docs/maintainers/releasing.md](docs/maintainers/releasing.md) is the full runbook: what the workflow does, what to do when a
step fails, how to yank a release, and the one-time setup on PyPI and GitHub.

In short: `python3 scripts/release.py bump`, read the changelog section it made, open the pull request, and
merge it when you want it published. The steps and their
checks are in [Cut a release](docs/maintainers/releasing.md#cut-a-release).

A published version cannot be replaced. To withdraw one, yank it on PyPI and release the next version
([how](docs/maintainers/releasing.md#yank-a-release)); never delete or move a release tag.

A pull request that changes `src/` or `api/` needs a line under **Unreleased** in the changelog; CI
fails without one. If nobody will notice the change, put `Changelog: none` in a commit message.

## Security

Do not open a public issue for a vulnerability. See [SECURITY.md](SECURITY.md).

## License

By contributing you agree your contribution is licensed under the [MIT License](LICENSE).
