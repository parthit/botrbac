---
name: ship-check
description: Find what review would catch before calling a change finished. Use for every change to src/, api/ or vm/, after the code and its tests are written and before the last commit or a pull request.
---

# Ship check

Passing checks has not been enough in this repository: most finished work still had a fault that review
found. This finds it first.

1. **Hand the diff to a fresh reviewer.** Start one general-purpose subagent. Give it the request word for
   word, the command that shows your whole diff, and the path of `review.md` next to this file. Do not tell
   it what you think of the work or what you already checked.
2. **Prove each finding.** Write a test that fails because of it. If the test fails, fix the code and keep
   the test. If you cannot make it fail, drop the finding.
3. **Look at the fixes the same way.** Read the diff of your fixes against `review.md` yourself: a rushed fix
   is where the next fault comes from.
4. Run the checks again. In your last message, name what you fixed and what you left and why.
