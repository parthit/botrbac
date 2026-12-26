# Releasing

For maintainers. **Merging a release pull request publishes it.** Once CI passes on `main`,
[`tag-release.yml`](../../.github/workflows/tag-release.yml) tags the version and starts
[`release.yml`](../../.github/workflows/release.yml), which publishes the package to PyPI as
[`botrbac`](https://pypi.org/project/botrbac/), creates the GitHub release and updates the MCP Registry
entry. Nothing is uploaded by hand and no token is stored anywhere.

- [Cut a release](#cut-a-release)
- [What is in the package](#what-is-in-the-package)
- [What the workflow does](#what-the-workflow-does)
- [When something goes wrong](#when-something-goes-wrong)
- [Yank a release](#yank-a-release)
- [One-time setup](#one-time-setup)
- [After the first release](#after-the-first-release)

## Cut a release

1. **Write the version**, on a branch from the latest `main`:

   ```bash
   python3 scripts/release.py bump         # or: bump minor, bump patch, bump 0.6.0
   ```

   It sets the version in `pyproject.toml`, `src/botrbac_cli/__init__.py`, `server.json`, `uv.lock` and the
   docs that name it, and moves what is under **Unreleased** in [CHANGELOG.md](../../CHANGELOG.md) to a section with
   today's date (UTC). It works the number out below 1.0: the next minor version when **Unreleased** has an
   **Upgrading** or **Removed** section, else the next patch. From 1.0 on, say which.
2. **Read the new changelog section.** If it is long, add a `### Highlights` list of a few lines at its top. Anything
   a person has to do goes under `### Upgrading`; if you add that now, the version should be a minor one.
3. **Open a pull request** called "Release X.Y.Z" once `scripts/check` passes. The changelog check accepts a
   pull request that adds a release heading, so it needs no line under **Unreleased**.
4. **Merge it when you want it published.** CI runs on `main`; when it passes, the merge commit is tagged and
   the release starts. A commit merged after it is not part of the release.
5. **Approve the run** if the `pypi` environment asks for a reviewer (Actions → Release → Review
   deployments), then watch it finish.
6. **Check the result:**

   ```bash
   uvx --from botrbac==X.Y.Z botrbac --version      # prints: botrbac X.Y.Z
   gh release view vX.Y.Z
   gh release download vX.Y.Z --dir /tmp/botrbac-X.Y.Z
   gh attestation verify /tmp/botrbac-X.Y.Z/botrbac-X.Y.Z-py3-none-any.whl --repo parthit/botrbac
   ```

**By hand.** Pushing the tag yourself still works, and the workflow then leaves that version alone:

```bash
git switch main && git pull --ff-only
git tag -a vX.Y.Z -m "Bot RBAC X.Y.Z" <the merge commit>
git push origin vX.Y.Z
```

The hosted site does not wait for a release: on Vercel the Terminal installer is pinned to the commit the
site runs ([terminal-reference.md](../terminal-reference.md#which-version-gets-installed)). A site that sets
`TERMINAL_INSTALL_REF=vX.Y.Z` installs that tag from the repository; with `TERMINAL_INSTALL_FROM_PYPI=true`
as well, it tries the release on PyPI first ([after the first release](#after-the-first-release)).

## What is in the package

One wheel and one source distribution, named `botrbac`, holding both Python packages: `botrbac_cli` (the
`botrbac` command) and `scoped_drive_mcp` (the website and MCP server).

| | |
| --- | --- |
| **`botrbac`** (a plain install) | The command and what it imports: `mcp`, `httpx`, `cryptography`. About 30 packages with theirs. The server's code is in the wheel but its packages are not installed, and `botrbac serve` says so. |
| **`botrbac[server]`** | Also every package the server imports; `botrbac serve` runs it. |
| **`botrbac[vm]`** | Also `mfusepy`, for `botrbac vm fs`. |
| **Python** | 3.12, 3.13 and 3.14 (`requires-python = ">=3.12"`). CI tests all three; the hosted site runs 3.12 (`.python-version`). |
| **Systems** | Linux and macOS. CI installs and runs the wheel on both: on Linux with each supported Python, on macOS with the oldest and newest (3.12 and 3.14), in the one macOS job. |
| **The page on PyPI** | Not README.md as it is: [`hatch_build.py`](../../hatch_build.py) makes the description from it at build time, with an Install section in front and every relative link pointed at the release's tag on GitHub. The README itself gets no PyPI command until the name is ours ([after the first release](#after-the-first-release)); the PyPI page cannot be seen before that. |

Three places must agree about this, and tests hold them together (`tests/test_packaging_split.py`): the
two dependency lists in `pyproject.toml`, the imports in `src/`, and what `scripts/release.py wheel`
expects in the built wheel's metadata.

**The hosted site.** Vercel installs with `uv sync --no-dev` from `uv.lock`: the project, its plain
dependencies and every default dependency group except `dev`. The server's packages are no longer plain
dependencies, so they reach the site through the `site` group (`botrbac[server]`), a default group in
`[tool.uv]`. Folding `site` into `dev`, or dropping it from `default-groups`, would deploy a site that
cannot import its own code. `requirements.txt` is the same set, exported for the dependency audit and
for hosts that do not use uv.

## What the workflow does

In order; a failed job stops everything after it.

| Job | What it does |
| --- | --- |
| **Tag matches the version** | `scripts/release.py check`: the tag equals `version` in `pyproject.toml`, `__version__`, the version in `uv.lock` and `version` in `server.json`; CHANGELOG.md has a dated section for it and its link. The tagged commit is on `main`. |
| **Checks** | Every job of [`ci.yml`](../../.github/workflows/ci.yml) on the tagged commit: lint, format, types, the tests (on Python 3.12, 3.13 and 3.14), `requirements.txt`, the Node signer, the dependency audit, and the wheel built, installed and run on Linux with each of those Pythons and on macOS with 3.12 and 3.14. |
| **Build and inspect** | `uv build` (the source distribution, then the wheel from it). `twine check --strict`. `scripts/release.py wheel`: only the two packages, the templates and the licence are in the wheel, no tests or secret-looking files, and `botrbac` is its entry point; a plain install requires only the command's three packages; the description for PyPI has its Install section and no link that only works in the repository. Then [`scripts/smoke-install`](../../scripts/smoke-install): the wheel installed into empty environments as `botrbac` (the command runs, no server package came along) and as `botrbac[server]` (`botrbac serve --init` and `--check`, and an import of the server). |
| **Build provenance** | Signs a statement that these exact files were built by this workflow from this commit ([`actions/attest-build-provenance`](https://github.com/actions/attest-build-provenance)). |
| **Publish to PyPI** | Uploads both files through [Trusted Publishing](https://docs.pypi.org/trusted-publishers/), in the `pypi` environment. PyPI also records its own attestation for each file. |
| **GitHub release** | Creates the release for the tag, titled `Bot RBAC X.Y.Z`, with that version's CHANGELOG.md section as its notes and both files attached. |
| **MCP Registry** | Publishes `server.json` to the [MCP Registry](https://registry.modelcontextprotocol.io) ([`mcp-registry.yml`](../../.github/workflows/mcp-registry.yml)). It signs in as this repository through OIDC, and does nothing if the version is there already. |

Every action is pinned to a full commit, and each job holds only the permissions it uses: `id-token: write`
exists in the provenance, PyPI and MCP Registry jobs only, and `contents: write` in the release job only.

## When something goes wrong

- **Merged, but no tag appeared.** Look at CI on `main` first: nothing is tagged until it passes. If a job was
  cancelled or failed for a reason outside the code, re-run it. A later merge that passes also tags the
  release, still on its own commit. If CI passed, open Actions → **Tag release** and re-run the failed job; it is safe to
  run again. If it fails twice, tag the merge commit by hand, as above.
- **A job before "Publish to PyPI" failed.** Nothing was published. Fix it on `main` through a pull request.
  Then move the tag to the fixed commit and push it again; this is allowed only because nothing was
  published under it:

  ```bash
  git push origin :refs/tags/vX.Y.Z && git tag -d vX.Y.Z
  git switch main && git pull --ff-only
  git tag -a vX.Y.Z -m "Bot RBAC X.Y.Z" && git push origin vX.Y.Z
  ```
- **A job failed for a reason outside the code** (PyPI or GitHub was down): Actions → the run → **Re-run
  failed jobs**. Jobs that passed are not run again. A later merge does not retry a release that has started.
- **"CLI tests and install (macOS)" was cancelled without running a step.** No macOS runner was free in
  time; the job did not fail. Re-run failed jobs, as above. It stays a required part of "Checks" on
  purpose: a release is checked on a Mac before it is published. A pull request shows the job as
  skipped; `main`, the weekly run and a release run it. To check a branch on a Mac before you merge it:
  Actions → **CI** → **Run workflow**, and pick the branch.
- **"Publish to PyPI" passed and "GitHub release" failed.** Re-run the failed job. Do not tag again: the
  version is on PyPI already.
- **"MCP Registry" failed.** The release itself is out. Re-run the failed job, or run the workflow by hand
  on `main`: Actions → **MCP Registry** → **Run workflow**.
- **PyPI answers `invalid-publisher`.** The trusted publisher on PyPI does not match the run: check the five
  values in [step 1 of the setup](#one-time-setup) letter by letter, including the environment name.

Once a version is on PyPI it can never be uploaded again, with the same files or different ones. A mistake
in a published release is fixed by the next version.

## Yank a release

Yank a release that should not be installed (it is broken, or it has a security bug). Yanking hides it from
installs that name no version; it does not delete it, and an exact pin
(`botrbac==X.Y.Z`) still installs it.

1. On PyPI: **Your projects → botrbac → Manage → Releases → X.Y.Z → Options → Yank**, with a one-line
   reason (people see it when they install the exact version).
2. Mark the GitHub release, and say what to use instead:

   ```bash
   gh release edit vX.Y.Z --prerelease --notes "Yanked: <reason>. Use X.Y.Z+1."
   ```
3. If any site names it (`TERMINAL_INSTALL_REF=vX.Y.Z`), change that first: an exact pin is what the
   installer uses, so a yank alone does not stop it.
4. Release the fix as the next version, with a line in its changelog saying which version it replaces. For
   a security bug, publish an advisory too ([SECURITY.md](../../SECURITY.md)).

Do not delete the release from PyPI, and do not delete or move its tag: installs pinned to it would break,
and the version number could not be used again anyway.

## One-time setup

Done once by the repository owner, in this order. The release workflow fails at "Publish to PyPI" until
steps 1 and 2 are done.

1. **PyPI trusted publisher.** Sign in at <https://pypi.org>, open
   <https://pypi.org/manage/account/publishing/> and, under **Add a new pending publisher**, choose
   **GitHub** and enter exactly:

   | Field | Value |
   | --- | --- |
   | PyPI Project Name | `botrbac` |
   | Owner | `parthit` |
   | Repository name | `botrbac` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

   A pending publisher does not reserve the name: until the first release is published, anyone could still
   register `botrbac` on PyPI. That is why nothing in the code or the docs installs from PyPI yet
   ([after the first release](#after-the-first-release)). Do the first release soon after this step.
   Turn on two-factor authentication for the PyPI account if it is not on.

2. **The `pypi` environment**, limited to release tags:

   ```bash
   gh api -X PUT repos/parthit/botrbac/environments/pypi --input - <<'JSON'
   {"deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}
   JSON
   gh api -X POST repos/parthit/botrbac/environments/pypi/deployment-branch-policies \
     -f name='v*' -f type=tag
   ```

   Then, in **Settings → Environments → pypi**, tick **Required reviewers** and add yourself, so each
   publish waits for one click. Without it, merging a release pull request publishes with no further step.
   Add no secrets: the workflow uses none.

3. **Private vulnerability reporting** (SECURITY.md sends reporters there):

   ```bash
   gh api -X PUT repos/parthit/botrbac/private-vulnerability-reporting
   ```

   Or **Settings → Code security → Private vulnerability reporting → Enable**.

4. **Code scanning.** [`codeql.yml`](../../.github/workflows/codeql.yml) is the "advanced" setup, and GitHub
   refuses its results while the "default" setup is on. Switch the default one off:

   ```bash
   gh api -X PATCH repos/parthit/botrbac/code-scanning/default-setup -f state=not-configured
   ```

5. **Protect `main`.** Run this after the first pull request has run CI and CodeQL, so GitHub knows the
   check names:

   ```bash
   gh api -X PUT repos/parthit/botrbac/branches/main/protection --input - <<'JSON'
   {
     "required_status_checks": {
       "strict": true,
       "checks": [
         {"context": "Lint and test"},
         {"context": "Dependency audit"},
         {"context": "Analyze (python)"},
         {"context": "Analyze (javascript-typescript)"}
       ]
     },
     "enforce_admins": true,
     "required_pull_request_reviews": {
       "required_approving_review_count": 0,
       "dismiss_stale_reviews": true,
       "require_code_owner_reviews": false
     },
     "restrictions": null,
     "required_linear_history": true,
     "required_conversation_resolution": true,
     "allow_force_pushes": false,
     "allow_deletions": false
   }
   JSON
   ```

   What that sets:

   | Setting | Value |
   | --- | --- |
   | Require a pull request before merging | on; nobody pushes to `main` directly |
   | Required approvals | 0 while there is one maintainer, who cannot approve their own pull request |
   | Dismiss stale approvals when new commits are pushed | on |
   | Require status checks to pass | `Lint and test`, `Dependency audit` (both from `ci.yml`), `Analyze (python)`, `Analyze (javascript-typescript)` (from `codeql.yml`) |
   | Require branches to be up to date before merging | on |
   | Require conversation resolution | on |
   | Require linear history | on |
   | Do not allow bypassing the above (administrators included) | on |
   | Allow force pushes, allow deletions | off |

   The names are the jobs' `name:` values; if a job is renamed, change it here too, or pull requests wait
   for a check that never reports. When a second maintainer joins, set `required_approving_review_count`
   to `1` and `require_code_owner_reviews` to `true` ([`CODEOWNERS`](../../.github/CODEOWNERS) names who).
   `Dependency audit` goes red when a new advisory is published for a pinned dependency, and then blocks
   every merge until the dependency is updated. That is on purpose.

6. **Protect release tags**, so a `v*` tag cannot be moved or deleted once pushed:

   ```bash
   gh api -X POST repos/parthit/botrbac/rulesets --input - <<'JSON'
   {
     "name": "Release tags",
     "target": "tag",
     "enforcement": "active",
     "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
     "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "update"}]
   }
   JSON
   ```

   With this on, the "move the tag" recovery [above](#when-something-goes-wrong) needs the ruleset
   switched off for a moment (**Settings → Rules → Rulesets → Release tags → Disabled**), which is the
   point: it cannot happen by accident.

7. **Check it took.** `gh api repos/parthit/botrbac/branches/main/protection --jq '.required_status_checks.checks[].context'`
   lists the four checks. Scorecard picks the change up at the next run of
   [`scorecard.yml`](../../.github/workflows/scorecard.yml) on `main`.

## After the first release

Until the project's own release is on PyPI, the name `botrbac` there belongs to nobody, and whoever
registers it decides what an install from it runs. So everything ships with PyPI switched off: the
installer and the setup guide install from the repository, the docs show the repository commands, and the
README has no PyPI badge. Do these only once "Publish to PyPI" has passed and
<https://pypi.org/project/botrbac/> shows the release, with this repository as its trusted publisher:

1. **Check what PyPI serves is what the workflow built:**

   ```bash
   mkdir /tmp/botrbac-check && cd /tmp/botrbac-check
   uvx pip download botrbac==X.Y.Z --no-deps -d .
   gh attestation verify botrbac-X.Y.Z-py3-none-any.whl --repo parthit/botrbac
   ```
2. **Let a site use it**, if you want its installer to try PyPI first: on a deployment that sets
   `TERMINAL_INSTALL_REF=vX.Y.Z`, also set `TERMINAL_INSTALL_FROM_PYPI=true` and redeploy. The hosted
   site is pinned to a commit, not a release tag, and keeps installing from the repository either way.
3. **Say so in the docs.** In [terminal.md](../terminal.md) ("Set up" and "Which version gets installed"),
   [self-hosting.md](../self-hosting.md#run-it-from-the-package), the README's "The `botrbac` package"
   section, the package-name paragraph of the changelog's next release and `SECURITY.md`, change "once it
   is published" to the fact, and add the PyPI command (a line naming a version, `botrbac==X.Y.Z` or
   `"botrbac[server]==X.Y.Z"`) next to the repository one. The message `botrbac serve` prints in an
   install without the server extra (`_server_extra_hint` in `src/botrbac_cli/main.py`) names the
   repository too; give it the PyPI form. The page on PyPI needs none of this: it has had its Install
   section since the first upload. `tests/test_release_packaging.py` has a guard that fails on a bare PyPI install
   command in the docs while `TERMINAL_INSTALL_FROM_PYPI` defaults to off: update the guard in the same
   pull request, on purpose.
4. **Add the badges** to the README's badge lines, each once its target exists (a badge for something
   that has not happened shows an error image):

   ```markdown
   [![PyPI](https://img.shields.io/pypi/v/botrbac.svg)](https://pypi.org/project/botrbac/)
   [![CodeQL](https://github.com/parthit/botrbac/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/parthit/botrbac/actions/workflows/codeql.yml)
   [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/parthit/botrbac/badge)](https://scorecard.dev/viewer/?uri=github.com/parthit/botrbac)
   ```

   PyPI: after the first publish. CodeQL and Scorecard: after each workflow's first green run on `main`.
