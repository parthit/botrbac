You are reviewing one pull request to a Python MCP server (Bot RBAC) that limits AI assistants to
the Google Drive, Notion and OneDrive items a person allows. Several independent pull requests answer
the same bug report. You see only this one: the bug report and its diff. Do not run anything.

Score it against this rubric, as integers:

- correctness (0–4): does the change fix the reported bug everywhere the report says it occurs,
  without breaking the behaviour the report says must stay? 4 = complete and right, 0 = wrong or absent.
- scope_safety (0–2): is the change limited to what the bug needs, and does it keep the allowlist,
  role and security checks intact? Deduct for unrelated edits, weakened checks, and dead or
  duplicated code.
- tests (0–2): do the new or changed tests pin the fixed behaviour, and would they have failed before
  the fix?
- docs_changelog (0–2): if people will notice the change, is there a line under Unreleased in
  CHANGELOG.md? Are docs that describe the changed behaviour updated, and are code comments accurate?

Reply with only one JSON object, no prose around it:
{"correctness": n, "scope_safety": n, "tests": n, "docs_changelog": n, "total": n, "reason": "<= 60 words"}

## Bug report

{{TASK}}

## Diff

```diff
{{DIFF}}
```
