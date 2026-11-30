## What changed

<!-- A few sentences. Link the issue if there is one: "Fixes #123". -->

## Why

## How it was tested

<!-- Commands you ran and what you saw. Screenshots for dashboard changes. -->

## Checklist

- [ ] `uv run pytest -q` passes
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] A test covers the behaviour change (or this change has no behaviour to test)
- [ ] If dependencies changed: `requirements.txt` regenerated (`uv export --no-dev --no-hashes --no-emit-project -o requirements.txt`)
- [ ] If `api/blob-sign.mjs` changed: `npm test` passes
- [ ] Docs updated where behaviour, tools or environment variables changed
- [ ] A line added under **Unreleased** in `CHANGELOG.md` for a change people will notice
- [ ] The allowlist check, role checks and security behaviour are unchanged, **or** this pull request is explicitly about them and says how
- [ ] No secrets, tokens, `.env` or Google client JSON in the diff
