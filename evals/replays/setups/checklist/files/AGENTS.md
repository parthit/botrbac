# Notes for coding agents

- Run `scripts/check` before you finish (`uv sync` first). It runs everything CI runs; a failing guard
  test says what to fix.
- Keep the allowlist check, role checks and security behaviour intact unless the task is explicitly
  about them.
- A change a person will notice gets a line under **Unreleased** in `CHANGELOG.md`; update the `docs/`
  page that describes the behaviour in the same change.
- Setting Bot RBAC up for someone: follow `docs/agent-setup.md` ("Instructions for the agent"); Terminal
  on a computer: `docs/terminal-agent-setup.md`.

## Before you call a change finished

Passing checks has not been enough here: review keeps finding the same few faults in finished work. Read
your whole diff once against this list, fix what you find, and add a test that fails without the fix.

- **Siblings.** Grep every caller and parallel path of what you changed (admin and other users, dashboard
  and tool, list and read, first call and retry, old stored records). Each one is updated, or left on purpose.
- **Two at once.** Production runs several servers over one store. Never save a record you read earlier
  without checking it is still the one you read; no writes or clean-up deletes while reading.
- **Stops halfway.** For each step that can raise: what is left behind? No slot, lock, quota or marker stays
  taken after a failure.
- **Unknown is not yes.** Check every returned boolean and status. A failure, a timeout or a search that hit
  its cap is reported as that, and an access check refuses.
- **Bounds.** Every new loop, wait, stored key and outside call has a cap or an overall deadline.
- **Taken back.** Whatever was granted stops working everywhere once it is switched off, narrowed or expired.
- **Edges.** Try empty, missing, exactly at the limit, one over, and a harmless look-alike.
- **Who controls this text?** Another assistant's or person's words are marked as theirs, and cannot set
  what someone else sees or decides.
- **True words.** Each sentence you wrote in a description, message, doc or comment matches what the code does.
