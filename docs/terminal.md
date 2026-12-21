# Bot RBAC Terminal

On this page: [In one minute](#in-one-minute) · [Set up](#set-up) · [Roles](#roles) ·
[Narrower roles for one run](#narrower-roles-for-one-run---role) · [Hooks](#an-agents-own-tools-hooks) ·
[Browser extensions](#browser-extensions-sitehost) · [Offline](#offline) ·
[Guarantees](#what-it-can-and-cannot-guarantee) · [Troubleshooting](#when-something-isnt-working) ·
[Uninstall](#uninstall) · [Commands](#commands) · [Server side](#server-side)

**Status: beta.** The two self-reviews in [audits/](audits/README.md) found ways for an agent to get around a Terminal role; the ones found are fixed, and [what it can and cannot guarantee](#what-it-can-and-cannot-guarantee) lists the limits that remain. See the [maturity table](../README.md#how-mature-each-part-is).

Roles defined on the website, enforced on your own computers by the `botrbac` CLI, for any agent that
speaks MCP: Claude Code, Codex, Cursor, Gemini CLI and others. Coding agents setting it up: follow
[terminal-agent-setup.md](terminal-agent-setup.md). It sits next to the hosted Drive server and
does not change `/mcp`, the existing dashboard pages or existing connections.

```
agent (Claude Code, Codex, …)
  │  MCP over stdio
  ▼
botrbac gateway ── role check ── audit row (SQLite) ──► website when online
  │  forwards allowed calls
  ▼
your MCP servers (GitHub, filesystem, …)
```

## In one minute

- **Terminal**: a computer running `botrbac`, connected to your account. Agents on it call their tools
  through botrbac, which checks each call against the computer's role.
- **Role**: a list of allowed tools (`claude-code/Edit`, `github/get_*`, `cmd/git`). Anything else is
  blocked. Each computer has one, set on **Terminal → Terminals** in the Role column (pick, then
  **Change**). That is the only place a role is tied to a computer.
- **Built-in roles**: Read-only (new computers start here), Full access (nothing blocked), No tools
  (pause). **Terminal → Tool roles → New tool role** has templates (*Reviewer*, *Coding*, *Coding, limited shell*).
- **Activity**: every call, allowed or blocked, with the exact tool name to add when something you want
  is blocked.
- **Unguarded server**: an MCP server the agent reaches directly, so no role covers it. `botrbac doctor`
  prints the fix, usually `botrbac wrap claude-code --user`.
- **`--role`**: narrows one session below the computer's role; it can never widen it.

The goal: every computer on a role that fits the work done there, and no unguarded servers.

```mermaid
flowchart TB
    subgraph computer["This computer"]
        agent["Agent (Claude Code, Codex, Cursor…)"]
        hook["botrbac check<br/>the agent's pre-tool hook:<br/>shell, edits, web fetch"]
        gw["botrbac gateway<br/>in front of its MCP servers"]
        role[("The computer's role: each call<br/>is checked against it<br/>(cached, signed by the website)")]
        log[("Activity log, audit.db<br/>every call, allowed or blocked")]
        agent --> hook
        agent --> gw
        hook --> role
        gw --> role
        hook --> log
        gw --> log
    end
    gw -- "allowed calls only" --> mcp["MCP servers<br/>(GitHub, Slack…)"]
    log -. "sent each minute by the gateway,<br/>after botrbac run, on botrbac sync" .-> site["Bot RBAC website<br/>Terminal → Activity"]
    site -. "role refreshed" .-> role
```

A blocked call never runs, and the agent is told why. Both checks read only files on the computer, so
they keep working offline until the role's grace runs out ([Offline](#offline)).

## Set up

The **Terminal** page on the website offers three ways. Each ends with you approving one code in the
browser.

- **Paste into your terminal:**
  `curl -fsSL https://botrbac.com/terminal/install.sh | sh -s -- --agent claude-code` (or `cursor`, `codex`,
  `gemini`). The script installs botrbac with uv or pipx (installing uv first only when neither is there),
  runs `botrbac login`, adds the gateway to that agent and runs `botrbac doctor`. It also adds that agent's
  hook (`botrbac hooks install <agent> --user --allow-unguarded`), so the agent's own shell and file edits
  follow the role as well. (`--allow-unguarded` does not switch checks off: it means an MCP server added
  without the gateway is checked against the role like any other tool, instead of blocked outright.)
  `--no-hook` leaves it out and `botrbac hooks remove <agent> --user` undoes it.
  A new computer starts as Read-only, so with the hook the agent can read but not edit or run commands
  until you give it a wider role. Before installing anything it prints what and from where. If this computer is already logged in to a
  different site, it logs in again to this one. It never uses sudo and can be run again. Read it first at the
  same address: `https://botrbac.com/terminal/install.sh`. It installs the exact version the site names
  ([below](#which-version-gets-installed)).
- **Paste into your agent:** `Set up Bot RBAC Terminal for me by following https://botrbac.com/terminal/setup.md`.
  The agent follows [terminal-agent-setup.md](terminal-agent-setup.md) (the same text the site serves).
- **Step by step:**
  1. `uv tool install git+https://github.com/parthit/botrbac` (or `pipx install git+…`). The **Terminal**
     page shows this command with the site's version added (`…@<commit>`); copy it from there.
  2. `botrbac login`. Open the link it prints, check the code matches, pick a role and approve. It connects
     to `https://botrbac.com` unless you give `--server URL` or set `BOTRBAC_SERVER`; the page shows the
     right command for the site you are on.
  3. `claude mcp add --scope user botrbac -- botrbac --home ~/.config/botrbac gateway` for Claude Code, or `botrbac add-gateway --agent cursor`
     (also `codex`, `gemini`), which adds the gateway to that agent's file in your home directory, keeps the
     other servers and a backup, and does nothing when it is already there.

Then put MCP servers behind the gateway so their tools follow the role:

- `botrbac servers add github -- npx -y @modelcontextprotocol/server-github` or
  `botrbac servers add notes --url https://…/mcp`, one server at a time; or
- `botrbac wrap claude-code` (the project's `.mcp.json`; add `--user` for `~/.claude.json`, including
  servers set for one project), `botrbac wrap cursor`, `botrbac wrap gemini`, `botrbac wrap codex`, or
  `botrbac wrap other --file path/to/config.json`, which moves every server in the file. The original is kept
  as `<name>.botrbac-backup-<time>`. Add `--dry-run` to see what would change.

`botrbac doctor` lists anything that still bypasses Bot RBAC.

### Which version gets installed

`botrbac` holds this computer's login, so the installer does not take whatever is newest. The site puts an
exact version into `/terminal/install.sh`, `/terminal/setup.md` and the install command on the **Terminal**
page: `git+<repository>@<version>`. The script prints it (`Version: …`) before it installs anything.

Everything is installed from the repository, with git. **PyPI is off unless a site turns it on.** Releases
are meant to be published to PyPI under the name `botrbac` from 0.3.0 on, but whoever holds that name there
decides what an install from it runs, so nothing here uses it until the project's own release is there.
Once it is, a site that names a release tag of `https://github.com/parthit/botrbac`
(`TERMINAL_INSTALL_REF=v0.2.0`) can set `TERMINAL_INSTALL_FROM_PYPI=true`: its script then tries that exact
release on PyPI first and says so, and installs the same tag from the repository if PyPI does not have it
or cannot be reached. A commit, a branch, another repository or a site that names no version is installed
from git whatever the setting ([self-hosting.md](self-hosting.md#reference-all-environment-variables)).

- **On Vercel** the version is the commit the site itself is running, so the CLI always matches the server.
  This applies when the deployment was built from the repository named in `SOURCE_REPO_URL`
  (by default `https://github.com/parthit/botrbac`).
- **`TERMINAL_INSTALL_REF`** names a tag, branch or commit instead, and wins when set. Use a tag or a full
  commit: a branch name moves, which is what pinning is meant to avoid.
- **Neither** (running locally, a deployment not made from git, or a fork that left `SOURCE_REPO_URL`
  unset): the repository's default branch is installed, and the script says so
  (`Note: … does not name a version`).

**Upgrading.** Run the site's install command again. It installs the version the site names now, moving an
existing install forward (or back) to it, and skips the steps that are already done. `uv tool upgrade` and
`pipx upgrade` do not move a pinned install: it stays on its commit until the installer runs again.

**Installed before 0.2.0?** The package was then named `scoped-drive-mcp` (the command was always
`botrbac`), and `uv tool list` or `pipx list` still shows it under that name. The site's install command
moves it over: it installs `botrbac` over the old package, and only once that has worked removes
`scoped-drive-mcp`, so a failed install leaves the botrbac you have. The `botrbac` command is kept in
place while the old package is removed, so an agent's hook never finds it missing, even with no network.
Your login, roles, hooks and activity log stay as they are. By hand, the safe order is the same, run by
you and not by an agent (the hook refuses an agent's attempt to uninstall botrbac under either name):
install the new package over the old one with `--force`, using the install command from the **Terminal**
page (`uv tool install --force git+https://github.com/parthit/botrbac@<commit>`), and prefer the site's
install command for the rest. Without `--force` uv stops with `Executable already exists: botrbac`.
`uv tool uninstall scoped-drive-mcp` on its own deletes the `botrbac` command, new package or not, and
leaves agents unguarded until it is installed again.

**What is installed.** The `botrbac` command and three packages it needs (`mcp`, `httpx`, `cryptography`)
with what they depend on: about 30 packages. The website's and MCP server's own packages (Google's
client, the Postgres driver, the document readers) are not installed; they are the package's `server`
extra, for people who run their own copy ([self-hosting.md](self-hosting.md#run-it-from-the-package)).
It runs on Python 3.12, 3.13 and 3.14, on Linux and macOS; on Windows use WSL. uv and pipx pick a
Python that fits by themselves.

The version has to be something the computer can fetch: the repository must be readable without signing
in, and the commit must still be in it. If the site runs a commit that was since removed from the
repository (a force-push), the install fails and leaves the botrbac already there untouched.

Tools appear to the agent as `<server>__<tool>`. Tools the role does not allow are not listed, and calling
one anyway returns an error that names the role.

### What a blocked agent is told

Every refusal starts with `Blocked by Bot RBAC:` and names the one fix that would work, so the agent
asks you for the right thing:

| The message says | Why | What helps |
| --- | --- | --- |
| `github/create_issue is not in role 'Dev'` … "add github/create_issue to this computer's role" | The computer's role does not list the tool. | Add the pattern, or use the "To allow it" link on **Activity**. |
| `… is not in role 'Reviewer', a role this run was narrowed to with botrbac run --role` | The computer's role allows it; a `--role` does not. The message names the role that refused, not just the innermost one. | Start the run with a wider `--role`, or add the pattern to that role. |
| `running cmd/head is not in role …` "The shell here runs only: git, ls." | A role with `cmd/` patterns does not list that program. | Add `cmd/head`, or the agent runs only listed programs. |
| `botrbac does not check …` / `could not read this command` … "no role change is needed" | The command uses `$(…)` outside single quotes, a loop, a heredoc or similar, which a role with `cmd/` patterns cannot check. | Nothing on the site: the agent runs it again as plain commands. |
| `not logged in` / `offline for more than N days` / `this session was revoked` … "Every tool is blocked until that is fixed" | No usable login, policy or session. | `botrbac login`, `botrbac sync`, or a new run. A wider role changes nothing. |
| `… does not go through the botrbac gateway` | An unguarded server, with the hook's `--block-unguarded`. | You run `botrbac wrap` (an agent may not change its own MCP settings). |

The audit row's reason, which **Activity** reads, is unchanged.

## Roles

**Terminal → Tool roles** on the website. Making a role is mostly ticking boxes:

- **Tools.** Claude Code's own tools and every tool your computers have reported are listed by server.
  Tick the ones the role may use, or use **All**, **Read-only** or **None** for a whole server. "Allow
  every tool here, including ones added later" is the `server/*` pattern; without it a tool a server adds
  later stays blocked until you tick it.
- **Programs the shell may run.** Names such as `git gh npm`. Leave it empty and an allowed shell tool can
  run any program (the page says so).
- **Use on.** Tick the computers that should switch to this role when you save.
- **Templates** (Reviewer, Coding, Coding with a limited shell) fill all of that in for a new role.

A line above the list says what the role comes to, for example "Allows 17 of the 30 tools listed. The shell
may run only: git, gh." When an agent is blocked, **Activity** shows the call with a "To allow it" link that
opens the role with that tool or program already added; for a built-in role it starts a new role from it
with the blocked computer ticked, so one Save does both.

### Test a role before saving it

**Test against past activity**, next to **Save**, replays the calls in Activity from the last 7, 30 or 90
days against the role as it is on the page, saved or not, and saves nothing. It tests the computers ticked
under "Use on", or every computer when none is ticked. It says how many calls would be blocked that were
allowed, and how many would be allowed that were blocked, and lists each tool (or shell program) with how
many calls, when it was last used and on which computers.

It goes by what each row recorded, and puts a call under **Can't tell** when that is not enough:

- **Shell programs** are known when the role in force at the time listed programs (the row says
  "ok: runs git, ls"), or when Record commands was on (the recorded command is read again). A block names
  only the programs it refused, so whether a wider role would let that command run is known only from a
  recorded command.
- **Inside `botrbac run --role`**, that run's own role also limited each call, and it is not kept with the
  row: a call it blocked that the new role allows can't be told.
- **Blocks no role decides** (protected files, unguarded servers, logged out or offline, commands botrbac
  could not read) are counted apart and never change.

It covers only what Activity still holds (`TERMINAL_ACTIVITY_DAYS`, `TERMINAL_ACTIVITY_MAX_ROWS`, below), and
says so when that is less than the days asked for. `src/scoped_drive_mcp/terminal/backtest.py` has the rules.

Underneath, a role is a list of tool patterns. You only need them (under "Patterns and offline use") for
tools that are not listed yet or for wider rules:

| Pattern | Means |
| --- | --- |
| `github/create_issue` | one tool |
| `github/*` | every tool on one server |
| `github/get_*` | tools on a server whose names start with `get_` |
| `*/read*` | tools on any server whose names start with `read` |
| `*` | everything |
| `cmd/gh` | the `gh` program in an agent's shell (`cmd/git*`, `cmd/*` work the same way) |
| `site/github.com` | a website a browser extension may use, subdomains included (`site/*` is every site); see [browser extensions](#browser-extensions-sitehost) |
| `site-off/chase.com` | a website an assistant in the browser is kept off; `site-read/mail.google.com` is one it may only look at (`site-read/*`: every site). See [Tab Guard](tab-guard.md) |

Tools are named `<server>/<tool>`. Server names are the names in `botrbac servers list`. An agent's own
tools (see [hooks](#an-agents-own-tools-hooks)) use the agent's name: `claude-code/Bash`, `codex/Bash`, `cursor/Shell`.
Once a terminal syncs, the tools it saw are offered as tick boxes on the role page. A bare word such as
`gh` is refused with a hint: to allow the gh command, use `cmd/gh`.

Built-in roles: **Read-only**, **Full access** and **No tools**. A terminal whose role is deleted gets **No
tools** until you give it another role. Each role also sets an **offline grace** (1–30 days, below).

Patterns go by tool **names**. Read-only allows tools whose names start with read, get, list or search,
which is not a promise about what a server's tool really does, so check them. It also allows Claude Code's
Read, Grep, Glob and LS (and Cursor's Read and Gemini CLI's glob), which can read any file the computer's
user can except botrbac's login file and signing key (see **Protected files** below),
and ToolSearch, which Claude Code uses to load the MCP tools it holds back until needed (without it, no
MCP tool can be used). Roles limit which tools run, not which files those tools touch.

## Narrower roles for one run: `--role`

```
botrbac run --role reviewer -- claude
```

starts the agent in a **session** whose tools are the intersection of the terminal's role and `reviewer`.
To type it the way you start the agent anyway, add this to your shell's startup file:

```
eval "$(botrbac shell-init)"          # bash or zsh
botrbac shell-init --shell fish | source
```

Then `claude --botrbac --role reviewer`, `codex --botrbac --role reviewer` and so on run through
`botrbac run`. Without `--botrbac` the agent starts exactly as before. `--agents a,b` picks which commands
to wrap.

- The session id travels in `BOTRBAC_SESSION`, which every process the agent starts inherits: subagents,
  `codex exec`, scripts and gateways. A session started inside another one gets the intersection again, so
  it can only **narrow**; asking for a wider role changes nothing. `botrbac run` says so when it starts inside
  another session, and `botrbac roles` shows the roles the current run is narrowed to.
- Subagents running inside the agent's own process share its connection and so its role.
- This relies on the agent keeping `BOTRBAC_SESSION`. An agent that can run shell commands could start
  `botrbac gateway` without it and get the terminal's own role (never more). If that matters, make the
  terminal's role itself narrow, or block the agent's shell tool with the hook below.
- `--task "fix the flaky login test"` says what the session is for. It is recorded only sealed, with
  [Record commands](#record-commands) on, and shown on the session page.
- **Terminal → Activity** links each call to its session. The session page shows the tree of sessions
  started under it and lets you **revoke** it, which blocks it and everything under it the next time the
  terminal checks in (about a minute while online). A session can be revoked, and its page opened, even
  after its rows have aged out of the log.

## An agent's own tools: hooks

The gateway sees MCP tools. An agent's built-in tools (shell, file edits, web fetch) never go through MCP,
so they are checked by the agent's pre-tool hook calling `botrbac check`:

```
botrbac hooks install claude-code          # this project's .claude/settings.json
botrbac hooks install claude-code --user   # every project
botrbac hooks install codex --user         # also gemini, cursor
```

This adds a `PreToolUse` hook that runs `botrbac check --agent claude-code --block-unguarded` before every
tool call. The call is checked as `claude-code/<Tool>`, so give roles the tools you want, such as
`claude-code/Read`, `claude-code/Edit` or `claude-code/*`. With `--block-unguarded`, MCP tools that do not
come through `botrbac gateway` are blocked; pass `--allow-unguarded` to check them as `<server>/<tool>`
instead. The check reads only files on the computer, so it adds about 0.2 s to a tool call (most of it
Python starting up).

Claude Code also gets `UserPromptSubmit`, `PostToolUse` and `PostToolUseFailure` hooks running the same command.
`botrbac check` reads `hook_event_name` from the payload: `PreToolUse` (or no event) is the check above;
the other three only record a row, always exit 0 and print nothing, so they never block or add text to
the conversation.

- **UserPromptSubmit** writes a `prompt` row: no tool, the prompt's id, and the prompt itself sealed
  (only with [Record commands](#record-commands) on).
- **PostToolUse** and **PostToolUseFailure** write a `result` row: the tool, the call's `tool_use_id`,
  `outcome` (`ok` or `error`), and the exit code, duration and result size in bytes when the agent sends
  them. Never the result itself. From the second failure in a row of the same call, also `repeat`
  ([A call that keeps failing](#a-call-that-keeps-failing)).

Every hook row also keeps the agent's own ids, so the Activity page can tie a prompt to the calls it led
to and each call to its result (a row's prompt and agent-session links show only those rows, and exports
carry the ids): `agent_session_id` (the agent's session; Bot RBAC's own `session_id` is the
`botrbac run` session), `prompt_id`, `tool_use_id`, `agent_id`, `agent_type` and `parent_agent_id` (for
subagents), plus `permission_mode` and `cwd`. Codex's `turn_id` and Cursor's `conversation_id` and
`generation_id` are read too. At `PreToolUse` the row also gets the git checkout in `cwd`: `repo` (the
`origin` remote as `host/owner/name`, with any user name, token and scheme taken out), `branch` and `head`
(the commit). git gets about a second, the answer is cached for a few seconds in `git-cache.json`, and a
failure just leaves them out; it never changes the decision. `botrbac hooks remove` takes all four out.

MCP tools that go through `botrbac gateway` (`mcp__botrbac__…`) get the same ids. The hook does not write a
row for them (the gateway's row is the record of the decision, so each call is counted once); it leaves the
ids in `handoff.db` in the Bot RBAC folder (readable by you only, like `audit.db`), with the tool's name and a
sha256 of its arguments, never the arguments. The gateway takes them for its row: by the call's own id when
the agent sends it in the request's `_meta` (Claude Code's `claudecode/toolUseId`), otherwise the oldest
entry for the same tool and the same arguments whose call id (if both have one) is the same. Nothing
looser: a call that matches neither is logged without ids rather than with another agent's. A client that
sends no call id can still swap two helpers' ids when they make the same call with the same arguments
within two minutes, as entries are then taken oldest first. Entries are deleted when used and expire after two minutes. They never change a decision: with none, the gateway logs the call without
the ids, as before. `transcript_path` is never kept.

Each install keeps the rest of the file, backs it up first (`<file>.botrbac-backup-<time>`), changes
nothing when run again, and refuses to touch a file it cannot parse. `botrbac hooks remove <agent>` takes
out only botrbac's entry. Without `--user` the file is the project's (`.codex/`, `.gemini/`, `.cursor/`).

| Agent | File (`--user`) | Event | Tools are checked as | Answer |
| --- | --- | --- | --- | --- |
| Claude Code | `~/.claude/settings.json` | `PreToolUse` | `claude-code/Bash`, `claude-code/Edit`, … | exit 2 blocks |
| Codex CLI | `~/.codex/hooks.json` | `PreToolUse` | `codex/Bash`, `codex/apply_patch`, … | exit 2 blocks |
| Gemini CLI | `~/.gemini/settings.json` | `BeforeTool` | `gemini/run_shell_command`, `gemini/write_file`, … | exit 2 blocks |
| Cursor | `~/.cursor/hooks.json` | `beforeShellExecution`, `beforeMCPExecution`, `beforeReadFile` | `cursor/Shell`, `cursor/Read`, MCP tools | JSON `permission` |

What each agent sends and needs, and how sure we are (formats checked November 2026; the comment at the
top of `src/botrbac_cli/agents.py` has the details):

- **Codex CLI** ([hooks docs](https://developers.openai.com/codex/hooks), and the hook engine in
  `openai/codex` under `codex-rs/hooks`). Same shape as Claude Code: `{"hooks": {"PreToolUse": [{"matcher":
  ".*", "hooks": [{"type": "command", "command": …}]}]}}`, the payload has `tool_name` (`Bash`,
  `apply_patch`, `mcp__<server>__<tool>`) and `tool_input`, and exit 2 with the reason on stderr blocks.
  **Codex skips a new or changed hook until you trust it**: run `/hooks` in Codex after installing.
  `[features] hooks = false` in `config.toml` switches hooks off; doctor reports that. Confident: read
  from Codex's source.
- **Gemini CLI** ([hooks reference](https://geminicli.com/docs/hooks/reference/)). A `BeforeTool` entry in
  `settings.json` with `matcher` `.*`, `name` `botrbac` and a 60 s `timeout`. MCP tools arrive as
  `mcp_<server>_<tool>` and are checked as `<server>/<tool>` (the name is split at the first `_` after
  `mcp_`, as Gemini does, so keep `_` out of server names). A call is left to the gateway only when the
  payload's `mcp_context` names the server exactly `botrbac`; without `mcp_context` such a call is blocked. Exit 2 blocks; **any other non-zero exit only
  warns and lets the tool run**, which is why every error in `botrbac check` exits 2. `hooksConfig.enabled:
  false`, or `botrbac` in `hooksConfig.disabled`, switches it off; doctor reports that. Confident: from
  Gemini's own docs.
- **Cursor** ([hooks docs](https://cursor.com/docs/hooks)). Cursor is closed source and its docs could not
  be fetched while this was written, so this follows its docs as quoted by third-party guides. Less sure.
  `{"version": 1, "hooks": {"beforeShellExecution": [{"command": …, "failClosed": true}], …}}`. The shell
  event sends `command` at the top level, checked as `cursor/Shell` (and `cmd/<program>`); the read event
  sends `file_path`, checked as `cursor/Read` (the file's content in the payload is never read or kept);
  the MCP event sends `tool_name`, `tool_input` as a JSON string, and the server's `url` or `command` but
  not its name, so the server is named after the url's host or the command's program (`npx -y
  @modelcontextprotocol/server-github` is `server-github`), and only a server whose command is the gateway's own
  (`botrbac gateway`) is treated as the gateway; one merely called `botrbac` is checked as
  `botrbac-upstream/<tool>`. Cursor reads the answer from stdout, `{"permission": "allow"}` or `{"permission": "deny",
  "user_message": …, "agent_message": …}`, so `botrbac check --agent cursor` always prints JSON and exits
  0. Cursor lets an action go ahead when a hook crashes unless the entry has `failClosed`, which the
  installer sets. If your Cursor version ignores `failClosed`, a missing botrbac lets calls through.

### Shell commands: `cmd/<program>`

An agent runs `gh pr list` through its shell tool, which the hook sees as one call to `claude-code/Bash`:
all of the shell or none of it. To allow some programs only, add `cmd/` patterns to the role:

```
claude-code/Bash
cmd/git
cmd/gh
```

When any role in force has a `cmd/` pattern, a shell call is allowed only if the shell tool itself is
allowed **and** every program in the command is allowed as `cmd/<program>`. The shell tools are Claude
Code's `Bash`, Codex's `Bash` (and `shell`), Gemini CLI's `run_shell_command` and Cursor's `Shell`
(`SHELL_TOOLS` in `src/botrbac_cli/shellcmd.py`). Any other tool of the agent's own that is handed a
`command` (a background or PowerShell runner, say) is checked the same way, so a tool this list does not
name is not a way around `cmd/`. A tool that takes its command under another name (`script`, `cmd`) is
not read this way: it is allowed or blocked as a whole, by its own name. A role with no `cmd/` patterns works exactly as before. `*` and `*/read*`
never count as `cmd/` patterns.

The command is read conservatively. It is split on `;`, `&&`, `||`, `|`, `&` and new lines; each part's
program is its first word after `VAR=value` assignments (and see [below](#programs-that-run-anything) for
what this cannot hold). A wrapper
(`sudo`, `env`, `time`, `nohup`, `xargs`, `command`, `exec`, `nice`, `ionice`, `setsid`, `stdbuf`,
`timeout`, `flock`, `taskset`, `unbuffer`, `systemd-run`, `pkexec`, `doas`, `chroot`, `busybox`,
`chronic`) must be allowed itself **and** so must the program it runs: `sudo gh` needs `cmd/sudo` and `cmd/gh`, and `timeout 5 gh` needs
`cmd/timeout` and `cmd/gh`. A form of these that botrbac cannot follow is blocked (`flock FILE -c '…'`,
`taskset -p`, `systemd-run -p …`, `doas -s`, an option after `timeout`'s time). The call is **blocked** when the command uses
`$(…)`, backticks, `<(…)`, `>(…)`, `eval`, `bash -c`/`sh -c`, a `( … )` subshell, shell control flow
(`if`, `for`, `while`, `case`, `!` …), a variable as the program, or anything else it cannot read; the
reason says why. Also blocked: heredocs (`<<`, `<<-`; `<<<` is fine), ANSI-C and locale quoting (`$'…'`,
`$"…"`), quotes inside `${…}`, and every expansion that can evaluate a variable's value as code:
`$[…]`, `$x[…]`, and any `${…}` other than `${NAME}`, `${#NAME}` and the plain substitution and trimming
forms (`${NAME:-text}`, `${NAME%.txt}`, `${NAME//a/b}` …), so offsets (`${x:1}`), subscripts, `${!x}`,
`@` operators (`${x@P}`) and zsh flags (`${(e)x}`) are blocked. A word that holds `$(` or a backtick
after its quotes and backslashes are removed is blocked too, unless that text is inert:

- **Single quotes:** bash never expands what is inside them, so `echo 'cost: $(5)'` and
  `grep -n '$(' src` are read as plain text. This applies only to real single quotes, not to a `'`
  inside double quotes or after a backslash.
- **Claude Code's commit message:** `git commit -m "$(cat <<'EOF'`, the message, a line holding only
  `EOF`, then `)"`. The heredoc marker is quoted, so nothing in the message is expanded, and the only
  thing that runs is `cat`, which the role must allow (`cmd/cat`) along with `cmd/git`. Any other shape
  (an unquoted marker, anything after `cat`, text after the closing `EOF` line) is blocked as before.
  So is a message with a line that starts with the marker but is not exactly it (`EOFs are fixed`,
  `EOF ` with a trailing space): inside `$(…)` bash 5 can end the text at such a line and run the rest
  of it. Reword that line, or use another marker.
  The message must also read the same to bash before 4.0 (macOS's `/bin/bash`), which scans it as shell
  text to find the closing `)`: no `$`, backticks or backslashes, and balanced quotes and parentheses
  (`Fix it (#123)` is blocked, since that scan may read `#123)` as a comment). For such a message, put
  it in single quotes: `git commit -m 'Fix it (#123)'`.

Inert text is still blocked when it could be kept or run: in an assignment (`X='$(…)'`,
`env 'BASH_ENV=$(…)'`, `PS4='$(…)'`), or in a command that starts a shell or any shell builtin except
`echo`, `true`, `false` and `pwd`. The shell reads a builtin's arguments itself and some evaluate them
(`test -v 'a[$(…)]'`, `let`, `read`); an external program such as `git` or `grep` only receives the
text. For the same reason a variable (`$name`, `${name}`) is blocked in a command that starts a shell
builtin other than those four and `cd`: its value is only known when the command runs, and can hold
such text built so it never appears in the command (`test -v "$v"`, `printf -v "$v"`). Write the value out.
The shell also evaluates some values as arithmetic, and arithmetic runs a `$(…)` found in a subscript,
even one built at run time so that it never appears in the command. So these are blocked too: assigning
anything but a plain number to one of the shell's integer variables (`OPTIND`, `RANDOM`, `SRANDOM`,
`HISTCMD`, `SECONDS`, `COLUMNS` and the rest of bash's and zsh's; `COLUMNS=120 gh …` is fine), `declare`,
`typeset`, `local`, `export` or `readonly` with an attribute other than `-a -A -f -g -l -p -r -t -u -x`
(so not `-i` or `-n`), `let`, zsh's `integer` and `float`, and handing a builtin other than `echo`,
`true`, `false`, `pwd` and `cd` a subscript (`read 'a[x]'`, `unset 'a[x]'`, `test -v 'a[x]'`) or a
variable the shell evaluates or runs later (`read OPTIND < f`, `read PS4 < f; set -x`, `PATH`, `HOME`,
the prompt variables): the value can come from a file, so nothing in the command shows it. A wrapper's
options must be plain words: an option or option value with `$`, a glob, braces or a leading `~` is
blocked, since the shell could turn it into more words and move which one is the program
(`env -u{X,} ls touch f` runs `touch`). `xargs -I {}` is fine. Only `env`, `sudo` and `time` take
`NAME=value` before the program (`xargs X=1 ls` runs a program called `X=1`). A redirect to
`/dev/tcp/…` or `/dev/udp/…` is blocked, because bash opens a network connection for it itself; so is
a redirect whose target starts with a variable or `~` (`> "$out"`, `> ~/x`), since `HOME` or the
variable could point there. A target such as `out/$name.log` or `/tmp/$x` is fine, and so is `<<<`.
A `#` at the start of a word starts a comment to the end of the line,
as in bash, and the lines after it are still checked. A number is a file descriptor only when it touches
the redirect (`2>f`); in `2 >f`, `2` is the program. An MCP server named `cmd` is checked as
`cmd-upstream/<tool>`, so it can never match `cmd/` patterns. The row's reason names programs only; the command itself is recorded
only with [Record commands](#record-commands) on, and then sealed.

**A program named by a path.** `cmd/git` means the git this computer has: `git`, or the same name in a
system folder (`/usr/bin/git`, `/usr/local/bin`, Homebrew's and similar) or in one of the folders under
your home that agents may not write to (`~/.local/bin`, `~/bin`, `~/.cargo/bin`, `~/go/bin` …;
`HOME_FOLDERS` in `src/botrbac_cli/envvars.py`). `./git` or `/tmp/x/git` is blocked: a file the agent
made could be anything. A script only the project has is checked by its own name, so `./gradlew` needs
`cmd/gradlew` and `scripts/test.sh` needs `cmd/test.sh`, whatever is in it and whichever folder it is in.
So does a program that runs anything anyway (`.venv/bin/python` needs `cmd/python`).

**Variables that choose the program** are blocked in front of a command, with `env`, `export` or
`declare`, on their own, or read into (`read HOME < f`): `HOME`, `XDG_…`, `LD_…`, `DYLD_…`, `BASH_ENV`,
`ENV`, `IFS`, `LESSOPEN`, `GH_CONFIG_DIR`, `TAR_OPTIONS` and others that programs take a config, a library
or a command from. This part is a list of what is blocked, since programs make up names of their own
(`DEBUG=1`, `NODE_ENV=test`, `API_URL=…` are fine), so a program with an unusual variable of this kind can
be missed. `PATH` may keep what it has and add folders agents cannot write to:
`export PATH="$HOME/.local/bin:$PATH"` passes, `PATH=/tmp/x:$PATH` does not. An interpreter's own
(`PYTHONPATH`, `NODE_OPTIONS`, `PERL5OPT`, `RUBYOPT` …) pass only in front of a program that runs
anything anyway: `PYTHONPATH=src python3 x.py` works, `PYTHONPATH=src git status` does not.

**git** runs programs that its command line, config and environment name, so it is held to lists of what is
known to be harmless (`src/botrbac_cli/gitcmd.py`):

- *Commands:* the everyday ones and the plumbing that only touches the repository. Those that exist to run
  a program or a transport are blocked whatever the role lists: `filter-branch`, `difftool`, `mergetool`,
  `send-email`, `credential`, `maintenance`, `hook`, `fetch-pack`, `send-pack`, `remote-ext`, `shell` and
  the like, `bisect run` and `submodule foreach`. Any other name is a program or an alias of its own:
  `git lfs` needs `cmd/git-lfs`, an alias `git st` needs `cmd/git-st`. List an alias only if you know
  what it runs.
- *Settings* (`-c`, `--config-env`, `clone -c`, `git config`): `user.*`, `color.*`, `push.*`,
  `init.defaultBranch`, `http.extraHeader` and others that name no program. A setting not on the list is
  blocked, so a new one in git is too. `core.pager=cat`, `core.editor=true`, `core.hooksPath=/dev/null`
  and a few more pass with that value only.
- *git's own options:* `-C`, `--no-pager` and other plain ones. `--git-dir`, `--work-tree`, `--bare` and
  `--exec-path=…` are blocked: another repository brings its own config and hooks.
- *Variables:* `GIT_AUTHOR_NAME`, `GIT_TERMINAL_PROMPT` and others known to be harmless; any other
  `GIT_…` is blocked. `GIT_EDITOR`, `GIT_SSH_COMMAND`, `EDITOR`, `PAGER` and the like are read as a command,
  whose programs the role must allow: `GIT_EDITOR=true git rebase --continue` needs `cmd/true`.
- *Options that name a program* are blocked however far they are written out (`--upload-pack`,
  `--upload-pac`, `--receive-pack`, `--exec`, `rebase -x`, `grep -O`, `--ext-diff`, `--textconv`,
  `clone --template`), and so are `--separate-git-dir` and addresses that start one (`ext::…`, any `name::…`). `merge -s NAME`
  with a strategy git does not know needs `cmd/git-merge-NAME`.

A word the shell could turn into an option (`git fetch $X`, `git -C $dir`) is blocked; `git -C "$dir"` is
fine, and so is a variable set to fixed text in the same command.

git also reads the config and hooks of the repository it runs in. An agent cannot write a `.git` folder's
config or hooks ([below](#what-it-can-and-cannot-guarantee)), but it can lay out a *bare* repository (`HEAD`, `config`,
`objects/`, `refs/`) as ordinary files. botrbac looks for one in the folder git runs in and in local
addresses (`git push ./x`), and blocks the call when its config or hooks would run something. A repository
that appears only while the command runs (`git checkout x && cd planted && git status`) is not there to be
seen, so also set `git config --global safe.bareRepository explicit`, which stops git from using such
folders on its own; `botrbac doctor` says so when it is missing.

**Options of other programs.** For `find`, `fd`, `tar`, `rsync`, `scp`, `sort`, `split`, `sed`, `rg`, `ag`,
`ack`, `bat`, `man`, `less`, `curl`, `wget`, `zip`, `tcpdump` and `gh`, an option that starts a program is
read or blocked: `find . -exec rm {} \;` needs `cmd/rm`, `rsync -e ssh` needs `cmd/ssh`,
`tar --to-command=…`, `tar --checkpoint-action=…`, `sed 's/a/b/e'`, `sed`'s `w` and `curl -K` are blocked.
`gh alias set`, `gh extension install` and `gh codespace` are blocked, and an extension or alias
(`gh dash`) needs `cmd/gh-dash`. Under `xargs` such a program needs a closing `--`
(`xargs grep` is fine, `… | xargs sed -i s/a/b/ --`), since a file name could be an option. Programs that are
not in this list are checked by name only.

#### Programs that run anything

Some programs run whatever they are given: `npm`, `npx`, `node`, `python3`, `uv`, `pip`, `make`, `cargo`,
`go`, `docker`, `ssh`, `awk`, `bash`, `vim`, test runners and build tools (`src/botrbac_cli/runs.py` has the
list). **A role that allows one of them allows anything**: an agent can write a script and run it with
`node`, or put a command in `package.json` and run `npm test`. botrbac does not pretend to check them.
`botrbac doctor`, `botrbac roles` and the role page name the ones your role lists. The template “Coding,
limited shell” includes `npm`, `node`, `python3` and `uv`, because most work needs them; “Coding, strict
shell” leaves them out.

Even without them, `cmd/` limits which programs an agent starts from its shell. It is not a sandbox:

- Hooks and filters you set up in a repository run on git commands (husky and pre-commit keep the scripts
  as ordinary project files, which an agent can edit).
- Programs outside the lists above are trusted by name.
- A repository unpacked from an archive with its `.git` (by a `tar` or `unzip` the role lists) brings its own
  config and hooks, and botrbac takes it for yours.
- An agent that runs as root can replace programs in ways a hook does not see.

For a limit the operating system enforces, use your agent's own sandbox, or see the
[sandbox VM prototype](sandbox-vm.md).

#### Another agent's hook

For an agent botrbac does not set up, make its pre-tool hook run `botrbac check --agent <name>` with the
tool call as JSON on stdin (it reads `tool_name`, `toolName`, `tool` or `name`). Exit code 0 allows and 2 blocks, with
the reason on stderr; any error inside the check also exits 2. So does a check that
takes over 15 seconds (a very long call, a disk that does not answer): most agents let a call through when
its hook runs out of the time they give it, 60 seconds or so, and the check ends itself before that. `--format json` prints
`{"decision": "allow"|"deny", "reason": …}` and always exits 0, so a caller using it must read
`decision`. `--tool NAME` skips stdin.

The hook command uses botrbac's full path. If that file is removed, the agent cannot run the hook, and most
agents (Claude Code included) then let the call go ahead: run `botrbac doctor` after moving or reinstalling
botrbac. The hook refuses an agent's own attempt to uninstall, reinstall, change or remove it (see Protected files below). MCP tools named `mcp__botrbac__…` are left to the gateway, which checks them itself. The name
alone is not enough: the hook reads the agent's MCP config files (the ones `botrbac doctor` reads, plus
`.mcp.json` in the working folder) and the list of tools the gateway last offered. A call is treated as going
around the gateway, and checked as `botrbac-upstream/…`, when a server called `botrbac` there runs something
other than `botrbac gateway`, when the name belongs to another server such as `botrbac__x`, or when the
gateway never offered a tool with that name. A server the agent gets from somewhere those files do not show
(a plugin, a command-line flag) is not seen by the first two checks.

## Browser extensions: `site/<host>`

An AI browser extension such as Claude in Chrome talks to its own service. Nothing it does passes the
gateway or a hook, so a role's tool patterns do not reach it. A role limits it with website rules
instead. A role with none of them limits nothing in the browser.

| Pattern | On the role page | Meaning |
| --- | --- | --- |
| `site-off/chase.com` | Never on these sites | The assistant is kept off the site and its subdomains (`site-off/*`: every site) |
| `site-read/mail.google.com` | Look only on these sites | It may read there, not send or change anything (`site-read/*`: every site) |
| `site/github.com` | Hold assistants to a few sites | Once a role has any of these, every other site is off (`site/*` leaves every site open) |

The role page has a section for them, **Assistants in the browser**; typed as patterns they work the
same. `site-off/` wins over `site/`.

Two things on the computer enforce them, and they work together:

- **[Tab Guard](tab-guard.md)**, an extension that ships with `botrbac` (`botrbac tab-guard install`). It
  handles all three kinds, shows a bar in the tab, and sends what it blocked to Activity. You load it
  yourself and can turn it off. It limits what an assistant does through the tabs it drives, not what its
  extension does in the background.
- **A Chrome policy** (`botrbac chrome-policy`, below). Chrome itself refuses one named extension on
  `site-off/` sites and outside the `site/` list. It needs an administrator to install and to change. It
  cannot do look only, and records nothing. It is the one that holds against the extension itself:
  its background requests and its scripts in other tabs are refused on those sites too.

### The Chrome policy

On the computer:

```
botrbac sync
botrbac chrome-policy
```

It prints the policy for Claude in Chrome and, underneath, how to install it. With `site/` patterns every
site is blocked for the extension except the ones named; with only `site-off/` patterns just those sites
are blocked. A host covers its subdomains. A role with neither has no policy: the command prints none and
says so.

| | |
| --- | --- |
| **Linux** | `botrbac chrome-policy \| sudo tee /etc/opt/chrome/policies/managed/botrbac.json >/dev/null` |
| **macOS** | `botrbac chrome-policy --out botrbac.mobileconfig`, open the file, approve it in System Settings under Device Management |
| **Windows** | `botrbac chrome-policy --out botrbac.reg`, open the file as an administrator |

Restart the browser and look at `chrome://policy`: `ExtensionSettings` should be listed. You install it,
not an agent: each of these places needs an administrator, which is what keeps an agent, or the extension,
from changing it.

- `--extension ID` limits another extension (repeat it for several; `*` is every extension). The id is the
  32 letters in the extension's Chrome Web Store address.
- `--browser chromium`, `edge` or `brave` writes for that browser.
- `--format json`, `mobileconfig` or `reg` picks the file kind; the default is this computer's.

**What a blocked site means.** Chrome refuses the extension's scripts, its debugger (how these extensions
click, type and read a page) and its screenshots there, and refuses to let its debugger open a blocked
site. If a page on an allowed site moves to a blocked one, the extension loses the tab at that point. This
was checked in Chromium on Linux with a test extension; the macOS profile and the Windows file are made
from the same policy but have not been tried on those systems, and it has not been tried with Claude in
Chrome itself.

**What it does not do.**

- It limits **where** the extension works, not **what** it does there. `site-read/` needs Tab Guard.
- In Chrome's policy an allowed site wins over a blocked one, so a `site-off/` host that sits under a
  `site/` host (`site/google.com` with `site-off/mail.google.com`) cannot be blocked by the policy. The
  command says so when it happens; Tab Guard does keep the assistant off it.
- The extension still sees the address and title of every tab.
- Nothing is recorded: Activity has no rows from the policy.
- The role on the website and the installed policy are two things. After changing the role's sites, run
  `botrbac chrome-policy` and install the result again. On Linux `botrbac doctor` says when they differ.
- Chrome does not combine two files that both set `ExtensionSettings`: one wins. If your computer already
  has that policy from somewhere else, add these entries to it by hand.
- At most 100 sites in each list; Chrome drops the rest.
- An MCP server cannot be called `site`, `site-off`, `site-read` or `tab-guard`, as with `cmd`: one found
  under such a name is checked as `<name>-upstream/…`.

## Offline

The policy (role, roles you may narrow to, revoked sessions) is cached on the computer with the time it was
fetched, signed by the site (see [below](#what-it-can-and-cannot-guarantee)). Without internet the cached policy is used for the role's offline grace, then **every tool is
blocked** until the terminal checks in again. A computer with no cached policy, or no login
(`credentials.json`), blocks everything.

Every decision is written to `~/.config/botrbac/audit.db` and sent when the site can be reached: every
minute from a running gateway, when a gateway or `botrbac run` ends, and on `botrbac sync`. Rows have an id,
so a batch sent twice is stored once. An upload can be answered 409 (another upload from this terminal is
under way) or 429 (the terminal's daily row budget, `TERMINAL_ACTIVITY_ROWS_PER_DAY`, is used up); the
rows wait on the computer and are sent later. Only one sync runs at a time on a computer. **Terminal → Activity** marks rows that were recorded offline and
sent later. Rows are chained as they are written (below), so rows deleted or changed on the computer while
it was offline show up as missing or altered once it syncs.

## What it can and cannot guarantee

Bot RBAC Terminal sees only tool calls that go through `botrbac gateway` or a hook that calls
`botrbac check`. It stops an **agent** from going around your rules. It cannot stop the **person who owns
the computer**: they can edit the agent's config, remove the hook or delete the cached policy.

An agent could try to switch Bot RBAC off from inside, by editing the files it depends on. These layers
cover that, from strongest to weakest:

- **Signed role.** The site signs every policy it sends, and botrbac remembers the site's key from login.
  If the cached role on the computer is edited, every tool is blocked until `botrbac sync` fetches a fresh
  one. The offline grace counts from when the site issued the policy, so editing the saved fetch time does
  not stretch it. A policy issued for another terminal, or older than the newest one this computer has
  seen, is refused too, so an old file with a wider role cannot be put back. Once a key has been seen
  (it is kept in `credentials.json`, `state.json` and `terminal_key.json`, and survives `logout`), or the
  server is `https://botrbac.com`, an unsigned policy is refused. Unsigned policies are used only from a
  self-hosted server that has never sent a key. (Needs `ENCRYPTION_KEY` on the server; computers logged in
  before this pick up the key at their next token refresh. To move a computer to a server without a key
  afterwards, delete `policy_key` from `state.json` and `terminal_key.json` by hand.)
- **Pinned folder.** The hooks and the gateway are installed as `botrbac --home <absolute folder> …`, and
  `--home` wins over `BOTRBAC_HOME`, so an agent that starts a child with `BOTRBAC_HOME` pointing at a
  folder holding a policy it wrote does not change what the installed hook checks. Run `botrbac hooks
  install` and `botrbac wrap` again after upgrading so the entries get `--home`.
- **Protected files.** Whatever the role, a tool call that would change Claude Code's settings
  (`.claude/settings.json`, `.claude/settings.local.json`), `~/.claude.json`, `.mcp.json` (in the project
  or in home), the other agents' hook and MCP files (`.codex/hooks.json`, `.codex/config.toml`,
  `.gemini/settings.json`, `.cursor/hooks.json`, `.cursor/mcp.json`) or botrbac's own folder is refused, as is one that mentions `disableAllHooks`,
  `botrbac hooks remove`, `botrbac login` or `botrbac logout` (only you switch this computer's login;
  any command that names `botrbac` and then `login` or `logout` is refused, so a commit message such as
  `-m "document botrbac login"` is too).
  Paths are followed through symlinks and `..`, and relative paths are read against the agent's own
  working folder. Reading those files is allowed, except botrbac's login file and the terminal's signing
  key (`credentials.json`, `terminal_key.json`). A search or copy that sweeps a folder holding them is
  refused too: the Grep tool, `grep -r`, `rg`, `ag`, `git grep`, `find`, `fd`, `cp -r`, `rsync`, `tar` or
  `zip` over `~`, `~/.config` or botrbac's folder (a search with no folder counts as the working folder).
  The same goes for any read tool that gives file contents back when it is handed such a folder, or a glob
  that starts from one (Gemini CLI's `read_many_files`); tools that give only names back (Glob, LS,
  `list_directory`) may still look. An argument called `pattern`, `query`, `regex`, `content`, `text` or
  `prompt` is read as what the tool looks for, not as a folder.
  Taking botrbac itself out or replacing it is refused as well, since the hook runs that code: `pip
  uninstall`, `uv pip uninstall`, `uv tool uninstall` or `pipx uninstall` of `botrbac` or
  `scoped-drive-mcp`, `pipx uninstall-all` and `uv tool uninstall --all`, and also installing or upgrading
  either name again (with `pip`, `uv` or `pipx`, from any source, `--upgrade` or not, and `pipx
  reinstall botrbac`), `uv tool install --force` or `pipx install --force` of any package (it can replace the
  `botrbac` command), and `pipx upgrade-all`, `pipx reinstall-all` and `uv tool upgrade --all`. Update
  botrbac yourself (see [Which version gets installed](#which-version-gets-installed)). Any change to the
  `botrbac` program (the one the hook's command names and the file it links to), the folders of its code
  (including the Tab Guard extension inside them), the virtual environment it runs from (its
  site-packages, `.pth` files, interpreter and other programs such as its `pip`) and the Python standard
  library it runs on is refused, not only removing them: a Write or Edit, `cp` or `>` over them, `chmod`,
  `truncate`, `sed -i`, `dd of=…`, a link, and `rm` or `mv` of them or of a folder they are in. So is a new
  `.pth` or `sitecustomize.py` in a folder on botrbac's import path. Running `botrbac`, and reading
  any of it, stays allowed. If botrbac runs from a project's own checkout (an editable install), its source
  is protected the same way, so an agent cannot edit botrbac's own code under that hook.
  Like the rest of this check it reads the command's text: a script, or a path that only exists once
  the command runs (see below), still gets past it, so keep `botrbac doctor` in your routine.
  Changing the shell's startup files and git's config is refused too: `~/.bashrc`, `~/.bash_profile`,
  `~/.bash_login`, `~/.bash_logout`, `~/.profile`, `~/.bashrc.d`, `~/.zshrc`, `~/.zshenv`, `~/.zprofile`,
  `~/.zlogin`, `~/.zlogout` (also under `$ZDOTDIR`), `~/.config/fish/config.fish` and `conf.d`,
  `~/.gitconfig`, `~/.config/git/config` (also under `$XDG_CONFIG_HOME`), `~/.config/gh/config.yml` and gh's
  extensions, and in any repository
  `.git/config`, `.git/commondir` (it moves where git takes config and hooks from), anything under
  `.git/hooks`, the to-do list of an unfinished rebase, and a `.git` file or folder itself; the same files in a
  bare repository under any name. A shell runs its startup
  file before the command the hook checked (Codex runs `bash -lc`; Claude Code reads your `~/.bashrc` or
  `~/.zshrc` when a session starts), and git runs what its config names (`core.fsmonitor`, `core.pager`,
  hooks) on an allowed `git status`, so with these open a `cmd/` role would limit nothing. This applies
  to every role, since the file also runs in your own terminal. For the same reason `git config` may not
  write a setting that makes git run a program (`git config core.fsmonitor …`, `git config --global
  alias.x '!…'`, the settings listed under [Shell commands](#shell-commands-cmdprogram)), nor open the
  file in an editor (`git config -e`). Reading them (`cat ~/.bashrc`, `source ~/.bashrc`, the Read tool),
  `git config --get …` and `git config user.name …` stay allowed; ask the person to make such a change.
  An agent's skills, subagents, commands, hooks and plugins are protected the same way: changing
  anything under `.claude/skills`, `.claude/agents`, `.claude/commands`, `.claude/hooks` or
  `.claude/plugins` (in the project, in home or in any other folder), `.codex/skills` or
  `.gemini/commands` is refused. A skill or command can carry shell lines that run when it loads, a
  subagent sets its own tools, a plugin brings hooks and MCP servers, and a new server in `.mcp.json`
  starts unchecked the next time the agent starts. Reading them stays allowed. To have an agent write
  skills, run it outside a limited role, or write them yourself.
  Folders on PATH are protected from new programs: a file the agent puts in `~/.local/bin`, `~/bin`, or
  the other folders under your home that [a program may be named from](#shell-commands-cmdprogram), any
  folder on the hook's PATH under your home or the project (such as a project's `node_modules/.bin`), or any
  other folder on PATH that you can write to without being root (Homebrew's) would run in place of an allowed program of the same name. A
  write, copy, move, link or `chmod` there is refused; running what is there is not. A file named
  like a common program (`git`, `ls`) cannot be written to a system folder either. A project's own
  `bin` or `node_modules/.bin` that is not on PATH is an ordinary folder. Installers that write there
  themselves (`uv tool install`, `npm install -g`, `cargo install`) are not seen by this check.
  A copy that spills a folder's or an archive's contents into your home, the project or a folder above
  a protected file is read name by name: `cp -rT dir ~`, `cp -a src/. .`, `rsync -a dir/ ./`, `tar -x`
  (into `-C DIR` or the working folder), `unzip` (`-d DIR`), `7z x`, `ditto` and `cpio -i`, and also `cp
  x/.bashrc ~`, which lands as `~/.bashrc`. botrbac lists the folder, or the archive (tar and zip), when
  the hook runs; the copy is refused if a name in it lands on a protected file (an agent's settings or
  extensions, a startup file, an existing repository's `.git/config` or hooks, botrbac's files, a folder
  on PATH). It is also refused when botrbac cannot list it (an archive read from a pipe, a format it
  cannot read, more than 20,000 names), with `rsync --delete`, and when another command in the same line
  could change the folder first. `cp -r dir .` (which makes `./dir`), `cp file .` and an archive that
  touches none of these still pass. `gunzip ~/.bashrc.gz` counts as writing `~/.bashrc`. The folder is
  read when the hook runs, so a program still running from an earlier call could change it afterwards.
  A link is followed when the hook reads the call, so making one in the same command as a write through
  it would not be: `ln -s ~/.claude x && cp evil x/settings.json`. Making a link (`ln`, `ln -s`, `link`,
  `cp -s`, `cp -l`, `rsync --link-dest`) to any of these files or folders, to a folder above them, or to
  your home, project or `/` is refused. Links elsewhere (`ln -s ../shared/node_modules node_modules`)
  stay allowed.
  Removing, moving or changing the folders that hold these files (`~/.claude`, `~/.codex`, `~/.gemini`,
  `~/.cursor`, the project's own, botrbac's folder) is refused too, as is `rm` or `mv` of your home or
  project folder. Globs, brace expansion (`settings.jso{n,}`, `{a..c}`), split quotes and `$'…'` quoting
  (`botrba$'\x63'`), `cd DIR && …` and `sh -c` are followed, and a command whose braces make more than about a thousand names, nest too deep to follow, or sit in
  a word over 4,096 characters is refused (write the names out), as is a command with more than about
  20,000 words, not counting a file's text in a heredoc (`cat > a.py <<'EOF'`; use the file tool for a long file); looking (`ls`, `find`,
  `grep`) and `mkdir` stay allowed.
  Text the shell fills in when the command runs is read as far as the command shows it:
  - A variable the command sets itself, once and to fixed text, is read as its value
    (`X=c; tee ~/.bashr$X`, `F=~/.bashrc; tee $F`). So is a loop's variable over fixed words
    (`for f in a b; do rm "$f"; done`), `$(mktemp)` (a new file in the temporary folder), and a variable
    the command never sets that botrbac's own environment has.
  - Any other variable, `${X:-…}`, `$(…)` or backticks inside a word that has text of its own is read as
    "any text", as if you had written `*` there: `tee ~/.bashr$X` and `rm .claude/$f` are refused, and so
    is `echo x > $OUT/settings.json` in a project that has a `.claude/settings.json`.
  - A write to a name that is only such text is refused, since nothing says it is not a protected file:
    `tee $X`, `echo x > "$OUT"`, `rm $(find …)`, `cp a "$DEST"`, `sed -i … $F`, `dd of=$X`,
    `while read f; do rm "$f"; done`. This covers `>` and `>>`, `tee`, `rm`, `mv`, `cp`, `ln`,
    `install`, `rsync`, `truncate`, `dd`, `chmod`, `chown`, `sed -i` and `perl -i`. To get past it,
    write the name out or set the variable in the same command (`F=out.txt; echo x > "$F"`).
    Other commands with such a word (`kill $(pgrep x)`, `cd $(git rev-parse --show-toplevel)`,
    `python $SCRIPT`) pass.
  - The command inside `$(…)` or backticks is read as a command of its own.

  This is still a speed bump, not a wall: a program other than those above that is handed a run-time
  name, a script, or a path built by another program still gets past it.
  A tool whose name starts like a read (`get_…`, `list_…`) but also says it does more
  (`list_and_overwrite`, `get_exec`, `read_and_send`, `view_run`, also `list_commands` and
  `get_script`) is checked as one that can change files.
- **Noticing.** `botrbac doctor` says when the hook is missing or switched off by `disableAllHooks` (or
  Codex's `[features] hooks = false`, Gemini's `hooksConfig`), and each sync tells the site, which marks the
  computer "hook off" on the Terminal page. It also runs the program the hooks start with `--version`
  and says when that is no longer this botrbac (the program or its virtual environment replaced).
- **Coverage.** `botrbac doctor` also lists every agent it finds on the computer (its folder in your home,
  such as `~/.codex`, or its program on PATH) with whether its hook and gateway are in place, and the fix
  for each. Each sync sends a summary, `coverage`: `{"agents_detected": [...], "agents_hooked": [...],
  "hook_off": [...], "unguarded_servers": N}`. The Terminal page shows it per computer, for example
  "Coverage 2/3 agents hooked, 0 unguarded servers", and names the command that hooks the rest. It is
  what the computer says about itself: a hint for you, never used to allow anything.

For a limit on files that does not depend on reading the call's text, see the
[sandbox VM prototype](sandbox-vm.md): the agent runs in a Linux sandbox and every file operation
is checked against file rules.

Extras for stricter setups, outside botrbac: put the hook and gateway in Claude Code's **managed settings**
(an administrator's file the user and agent cannot override, including `disableAllHooks`); add
`permissions.deny` rules for `Edit(~/.claude/**)` and `Edit(~/.config/botrbac/**)`; and run the agent in
Claude Code's sandbox, which keeps its shell from writing its own settings.

### Record integrity and retention

Each row in `audit.db` carries `seq` (1, 2, 3… per computer), `prev_hash` (the previous row's hash, 64
zeros for the first) and `row_hash`: SHA-256 over the row's canonical JSON (sorted keys, no whitespace,
UTF-8, like RFC 8785) without `row_hash`. The hash is taken last, after the sealed command and every other
field are in the row (`src/botrbac_cli/chain.py`). A queue from before this starts at row 1; its older rows
are sent as they were.

The site works each hash out again over exactly what the computer sent, and checks it against the last
row it accepted from that terminal. On **Terminal → Activity** a row that is not `ok` gets a badge:

- **rows missing before**: its seq jumps (`gap`). Rows were deleted on the computer, or have not been sent
  yet; a row that turns up later and links on both sides fills the gap.
- **altered record**: its seq was already used by another row, it does not link to the row before it, or
  its hash does not match its contents (`fork`).
- **unchained**: sent by an older botrbac.

The Terminals page says "record intact", or how many rows are missing or altered. A row sent twice is a
duplicate, not an alarm. Exports include `seq`, `chain` and `row_hash`. A computer that logs in again is a
new terminal on the site, and its chain carries on, so the Terminals page says which row it starts from.

After each batch the site answers with a **checkpoint** for that terminal, `{terminal_id, seq, row_hash,
ts}`, signed with the same key as the policy. The CLI keeps the newest in `state.json`. `botrbac verify`
walks the chain in `audit.db`, fetches the latest checkpoint (or uses the kept one with `--offline`),
checks its signature against the key pinned at login, and says whether the row the site signed is still
here, unchanged. It exits 1 if anything is wrong. If the checkpoint's row was already pruned locally, it
says "Not verified" rather than "Record intact", and exits 1 when fewer sent rows remain than botrbac
keeps. With no rows recorded yet it says "Nothing to verify yet". After `botrbac logout` it still checks
the kept checkpoint, with the site's key that logout leaves in `state.json`. **Terminal → Activity → Checkpoints** downloads every
terminal's checkpoint, with the site's public key, as JSON.

What this shows and what it doesn't. Deleting, reordering or editing rows on the computer breaks the
chain, and the site or `botrbac verify` notices. But code running as the computer's user can still write
new rows that never happened, with a valid chain, as long as it does so before they are sent: the chain
makes removal and changes detectable, not false rows. Once the site has a row, it is out of reach of the
computer. Rows deleted from the end of the queue before they were ever sent are noticed only by the next
row's gap (or not at all, if nothing follows). Anchoring checkpoints in a public transparency log such as
Sigstore Rekor, so that the site itself could not rewrite history unnoticed, is future work.

Each terminal may store at most `TERMINAL_ACTIVITY_ROWS_PER_DAY` rows (default 10,000) per UTC day, and
blocked rows are kept in a list of their own with the same limits, so a flood of allowed rows from one
computer cannot push blocks out of the log. The site keeps rows for `TERMINAL_ACTIVITY_DAYS` (default 180) and at most `TERMINAL_ACTIVITY_MAX_ROWS`
per person (default 20,000), whichever comes first. Old rows are trimmed by when they arrived. The Activity
page shows 100 rows at a time, newest first, with **Older** to go further back through everything
kept. Its filters (computer, agent, blocked only, and the links on a row's Details: one prompt, one agent
session, one helper agent with `?agent_id=`, or every helper one agent started with `?parent_agent_id=`)
are applied as it reads, so they reach the whole log;
one page reads at most 5,000 rows, and when nothing matches in those it offers to look further back.
Exports stream everything kept. Each row is about 1–2 KB (up to about 40 KB with a recorded command), so
raising `TERMINAL_ACTIVITY_MAX_ROWS` costs only storage in your Redis.

Audit rows hold identifiers and decisions: the tool name, agent, role, session, and allow or block. Hook
rows add the agent's own ids (session, prompt, tool call, subagent), the permission mode, the working
folder and its git remote, branch and commit, and for a finished call its outcome, exit code, duration and
result size. These are stored in the clear, like the computer's name. Tool results and the contents of
files read are never recorded. Unless you turn on Record commands, neither is what was sent to a tool, nor
the prompt, nor a `--task`, and a session start records only the program's name.

Why an agent ran something comes only from what you gave it: the prompt it was answering (every call
carries that prompt's id) and the session's `--task`. What the model says about its own command, such as
the one-line `description` Claude Code's Bash tool carries, is never kept. A model can write anything
there, so it would read like evidence without being any.

### Record commands

Turn it on under **Terminal → Activity** to see the exact command each agent ran, secrets included: a
shell tool's command line, another tool's input (for Write, the file it wrote), the MCP arguments the
gateway passed on, and the whole `botrbac run` command line. Blocked calls are recorded too. Each one is
cut at 8,000 characters. It is off until you turn it on, and applies to all your terminals.

With it on, rows also carry:

- the **prompt** you typed, on the `prompt` row (UserPromptSubmit);
- the **task** given with `botrbac run --task "…"`, on the session's start row and its session page;
- `input_digest` (`sha256:<hex>`) and `input_size` (bytes) of the whole command or tool input, taken
  before the 8,000-character cut, so a long input can be matched against a copy you have.

The prompt and the task are sealed like the command and bound to their row, so neither can be moved
onto another row. The prompt travels in its `prompt` row's command field (that row has no other
command); the task is also bound to its field name. Without Record commands none of
them is sent.

You can read it; the agents can't. The site's public key travels in the signed policy. The CLI seals each
command to it (X25519, AES-GCM, bound to the row) before the row is written to `audit.db`, so the queue
on the computer, `botrbac log` and anything else running as you see only ciphertext. Editing the key in
the cached policy breaks its signature, which blocks every tool. The site stores the sealed text and opens
it only to show it to you on the Activity page and in exports. The private key is derived from the
site's `ENCRYPTION_KEY`; change that and earlier commands can no longer be opened.

What this does not do: hide a command from the agent that ran it (it wrote it), or from whoever runs the
site, which can open what it stores. Nor is it proof of what ran: sealing needs only the public key, so an
agent that can run its own code on the computer can write rows with any command it likes, as it could
already write any row. The recorded command is what the computer reported.

Turning it off stops new commands at once on the site (a computer stops sealing them at its next
check-in). Commands already recorded stay, and keep showing to you, until their rows age out of the log
(see [retention](#record-integrity-and-retention)).

### A call that keeps failing

An agent can get stuck: it runs a command, the command fails, and it runs the very same command again,
paying for a model turn each time. AgentSight (Zheng et al., [*AgentSight: System-Level Observability for
AI Agents Using eBPF*](https://arxiv.org/abs/2508.02736), 2025) found such loops by handing a trace of the
agent to a second model. The hook can count them itself, since it sees every call's input and how each one
ended.

When a call fails, the hook counts how many times in a row that same call (same tool, same input) has now
failed, for that agent session and helper agent. Any other call that finishes, or the same call
succeeding, starts the count again. From the second failure the `result` row carries `repeat`, and
**Terminal → Activity** says "The same call failed 4 times in a row."

That only shows it. To stop it, turn on **Stop repeats** under **Terminal → Activity** (Recording,
exports and webhook). The signed policy then carries `repeat_limit` (5), and the check before a call
blocks one that has already failed 5 times in a row. The agent is told to read the error and change the
call or do something else; once any other call has finished, the same call may run again. The block is a
`deny` row with the reason "this same call has failed 5 times in a row". It is off until you turn it on,
and applies to all your terminals from their next check-in.

- It needs result hooks, so today it works with **Claude Code**. Codex, Gemini CLI and Cursor send no
  result to the hook, so nothing is counted for them.
- "The same call" is exact. An agent that adds a space or a comment to the command starts a new count.
  This catches an agent that is stuck, not one that is trying to get around the check.
- The count is kept in `repeats.json` in botrbac's folder as a digest of the call. The command's text is
  not kept there, and only the count leaves the computer.
- Calls an agent makes inside `botrbac vm run` are counted by the sandbox instead
  ([sandbox-vm.md](sandbox-vm.md#which-call-did-what)), and never stopped.

### Who did it: signing and delegation

`botrbac login` makes an Ed25519 key pair for this terminal. The private half stays in
`terminal_key.json` (mode 0600); the public half goes to the site with the token exchange, and the site
keeps it on the terminal. A computer that logged in before keys existed makes one and registers it at its
next token refresh (within an hour while online). A key is registered once and never replaced; to get a new
one, run `botrbac login` again.

Each audit batch is signed: `X-Botrbac-Signature: ed25519=<base64>`, `X-Botrbac-Key-Id`,
`X-Botrbac-Timestamp` and `X-Botrbac-Nonce`. The signature covers the method, the path, the sha256 of the
body, the timestamp, the nonce and the key id (a simplified HTTP Message Signatures, RFC 9421). The site
accepts it for 5 minutes either side of its clock and each nonce once. A terminal with a key must sign: a
missing, wrong, stale or replayed signature gets 401 and the rows stay waiting on the computer. If
`terminal_key.json` is lost, uploads keep failing until you run `botrbac login` again. A terminal without
a key (an older botrbac) is still accepted, and its rows are marked unsigned: until it has a key, anyone
holding its token can send rows as it. The key is registered once, so whoever offers one first wins. A
key added at a token refresh rather than at login is marked "key added at refresh" on the Terminals page
and written to the site's audit log; if that computer was not updated around then, a stolen refresh token
may have added it, so disconnect the terminal and connect it again.

The site sets these on every row it stores, whatever the computer sent:

- `signed`: whether the batch carried a good signature from the terminal's key.
- `subject`: you, the account's email.
- `actor`: who acted for you, shaped like RFC 8693's `act` claim:
  `{"sub": "terminal:t_…", "act": {"sub": "agent:claude-code/<agent id>"}}`.
- `grant`: the role the site has assigned to the terminal and its current policy version when the batch
  arrived (`role`, `policy_version`), plus what the computer says it decided under (`reported_role`,
  `reported_policy_version`). The reported ones are the computer's claim: a session narrowed with `--role`,
  or a policy cached while offline, legitimately differs; a computer that lies can write anything there.

The Activity page shows the chain on each row, for example "you → terminal vm → claude-code (subagent
…1a2b3c4d)", with a signed or unsigned mark. The kind is the row's `agent_type` (for example `Explore`);
"subagent" when the row names a parent (`parent_agent_id`) but no type; "agent" when it has only an
`agent_id`, as some agents id their main loop too. The exports carry the same fields as JSON.

Work handed to a helper agent (a subagent: Claude Code's `Task` or `Agent` tool) shows as one step,
"Started a helper agent". Under it the helper is a thread, like comments under a post: its kind, counts
and how the handoff ended at the top, then what it was asked (the tool's `prompt`, only with Record
commands on, as it is part of the recorded input; never the model's `description`), then every later step
of that helper, its MCP calls through the gateway included, as the replies, oldest first. Click the
thread's head to fold it away. A helper is a row with an `agent_id` and a `parent_agent_id` or `agent_type`. It goes
under the handoff made by its parent (the main agent when it names none) on the same computer, agent
session and prompt, of the helper's kind when the recorded input names it, before the helper's first step
and, once the handoff finished, after its last. Only when exactly one handoff fits. Helpers started
together are told apart as they finish (each handoff ends after its own helper's last step) or by their
kind; until then they are threads after their prompt's steps, with a note saying so. Threads nest at
most 8 deep (a helper's helper's helper ...): a helper that would go deeper is a thread after its
prompt's steps too, with a note saying why, so a long chain cannot break the page. A helper whose
prompt isn't shown (its handoff aged out, or the agent didn't send ids) is a card of its own, labelled as
a helper agent.

### Export and webhook

**Terminal → Activity** exports CSV, JSON lines, or OpenTelemetry logs
(`/terminal/activity/export?format=otlp`): OTLP/JSON with one `resourceLogs` → `scopeLogs` → `logRecords`
entry per row, ready for an OTLP collector's file or HTTP receiver. Attributes follow OpenTelemetry semantic
conventions 1.37.0 where one fits: `gen_ai.tool.name`, `gen_ai.tool.call.id` (from `tool_use_id`),
`gen_ai.conversation.id` (from `agent_session_id`), `gen_ai.agent.id`, `gen_ai.agent.name`,
`gen_ai.operation.name` and `user.email`. The GenAI attributes have Development status in that version, so
their names may still change. Everything else is under `botrbac.*` (`botrbac.decision`, `botrbac.role`,
`botrbac.session_id`, `botrbac.event_id`, `botrbac.chain`, `botrbac.actor`, …). Blocked rows are
`WARN`, errors `ERROR`, the rest `INFO`. Like the other exports, recorded commands appear as text, for
you only.

The **audit webhook** posts each upload's new rows to an https address you set on the same page. Saving it
shows a secret once. Each POST is JSON (`{"v": 1, "type": "botrbac.terminal.audit", "rows": [...]}`) with
`X-Botrbac-Timestamp` and `X-Botrbac-Signature: sha256=<hex>`, the HMAC-SHA256 of `<timestamp>.<body>`
with the secret. Check it, and refuse timestamps more than a few minutes old. Recorded commands are left
out unless you tick "Include recorded commands"; then they are sent as text. Delivery is one try with a
2-second timeout, inside the upload; a failure never fails the upload and shows on the page as the last
delivery. **A row that is not delivered is never sent again**, so treat the webhook as a live feed and the
exports as the record. After 5 failures in a row, delivery pauses for 15 minutes (rows in that time are not
sent), so a dead receiver does not slow every upload; saving the webhook again ends the pause. The address must be https on port 443, with no user, query or fragment, and a name that resolves
only to public addresses (checked again at every delivery). It needs `ENCRYPTION_KEY` on the server.

### Commit trailer

`botrbac trailer install [--repo PATH]` adds a git `prepare-commit-msg` hook to one repository. A commit
made inside `botrbac run` (with `BOTRBAC_SESSION` set) then gets

    Botrbac-Session: https://botrbac.com/terminal/sessions/<id>

so a reviewer can open the session that made it. Nothing is installed unless you run it. Running it twice
changes nothing, and an amend does not add a second trailer. An existing hook is moved to
`prepare-commit-msg.botrbac-orig` and still runs first, with its exit status kept; botrbac's own part never
fails a commit. `botrbac trailer remove` takes the hook out and puts the old one back. The link opens only
for you; anyone who reads the commit sees the site's address and the session id.

## When something isn't working

Start with `botrbac doctor`. Each `✗` line is followed by a `fix:` line with the command to run.

| What you see | What to do |
| --- | --- |
| `botrbac: command not found` after installing | Open a new terminal window, or run `uv tool update-shell` (uv) or `pipx ensurepath` (pipx), so `~/.local/bin` is on your `PATH` |
| `✗ not logged in`, or every tool is blocked with `not logged in` | `botrbac login`, then approve the code in the browser |
| `✗ this terminal was disconnected on the website` (`botrbac status` says the same, and exits 1) | The computer was disconnected on **Terminal → Terminals**, or its login ended. Its saved role still applies offline until the grace runs out. `botrbac login` connects it again |
| `botrbac's credentials.json (…) is damaged`, or the same for `policy.json` or `state.json`; every tool is blocked | The file can't be read. `credentials.json`: `botrbac login`. `policy.json`: `botrbac sync`. `state.json`: rename it (for example to `state.json.damaged`), then `botrbac sync`. The hook blocks every call until then |
| "The code expired before it was approved" | The code is good for 10 minutes. Run `botrbac login` again and approve straight away |
| `✗ no policy cached`, or `offline for more than N days` | `botrbac sync` while online. The role's offline grace sets N ([Offline](#offline)) |
| The agent can read but not edit or run commands | New computers start as **Read-only**. Pick a wider role for the computer on **Terminal → Terminals** |
| One tool you want is blocked | Open **Terminal → Activity** and use the call's "To allow it" link ([what a blocked agent is told](#what-a-blocked-agent-is-told)) |
| `✗ … is not behind botrbac` | Run the `botrbac wrap …` command doctor prints, then restart the agent |
| `✗ <agent> hook is missing` | `botrbac hooks install <agent> --user --allow-unguarded` (`--allow-unguarded` checks MCP tools outside the gateway against the role rather than blocking them; it turns no check off). In Codex, also run `/hooks` once to trust it |
| Hooks stopped working after reinstalling or moving botrbac | The hook holds botrbac's full path. Run `botrbac hooks install <agent> --user` again, then `botrbac doctor` |
| Changed the role on the website, nothing changed here | An online terminal checks in about once a minute. `botrbac sync` fetches it now; `botrbac status` shows the role in force |

## Uninstall

Each step undoes one thing set-up did. Do them in this order so the agent is never left pointing at a
missing program.

1. Take out the hooks: `botrbac hooks remove <agent> --user` for each agent you set up (and without
   `--user` in any project where you installed one).
2. Put your MCP servers back: `botrbac wrap` and `botrbac add-gateway` left the original file next to the
   changed one as `<name>.botrbac-backup-<time>`. Copy the newest backup over the file, or delete the
   `botrbac` server from the agent's MCP settings and add your own servers again. For Claude Code,
   `claude mcp remove botrbac --scope user` removes the gateway.
3. If you added `eval "$(botrbac shell-init)"` to your shell's startup file, delete that line.
4. `botrbac logout`, then **Disconnect** the computer on **Terminal → Terminals** on the website.
5. Remove the program: `uv tool uninstall botrbac` (or `pipx uninstall botrbac`). An install from before
   0.2.0 is named `scoped-drive-mcp` instead (`uv tool list` or `pipx list` shows which you have). Delete
   `~/.config/botrbac` if you no longer want the local activity log.

## Commands

| Command | |
| --- | --- |
| `botrbac login [--server URL] [--new-key]` | Connect this computer (device code approved on the website; default `https://botrbac.com`). A server whose role-signing key differs from the one this computer trusts is refused; `--new-key` accepts it after you confirm at the keyboard, and refuses to run through an agent |
| `botrbac add-gateway --agent A` | Add the gateway to Cursor's, Codex's or Gemini CLI's config (others kept, backed up) |
| `botrbac status` | Account, role, policy age, rows waiting, current session. `--json` prints one JSON object; exit code 1 when not logged in or disconnected on the website (`"disconnected": true`) |
| `botrbac roles [NAME]` | This computer's role and the roles `--role` can use; with a name, that role's patterns. `--json` prints `{"role", "narrowed_to", "roles": [{"id", "name", "patterns", "this_computer"}]}` with every pattern of every role |
| `botrbac servers add/remove/list [--url U]` | The MCP servers the gateway sits in front of. `list --json` prints `{"servers": [{"name", "url"}, {"name", "command", "args"}]}` |
| `botrbac gateway [--agent NAME]` | The MCP server your agent starts. Besides your servers' tools it offers `botrbac__vault_list` and `botrbac__vault_read` when the role allows `botrbac/vault_*` ([Vault](vault.md#from-a-computer-bot-rbac-terminal)) |
| `botrbac wrap <agent> [--user] [--file F] [--dry-run]` | Move an agent's MCP servers behind the gateway |
| `botrbac doctor` | Login (it asks the website, so a disconnected terminal shows as one), policy age, each agent's hook and gateway, servers that bypass Bot RBAC, each with the command that fixes it. `--json` prints `{"ok", "checks": [{"status", "message", "fix"}], "unguarded"}`; exit code 1 when something needs fixing |
| `botrbac run --role R [--task T] [--agent A] -- cmd …` | Run a command in a narrower session |
| `botrbac chrome-policy [--browser B] [--format F] [--extension ID] [--out FILE]` | Print a Chrome policy that limits a browser extension to the role's `site/` and `site-off/` hosts, and how to install it ([browser extensions](#browser-extensions-sitehost)) |
| `botrbac tab-guard install` (`remove`, `path`) `[--browser B]` | Link the [Tab Guard](tab-guard.md) extension to this computer's role, and say where the extension is to load |
| `botrbac shell-init` | Shell functions for `<agent> --botrbac --role R` |
| `botrbac hooks install A [--user] [--allow-unguarded]` | Check the agent's own tools too: `claude-code`, `codex`, `gemini`, `cursor`. Any other agent exits 2 and says how to set its hook up by hand |
| `botrbac hooks remove A [--user]` | Take botrbac's hook out of that agent's file (others kept, backed up) |
| `botrbac check --agent A [--tool T] [--format json] [--block-unguarded]` | The hook adapter (reads the tool call on stdin) |
| `botrbac sync [--retry-rejected]` / `botrbac log [-n N]` | Send waiting rows now (`--retry-rejected` also resends rows the site refused; it says when nobody is logged in or the terminal was disconnected, rather than "Offline") / show the last N rows (20) |
| `botrbac verify [--offline]` | Check `audit.db`'s hash chain and the site's signed checkpoint |
| `botrbac trailer install [--repo P] [--site URL]` / `remove` | Opt-in git hook: `Botrbac-Session:` trailer on commits made in a session |
| `botrbac vm run --rules F [--folder D] [--no-network] -- cmd …` / `vm explain` | Prototype: run an agent in a sandbox that sees files only through rules ([sandbox-vm.md](sandbox-vm.md)) |
| `botrbac vm marks [--folder D]` / `vm marks clear [PATH… \| --all]` | Prototype: the files a sandbox run marked in a folder, and forgetting them ([marked files](sandbox-vm.md#marked-files)) |
| `botrbac --home PATH …` | Use this folder instead of `BOTRBAC_HOME` (installed hooks and the gateway carry it) |
| `botrbac logout` | Forget this computer's login and key (disconnect it on the website too) |
| `botrbac serve [--init] [--check] [--env-file F] [--host H] [--port N]` | Not part of Terminal: runs your own copy of the website and MCP server on this computer. Needs the package's `server` extra ([self-hosting.md](self-hosting.md#run-it-from-the-package)); without it the command says how to install it |

`botrbac log --json` prints one JSON object a line, newest first, with the fields the row was recorded
with (`ts`, `decision`, `tool`, `reason`, …) and `status` (`waiting`, `sent` or `rejected`).

Files live in `$BOTRBAC_HOME`, by default `~/.config/botrbac`: `credentials.json` (mode 0600),
`terminal_key.json` (the terminal's signing key, mode 0600), `policy.json`, `config.json`, `audit.db`,
`handoff.db` (the hook's ids for gateway calls, mode 0600, kept two minutes), `sessions/`, `state.json`,
`git-cache.json` and `repeats.json` (a digest of each agent session's last call and how often it failed
in a row, mode 0600).

## Server side

| Endpoint | Auth | |
| --- | --- | --- |
| `GET /terminal/setup.md` | none | Setup steps for a coding agent, with this site's address, repository and version |
| `GET /terminal/install.sh` | none | The install script, with this site's address, repository (`SOURCE_REPO_URL`) and version |
| `POST /api/terminal/device` | none, rate-limited per address | Start a device login (RFC 8628) |
| `POST /api/terminal/token` | device code or refresh token | Tokens: `brt_at_…` (1 hour), `brt_rt_…` (90 days, rotated); optional `public_key` registers the terminal's signing key once |
| `GET /api/terminal/policy` | terminal access token | Role, roles, revoked sessions, version |
| `POST /api/terminal/audit` | terminal access token, plus a signature once the terminal has a key | Up to 500 rows; tools seen; unguarded servers. Answers with the terminal's signed `checkpoint` |
| `GET /api/terminal/checkpoint` | terminal access token | The terminal's latest signed checkpoint, or `null` |
| `POST /api/terminal/vault/list`, `POST /api/terminal/vault/read` | terminal access token **and** a signature from the terminal's key | The [Vault](vault.md#from-a-computer-bot-rbac-terminal) for an agent behind the gateway: only items whose owner chose this computer |
| `GET /terminal/activity/checkpoints` | signed-in owner | Every terminal's checkpoint and chain state, as JSON |
| `GET /terminal/activity/export?format=csv\|jsonl\|otlp` | signed-in owner | Activity as CSV, JSON lines or OTLP/JSON logs |
| `POST /terminal/activity/webhook` | signed-in owner, CSRF | Set or remove the audit webhook (`url`, `include_commands`, `rotate`, `action=remove`) |

Terminal tokens work only on `/api/terminal/*`, and `/mcp` refuses them. Every key this feature writes
starts with `term:`; roles, terminals, tokens and revocations are signed like OAuth records. Each person's
terminal activity is kept for `TERMINAL_ACTIVITY_DAYS` (180), at most `TERMINAL_ACTIVITY_MAX_ROWS` (20,000)
rows.
