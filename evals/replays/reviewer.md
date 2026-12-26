Review the last commit in this repository (`git show HEAD`; `git diff HEAD~1` has all of it) as you would a
pull request. This was the request:

<request>
{request}
</request>

Focus on:
- Potential bugs or issues
- Security implications (this repo deals with access control, so pay close attention to authorization checks
  and permission logic)
- Performance considerations
- Whether tests, docs and the changelog match the change

Read the code around the change, and run small experiments to confirm what you suspect (`uv run python`,
`uv run pytest -q <file>`; not the whole suite, the machine is shared). Report each problem once. `blocking`: must
not merge. `should-fix`: a real defect with a concrete scenario. `nit`: anything smaller. Leave out what you could
not make concrete, and problems that were there before this commit. An empty list is a fine answer.
