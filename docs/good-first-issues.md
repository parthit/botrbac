# Starter tasks

Small, well-scoped pieces of work for a first contribution. Each one was checked against the code
when this page was written. They are not GitHub issues yet: if you want one, open an issue saying
so (or the maintainer can file them under the `good first issue` label), then follow
[CONTRIBUTING.md](../CONTRIBUTING.md). Larger work is under "Known debt" in
[architecture.md](architecture.md#known-debt).

## 1. A test that every relative link in the docs resolves

- **What:** add a test that reads `README.md`, `CONTRIBUTING.md`, `SECURITY.md`, `llms.txt` and
  `docs/**/*.md`, and fails when a relative link names a file that does not exist or a `#heading`
  that the target file does not have.
- **Where:** `tests/test_repo_guards.py`, next to the checks that keep `docs/tools.md` in step with
  the code.
- **Why:** files move (the audit reports moved to `docs/audits/`), and today nothing notices a link
  left behind.
- **Done when:** the test passes on `main`, and fails if you rename a heading that another page
  links to.

## 2. Remove or document two settings

- **What:** `BOT_EMAIL` is a field in `Settings` that no code reads. `AUTH_MODE` accepts one value,
  `oauth_bot`. Neither is in the environment-variable reference.
- **Where:** `src/scoped_drive_mcp/config.py` (`bot_email`, `auth_mode`),
  `src/scoped_drive_mcp/drive_client.py` (`CREDENTIAL_PROVIDERS`), `tests/conftest.py`
  (`make_settings` passes `bot_email`), and the reference table at the end of
  `docs/self-hosting.md`.
- **Why:** a setting that does nothing is a question every self-hoster has to answer by reading
  the code.
- **Done when:** each is either gone (with the tests still passing) or has a line in the reference
  saying what it does.

## 3. Put the atomic operations in the store interface

- **What:** `getdel`, `swap` and `replace_list` exist on every backend but are not part of
  `KeyValueStore`, so callers reach them with `getattr(store, "swap", None)` and carry a fallback.
- **Where:** `src/scoped_drive_mcp/store/protocol.py` (the interface); the `getattr` calls in
  `store/wrappers.py`, `store/__init__.py`, `mcp_oauth.py` and `bridge/pairing.py`; the contract in
  `tests/test_store_backends.py`.
- **Why:** it is listed under Known debt. With the methods in the interface the type checker proves
  every backend has them, and the fallbacks that are never taken can go.
- **Done when:** no `getattr` remains for these three names, `uv run mypy` passes, and the contract
  test covers each on all three backends. Leave `replace` (only on `SignedStore`) for a second
  change.

## 4. Trim a pairing's message index as messages expire

- **What:** each pairing keeps a list of message ids, `bridge:linkmsgs:<link>`. Messages expire
  after 14 days, but their ids stay in the list until the pairing itself is purged.
- **Where:** `src/scoped_drive_mcp/bridge/mail.py` (where the list is pushed to and deleted),
  `bridge/collab.py` (where it is read), and the daily clean-up in `src/scoped_drive_mcp/ops.py`.
- **Why:** it is limit 5 in [architecture.md](architecture.md#limits): a long-lived, chatty pairing
  grows the list without bound.
- **Done when:** ids of expired messages are dropped (in the sweep, or when the list is read), a
  test shows the list shrinking, and that line in the Limits section is updated.

## 5. Run the CLI's tests on macOS

- **What:** CI runs only on `ubuntu-latest`, and the `botrbac` CLI is used mostly on Macs. Add a
  job that runs the CLI's tests on `macos-latest`.
- **Where:** `.github/workflows/ci.yml`; the tests are `tests/test_terminal_*.py`.
- **Why:** both self-reviews list "the CLI on Windows and macOS" as not exercised
  ([audits/](audits/README.md)).
- **Done when:** the job is green, or the tests that fail on macOS are fixed or reported as issues
  with the failure output.

## 6. Check one Notion behaviour against a real workspace

- **What:** find out what Notion's API answers when a database id is fetched as a page: 404
  `object_not_found`, or 400 `validation_error`. The code that allows and reads databases depends
  on the answer, and it has only been run against a fake.
- **Where:** `src/scoped_drive_mcp/notion/` (`service.py` and `client.py`); item U19 in
  [audits/AUDIT-2026-12-03.md](audits/AUDIT-2026-12-03.md), still open in the second review.
- **Why:** if the answer is 400, a database cannot be allowed or read. You need a free Notion
  workspace and an internal integration; no change to the hosted site.
- **Done when:** the answer is written in the issue with the request you made, and either a test in
  `tests/test_notion.py` pins the handling or a fix is proposed.

## 7. A test that the screenshot data still seeds

- **What:** `scripts/make_screenshots.py` builds the app, signs a made-up person in, connects two
  assistants and makes real tool calls. Nothing runs it in CI, so a renamed tool argument breaks it
  silently.
- **Where:** `scripts/make_screenshots.py` (`serve`, `seed`); a new test beside
  `tests/test_make_secrets.py`, which tests another script the same way.
- **Why:** the README's pictures are regenerated by this script, and it should not rot.
- **Done when:** a test starts the app on a free port, runs `seed()` without the browser, and
  asserts two requests are waiting. It must not need Node or Chromium.

## 8. A pass with Safari and a screen reader

- **What:** go through sign-in, Files, an access request and the consent page in Safari and with
  VoiceOver (or NVDA), and write down what does not work.
- **Where:** the pages are in `src/scoped_drive_mcp/templates/`; `tests/test_a11y_markup.py` pins
  the markup rules already found.
- **Why:** the second self-review lists Safari and a screen reader as not exercised.
- **Done when:** each problem is an issue with the page, the steps and what was announced or shown.
  No code is needed, though a fix with a markup test is welcome.
