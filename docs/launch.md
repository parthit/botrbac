# Launch checklist

For the maintainer, before posting Bot RBAC somewhere public (Hacker News, Product Hunt, a CV). It lists
what is ready, what is known to be open, and plain answers to the questions people will ask. Update the
facts here before each launch; do not post an answer this page cannot back.

Getting listed in search engines and MCP directories, with text ready to paste, is in
[listings.md](listings.md).

## Blockers: do these first

1. **Publish `botrbac` to PyPI, or stop pointing at it.** The name is not registered yet
   (`https://pypi.org/pypi/botrbac/json` answers 404), so anyone could take it. Until the owner
   holds the name, nobody should be told to install from it (the docs install from git, and the
   installer uses PyPI only when a site turns it on). The steps are in [releasing.md](releasing.md#one-time-setup): add the trusted
   publisher, then make the first release soon after, because a pending publisher does not
   reserve the name.
2. **Turn on private vulnerability reporting.** It is off
   (`gh api repos/parthit/botrbac/private-vulnerability-reporting` answers `{"enabled":false}`),
   and [SECURITY.md](../SECURITY.md) sends reporters to that form. Only the owner can turn it on:
   **Settings → Code security → Private vulnerability reporting**.
3. **Merge and deploy what the docs already describe.** The CodeQL, Scorecard and Release workflows
   exist in `.github/workflows/` but have not run on `main`. Their badges were left out of the README
   until each has a green run ([releasing.md](releasing.md#after-the-first-release)). `/healthz` and `/readyz` answer only after the next deploy; `/health` and
   `/health/ready` work today.

## Ready

- The core: the Google Drive allowlist, a role for each connected app, approval links, the activity
  log, self-hosting. The [README](../README.md#how-mature-each-part-is) labels everything else beta or
  experimental, and says all of it is pre-1.0.
- `scripts/check` runs what CI's "Lint and test" job runs: lint, format, a strict type check of all of
  `src/` and `api/`, the test suite (over 4,000 tests, no network) with a coverage floor (lines and branches), and the
  Node signer's tests. CI also audits the pinned dependencies.
- The README shows the real dashboard (`scripts/make_screenshots.py` regenerates the pictures from
  made-up data).
- A runbook for incidents ([incident-response.md](incident-response.md)) and one for running a copy
  ([operations.md](operations.md)).
- Limits and known debt are written down ([architecture.md](architecture.md#limits)), and so is the
  threat model ([security.md](security.md#threat-model-in-one-page)).

## Check on the day

- [ ] The three blockers above are done.
- [ ] `main` is green and botrbac.com runs it (`/health/ready` answers 200).
- [ ] Sign in with a fresh Google account, allow one file, connect one assistant, get one refusal and
      approve it. The same on a self-hosted copy from [agent-setup.md](agent-setup.md).
- [ ] The screenshots still match the dashboard. Regenerate them if a page they show has changed.
- [ ] Google OAuth verification status is what [google-verification.md](google-verification.md) says.
- [ ] Issue templates work, and a test report through the vulnerability form arrives.
- [ ] Someone is watching the logs, the inbox for security reports and the store's usage limits for the
      first day.

## Known open

- **No external audit.** Only self-reviews ([audits/](audits/README.md)).
- **One maintainer** runs the hosted site. There is no on-call rota and no uptime promise.
- **`main` is protected, but lightly.** A GitHub ruleset, "Protect main", requires a pull request and a
  passing "Lint and test" check, and blocks force pushes and deletion. It asks for 0 approving reviews,
  does not require review from code owners, does not require the "Dependency audit" or CodeQL checks,
  and lets a repository admin bypass it on a pull request. So nothing but the maintainer's own care
  stands between an agent-written pull request and `main`. To tighten: require the other checks once
  they have run, and require one review ([releasing.md](releasing.md#one-time-setup), step 5).
  A second ruleset, "Protect tags", stops tags being moved or deleted.
- **Tests run against fakes** of Drive, Notion, Microsoft Graph and X, not the live services. The
  Redis and Postgres stores are tested against real servers in CI.
- **The first experimental feature a new person meets is on by default.** The consent page ticks
  "Message your other assistants" (the mailbox) unless the person unticks it.
- **The items each audit left open**, listed at the end of
  [AUDIT-2026-12-07.md](audits/AUDIT-2026-12-07.md#still-open).
- **Known debt** in [architecture.md](architecture.md#known-debt).

## Questions to expect, and the honest answers

**Why should I trust the hosted version with my tokens?**
You do not have to. For Google Drive the token is limited by Google to the files you picked in Google's
file picker (`drive.file`), so the hosted site cannot reach the rest of your Drive even if it is
compromised. It can reach the files you picked, and it holds an encrypted refresh token to do so. It is
a new service run by one person with no external audit. If that is not enough, run your own copy: it is
one Vercel function, and [self-hosting.md](self-hosting.md) takes about 30 minutes.

**What about OneDrive and X?**
They are weaker, and the docs say so. Microsoft has no per-file permission for personal OneDrive
accounts and X's permission covers the whole account, so the server holds a token for all of it and
Bot RBAC's own list is the only check. Notion sits in between: Notion limits the server to the pages
you share on its screen. Use those connections only on a copy you run, or accept that risk knowingly.
OneDrive is labelled beta and X experimental ([onedrive.md](onedrive.md), [twitter.md](twitter.md)).

**How much of this was written by AI?**
Most of it. Nearly every commit is written by a coding agent (Claude Code, and for a while Cursor's
agent) under the maintainer's direction; `git shortlog -sn` shows the agents as the top committers,
and most of the maintainer's own commits are merges of agent pull requests. The maintainer decides
what is built and merges it.

**Then how is it reviewed and tested?**
By checks that do not depend on who wrote the code. The test suite (over 4,000 tests, no network)
covers the tools, the dashboard, the OAuth server and the CLI against fakes, and the store against real
Redis and Postgres in CI. CI also runs lint, a strict type check of all of `src/` and `api/`, a
coverage floor and a dependency audit, and an automated review comments on each pull request.
A pull request cannot merge into `main` without the "Lint and test" check passing, though no human
approval is required. Structural rules are tests too: a tool cannot be registered
without the role check, and `docs/tools.md` must match the role map. None of that replaces a human
security review by someone outside the project, and none has happened yet.

**What does "audit" mean in this repository?**
A self-review. The two dated files in [audits/](audits/README.md) were produced by the maintainer
running several coding agents against the code and reproducing what they found. They found real
problems, mostly in the Terminal CLI, and those were fixed. They are not independent, and they did not
exercise the live services or the hosted deployment. Do not cite them as an audit.

**Why so many features for a project this young?**
A fair criticism. The core is the Drive allowlist with roles. Notion, OneDrive, X, the Terminal CLI,
sharing, the mailbox and the sandbox were added quickly and are labelled beta or experimental. Judge
the project on the core.

**Is the Terminal CLI a security boundary?**
Against an agent, it tries to be, and both self-reviews found ways around it that have since been
fixed. Against the person who owns the computer, no: they can edit the cached policy.
[terminal.md](terminal.md#what-it-can-and-cannot-guarantee) lists what it cannot guarantee.

**What happens to my data if the hosted site goes away?**
Your files stay in your Drive. For Drive, Bot RBAC stores your list, an encrypted token and an activity
log, and keeps no copy of the files. (Files that paired people send each other through it are held,
encrypted, for a time: [sharing.md](sharing.md#sending-a-file-to-a-paired-person).) Disconnect Drive on
the dashboard, which revokes the token, or remove the app's access in your Google account.
