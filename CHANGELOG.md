# Changelog

Notable changes to Bot RBAC are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). While the version is below 1.0, a minor
version may include breaking changes; they are called out under **Changed** or **Removed**.

Upgrading? Read the release's **Highlights** and **Upgrading** at the top of its section: **Upgrading**
lists everything you have to do yourself. How to move a copy to a release is in
[docs/operations.md](docs/operations.md#upgrade-and-roll-back).

## [Unreleased]

### Upgrading

For everyone who uses a copy:

- You are signed out once: the session cookie has a new name.
- Files attached to Mailbox messages before the upgrade cannot be opened any more. Send them again.
- Start a new chat, or reconnect Bot RBAC in the assistant, to see the new tool list.
- A pairing that lets two assistants work without asking, or treats one as you, asks you again when the
  assistant that acts may do less than the one that asks. Accept it on the pairing's card in **Mailbox**.

If you run a copy:

- `APP_BASE_URL` must start with `https://` or `http://` and hold no user name, query or fragment.
- A `DATABASE_URL` to another computer with no `sslmode` now uses `sslmode=require`. Set `sslmode` yourself if
  that database has no TLS.
- After a move from Redis to Postgres, remove the Redis variables. Until then each start logs a warning.
- `botrbac serve` reads a `.env` in the current folder only when it is a regular file that is yours and that
  nobody else can change; name any other with `--env-file`. A settings file can no longer set proxy, TLS,
  Python, loader, `PATH`, `FORWARDED_ALLOW_IPS` or `VERCEL*` variables.
- Two limits are new, and on by default: 1,200 `/mcp` calls a minute for all of one person's assistants together
  (`MCP_ACCOUNT_RATE_LIMIT`), and 240 dashboard requests a minute for each account (`DASHBOARD_RATE_LIMIT`).
- `AUTH_MODE` can be deleted from your settings. It is ignored.
- A client that reads `twitter_action_off`: the X action's name is now in `x_action`, and `action` says what to do.

If you use Terminal:

- Update `botrbac` on each computer yourself. An agent is refused when it tries.
- If a role allows `cmd/timeout`, `flock`, `taskset`, `unbuffer`, `systemd-run`, `pkexec`, `doas`, `chroot`,
  `busybox` or `chronic`, also add the programs it should start: `timeout 5 rm x` now needs `cmd/timeout` and
  `cmd/rm`.
- `site`, `site-off`, `site-read` and `tab-guard` are reserved server names, as `cmd` is. An MCP server with one
  of these names is checked as `<name>-upstream/…`, so a role that names its tools has to say that.
- Some commands that passed are now refused, whatever the role: see **Protected files** under **Security**.
- Rebuild the sandbox image if you use `botrbac vm`.

### Security

Most of these come from the self-review in [docs/audits/AUDIT-2026-12-17.md](docs/audits/AUDIT-2026-12-17.md)
and later runs like it.

Server and dashboard:

- **Reset address** on `/admin` deletes what is stored for the address, unless you choose to keep it. Before, the
  next Google account with that address could see the previous person's records.
- Requests no longer offers one-click **Approve** for a folder or a shortcut. It said it allowed only that one item,
  but approving a folder allows everything in it.
- Deleting a file list also ends an approval whose assistant has not yet collected its token. Before, that assistant
  could reach a later list with the same name.
- A trusted agent platform starts with every extra off: Mailbox, Shared with me, X and Gmail. X also starts off
  when you approve any new assistant.
- Files on messages: records, encrypted pieces and download links are signed, and a link is stored as a hash.
  Someone able to write to the store, without `ENCRYPTION_KEY`, could read another person's attachment, replace
  one or make a download link.
- Files on messages: the daily allowance holds when several sends arrive at once, what is kept is capped at 200 MB
  an account and 1 GB a server, an upload is capped at `MAX_BYTES`, and the Mailbox switch must be on as well.
- Mailbox: a second send with the same idempotency key, arriving while the first is still being checked, is told to
  retry instead of storing files that were never counted.
- Checkouts: a refused write no longer names a folder the assistant cannot see.
- An assistant that wants to move its wake-up to a new address needs your approval in **Mailbox**.
- Opening a page can no longer bring back a Notion, OneDrive, X or Gmail connection that was ended at that moment.
- Text from files, mail, pages, messages, status lines and checkout notes is marked as untrusted with a random id in
  its start and end markers, so it cannot fake the end of its block. Names with hidden characters or line breaks
  are cleaned.
- Notion: a formula that reads through a relation or rollup is shown as hidden, because it can hold text from pages
  you did not allow.
- Gmail: `gmail_read_thread` downloads only messages under an allowed label. `gmail_draft_reply` says when the
  Reply-To address is at another domain than the sender (`reply_to_differs`).
- X: `twitter_list_allowed` says that a list's owner decides its members, so someone else's list can bring in new
  accounts later.
- OneDrive: names with invisible formatting characters or look-alike slashes are refused.
- Deleting an account and signing up again does not reset its limits.
- The session cookie has the `__Host-` prefix over HTTPS, so a sibling subdomain cannot set it, and pages send
  `Cross-Origin-Opener-Policy`.
- Reading a person's records without an account fails instead of using the admin's.
- Spreadsheets with a great many formats, deeply nested JSON and text with a broken surrogate are refused instead of
  using up memory or failing with an internal error.
- The copy from Redis to Postgres runs once only, and only into a Postgres with none of the admin's records. Running it
  again brought back an old allowlist and Drive sign-in.
- Upstash Redis commands are not retried, so a retried write cannot report the wrong result.
- `botrbac serve` no longer writes the web server's access log, which held sign-in codes, download links and
  addresses.
- `botrbac serve --init` and `scripts/make_secrets.py --write-env` refuse a settings file that is a symbolic link or
  belongs to another user.
- The server needs Starlette 0.49.1 or later (CVE-2025-54121), `requirements.txt` carries a hash for every package,
  and a `.vercelignore` keeps `.env` and other secret files out of `vercel deploy` uploads.

Terminal:

- **Protected files** covers more: shell startup files, git config and hooks, `~/.ssh/config`, `.mcp.json`, Claude
  Code's skills, agents, commands, hooks and plugins, Codex's skills and Gemini CLI's commands, every folder on `PATH`
  under your home or the project, and `botrbac` itself. Reading them is still allowed.
- **Protected files** reads names as the shell does: brace expansion, `$'…'`, variables, `$(…)`, links, options such as
  `sort -o.git/config`, and bare repositories. Before, `cat ~/.config/botrba{c,}/credentials.json` printed
  `botrbac`'s login tokens under any role.
- **Protected files** refuses a write to a name that is only known when the command runs (`tee $X`, `rm $(find …)`),
  and a copy or an archive that could overwrite a protected file or whose contents it cannot list. A variable set in
  the same command, a loop over fixed words and `$(mktemp)` still pass.
- **Protected files** no longer treats a tool as read-only when its name says it does more, such as
  `list_and_overwrite`.
- A role with `cmd/git` holds git to lists of commands, options, settings and variables known to be harmless. Many
  ways to make git run another program are closed, shortened options (`git rebase --exe=…`) included. `git difftool`,
  `mergetool`, `send-email`, `credential` and `maintenance` are refused. For any role, `git config` cannot write a
  setting that makes git run a program.
- A role with `cmd/` programs refuses more ways to run a program that is not on it: variables that choose one
  (`HOME`, `PATH`, `LD_PRELOAD`), arithmetic the shell would evaluate, a wrapper after `xargs`, `sed`'s `w` and `e`,
  `curl -K`, `tar --to-command`, and `/dev/tcp` or `/dev/udp`. `find -exec rm` needs `cmd/rm`.
- A program that starts another (`timeout`, `flock`, `doas`, `busybox` and the others under **Upgrading**) needs both on
  the role, and forms that hide the second one, such as `flock FILE -c '…'`, are refused.
- Every word of a command is checked. Words after the first 400 were not. A command too long to read is refused, and
  the check refuses a call after 15 seconds instead of letting the agent's hook time out.
- A program that is a link, such as Homebrew's `git`, cannot be replaced through the link.
- When `botrbac` is not on `PATH`, a file in the agent's folder cannot run inside the hook. `botrbac doctor` checks
  that the program the hooks run is this `botrbac`.
- **Protected files** reads a command the same way in every agent's shell. Before, Cursor's shell was not read as one,
  nor was any tool of the agent's own that botrbac does not know by name, so there `rm -rf ~/.cursor` and
  `echo x >> ~/.bashrc` passed under a role that allows the shell. A relative path is also read against the folder the
  call says it runs in, and a Codex patch against the files its headers name.

Sandbox VM:

- A link the agent makes may not go through, or end at, another link, nor point at a path no rule allows. It could
  reach a folder an `fs/deny` rule hides. This also refuses npm workspace `.bin` links and versioned library links in
  the shared folder; run such a step outside the sandbox.
- `.git/commondir` is read-only, and `truncate` on a FIFO, socket or device is refused.
- Network: an IPv4 address written another way (`16843009`, `0x1010101`) and a request with a bare CR, LF or NUL inside
  a line are refused, and a plain-HTTP connection carries one request.
- The container drops every capability it does not use, runs at most 8,192 processes and threads, and has a pinned base
  image and packages.

### Added

- **Vault:** keep an API key, a password or a small file under a name and a description. An assistant sees those, and
  gets the value only by asking for that one item with a reason, which is logged. It is off for every assistant until
  you tick **Vault** or **Save to Vault**, and an item can have an end date, a number of reads and a list of who can
  read it. A coding agent behind `botrbac gateway` can read the items you choose for its computer.
  [docs/vault.md](docs/vault.md)
- **Keys** (off unless the server sets `KEYS_ENABLED=1`): an assistant calls an API with a key it never holds. Bot RBAC
  adds the key, sends the request only to the base URL you gave, and takes the key out of the answer. A new key makes
  read calls only, and any other call waits for your approval, once per endpoint. `KEYS_DAILY_CALLS` and
  `KEYS_TIMEOUT_SECONDS` set the limits. [docs/keys.md](docs/keys.md)
- **Hours:** let one assistant use one Vault item, one part or everything only at set times, under **Connections →
  Hours**. [docs/hours.md](docs/hours.md)
- **Tab Guard:** a Chrome extension that holds an assistant's browser extension, such as Claude in Chrome, to the
  sites its computer's role allows. `botrbac tab-guard install` links it, and `botrbac chrome-policy` prints a Chrome
  policy with the same sites. [docs/tab-guard.md](docs/tab-guard.md) says what gets round it.
- **Remove one item from an allowed folder.** **Remove** on Files, and **Stop sharing**, keep one file or folder out
  while the folder around it stays. Google Drive only.
  [docs/security-details.md](docs/security-details.md#what-an-assistant-can-reach)
- **Settings:** **Delete my account**, **Download (JSON)** of your data, and **Sign out everywhere** with the browsers
  that are signed in.
- `ENCRYPTION_KEY` can be replaced without anyone reconnecting: set `ENCRYPTION_KEY_PREVIOUS` and re-encrypt on
  `/admin`. [docs/incident-response.md](docs/incident-response.md#replace-encryption_key)
- A public `/status` page says whether the site and its storage answer, and shows the notice an admin can post to
  everyone.
- `/.well-known/security.txt` says where to report a security problem: GitHub's private form, and `CONTACT_EMAIL` when
  it is set.
- **Sync who you follow** on Files, X. It also removes accounts an earlier sync added that you have since unfollowed.
  [docs/twitter.md](docs/twitter.md)
- **Unread mail shows on any tool call**, as a count and the sender's name, with no wake-up to set up.
  [docs/mailbox.md](docs/mailbox.md#mailbox) has steps for starting Claude, Cursor, ChatGPT and Grok when mail arrives.
- With push notifications on, the app's icon shows how many things wait in your Inbox.
- Terminal: **Stop repeats** blocks a call that has failed 5 times in a row until the agent changes it. Off until you
  turn it on. [docs/terminal-reference.md](docs/terminal-reference.md#a-call-that-keeps-failing)
- Terminal: a **Coding, strict shell** template. `botrbac doctor`, `botrbac roles` and the role page say which allowed
  programs can run anything.
- Sandbox VM: `fs/mark:<glob>` names files that must not leave through an allowed host, and the audit gets one row for
  each tool call. [docs/sandbox-vm.md](docs/sandbox-vm.md#marked-files)
- A public MCP Server Card at `/mcp/server-card`, named by `/.well-known/ai-catalog.json`, for directories. It lists
  no tools and says nothing about any account.
- Every public guide is also served as Markdown: add `.md` to its address, as in `/docs/roles.md`.
- `scripts/demo.py` runs the real dashboard with made-up data and no Google account, and `scripts/site-check` checks a
  deployed copy from outside. GitHub runs it for botrbac.com every 3 hours and after each deploy.
- Docs for [teams](docs/teams.md), [everyday problems](docs/faq.md), [words used](docs/glossary.md) and
  [what data it holds](docs/security.md#data-and-permissions-at-a-glance). [docs/README.md](docs/README.md) lists every
  page by task.

### Changed

Assistants and tools:

- **Assistants see only the tools for what you have set up.** With only Drive connected, a Read only assistant sees 11
  tools instead of about 50.
- **One set of file tools.** `read_file`, `search_files` and the others take a `service` for OneDrive, shared and
  received files. The old tool names still work. If you told your AI app to always allow one of these tools, that now
  covers its other services too.
- Plans, the shared board, checkouts and wake-ups have a switch of their own for each assistant, **Plans, board and
  checkouts**. Assistants already using them keep them.
- **A file someone sends you is hidden from your assistants** until you choose **Let my assistants open it** or save
  it. You can turn this step off for one person. One person can have at most 20 files (40 MB) waiting for you.
- Every tool error says whether to retry and what to do next (`retryable`, `action`). An argument a tool does not take
  is refused instead of ignored, and Activity shows calls refused for their arguments, without the arguments.
- `list_allowed` tells an assistant its access level, which features are off, and how you turn each one on.
- Large shared, received and OneDrive files can be downloaded in parts, as Drive files could.
- Access requests are kept apart for each assistant, and show its words in quotation marks.
- An assistant can save at most 20 Gmail drafts an hour.
- The `watch_mailbox` prompt asks for the shortest schedule the app allows, down to 15 minutes.
- The MCP server calls itself `bot-rbac` (it was `scoped-drive`) and reports Bot RBAC's version.
- Gmail search over several labels asks Gmail for far fewer messages, so it answers sooner.
- Error messages say "file list" where they still said "role", and name a part that is off the same way everywhere:
  "Sharing is not set up on this server."

Dashboard and site:

- **A simpler dashboard.** Pages say less, options that were folded away are on the page, and one flat menu links every
  page. Mailbox and Vault are pages of their own.
- **One link connects any assistant.** Overview and Connections show it, and the
  [connect guide](https://botrbac.com/docs/connect#clients) says where each app takes it. A new account gets a
  checklist, and approving an assistant before you have allowed a file suggests picking one first.
- The approval page names what is on your Allowed list, says that an assistant's own Google Drive connector goes around
  Bot RBAC, and says when a service opens the whole account.
- A request says what approving opens, a whole folder included, and that it opens to every assistant without a file
  list. It also says when its file is already open through a folder, and how to close it.
- The dashboard, the site and the docs use the same words: assistant, access level, file list and tool role. The
  switches under **Connections**, **Assistants** have the names the consent page and the docs use: Plans, board and
  checkouts; Shared with me; Act on X for you; Keys; Vault; Save to Vault.
- Pairing cards say whether you or an assistant started or joined the pairing, and warn you when an assistant did it
  with another person. An assistant sees only the invite codes it made.
- Activity tells a request with no key from a refused one, and records what the caller called itself, marked unchecked,
  and on Vercel its country. The address is not recorded.
- The home and sign-in pages are shorter, and say what each connection opens to Bot RBAC.
- The privacy policy covers every feature and names what is stored for it. The terms cover ending an account,
  liability and changes.
- The admin page and every page that lists your assistants open faster on a server with many accounts.

Terminal:

- The built-in roles have new names: Read-only is **Look only** and Full access is **No limits**. What they allow is the
  same, and `--role` still takes the old names.
- The Activity tab is **Agent activity**, and **Record commands** is there in one place, under Recording, exports and
  webhook.
- A refusal says why and what to do instead, and a bad entry in a role's Programs or website box is explained in the
  box's own words.
- `export PATH="$HOME/.local/bin:$PATH"` is allowed.
- `botrbac servers add` no longer replaces a server of the same name: it says so and names the command that removes the
  old one. `servers remove` of a name that is not there exits with code 1, and `--url` must be a web address.
- `botrbac sync` says `Offline` only when the website could not be reached, and `Not sent` when it answered but did not
  take the rows. It exits with code 1 when the role could not be fetched.
- `botrbac status` without a saved role says that every tool is blocked and names `botrbac sync`. In `--json`,
  `policy_age_seconds` is then `null` and `fix` names the command. `botrbac roles --json` prints a JSON error when it has
  nothing to list.
- Messages about what went wrong go to stderr, and `botrbac vm --help` lists only the commands a person runs.
- `botrbac hooks install` says when nobody is logged in yet, and `botrbac wrap` says whether it added the gateway.

Running a copy:

- `botrbac serve` explains a port already in use, a bad `ENCRYPTION_KEY`, an `APP_BASE_URL` on another port and Google
  values in the wrong setting. `--check` lists each missing step in order, and warns when a server with a public
  address has `ALLOWED_EMAILS` empty.
- `/admin` shows **Old full-Drive connections** and **Signed records** only when there is something to do there.
- [SECURITY.md](SECURITY.md) says how fast reports are answered.

For contributors:

- CI opens every main dashboard page in Chromium, builds and tries the sandbox image, and runs the macOS job on a pull
  request only when the CLI changes. A release also updates the MCP Registry entry.
- The longest docs pages are split, and pages only the maintainer needs are in `docs/maintainers/`.
  [CONTRIBUTING.md](CONTRIBUTING.md) lists the steps to add a tool.
- CI also checks the sandbox image's packages for known vulnerabilities.

### Fixed

- When Google has ended a Drive connection, the shared tools and the pages say to reconnect. They said to try again
  later, and the log had a traceback for each call.
- A Google Drive call that gets no answer fails within the function's time limit, so the assistant is told to try again
  instead of losing the connection.
- Terminal no longer calls a computer "Protected" before it has reported in. It says "Not checked yet".
- An approval page left open past the end of your session goes to sign-in instead of saying your account is not
  allowed.
- The self-hosting guide's commands for a copy on your computer printed the secrets without saving them.
- The guide to how Bot RBAC works said file names are never logged. Activity shows item names; file contents, search
  text and secrets are what is never recorded.
- The sandbox image can be built again: a file its build needs was left out.
- `botrbac serve --port` refuses a port outside 1 to 65535 in words instead of with a traceback, and `botrbac log` says
  when nothing is recorded.
- On a phone, tabs, filters, long file names and the tool role page fit the screen.
- When the database accepts a connection and never answers, a page or an assistant's call now fails within
  seconds instead of waiting until the host stops it, and `/health/ready` answers 503 within about 5 seconds.
- Terminal: a computer with many unsent Activity rows could never finish sending them when the database was
  slow. An upload of 500 rows now takes about a second or two there.
- **Allow** no longer takes many seconds when other people left requests to connect unfinished.
- When Notion's sign-in service is down, assistants are told to try again later. They were told that you had to
  reconnect Notion.
- Notion tools say when Notion is not connected. They said the page was not allowed.
- A Notion page shows where it holds content nested deeper than Bot RBAC reads. A Notion or OneDrive search says when
  there was more than it read.
- Gmail messages in HTML that never closes its `<head>` are no longer empty.
- When an account reaches its limit of connections, a trusted agent platform in daily use is no longer the first one
  dropped. The one unused for longest goes first.
- `read_drop` no longer offers an offset it does not take. It points to `download_drop` for the rest of a long file.
- Files, OneDrive: an id that Microsoft cannot read is refused in words, instead of saying OneDrive did not answer.
- `list_folder` keeps one order across pages, so a long folder no longer repeats or skips items.
- Activity says that a connection ended because connections last 30 days.
- Ctrl-C under `botrbac run` and `botrbac vm run` goes to the agent. It used to be killed a moment later, in the middle
  of what it was saving.
- `botrbac servers add` and `botrbac wrap` no longer drop your other servers when `config.json` is damaged: they name the
  file and how to fix it, and leave it alone. `wrap` saves your servers before it changes the agent's file.
- A second backup of an agent's settings in the same second no longer replaces the first, which held your own file.
- Two `botrbac` processes saving at once, such as a gateway and `botrbac sync`, no longer lose each other's change.
- When a finished MCP call cannot be recorded, for example on a full disk, the agent gets the call's result instead of an
  error that makes it run the call again.
- `botrbac chrome-policy` and `botrbac doctor` print an install command that keeps the extensions, browser and format you
  asked for. The command they printed made a policy for Claude in Chrome only.
- A settings file that is not valid JSON or UTF-8, a folder that cannot be written, an address that is not a Bot RBAC
  website and Ctrl-C end in one plain line instead of a traceback. Letters such as é in an agent's settings stay as they
  are.
- The install script stops when uv cannot be downloaded, and says so. It went on and failed later with another reason.

### Removed

- `AUTH_MODE`. It had one possible value.
- **Allow everyone you follow** on Files, X. **Sync who you follow** replaces it, and accounts added with the old button
  stay until you remove them.
- Support for Mailbox messages and sent files stored by a version before 0.3.0. They expire within 14 days: upgrade
  through 0.3.0 if any are still waiting.

## [0.3.0] - 2026-12-16

### Highlights

A summary of this release; each item is described in full below. 0.2.0 was prepared but never tagged, so
this is the first release since 0.1.0, and the first one meant for PyPI.

- **A smaller install.** `botrbac` alone is the Terminal command and about 30 packages; the website and
  MCP server are the `server` extra. See **Changed**.
- **`botrbac serve`** runs your own copy of the website and MCP server from an install, with `--init`
  and `--check` to set it up.
- **Python 3.13 and 3.14**, next to 3.12, on Linux and macOS.
- **Security:** two ways a Terminal role that lists only a few shell programs could run any program are
  closed; stored sign-ins are bound to their service; fixes in the sandbox VM's proxy and file rules,
  the mailbox, upload links and the review bot.
- **Gmail** (experimental): read mail under the labels you allow, and save drafts that never send.
- **Agent identity** (experimental): agents connect with their own signed, short-lived grants.
- **Bot Bridge:** files on messages between your own assistants.
- **Terminal:** test a role against past activity before saving it.
- **Dashboard:** clearer names, Requests folded into Inbox, Activity by day, a Files filter.

### Upgrading

- **A copy on Vercel, or run from a checkout:** nothing to do.
- **The server installed as a package (not a checkout):** add the `server` extra,
  `uv tool install --force "botrbac[server] @ git+https://github.com/parthit/botrbac@v0.3.0"`;
  `botrbac serve` says so when it is missing.
- **Terminal:** run the site's install command again; `uv tool upgrade` does not move a pinned install.
- **`BOT_EMAIL`** is ignored now; you can delete it.

### Security

- Terminal: the commit-message heredoc form (`git commit -m "$(cat <<'EOF' … EOF\n)"`) is refused
  when a line of its text starts with the marker without being exactly the marker. Inside `$(…)`,
  bash 5 ends the text at a line such as `EOF)"; curl … | sh` and runs the rest of it, so a role
  allowing only `git` and `cat` could run any program.
- Terminal: a variable (`$name`, `${name}`) is refused in a command that starts a shell builtin
  other than `echo`, `true`, `false`, `pwd` and `cd`. Builtins such as `test -v`, `[ -v`, `let`, `read`,
  `printf -v`, `declare` and `trap` evaluate a value like `a[$(…)]`, which can be built without `$(`
  ever appearing in the command (`p=\$; v=a[${p}\(…\)]; test -v "$v"`), so a role allowing only
  `cmd/test` (the *Coding, limited shell* template) could run any program.
- Connections: each stored sign-in (Drive, Notion, OneDrive, X, Gmail) now names the slot it was saved
  for. They share one encryption key, so someone able to write to the store could copy, say, the Gmail
  token into X's slot and have it sent to X. A record copied to another slot is now refused. Records
  saved before this name no slot and are read as before until they are next written.
- Sandbox VM: inside a TLS session the proxy opens to put a secret in, a request whose request line
  names another host (`GET http://other.example/ …` with `Host:` the bound host) is refused. Servers take
  the host from such a URL, so the key could reach another site behind the same server or CDN. One
  naming the bound host is sent with just its path.
- Sandbox VM: chunked bodies are read strictly (hex sizes only; no `0x`, `_`, signs, spaces or bare line
  breaks) and each size is written out again in one form. Before, a size such as `0x2` went on
  unchanged and a lenient host could find the end of the body elsewhere (request smuggling).
- Sandbox VM: more files that run code on your computer later are read-only to the agent, whatever the
  rules say: Gemini CLI, Cursor and Codex project settings (`.gemini/settings.json`, `.cursor/mcp.json`,
  `.cursor/hooks.json`, `.codex/config.toml`, `.codex/hooks.json`), `.githooks/`, lefthook files,
  `.gitlab-ci.yml`, `.circleci/`, `mise.toml` and `.git/info/attributes`.
- Sandbox VM: moving a symlink, or a folder that holds one, checks its target again from where it lands.
  A link made deep with a `../..` target could be moved up until it pointed outside the shared folder
  (at `~/.bashrc`, say) or at a path an `fs/deny` rule hides.
- Sandbox VM: `net/allow:*` and `net/allow:*.<domain>` match host names only, not IP addresses, so
  `net/deny:<name>` can no longer be passed by connecting to the name's address. To allow an address,
  name it or its network.
- Sandbox VM: IPv4-compatible (`::a.b.c.d`) and IPv4-translated (`::ffff:0:a.b.c.d`) IPv6 addresses and
  the old site-local range `fec0::/10` are refused as non-public.
- CI: the pull request review bot may comment only on the pull request it reviews, with the text given
  inline. Before, an instruction hidden in a diff could have it post any file (`--body-file`) on any issue.
- Mailbox wake-ups: a saved sender key now opens only for the URL and sign-in scheme it was saved with.
  Someone who can change the stored wake-up (write access to Redis or Postgres) can no longer point it
  at another path and have your key sent there. Keys saved earlier are bound to their URL the next time
  they are used.
- Upload links (`start_upload` with `direct=true`) now count against the uploader's own quarter of the
  Blob budget, as sent files do. Before, one account repeating start and cancel could use up the shared
  budget and pause every other person's file sends for days.
- Mailbox: turning off a pairing of your own assistants deletes its shared board, and one account may
  write at most 100 board notes an hour (`rate_limited`). Before, one account could fill the server's
  store by pairing, writing a full board and re-pairing.
- Plans: a hand-off names the plan and its steps only where the sending assistant wrote them; others
  are left to `get_plan`, which marks them untrusted. A hand-off taken as from you ("Treat as me") no
  longer carries the other assistant's words back as yours.
- Mailbox: one person may have at most 2 `check_messages` waits open across all their apps; more get
  `wait_skipped`, so one account with many apps cannot take every wait on a server.
- Access requests: the answer an assistant gets for a file it may not open reads the same whether or
  not Bot RBAC's Google sign-in can open that file. Before, one sentence was left out when the file's
  name could be read, so an assistant could tell a real file id (one removed from Allowed, say) from a
  made-up one.
- Sharing: an app whose **Shared with me** switch is off, or one connected through a named role, is no
  longer told which paired person shares a file it asked for.
- Checkouts: a named role whose owner has not let it message the other assistants gets `checked_out`
  without the hold's note or the holding assistant's name, so a checkout note is no way to pass it text.
  roles.md no longer says a named role can check files out; it never could.
- Inbox: no one-click Approve for a request that is a folder or a shortcut, since approving a folder
  allows everything in it, now and later; those open on the Requests page. The Inbox shows each item's
  type. Before, the one-click confirmation said "This allows only this one item" for a folder too.
  Requests filed before this keep the one click without that claim.
- Dashboard: the short message after a row action ("Allowed …") no longer keeps characters that can
  reorder a file name, as everywhere else on the dashboard.
- Mailbox: at most 8 `check_messages` waits sleep at once per server process; others return
  `wait_skipped` at once. Waits hold a shared worker thread, so a few accounts with many apps could
  stall every other user's tool calls and dashboard pages.

### Added

- `botrbac serve` runs your own copy of the website and MCP server on your computer, with no checkout:
  install the package with its `server` extra, `botrbac serve --init` writes a private settings file with
  `SESSION_SECRET` and `ENCRYPTION_KEY` in it (values already there are kept, no secret is printed;
  `--cron` and `--push` add `CRON_SECRET` and a VAPID pair), `botrbac serve --check` names what is still
  missing, and `botrbac serve` starts it on `127.0.0.1:8000` (`--host`, `--port`, `--env-file`). It says
  so when other computers can reach it, and does not start on a setting it cannot use. When it reads a
  `.env` nobody named, it prints that file's full path.
  `python -m scoped_drive_mcp` is the same command
  ([self-hosting.md](docs/self-hosting.md#run-it-from-the-package)).
- Python 3.13 and 3.14 are supported next to 3.12. CI runs the tests on all three and installs and runs
  the built package on Linux and macOS with each.
- `botrbac roles --json`, `botrbac log --json` (one object a line) and `botrbac servers list --json`,
  next to `status --json` and `doctor --json`.
- The package's page on PyPI gets its own text, built from the README: an Install section first, and
  every link and picture pointed at that release on GitHub so none of them is dead there. Both Python
  packages carry a `py.typed` marker.
- Every pull request now builds the package, runs the release workflow's checks on it and installs it
  both ways (`botrbac` and `botrbac[server]`), so a release does not find a packaging problem first.

- Bot Bridge: files on messages. `send_message` and `reply` take `attachments` (up to 5 files, 10 MB each,
  20 MB a message: text, Markdown, CSV, JSON, YAML, patches, PDF, PNG, JPEG, GIF, WebP, HTML, SVG), inline
  or by the `upload_id` of `start_upload(for_message=true)`. `list_attachments(thread_id | msg_id)` and
  `get_attachment(attachment_id)` read them, with a 5-minute download link when `APP_BASE_URL` is set (it
  checks the reader's rights again each time it is opened).
  Two new permissions decide who may: `attachments:send` and `attachments:read`, off for every app and
  every named role until you tick **Send attachments** or **Open attachments** (Connections). A named role
  also chooses which kinds of file and how large a file it may open. Every file sent, opened or refused is
  on Activity and in the audit log with its size and SHA-256. Files are untrusted data: their bytes must
  match their type, names are cleaned, and nothing is shown or run. A body over 16 KB is still refused, and
  an assistant that may attach is now told it can send it again with `overflow="attach"`, which keeps the
  start in the message and attaches the rest as `message-overflow.md`. Messages without attachments are
  unchanged. See [tools.md](docs/tools.md#files-on-messages-attachments).
- X: **Allow everyone you follow** and **Allow your followers** on Files → From X add every one of those
  accounts to the X allowlist at once (by id, up to 1,000 per press), instead of one handle at a time.
  It is a copy of X's list at that moment, not a live link. **Remove all accounts** clears the allowed
  accounts again, keeping lists. Connect X now also asks for `follows.read`; connections made before
  need **Connect X** again to use the new buttons. Everything else keeps working without it.
- **Agent identity** (experimental): agents that run on their own, like Claude Managed Agents, can
  connect with a Workload Authorization Grant instead of a shared API token or a 30-day sign-in. Trust
  the platform's issuer once under Connections → Assistants, choose what its agents can do, and set
  the aud_tenant shown on the card. Each agent then trades a short-lived signed grant for a five-minute
  token, with no refresh token, and Activity names the agent on each call. `WAG_ISSUER_HOSTS`
  (default `identity.anthropic.com`) limits which issuers can be trusted; empty turns it off. See
  [docs/agent-identity.md](docs/agent-identity.md).
- **Gmail drafts** (experimental, off until you allow them): assistants can save a new email, or a
  reply to mail under your allowed labels (in its conversation), as a draft in your Gmail. Nothing is
  sent: you check each draft and send it yourself. Turn it on with **Let assistants write drafts** on
  Files → From Gmail; Google asks again, adding “Manage drafts and send emails”, because it has no
  drafts-only permission. Bot RBAC never sends. Each app also needs its own **Gmail drafts** switch,
  which starts off, and **Read and edit**. Operators: add the `gmail.compose` scope to the Gmail
  project's Data access list. See [docs/gmail.md](docs/gmail.md#drafts).
- **Gmail** (experimental, off unless configured): assistants can read and search the mail you put
  under Gmail labels you allow on Files → From Gmail, and nothing else. Read-only: nothing sends,
  drafts, labels or deletes mail. Spam and trash stay closed. Each app needs its own **Gmail** switch,
  which starts off. Offered to everyone who signs in once configured, through a Google OAuth
  client of its own (`GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET`). See
  [docs/gmail.md](docs/gmail.md).
- Gmail: you can allow your whole **Inbox** on Files → From Gmail, not only labels you made. This
  lets assistants read every email you receive, including mail from strangers; the page warns about
  it. Mail archived out of the Inbox stops being readable unless another allowed label covers it,
  and spam and trash stay closed. Gmail's other system labels (Sent, Starred, the categories and the
  rest) still can't be allowed.
- Two public guides for the searches people type: [Access control for AI
  assistants](https://botrbac.com/docs/access-control-for-ai-assistants) and [Limit ChatGPT or Claude
  to some Drive files](https://botrbac.com/docs/limit-google-drive-access). Both are in the guides
  menu, the sitemap and `llms.txt`.
- Five more public guides: [Compare options](https://botrbac.com/docs/compare) (built-in connectors,
  Google's Drive MCP server, a second account, hosted gateways and Bot RBAC),
  [Limit Notion access](https://botrbac.com/docs/notion-ai-assistant-access),
  [Limit OneDrive access](https://botrbac.com/docs/onedrive-ai-assistant-access),
  [Claude Code permissions](https://botrbac.com/docs/claude-code-permissions) and
  [Prompt injection and MCP](https://botrbac.com/docs/prompt-injection-mcp).
- Tests that fail when the code stops matching what the guides promise: no tool shares, moves or
  permanently deletes, only Full can trash, and revoking takes about two seconds. `scripts/release.py
  check` also checks the version in `server.json`.
- The site's structured data gives the other ways the name is written (`botrbac`, "Bot RBAC MCP
  server") and keywords for the software entry.
- `server.json`, the entry for the official MCP Registry, and `glama.json` for Glama. How to publish
  them and get listed elsewhere is in [docs/maintainers/listings.md](docs/maintainers/listings.md).
- For contributors: a test fails when a relative link in the README or `docs/` names a file or heading
  that does not exist; `swap`, `getdel` and `replace_list` are part of the `KeyValueStore` interface, so
  the type checker proves every backend has them; CI runs the CLI's tests on macOS as well.
- Sandbox VM: a secret can be limited to paths and methods. `vm run --secret NAME=host/path` puts the
  key in only for requests at or below that path, and `--secret-methods NAME=GET,HEAD` only for those
  methods; any other request to that host is refused. See
  [Secrets the agent never holds](docs/sandbox-vm.md#secrets-the-agent-never-holds).
- Notion: with `NOTION_ALLOW_CREATE=1`, `notion_create_page` can now add a row to an allowed database.
  Give the database as `parent_page_id` and, optionally, `properties` (property name to a simple value:
  text, number, checkbox, select, multi-select, status, date, URL, email, phone). Unknown properties,
  other property types and select options the database does not already have are refused, never
  dropped. `notion_parent_unsupported` is no longer returned. It has been tested against a stand-in for
  Notion, not yet against a real workspace. See
  [docs/notion.md](docs/notion.md#adding-a-row-to-a-database).
- Terminal: **Test against past activity** on the tool role page, next to **Save**. It replays the calls
  kept in Activity from the last 7, 30 or 90 days against the role as it is on the page, saved or not,
  and says how many allowed calls would be blocked, how many blocked calls would be allowed, and which
  it can't tell from what was recorded. Nothing is saved
  ([terminal.md](docs/terminal.md#test-a-role-before-saving-it)).

### Changed

- **Installing `botrbac` no longer installs the server's packages.** The package now requires only what
  the `botrbac` command uses (`mcp`, `httpx`, `cryptography`): about 30 packages and 40 MB where it was 70
  and 180 MB, with no Google client, Postgres driver or document readers on a computer that only runs
  Terminal. The website and MCP server need the new `server` extra: `botrbac[server]`. Nothing changes for
  a checkout (`uv sync` installs both, as before) or a deployment on Vercel, and the site's installer
  needs no change. If you installed the package from the repository to run the server from it (not from a
  checkout), add the extra: `uv tool install --force "botrbac[server] @ git+https://github.com/parthit/botrbac@<version>"`.
  `botrbac serve` says the same when the extra is missing. Nothing has been published yet, and nothing
  installs from PyPI until it has.
- The package no longer says it runs on any operating system: it names Linux and macOS, the two it is
  tested on (on Windows, use WSL). `requires-python` is `>=3.12` (it was `>=3.12,<3.13`).
- Running the server locally from a checkout is `uv run botrbac serve` (the README and
  [self-hosting.md](docs/self-hosting.md#run-it-on-your-computer)); `uvicorn api.index:app` still works.
  `scripts/make_secrets.py` is unchanged for people who use it.

- Files: a Google Drive folder that shows nothing now says why. Picking a folder in Google's window
  opens the folder but not the files already inside it, and the page used to call such a folder
  empty. It now explains this and offers **Pick files in this folder**, which opens Google's window
  inside that folder. A folder that lists some files carries the same button, the Shared with me page
  explains an empty Drive folder, and `list_folder` and `list_shared_folder` add a `note` when a
  folder has nothing they can list.
- The guides under `/docs`, `/faq` and `/about` are now kept by the CDN as intended. They were sent with
  `Vary: Cookie`, which the CDN refuses to keep, so every visit still started the function.
- The guide at [botrbac.com/docs/access-control-for-ai-assistants](https://botrbac.com/docs/access-control-for-ai-assistants)
  is now titled **RBAC for AI assistants**, the words people search for, at the same address. It
  gains a section on what roles for an assistant look like, and the home page links to the guide.
- **Dashboard pages load faster.** A page now asks the store for each record once (it used to ask for
  the allowlist, the connected apps and your pairings two or three times), checks your session in one
  round trip instead of two, and Overview, Connections, Activity and Inbox start their reads together
  instead of one after another. With a store that takes 20 ms a call, Overview went from about 290 ms of
  waiting to about 125 ms, Connections from 310 to 105 and Activity from 295 to 85. This applies to
  pages you open only: assistants' calls and form posts read the store every time, as before
  ([architecture.md](docs/architecture.md#consistency-and-caching)).
- **Guides and legal pages are served from the CDN.** `/docs` and its guides, `/faq`, `/about`,
  `/privacy`, `/terms`, `robots.txt` and `llms.txt` may be kept by the CDN for five minutes when the
  visitor is not signed in, so they no longer wait for the function to start. While the CDN holds a
  guide, a signed-in person sees it with the public header instead of the dashboard menu.
- **Tool calls no longer wait for each other.** The Activity row of every tool call (and of every
  refused token) was written on the server's event loop, so while one call's row was on its way to the
  store nothing else on that instance moved. Forty calls arriving together took forty store round trips
  one after another; they now overlap (about 1,030 ms down to 230 ms with a 20 ms store). The row is
  still written before the tool answers, and still written when the client has gone away.
- **A shorter tool list.** `tools/list` no longer sends the `title` annotations on every argument or
  an output schema that only says "an object": about 15% less for an assistant to read each time it
  connects. Names, descriptions and arguments are unchanged ([tools.md](docs/tools.md)).
- **Faster cold start, smaller deployment.** The connection pools for Notion, OneDrive, X and Gmail are
  built on the first call to each, not at start (about 0.15 s less on a cold start), and `vercel.json`
  leaves Google's description files for APIs other than Drive out of the function. On Postgres the
  server keeps up to 8 idle connections instead of 4, enough for one page's reads side by side.
- Activity: rows are grouped under day headings (Today, Yesterday, then the date) in your own time
  zone, and a row under an earlier day shows only its time.
- Files: an **All / Assistants can open / Can’t open** filter above the list (an item allowed through
  its folder counts as one they can open). On a wide screen each item is one line, with its type, status and buttons beside
  its name.
- Connections › Services lists the services this server doesn't offer (Notion, OneDrive, X, Gmail) in a
  **Not on this server** card, instead of a vague "More services" box.
- Sharing › Pairings starts with **Share your first file**, three steps that tick themselves off, until
  you have a pairing and have shared something.
- Assistant cards on Connections have shorter notes (what it can open, the wake-up, Rename), and the
  agent-identity setup is folded into **Advanced: agents that run without you** at the end of the tab.
- **Connections → Services:** once Google refuses to renew a Google Drive connection, its card says
  **Reconnect needed** with a **Reconnect Google Drive** button, instead of **Connected**. It used to
  stay **Connected** while Files said **Reconnect Google Drive** and assistants could open nothing.
  Connecting again, or Google renewing the same connection after all, clears it.
- **Files:** the action bar's **Remove from Bot RBAC** is now **Forget**, so it is no longer confused with
  **Remove** (taking an item off your assistants' Allowed list). What it does is unchanged. On phones
  a row under an allowed folder says "Allowed via folder" once instead of twice.
- **Activity:** the **Needs attention** filter is called **Blocked**, which is what it counts. A blocked
  file that an assistant is still asking for links to that request (**Approve or deny its request**)
  instead of to Files.
- **The consent page leaves “Message your other assistants” unticked.** Every extra starts unticked
  unless it only reads what someone already shares with you, so a new connection gets the least access
  by default. Turn it on there, or later on the assistant's card in Connections. Apps already connected
  keep their setting.
- The home page's **Sign in with Google** uses Google's dark button so it stands out from **See how it
  works**. Settings says what the **People** link is.
- **Dashboard design pass**, so a first-time person can find their way:
  - **Requests** is no longer its own menu item. It is the **Requests** filter next to Unread and All
    in **Inbox**, and the Overview banner's **Review** opens Inbox. The Inbox explains its number only
    when Unread and the menu's number differ, and its empty panel says what Approve and Deny do.
  - One name per idea: an assistant's Read only / Read and edit / Full is its **access level** (on the
    landing page, the consent screen and each assistant card); a set of files with its own address is
    a **file list** (Connections › File lists, once called file roles); a list of tools for a computer
    is a **tool role** (Terminal › Tool roles). Whatever you connect is an **assistant** in the
    dashboard and on the consent page (not an app or an agent); Terminal says **coding agents** for
    the tools such as Claude Code that run on your computer. Breadcrumbs use › everywhere.
  - **Connections** shows Services, Assistants and File lists as tabs (links to `/connections#…` still
    land on the right one, at the top of the page, with the tabs in view). Each assistant card saves
    its access level and extras as you change them; Rename and Disconnect sit together below.
    How to set up a file list folds away once you have one.
  - Buttons mean the same everywhere: the one decision on a page is solid, Allow, Share and Approve in
    a list are tinted, and Remove, Deny and Disconnect are a neutral outline that turns red only on
    hover. **Review** in the Requests table is now **More choices**, a button, as in Inbox.
  - **Approve** is solid wherever it appears (it still asks to confirm in a list), beside a neutral
    **Deny**. Activity's filters are labelled chips (**Show**, **Assistant**), the chosen one filled.
    Table headers and labels are sentence case, page titles are a little smaller, and every tick box
    and radio button is 22px. An assistant's id suffix (…ab12c) shows only when two share a name.
  - Inbox's Unread / All / Requests are the same underline tabs as every other page. A request's
    reason is marked as the assistant's own, unchecked words in the Requests list and on its page too,
    and **Ask for access** now reads **Ask for a file**. Approve, Deny and More choices fit on one line.
  - An assistant card saves as you change it: pick an access level or tick a box and a note says
    “Saved”, naming the app and its new level; a refused change puts the card back. Without
    JavaScript the card keeps its **Save changes** button. **Copy MCP URL** is **Copy address**. Pairing starts from **Invite a person to share
    with**, and the Sharing intro shows once, on Pairings. Built-in tool roles have one-line summaries,
    and the People page folds what an account reset does.
  - Small print is 14px in a darker grey, card text keeps a readable line length, tick boxes are 24px,
    “Waiting for you” chips have darker text, and every fold uses the same › marker.
  - Pairing on Sharing is one sentence (“How pairing works” folds the steps); a request's page quotes
    the assistant like the Inbox does; the Requests column is **Asked to** (“Get a file” for a request
    for something new); Connections drops its page intro; Settings swaps its repeated links for **Stop
    using Bot RBAC**.
  - **The landing page is about 40% shorter.** It keeps the pitch, who it is for, the dashboard
    preview, the access levels and the sign-in box; the setup cards (now three short steps in the
    sign-in box), the call diagram, the boundary list and the FAQ teaser are gone (the questions are on
    **FAQ**, which keeps their structured data). The preview now looks like the real Files › Allowed
    tab and an Inbox request, with Remove, Approve, Deny and More choices.
  - A request looks the same in all three places it shows (the Inbox panel, a row on Requests, and
    its own page): the same status pill, the same facts in the same order (Assistant, Item, Asked to,
    Asked), the assistant's own words in the same labelled box, and the same **Approve**, **Deny** and
    **More choices**, each asking the same question before it acts.
  - **Help** and **Settings** sit in view at the right of the header (round icon buttons, written
    out in the phone menu), and **Terminal** moves next to Connections. The account menu keeps Manage
    people and Sign out. Menu items, Overview's cards and empty pages have simple line icons.
  - On phones the **Menu** button shows the Inbox
    count. Files says how to share with a person before anyone is paired. Overview's connect steps are
    a numbered list, and Terminal's **Full guide** opens the guide on this site.
  - **Phones:** every button, chip, fold, tick-box row and guide contents link is at least 44px tall
    on a touch screen (Requests rows, Files rows and Activity's chips were 38–40px). Radio buttons are
    24px, Inbox and Activity counts and times are 14px, and the consent page's extras are shorter.
    Checked at 360 and 390 px wide: nothing scrolls sideways.
  - Files on a phone keeps Allow and Remove at the end of each row. Terminal says who it is for, and
    its security note moves into **How it works**. Settings folds server details for admins.
  - Requests keeps the **Inbox** title, drops the status column under “Waiting for you”, and is a
    compact card per request on phones; Unread / All / Requests sits on its own line under the title.
  - **Files**: an item allowed through its folder no longer repeats “Allowed via folder” beside its
    badge; the search box says “Search your files by name”; the always-shown picker help is a quiet
    line, and the iPhone steps fold away.
  - **Sharing** explains pairing once, in the **Invite a person to share with** card; **Enter a code** is now
    **Have a code?**, with an example in the box. **Terminal** puts **Connect your first computer**
    before **How it works**, which is folded; “paste into your agent” comes first, and the manual steps
    and options fold into one **Other ways and options**. Commands wrap only at spaces. Every Terminal
    tab keeps the **Terminal** title, and the tool-role explainer folds away.
  - Shorter explanations on Overview (the “never sign in as you” note shows only during setup, the
    app list folds once an assistant is connected, and Sharing with nobody paired says **Invite
    someone**), Activity › Mailbox and Sharing. The admin menu item is **Manage people**.
  - **Settings** shows your account (who you are signed in as, where things are, Sign out).
  - **Page not found** says why it may have happened and links to Inbox, Files and Connections (Guides
    and FAQ when signed out).
  - Sign-in lists what signing in shares as short points; the home hero drops its duplicate Privacy and
    Terms links (they stay in the footer) and **See how it works** is a link.
  - Guides with four or more sections start with an **On this page** list, without a repeated eyebrow
    above the title. Labels and small print are at least 13px, tick boxes are larger, and long names
    in code no longer break mid-word.

- The home page title and description say "AI assistants", not only "AI agents": "Bot RBAC:
  Role-based access control for AI assistants".
- The question list at the top of the FAQ has larger tap targets on phones (at least 24px tall).
- For contributors: each optional feature is a package of its own. The sandbox VM modules moved to
  `src/botrbac_cli/sandbox/`, and Notion, OneDrive and X to `src/scoped_drive_mcp/notion/`,
  `onedrive/` and `twitter/` (`service.py` and `client.py` in each). Gmail follows the same layout in
  `gmail/`. Import paths changed and
  nothing else did; each package's `__init__.py` gives its tier and docs page.

### Fixed

- Mailbox: a pairing's list of message ids no longer grows for as long as the pairing lives. Ids of
  expired messages are dropped from its old end as new mail is sent.
- Mailbox: on a deployment without `ENCRYPTION_KEY`, renaming an assistant or turning a pairing off at
  the same moment as another change to that pairing no longer overwrites the other change.

### Removed

- The `BOT_EMAIL` setting, which nothing read. A deployment that still sets it starts as before; the
  variable is ignored. `AUTH_MODE` is now in the
  [environment-variable reference](docs/settings.md#reference-all-environment-variables).

## [0.2.0] - 2026-12-08

### Highlights

A summary of this release; each item is described in full below.

- **The package is named `botrbac`** (it was `scoped-drive-mcp`), with a release workflow ready to publish it;
  see **Changed** to move an install.
- **Security:** an agent can no longer uninstall botrbac, read its login or signing key, or replace the
  pinned role-signing key; fixes to OAuth registration, Notion, sent files, uploads and wake-ups.
- **Inbox** and **push notifications**: one page for everything that waits for you.
- **Mailbox:** your own assistants work together (requests, plans, presence, a shared board), in threads.
- **X:** you choose what assistants may do there; long posts are read in parts and links show where they lead.
- **Terminal:** agent swarms on Activity, a hook about three times faster, and a sandbox prototype (`botrbac vm run`).
- **Public site:** guides, FAQ and About readable without signing in, with `/sitemap.xml` and `/llms.txt`.
- **Tools:** downloads in parts (`byte_offset`), and many fixes to paging, truncation notes and error codes.

### Upgrading

- **Terminal installed before 0.2.0** (listed as `scoped-drive-mcp`): run the site's install command
  again. Do not run `uv tool uninstall scoped-drive-mcp` on its own; see **Changed**.

### Security

- Request ids are always made by the server. Off Vercel, a caller's W3C `traceparent` used to become
  the `request_id`, so a caller could choose the id written on audit lines or reuse another request's.
  The caller's value is still carried, as `trace_id` only ([operations.md](docs/operations.md)).
- Terminal installer: moving an install off the old package name never leaves the `botrbac` command
  missing. uv deletes the command when the old package is uninstalled, and an agent whose hook command
  is missing lets every call through; the installer now keeps the command in place across that step, with
  or without a network.
- `/oauth/register` and `/oauth/token` refuse, without counting it against the rate limit, a request a
  browser marks `Sec-Fetch-Site: cross-site` and that has a `null` or no `Origin`. A sandboxed frame on any site (`Origin: null`) could use up
  a visitor's allowance and lock out their own apps.
- Notion: a token refresh that finishes after Disconnect or an admin reset is no longer saved, and the
  new tokens it got are revoked at Notion. Before, the connection came back after Disconnect.
- Notion: an @-mention of a page or database the allowlist does not cover reads as `[page mention]`
  instead of showing that page's title.
- Sent files: each sender may use at most a quarter of the Blob budget, so one person's abandoned direct
  sends (counted when their upload links are issued) can no longer pause everyone's sends.
- Notifications: a paired person's items may use only 8 of the 12 pushes an hour (and 24 of the 36
  tries), so "An assistant is asking for access" is no longer skipped after a paired person used them up.
- Assistant uploads: the limit of 3 open uploads is checked in the same step that records a new one, so
  starts that arrive together can no longer pass it.
- Drive: the scope checker's caches are bounded (64 people, each at most `max_folders` plus lookups
  folders), so memory no longer grows on a long-running instance.

- Terminal: `botrbac login` no longer replaces the pinned role-signing key. A server that sends a
  different key is refused and nothing is saved; `botrbac login --new-key` accepts it after a person
  confirms at a terminal (it refuses to run through an agent). Before this, an agent able to start a
  local server could log the computer in to it and sign itself any role. The hook also refuses
  `botrbac login` and `botrbac logout` from an agent, and `BOTRBAC_SERVER` now steers only `login`:
  `sync`, `status` and the rest always use the server the computer logged in to.
- Terminal: `cmd/` roles block every expansion that can evaluate a variable as code (`${x@P}`,
  `${x:y}`, `${a[i]}`, `${!x}`, `$[…]`, `$x[…]`, zsh `${(e)x}`) and words that hold `$(` once
  unescaped. `x=\$\(rm …\); echo ${x@P}` previously passed a role that allowed only `echo`.
- Terminal: the signing key (`terminal_key.json`) is protected like the login, and searches or copies
  that sweep a folder holding them (the Grep tool, `grep -r`, `rg`, `git grep`, `find`, `cp -r`, `tar`,
  `zip`, … over `~` or `~/.config`) are refused. The Read-only role could read the tokens with Grep.
- Terminal: protected paths are resolved against the agent's working folder from the hook's payload,
  and a `.claude/settings.json` (or another agent's hook file) is recognised under any folder.
- Apps: a missing switches record no longer turns an app's parts back on. Every approval writes the
  switches down and marks the signed grant; a marked grant with no record has every part off. Older
  grants are marked when their owner changes a switch or the admin signs existing records. The same for
  X: a connection made since this version records that its choices were written down, so deleting them
  turns reading and search off instead of on.
- Wake-ups: a saved sender key is reused only for the same host **and path**, whatever the scheme
  (before, only Claude routines pinned the path), and `set_webhook` no longer returns the URL or the
  key's last four characters to the assistant.
- Terminal: a read tool handed a folder can no longer read botrbac's login and signing key. Gemini
  CLI's `read_many_files` (and any other tool that gives file contents back) is refused a folder that
  holds them (`~`, `~/.config`, botrbac's own folder) and a glob that starts from one. Under the
  Read-only role, `read_many_files {"paths": ["~/.config/botrbac"]}` returned both files. Tools that
  give only names back (Glob, LS, `list_directory`) are unchanged.
- Terminal: an agent can no longer take botrbac itself out. `pip uninstall`, `uv pip uninstall`,
  `uv tool uninstall`, `pipx uninstall` (and `conda`/`mamba remove`) of `botrbac` or
  `scoped-drive-mcp`, `pipx uninstall-all` and `uv tool uninstall --all`, and `rm`/`mv` of the
  `botrbac` program, its code or a folder they are in, are refused for every role. With the program gone the hook cannot run, and most agents then let every call through.
- Terminal: `botrbac check` blocks (exit code 2) on every error. A botrbac folder it could not use
  made it exit 1 with a traceback, which Claude Code reads as "allow".
- Pairing: an assistant connected through a named role is no longer handed its person's open dashboard
  invite code by `request_link`; it gets a new invite that only that person's own assistants can join.
- Dashboard: characters that reorder the text around them (the bidi overrides and isolates) are taken
  out of every name the dashboard shows. A file named `invoice` + U+202E + `gpj.exe` read as
  "invoiceexe.jpg" on the Inbox and Requests pages, where its owner approves it.
- Requests: text an assistant wrote about a file is no longer shown as the file's name. The Requests
  list and the page of a refused file say "a file it describes as …" when only the assistant named it, as the Inbox
  already did.
- Metric lines and counters hold no paths, arguments, file names, addresses or tokens. An inbound
  `traceparent` or `x-vercel-id` is used only when exactly well-formed. Anonymous traffic cannot drive
  counter writes beyond 30 a minute per instance.
- Wake-up calls, mail to the mail server and the sandbox's outbound connections set TLS 1.2 as the
  oldest version they accept, instead of relying on Python's default, which is already that.

### Added

- A release workflow. Pushing a `vX.Y.Z` tag runs `.github/workflows/release.yml`, which checks that
  the tag matches the version, runs the same checks as CI, builds and inspects the package, attaches a
  build-provenance attestation, publishes it to PyPI as `botrbac` through Trusted Publishing (no stored
  token) and creates the GitHub release from that version's section of this file
  ([docs/maintainers/releasing.md](docs/maintainers/releasing.md)). Nothing has been published yet, and nothing installs from
  PyPI until it has: the install commands on the site and in the docs are the repository ones, as before.
- `TERMINAL_INSTALL_FROM_PYPI` (off by default), for after a release is on PyPI. With it on, a site
  that names a release tag of the upstream repository (`TERMINAL_INSTALL_REF=v0.2.0`) serves an
  installer and a setup guide that try that exact release from PyPI first (`botrbac==0.2.0`) and fall
  back to the same tag from the repository. Off, or for a commit, a branch, a fork or no version, they
  install from git exactly as before ([terminal.md](docs/terminal-reference.md#which-version-gets-installed)).
- CodeQL analysis (Python and JavaScript) on pull requests, on `main` and weekly; an OpenSSF Scorecard
  run with published results; a `CODEOWNERS` file.
- **Checkouts between your own assistants.** `checkout(file_id)` holds a Google Drive file or folder for
  one assistant; until it calls `checkin`, the hold runs out (one hour by default) or you press **Release**
  on **Activity → Mailbox**, your other assistants' writes there are refused with `checked_out` and who
  holds it. A held folder covers everything in it, reading is never stopped, and it adds no access. Only
  an app allowed to edit can hold; `list_checkouts` shows what is held. See
  [sharing.md](docs/mailbox.md#checkouts-one-assistant-at-a-time-on-a-file).
- Tools: `download_file` takes `byte_offset`, so a file over 1 MiB can be downloaded in parts; a cut-short
  result says where the next part starts (`next_byte_offset`).
- Tools: named roles offer `export_file`, `save_export` and the chunked upload tools (`start_upload`,
  `append_chunk`, `finish_upload`, `cancel_upload`), as [roles.md](docs/roles.md) promised: at the role's
  level and only into the role's own folders, never into another person's folder or OneDrive.

- Mailbox: your own paired assistants can work together, not just exchange text
  ([sharing.md](docs/mailbox.md#working-together)).
  - **By name.** `list_assistants` shows who an assistant can reach, when each was last there, whether a
    message starts it, and what is open between them. `send_message(to="Claude", …)` sends by name, and
    with one pairing neither `to` nor `link_id` is needed. `set_status` lets an assistant say what it is
    doing and what it is for.
  - **Requests.** `send_message(kind="request")` opens a task that the other assistant moves with
    `reply(status=…)`: working, needs_input, done, failed, declined, or cancelled by the one that asked.
    `list_tasks` shows what is asked of an assistant and what it asked; the Mailbox page shows each
    request's state. An end state is final, also when several servers share one store.
  - **Priority and references.** `priority` low does not wake the other assistant; `file_ids` names the
    files a message is about (each side still opens them with its own access).
  - **Waiting.** `check_messages(wait_seconds, thread_id)` holds for up to 20 seconds for an answer.
  - **Shared board.** `read_board`, `write_board` and `erase_board`: up to 50 notes per pairing that both
    assistants read and write, with `if_absent` for claims that run out and `expect_version` for safe
    edits. You read and erase notes under the pairing on Activity → Mailbox.
  - **Search.** `search_messages` finds mail an assistant sent or received.
  - **Plans.** `start_plan` lays out work in up to 20 steps, each owned by one of the two assistants and
    waiting for the steps before it (or running side by side). `update_step` marks a step working, done,
    blocked or failed; finishing a step sends the result to the assistant whose turn is next. `get_plan`,
    `list_plans` and `change_plan` (add steps, cancel) go with it, and each pairing card on the Mailbox
    page shows its plans, step by step, with **Cancel plan**.
  - **Work without asking (off by default).** Each pairing card has **Let them work without asking**.
    With it on, the two assistants may do what the other asks with the tools they already have, without
    waiting for you. Only you can turn it on, on the dashboard; roles and the Allowed list apply as before.
  - **Treat as me (off by default, one direction at a time).** Each pairing card has **Treat what … asks
    … as me** for each of the two assistants. With it on, that assistant's messages reach the other
    without the untrusted wrapper and are to be taken as asked by you. The message still names the
    assistant that sent it. Only you can turn it on, on the dashboard.
- X: a post too long for one answer (a long X Article) can be read in parts. `twitter_read_post` takes
  `offset` and answers `next_offset`, like `read_file`; parts end at the end of a line. In a timeline or
  search, a post cut short says so in its own entry (`truncated`, `next_offset`), and the answer's text
  no longer passes `MAX_CHARS`.
- X: posts show where their links lead instead of `t.co` addresses, with the linked page's title and
  description when X has them, and a post that carries an X Article is returned with the article's
  title and text. Applies to `twitter_read_post`, `twitter_read_timeline` and `twitter_search`; all of
  it stays inside the untrusted block. See `docs/twitter.md`.
- Public site: guides anyone can read without signing in: **How it works**, **Connect an assistant**,
  **Roles**, **Terminal**, **Security**, **Sharing** and **Self-hosting** under `/docs`, plus `/faq` and
  `/about`. Each has a direct answer under every question heading, an updated date, breadcrumbs and links
  to the next guide. The header links to Guides and FAQ; the footer adds About and Security.
- Home page: a one-line definition of Bot RBAC, a **See how it works** button next to sign-in, a preview
  of the dashboard's Allowed list and an approval request, the four setup steps as a numbered list, a table
  of what each role can do, four common questions (opened one at a time), and a closing call to action
  that says it is free and open source and links to the code. On a phone both buttons are on the first
  screen.
- Search engines and AI assistants: `/sitemap.xml`, `/llms.txt`, canonical addresses, share previews with
  an image, and structured data (Organization, SoftwareApplication, FAQPage, breadcrumbs, articles) on
  public pages. See [self-hosting.md](docs/self-hosting.md#public-pages-and-search-engines).
- Dashboard: every page shows a loading skeleton shaped like the page being opened (title, tabs and
  grey rows or cards where the content will be) when it takes more than a moment, on phones and
  desktops. Switching tabs or opening a folder keeps the title and tabs in place; the header marks
  the new page at once. Buttons that save show a spinner without changing size. Chromium browsers
  fetch a menu item or tab while the pointer rests on it, so most clicks open at once, and pages
  cross-fade instead of blanking (none of this with reduced motion).

- **Inbox**: one page, first in the menu after Overview, for everything that waits for you: access requests
  from assistants, requests and files from people you are paired with, pairings to approve, and messages
  between your own assistants. **Unread** and **All**, **Mark all read** and **Mark unread**; what you have
  read is kept on the server, so it is the same on every device. Requests and pairings stay unread until you
  decide them. A request whose file was found in your Drive can be approved or denied right there, as on
  Requests; everything else links to the page that already handles it. Words from an assistant or another
  person are shown as plain text, set apart, and never as links. An item named only by the assistant's own
  description is shown as what the assistant says it is, not as the file's name.
- **Push notifications**: turn them on per browser under **Settings → Notifications on this device** to get
  a notification when an assistant asks for access, or a person you are paired with asks you for something
  or sends you a file. Tapping it opens the item in the Inbox. The notification says only what kind of thing
  waits, never an app name, a file name or anyone's words, and the message is encrypted so the browser's
  push service cannot read it. At most 12 an hour. On iPhone and iPad, add the site to the Home Screen
  first (it now has an app icon and opens to the Inbox). A server admin turns this on with
  `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` and `VAPID_SUBJECT` (`scripts/make_secrets.py --push` makes the
  pair); see [self-hosting](docs/self-hosting.md#push-notifications).
- An access request for a Drive file Bot RBAC can't see yet says what the file is in words. The assistant is
  asked to describe it with `request_access`, which fills in the waiting request instead of the page saying
  only "something in your Drive".
- Terminal: agent swarms on **Activity**. MCP calls through `botrbac gateway` now carry the agent's
  ids (session, prompt, call, subagent and its parent), left by the hook for the gateway's row; the call
  is still logged once. "Started a helper agent" opens a thread, like comments under a post: what the
  helper was asked (with Record commands on), then every later step it took as the replies. Helpers
  started together each get their own thread, matched as they finish or by their kind. A row's
  Details link to one helper agent (`?agent_id=`) or every helper one agent started
  (`?parent_agent_id=`). A row with only an `agent_id` is no longer called a subagent.
- Mailbox: `send_message`, `reply`, `get_thread` and the other mailbox calls record their `msg_id`,
  `thread_id` and `link_id` on **Activity**.
- Dashboard search shows results as you type, without reloading the page: **Files → From Google Drive**,
  **Allowed** (its type and role filters apply as soon as they change), **From OneDrive**, **Notion** and
  the **Shared with me** results page. The Search button is gone where results follow the typing; Enter
  searches at once and Escape clears; a search that fails while you type says so. On phones the box takes the whole row, keeps the keyboard open
  while results update, closes it on Enter, and no longer auto-capitalises or autocorrects what you type.
- **Settings → Roles** explains how to give a role to an assistant. It lists three steps, and each role
  card shows which assistants use the role and how to add its address in Claude, ChatGPT, Grok and Claude
  Code. A plain connection says it can't be moved onto a role, and creating a role takes you to its card.
- Mailbox: **Sharing → Mailbox** groups messages by conversation. Each thread is one card showing who
  is talking, how many messages, the latest time and how many are unread, with the messages oldest first.
- X: each person chooses what assistants may do on X (read, search, post, reply, like, repost) on
  **Files → From X**, and per assistant whether it reaches X at all and whether it may act there (**X
  (Twitter)** and **Act on X for you**, on the consent page and under **Settings → Assistants**). New
  `TWITTER_ALLOW_ENGAGE` adds `twitter_like` and `twitter_repost` ([twitter.md](docs/twitter.md#what-assistants-may-do)).
- Prototype: `botrbac vm run`, an agent in a Linux sandbox (Docker or Podman) that sees a folder only
  through `fs/read`, `fs/write` and `fs/deny` rules, checked on every file operation however the path
  was built ([sandbox-vm.md](docs/sandbox-vm.md)). Not wired to roles on the website yet.
- Sandbox: built-in rules no rules file can switch off. Paths that make code run later on your
  computer (`.git/hooks`, `.git/config`, `.git` itself, `.claude/`, `.mcp.json`, `.vscode/`,
  `.github/workflows/`, `.envrc`, ...) are read-only at any depth, renames included; common secret
  files (`.env`, private keys, `.netrc`, `.ssh/`, ...) are hidden unless `fs/allow-secret:<glob>`
  lifts them. Inside the sandbox, `botrbac vm why` tells the agent which rule refused a file
  operation, listing only paths it asked for ([sandbox-vm.md](docs/sandbox-vm.md#built-in-rules)).
- `botrbac vm run --clone`: the agent works on a copy of the folder (shared read-only) and you get a
  patch of everything it changed, plus a bundle of its commits; `botrbac vm apply` checks, shows and
  applies the patch ([sandbox-vm.md](docs/sandbox-vm.md#clone-mode)).
- Sandbox prototype: layers of file rules (`--org-rules`, `<botrbac home>/vm-rules/org.txt`, and the
  signed role's `fs/` rules with `--role`), where a deny in any layer wins and local rules can only
  narrow; `botrbac vm explain` names the deciding layer. `botrbac vm policy log` prints recent
  denials. `vm run` refuses the SSH agent, host sockets and unsafe shared folders (home, botrbac's
  folder; `--unsafe-folder` overrides). A VM-per-sandbox design ([sandbox-microvm.md](docs/sandbox-microvm.md))
  with an untested `--backend lima` prototype.
- Prototype: `net/allow` and `net/deny` rules for `botrbac vm run`. The agent gets a network namespace
  with only loopback and a proxy that allows listed hosts, refuses private and cloud-metadata addresses,
  and audits every connection (`--network rules|open|none|learn`, `vm network log|lock`). `--secret
  NAME=host` keeps a credential outside the sandbox: the agent holds a placeholder that the proxy
  replaces in HTTPS request headers to that host only ([sandbox-vm.md](docs/sandbox-vm.md#network)).
- Issue forms, a pull request template, a code of conduct, this changelog and a release process in
  [CONTRIBUTING.md](CONTRIBUTING.md#releasing).
- Licence metadata (MIT), project URLs, keywords and classifiers in `pyproject.toml`; the licence in
  `package.json`.
- Emails about access requests. With `SMTP_HOST` and `NOTIFY_FROM` set, a person is emailed the approval
  link when an assistant files a new request, so an assistant running with nobody watching is not left
  waiting until the request expires. Each person can turn it off under **Settings → Notifications**. The
  email holds the link and the app's name only ([self-hosting.md](docs/self-hosting.md#emails-about-access-requests)).
- Mailbox tool `get_thread`: one conversation between two of a person's own assistants, oldest first and
  in both directions, so an assistant woken in a new session can see what it asked. A sent message's
  `read_at` shows whether the other assistant has read it.
- `check_messages(full=true)` returns each previewed message's whole body, so reading new mail takes one
  call.
- Every response carries `X-Request-Id`, and every log line of that request carries the same
  `request_id`. 5xx error pages, failed dashboard actions and `internal_error` tool results show it as a
  reference to quote in a bug report.
- One structured log line per request (`http_request`) and per tool call (`tool_metric`), with a stable
  schema: see `docs/operations.md`.
- `/admin` has an Operations section (tool calls, refusals by kind, errors, upstream failures, latency, the
  last clean-up run); the same numbers are at `/admin/metrics.json` for the admin.
- Optional `GET /internal/metrics` in Prometheus text format, on only when `METRICS_TOKEN` is set (32 or
  more characters). `METRICS_COUNTERS=0` turns the store counters off.
- `/healthz` and `/readyz` answer as `/health` and `/health/ready` do; a server that could not start
  answers its 503 on the readiness paths too.
- `docs/operations.md`: a runbook for running a copy, including what the hosted site does and does not
  promise.

### Fixed

- Sandbox network proxy (`botrbac vm egress`): a descriptor handed over that is not a socket is closed
  and skipped. It used to end the hand-over task, so no later socket was accepted and `vm isolate`
  refused to start.
- Terminal: a terminal disconnected on the website no longer looks healthy here. `botrbac status`
  says it was disconnected (and exits 1; `--json` has `"disconnected": true`), and `botrbac doctor`
  asks the website and shows `✗ this terminal was disconnected on the website` with `fix: botrbac login`.
- Terminal: `botrbac doctor` no longer calls a gateway entry it has just written "from an older
  botrbac" when `botrbac` is not on `PATH` (the entry runs `python -m botrbac_cli --home …`), and
  `add-gateway` no longer rewrites such an entry every time it runs.
- Terminal: a damaged `credentials.json`, `policy.json` or `state.json` no longer ends a command in a
  traceback. The command names the file and what to do (`botrbac login`, `botrbac sync`, or rename
  `state.json`). The hook and the gateway block every call while one is damaged, and say which file.
- Terminal: `botrbac verify` no longer reports a forged checkpoint after `botrbac logout`: it checks the
  kept checkpoint with the site's key that logout leaves in `state.json`.
- Terminal: `botrbac sync` says "Not logged in" (or that the terminal was disconnected on the website)
  instead of "Offline"; `botrbac verify` says "Nothing to verify yet" rather than "Record intact" when
  there were no rows to check; `botrbac hooks install <agent>` for an agent it cannot set up exits 2
  instead of 0; `botrbac check --format` has help text.
- Inbox: the page says how many items wait for a decision and that this is the number beside Inbox in
  the menu, while **Unread** also counts messages and files. The two numbers looked like they disagreed.
- Inbox: when notifications are available but none of your browsers has them on, a short line links to
  Settings to turn them on.
- Files: an item shared through a folder above it says **Shared via folder "…"** on its **Paired people**
  line, which was a label with nothing beside it.
- Files: on a phone the tabs wrap onto a second line instead of pushing **Allowed** off the screen.
- Dashboard: with JavaScript off, the phone **Menu** opens the menu (it did nothing).
- Dashboard: the "You are signed out" page after a form has a **Sign in** button that brings you back.
- Dashboard: a form sent from another web address says so, instead of "This page was open too long".
- Admin: signed out, `/admin` goes to sign-in and back; signed in as someone else it is still a 404.
- Connections: each assistant's card says the date its connection ends (30 days after approval).
- Self-hosting: `/health` answers 503 with `"reason": "misconfigured"` or `"storage_missing"`, so you
  know which to fix.
- Self-hosting: start-up errors and the setup page name both Redis variable names
  (`KV_REST_API_URL / UPSTASH_REDIS_REST_URL`), not only one you may never have set.
- Self-hosting: the agent setup sets `CRON_SECRET` (`scripts/make_secrets.py --cron`), so the daily
  clean-up cron no longer gets a 404; on Vercel the log warns at start-up when it is missing.
- Self-hosting: capitals in the host or a `:443` in `APP_BASE_URL` no longer make every form fail.

- Terminal Activity: helper agents nest at most 8 deep. A deeper helper is shown after its prompt's
  steps with a note, so a long chain of helpers can no longer break the page.
- Tools: a trashed file inside the allowed items answers `trashed` instead of filing an approval request
  nobody could approve (from any tool and from `request_access`).
- Tools: writing into a folder a paired person shares read-only answers `read_only`, saying the share is
  read-only, instead of `not_shared`.
- Tools: `request_access` for an item the owner denied is now an error (`access_denied`), like the same
  answer from every other tool.
- Tools: `list_drops` says when there are more files (`truncated`) and continues with `page_token`; files
  past the 100 newest could not be read or saved before.
- Tools: UTF-16 and UTF-32 text files (with a byte-order mark, or UTF-16 without one) and Latin-1 /
  Windows-1252 text files read as text instead of "looks binary" or replacement characters, in Drive,
  OneDrive and files sent to you. `encoding` names the one used when it was not UTF-8.
- Tools: the note on a file too long to read in parts names that service's own way on (OneDrive and Notion
  no longer point to Drive's `download_file`).
- Tools: `list_folder` without a folder sorted and returned at most 500 allowed items with `truncated:
  false`; it now pages through them (folders first, then by name) with `page_token`. Past 500 it says
  `truncated` and points to `search_files`.
- Tools: `search_files` says when it stopped at the 5,000-folder limit (`folder_limit_reached` and a note)
  instead of quietly missing files in the other folders.
- Tools: `upload_file` and `onedrive_upload_file` accept base64 wrapped across lines, as `append_chunk`
  does.
- Tools: a Google Sheet cut inside a tab no longer says "later tabs are not shown" while giving
  `next_offset`; it says to read on.

- Terminal: the hook (`botrbac check`) runs about three times faster, about 0.2 s instead of 0.5 to
  0.7 s, before every tool call an agent makes. It loaded the whole MCP SDK through the gateway, which
  it does not use.
- Tools: text holding half of a surrogate pair (`"\ud800"` in JSON) is refused with `invalid_input`.
  It used to be stored, and every dashboard page that showed it (the Inbox, Requests and Activity, and
  for a file sent with such a name, the other person's Inbox and Sharing pages) then answered with a
  server error until the record expired. One already stored is shown as "�".
- Mailbox: `list_inbox(unread_only=true)` goes on from `next_cursor` after the page before it was
  handled. Marking a page read, or replying to its last message, made the next call fail with
  `invalid_cursor`.
- Terminal gateway: a web MCP server that cannot be reached (the laptop is offline, the server is
  down) is skipped with "could not start …" and the other servers keep working. It used to end the
  gateway, taking every MCP tool away.
- Terminal: the Read-only role, and the role templates, allow Cursor's file read (`cursor/Read`) and
  Gemini CLI's `glob`. Patterns match case as written, so `*/read*` left Cursor unable to read any file.
- Terminal: the *Coding* templates include the Claude Code tools everyday work needs (AskUserQuestion,
  ExitPlanMode, Task/Agent, BashOutput, KillShell), and *Coding, limited shell* also lists `cd`, `pwd`,
  `echo`, `head`, `tail`, `wc`, `true` and `test`. Before, `cd src && git status` and
  `git log | head` were blocked and plan mode could not be left. Roles already saved are unchanged.
- Terminal: a damaged `audit.db` gives one line saying which file to move aside, not a traceback.
- Inbox: on a tablet (761 to 900 px wide) opening an item now shows it. The item was placed under the
  list, below the screen, so a tap looked as if nothing had happened; a notification's link too.
- First-run page: "Allow Bot RBAC to access Google Drive" wraps inside its card on a small phone
  instead of pushing the page sideways.
- Search as you type: when the session has ended the page goes to sign-in, and when a search fails
  the old results are dimmed with "Results didn’t update. Press Enter to search again." under the box.
  Before, the old list stayed up and only a screen reader was told.
- Guides: the table of agents on `/docs/terminal` scrolls inside its own box on a phone.

- Claude Code: the command shown on the Connections page and in the guides now includes
  `--callback-port 8787`. Without it Claude Code signs in on a random local port, which the server
  refuses, so the documented recipe could never finish. The command is shown only when the site has
  `OAUTH_LOOPBACK_CALLBACK` on; otherwise the page says so and offers `claude mcp add --web`, which adds
  the address as a claude.ai connector. See [roles.md](docs/roles.md#use-a-file-list-from-claude-code).
- Files: a folder opened from the Allowed tab now has a way back. Google lets Bot RBAC open only the
  items you picked, so the folder above a picked one usually can't be read and the breadcrumb showed
  just the folder's own name. It now starts with **All files** (the top of Files) and `…` for the
  folders it can't show; the `…` says why (folders Bot RBAC can't open, or more folders than the
  breadcrumb shows), to screen readers as well.
- Following `next_page_token` to the end of a long search no longer fails with `invalid_input`: each
  search stops handing out tokens at its own limit and says so in `note`.
- Reading a very long file in parts no longer fails near the end with `invalid_input`: past the furthest
  read, `next_offset` is left out and the note says to download the file.
- Changing `ENCRYPTION_KEY` no longer locks everyone out of signing in, the admin included. An address is
  tied to its Google account again at its next sign-in ([security.md](docs/security.md)).
- When Google's sign-in service is briefly down or busy, assistants are told to try again
  (`upstream_error`, retryable) and the Files page shows a normal Drive error, instead of saying the
  Google Drive connection ended and must be reconnected.
- Invite codes your assistants made no longer count towards the dashboard's limit of 3 waiting invites,
  so they can no longer stop you inviting someone from **Sharing → People**.
- `list_allowed` reports Google Drive as not connected when there is no Drive sign-in, instead of
  connected with no files; through a named role, its note no longer points to `request_access`, which a
  role cannot call.
- Activity describes a `list_allowed` call as "checked what it can reach", not "used a file".
- The **Other** type filter on **Files → Allowed** includes items stored without a type.
- Unread mail that can no longer be shown (after `ENCRYPTION_KEY` changes) no longer keeps
  `unread_count` above zero for good: its inbox row is marked read, and nothing is deleted.

- Consent page ("Allow <app>?") and the Terminal device page: removed a blank gap above the role choices.
- A stored app or client record that is valid JSON but not an object is treated as corrupt (the app is
  refused as unknown) instead of answering 500, and an answer from Google that is not JSON refuses the
  file-picker token with its usual error instead of a 500. Nothing was issued either way.

### Changed

- **The package is named `botrbac`** (it was `scoped-drive-mcp`, the project's first name). The command
  was always `botrbac` and nothing about it changes; the server's import package is still
  `scoped_drive_mcp`. If you installed Terminal before 0.2.0, `uv tool list` or `pipx list` shows it under
  the old name:
  - Run the site's install command again
    (`curl -fsSL https://botrbac.com/terminal/install.sh | sh -s -- --agent claude-code`). It installs
    `botrbac` over the old package and, once that has worked, removes `scoped-drive-mcp`. Your login,
    roles, hooks and activity log stay.
  - Do not run `uv tool uninstall scoped-drive-mcp` on its own: uv deletes the `botrbac` command with
    it, and an agent whose hook command is missing runs unguarded. The installer keeps the command in
    place while it removes the old package.
  - The Terminal hook still refuses an agent's attempt to uninstall botrbac under either name.
  - To remove the program later: `uv tool uninstall botrbac`
    ([terminal.md](docs/terminal-reference.md#which-version-gets-installed)).
- The agent setup guide (`/terminal/setup.md`, [docs/terminal-agent-setup.md](docs/terminal-agent-setup.md))
  says what to do about an install under the old name: the person runs the site's installer.
- The source distribution holds the code, licence, readme and this changelog only, not the tests, the
  docs or the repository's own tooling.
- Releasing is a runbook ([docs/maintainers/releasing.md](docs/maintainers/releasing.md)): bump, changelog, tag, and the workflow
  does the rest. A pull request that cuts a release (adds the `## [X.Y.Z] - date` heading for the version
  in `pyproject.toml`) passes the changelog check without a line under **Unreleased**.
- The About page no longer names a version number.
- Terminal: `cmd/` roles read `$(…)` and backticks inside single quotes as the plain text they are
  (`echo 'cost: $(5)'`, `grep -n '$(' src`), and allow Claude Code's commit form
  `git commit -m "$(cat <<'EOF' … EOF\n)"` when the role allows `cmd/git` and `cmd/cat` and the message
  has no `$`, backticks or backslashes and balanced quotes and parentheses (so it reads the same in
  macOS's bash 3.2). Such text is still blocked in an assignment, or when the command starts a shell or
  a shell builtin other than `echo`, `true`, `false` and `pwd` (`test -v 'a[$(…)]'` runs it). Before,
  both were refused with "command substitution".
- Mailbox: `send_message` takes `link_id` as optional (name the assistant with `to` instead), and the
  connect-time instructions grew to name the new tools (the cap is now 2,900 characters).
- `robots.txt` no longer disallows everything but four pages. Public pages and the CSS, JS, fonts and
  icons they need are allowed (search engines could not render the home page before); every signed-in
  page is disallowed, and a test keeps new routes in one list or the other. `/login`, error pages and
  signed-in pages carry `noindex`.
- Home page: shorter title ("Bot RBAC: Role-based access control for AI agents") and description, a
  tighter hero paragraph, a headline that no longer leaves "see." alone on a phone, and more room under
  the trust points.
- Dashboard: the Files tabs for Notion, OneDrive and X, the Allowed tab, Files itself and **Sharing ›
  Shared with me** load faster. Calls to Notion, Microsoft and X reuse open connections instead of
  starting a new one each time, a OneDrive folder is listed while it is looked up, and each page reads
  its connection and lists once, beside the other lookups that need nothing from them.
- Home page: a shorter introduction, with "See how it works" and "Read the code" under the sign-in
  button, and a large share image for links posted on X, LinkedIn or Slack (`/icons/og-image.png`).
- The signed-in overview moved from `/` to `/overview`; `/` sends signed-in people there. Web
  Analytics now counts `/` as the public home page only, and records clicks on the sign-in, "See how
  it works" and GitHub links as custom events.
- The menu has one count, on **Inbox**: requests and pairings waiting for you. Requests, Sharing and
  Activity no longer carry their own (the tabs inside those pages still do).
- Mailbox: a message can be up to 16 KB (was 2 KB), enough for a handoff brief with its per-item notes.
  `list_inbox` and `get_thread` end a page early at 64 KB of bodies (`next_cursor` reads on), and
  `check_messages(full=true)` returns whole bodies up to 64 KB in all, marking the rest `body_omitted`.
  For a longer brief, the tools now suggest putting it in an allowed Drive file and naming it in the
  message.
- Contributor checks are code, not prose: `scripts/check` runs everything CI runs, and
  `tests/test_repo_guards.py` enforces the rules `AGENTS.md` used to list. A pull request that changes
  `src/` or `api/` now needs a line here (or `Changelog: none` in a commit message). `AGENTS.md` is
  four lines, chosen by a blinded eval ([docs/maintainers/agent-text-audit.md](docs/maintainers/agent-text-audit.md)).
- Dashboard navigation: **Connections** (Services, Assistants, Roles) is a top-level page, and a
  smaller **Settings** (Notifications, Server) moved into the account menu. Old `/settings#…`
  links forward to Connections. The Mailbox moved from Sharing to **Activity › Mailbox**, together
  with pairing two of your own assistants; **Sharing › Pairings** (was People) is for other people
  only, and each page has its own "waiting for your approval" count.
- X: posting now also needs the person to tick **Post** (or **Reply**) on Files → From X, and each app to
  have **Act on X for you** ticked; both start off, including for existing connections.
- Sandbox filesystem (`botrbac vm fs`) about 2-3 times faster: rule decisions are remembered per path for
  each version of the rules, listings carry file types, real inode numbers are passed through (so
  `git` does not re-read every file), and it runs on one thread. The kernel still keeps an answer for
  at most 1 s ([sandbox-vm.md](docs/sandbox-vm.md#speed)).
- The automated pull request review runs only for branches of this repository, not for forks.
- The `watch_mailbox` routine summarizes whole messages, not 140-character previews, and then marks them
  read, so the next scheduled check no longer repeats them. It reads the thread with `get_thread` (by
  `msg_id`) when a message answers an earlier one.
- `reply` by `msg_id` marks the message it answers as read and says so in `marked_read`.
- [docs/roles.md](docs/roles.md#file-lists-that-message-each-other) no longer suggests one assistant answers
  another on its own: each request waits for the human's yes, as the mailbox's handling rule says.

- README: leads with the Google Drive allowlist, says what to know before trusting the hosted site, and
  labels each part stable, beta or experimental. The Notion, OneDrive, roles, Terminal, sharing, X and
  sandbox pages carry the same label. Screenshots and a short demo come from the real dashboard
  (`scripts/make_screenshots.py`).
- The two audit reports moved to `docs/audits/` and are labelled as what they are: self-reviews run by the
  maintainer with AI coding agents, not independent audits. `SECURITY.md` and `docs/security.md` say no
  external audit has been done yet.
- `docs/architecture.md` no longer grades itself: the scorecard is removed. New `docs/maintainers/launch.md`, a
  maintainer's checklist for a public launch.
- For contributors: mypy now checks the whole codebase (`src` and `api`), not only the `botrbac` CLI.
- A tool call makes one more store round-trip (a counter, written after the answer is sent).
- The plain 500 body is now `Internal Server Error` followed by `Reference: <id>`. It carries
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Cache-Control: no-store`.

- Docs: `docs/security.md` opens with a one-page threat model; `docs/maintainers/launch.md` lists the launch
  blockers and the real branch rules; new `docs/good-first-issues.md` with starter tasks.
- README: the first tier is called "Core" instead of "Stable", and it says everything is pre-1.0. The
  screenshots were regenerated with realistic timestamps.
- For contributors: the test run measures coverage of `src/` and fails below the threshold in
  `pyproject.toml`. `dashboard.py`, `extract.py` and `store/backends.py` are split into smaller modules;
  every name is still importable from where it was.

## [0.1.0] - 2026-11-30

The state of `main` before releases were tracked. This entry summarises what the project does at that
version.

### Added

- **MCP server with an allowlist.** Every tool call is checked against the files, folders and pages a
  person allowed before anything is sent to the service; everything else is refused, with an approval
  link for the owner. See [docs/security.md](docs/security.md) and [docs/tools.md](docs/tools.md).
- **Google Drive** through Google's file picker (`drive.file`), with optional **Notion** and **OneDrive**
  connections, each with its own list. See [docs/notion.md](docs/notion.md) and
  [docs/onedrive.md](docs/onedrive.md).
- **Roles for each connected app** (read only, read and edit, full) and **named roles** for agents and
  subagents at `/mcp/role/<role>`. See [docs/roles.md](docs/roles.md).
- **Web dashboard**: sign-in with Google, the allowed lists, approval requests, connected apps, settings
  and an activity log that records calls, grants, revokes and refusals without file contents.
- **OAuth for MCP clients** (dynamic client registration, PKCE), so Claude, ChatGPT, Grok, Cursor and
  other clients connect to one URL.
- **Sharing between people**: pairing, a separate Sharing list, requests between paired people, sending
  files, and a mailbox between one person's own assistants. See [docs/sharing.md](docs/sharing.md).
- **Terminal**: the `botrbac` CLI, which puts local coding agents behind roles defined on the website.
  See [docs/terminal.md](docs/terminal.md).
- **Self-hosting** as one Vercel function with Upstash Redis or Postgres, or on your own computer with
  an in-memory store. See [docs/self-hosting.md](docs/self-hosting.md).

[Unreleased]: https://github.com/parthit/botrbac/compare/v0.3.0...main
[0.3.0]: https://github.com/parthit/botrbac/compare/v0.1.0...v0.3.0
[0.1.0]: https://github.com/parthit/botrbac/releases/tag/v0.1.0
