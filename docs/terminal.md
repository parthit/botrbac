# Bot RBAC Terminal

On this page: [In one minute](#in-one-minute) · [Set up](#set-up) ·
[Asking you when something is blocked](#asking-you-when-something-is-blocked) · [Roles](#roles) ·
[Narrower roles for one run](#narrower-roles-for-one-run---role) · [The limits](#the-limits) · [Secret files](#secret-files) ·
[Troubleshooting](#when-something-isnt-working) · [Uninstall](#uninstall) · [Commands](#commands). How commands,
edits and browser extensions are checked: [terminal-reference.md](terminal-reference.md).

**Status: beta.** Self-reviews in [audits/](audits/README.md) found ways for an agent to get around a Terminal role; the ones found are fixed, and [what it can and cannot guarantee](terminal-reference.md#what-it-can-and-cannot-guarantee) lists the limits that remain. See the [maturity table](../README.md#how-mature-each-part-is).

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
- **Built-in roles**: Look only (new computers start here), No limits (nothing blocked), No tools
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
    log -. "sent each minute by the gateway,<br/>after botrbac run, on botrbac sync" .-> site["Bot RBAC website<br/>Terminal → Agent activity"]
    site -. "role refreshed" .-> role
```

A blocked call never runs, and the agent is told why. Both checks read only files on the computer, so
they keep working offline until the role's grace runs out ([Offline](terminal-reference.md#offline)).

## Set up

The **Terminal** page on the website offers two ways: paste one line into your agent, or one into your
terminal. The same steps can be done by hand. Each way ends with you approving one code in the browser.

- **Paste into your terminal:**
  `curl -fsSL https://botrbac.com/terminal/install.sh | sh -s -- --agent claude-code` (or `cursor`, `codex`,
  `gemini`). The script installs botrbac with uv or pipx (installing uv first only when neither is there),
  runs `botrbac login`, adds the gateway to that agent and runs `botrbac doctor`. It also adds that agent's
  hook (`botrbac hooks install <agent> --user --allow-unguarded`), so the agent's own shell and file edits
  follow the role as well. (`--allow-unguarded` does not switch checks off: it means an MCP server added
  without the gateway is checked against the role like any other tool, instead of blocked outright.)
  `--no-hook` leaves it out and `botrbac hooks remove <agent> --user` undoes it.
  A new computer starts as Look only, so with the hook the agent can read but not edit or run commands
  until you give it a wider role. Before installing anything it prints what and from where. If this computer is already logged in to a
  different site, it logs in again to this one. It never uses sudo and can be run again. Read it first at the
  same address: `https://botrbac.com/terminal/install.sh`. It installs the exact version the site names
  ([below](terminal-reference.md#which-version-gets-installed)).
- **Paste into your agent:** `Set up Bot RBAC Terminal for me by following https://botrbac.com/terminal/setup.md`.
  The agent follows [terminal-agent-setup.md](terminal-agent-setup.md) (the same text the site serves).
- **By hand:**
  1. `uv tool install git+https://github.com/parthit/botrbac` (or `pipx install git+…`). The setup steps the
     site serves (`https://botrbac.com/terminal/setup.md`, linked from the **Terminal** page) show this
     command with the site's version added (`…@<commit>`); copy it from there.
  2. `botrbac login`. Open the link it prints, check the code matches, pick a role and approve. It connects
     to `https://botrbac.com` unless you give `--server URL` or set `BOTRBAC_SERVER`; the setup steps show
     the right command for the site you are on.
  3. `botrbac add-gateway --agent claude-code` (it runs `claude mcp add`; run again, it says whether the entry is right), or `--agent cursor`, `codex` or
     `gemini`, which adds the gateway to that agent's file in your home directory, keeps the
     other servers and a backup, and does nothing when it is already there.
  4. `botrbac hooks install claude-code --user --allow-unguarded` (or `cursor`, `codex`, `gemini`): the hook that makes the agent's
     own shell and file edits follow the role. `botrbac handoff accept … -- claude` does not start without it. With it, the agent
     on a new computer can only look until you give the computer a wider role.

Then put MCP servers behind the gateway so their tools follow the role:

- `botrbac servers add github -- npx -y @modelcontextprotocol/server-github` or
  `botrbac servers add notes --url https://…/mcp`, one server at a time (to change one, remove it and add
  it again); or
- `botrbac wrap claude-code` (the project's `.mcp.json`; add `--user` for `~/.claude.json`, including
  servers set for one project), `botrbac wrap cursor`, `botrbac wrap gemini`, `botrbac wrap codex`, or
  `botrbac wrap other --file path/to/config.json`, which moves every server in the file. The original is kept
  as `<name>.botrbac-backup-<time>`. Add `--dry-run` to see what would change.

`botrbac doctor` lists anything that still bypasses Bot RBAC.

### What a blocked agent is told

Every refusal starts with `Blocked by Bot RBAC:` and names the one fix that would work, so the agent
asks you for the right thing:

| The message says | Why | What helps |
| --- | --- | --- |
| `github/create_issue is not in role 'Dev'` … "add github/create_issue to this computer's role" | The computer's role does not list the tool. | Answer when the agent [asks you](#asking-you-when-something-is-blocked), add the pattern, or use the "To allow it" link on **Activity**. |
| `… is not in role 'Reviewer', a role this run was narrowed to with botrbac run --role` | The computer's role allows it; a `--role` does not. The message names the role that refused, not just the innermost one. | Start the run with a wider `--role`, or add the pattern to that role. |
| `running cmd/head is not in role …` "The shell here runs only: git, ls." | A role with `cmd/` patterns does not list that program. | Add `cmd/head`, or the agent runs only listed programs. |
| `botrbac does not check …` / `could not read this command` … "no role change is needed" | The command uses `$(…)` outside single quotes, a loop, a heredoc or similar, which a role with `cmd/` patterns cannot check. | Nothing on the site: the agent runs it again as plain commands. |
| `not logged in` / `offline for more than N days` / `this session was revoked` … "Every tool is blocked until that is fixed" | No usable login, policy or session. | `botrbac login`, `botrbac sync`, or a new run. A wider role changes nothing. |
| `… does not go through the botrbac gateway` | An unguarded server, with the hook's `--block-unguarded`. | You run `botrbac wrap` (an agent may not change its own MCP settings). |
| `a server called botrbac here does not run the botrbac gateway` | A file defines a server called `botrbac` that is not [the real one](terminal-reference.md#which-server-is-the-real-gateway). If you did not write it, it may be trying to get past your role. | Look at the file it names, then do what the message says. |

The audit row's reason, which **Activity** reads, is unchanged.

### Asking you when something is blocked

When the computer's role blocks a call, the agent can ask you about it with the gateway's `ask_permission`
tool. In an agent that can show a form from an MCP server, the question appears in the terminal, with the
exact call, the folder, the programs it runs and the role:

| You choose | What happens |
| --- | --- |
| **Just this time** | That exact call may run once, within 10 minutes. The same tool with any other input, or in another folder, is still blocked. The role does not change |
| **Add to role** | You confirm with one click on the website, and the tool or the programs are allowed from then on |
| **No** | It stays blocked, and the agent is told not to ask about that call again (for a day) |

**Add to role** depends on the role. A built-in role is never changed: the computer moves to a new role copied
from it, such as "Look only (MacBook)", and your other computers stay as they are. One of your own roles is
changed in place, and the page names the other computers that use it. When a role has no shell, the shell is
added together with the programs in the command, so allowing `curl` does not allow every command.

The click on the website is there because a program on the computer could answer the question in the terminal
itself. For one call that is a limited risk; a role change lasts and can reach your other computers.

An agent that cannot show the question gives you a link instead, and the request waits in your **Inbox** (with
a notification, if you turned those on) for a day. After you answer, tell the agent to go on. The website shows
the call itself only with [Record commands](terminal-reference.md#record-commands) on; otherwise it shows the
tool and the programs.

Some blocks never ask, because no answer should lift them: a protected file, a command botrbac cannot read, a
computer on **No tools**, a `--role` the run was narrowed to, and an unguarded server blocked by the hook. A tool
the gateway hides because the role does not list it is not asked about either. It needs both the hook and the gateway, a
connection to the website, and botrbac and the website on a version that has it.

## Roles

**Terminal → Tool roles** on the website. Making a role is mostly ticking boxes:

- **Tools.** Claude Code's own tools and every tool your computers have reported are listed by server.
  Tick the ones the role may use, or use **All**, **Look only** or **None** for a whole server. "Allow
  every tool here, including ones added later" is the `server/*` pattern; without it a tool a server adds
  later stays blocked until you tick it.
- **Programs the shell may run.** Names such as `git gh npm`. Leave it empty and an allowed shell tool can
  run any program (the page says so). `npm`, `node`, `python3` and `uv` run whatever code they are given, so a list
  with one of them keeps habits in check and does not contain an agent.
- **Use on.** Tick the computers that should switch to this role when you save; their agents follow it from the
  next check-in. Unticking changes nothing: to move a computer off a role, pick another one for it on **Terminals**.
- **Events.** What a server sends by itself has a list of its own, **Events from …**
  ([events](terminal-reference.md#events-eventservername)).
- **Templates** (Reviewer, three for coding, two for [Croncierge](croncierge.md)) fill all of that in for a new role.
  Not sure? Start with **Coding** on your own computer.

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
says so when that is less than the days asked for. `src/botrbac_server/terminal/backtest.py` has the rules.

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
| `site/github.com` | a website a browser extension may use, subdomains included (`site/*` is every site); see [browser extensions](terminal-reference.md#browser-extensions-sitehost) |
| `site-off/chase.com` | a website an assistant in the browser is kept off; `site-read/mail.google.com` is one it may only look at (`site-read/*`: every site). See [Tab Guard](tab-guard.md) |

Tools are named `<server>/<tool>`. Server names are the names in `botrbac servers list`. An agent's own
tools (see [hooks](terminal-reference.md#an-agents-own-tools-hooks)) use the agent's name: `claude-code/Bash`, `codex/Bash`, `cursor/Shell`.
Once a terminal syncs, the tools it saw are offered as tick boxes on the role page. A bare word such as
`gh` is refused with a hint: to allow the gh command, use `cmd/gh`.

Built-in roles: **Look only**, **No limits** and **No tools**. A terminal whose role is deleted gets **No
tools** until you give it another role. Each role also sets an **offline grace** (1–30 days, below).

Patterns go by tool **names**. Look only allows tools whose names start with read, get, list or search,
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
- A run keeps the roles it was started with. Making one of them **narrower** on the website also counts for
  runs that are under way, once the computer checks in (about a minute while online). Making one wider does not.
- Subagents running inside the agent's own process share its connection and so its role.
- This relies on the agent keeping `BOTRBAC_SESSION`. When the role lists programs (`cmd/`), a command that sets
  or clears it, or starts an agent or `botrbac` without it, is refused. A program that
  [runs anything](terminal-reference.md#programs-that-run-anything) can still drop it and get the terminal's own
  role (never more), and so can any command under a role that allows the whole shell. If that matters, make the
  terminal's role itself narrow, or block the agent's shell tool with the hook below.
- `--task "fix the flaky login test"` says what the session is for. It is recorded only sealed, with
  [Record commands](terminal-reference.md#record-commands) on, and shown on the session page.
- **Terminal → Agent activity** links each call to its session. The session page shows the tree of sessions
  started under it and lets you **revoke** it, which blocks it and everything under it the next time the
  terminal checks in (about a minute while online). A session can be revoked, and its page opened, even
  after its rows have aged out of the log.

## The limits

- It limits **agents**, not you. Whoever owns the computer can edit the agent's settings or remove the hook.
- It sees only calls that go through the gateway or the hook. `botrbac doctor` lists what does not.
- `cmd/` rules are not a sandbox. A program that can run anything (`python3`, `npm`, `make`) still can once a
  role allows it; `botrbac doctor` and the role page say which of yours do. For a hard boundary, run the agent
  in a container or a virtual machine.
- **Secret files** are hidden only in the sandbox ([below](#secret-files)).
- If the `botrbac` program is missing or removed, most agents skip its hook and let calls through.
- Offline, it uses the last role the site signed until the grace period ends. Then every tool is blocked.

The full list, with what is done about each: [what it can and cannot guarantee](terminal-reference.md#what-it-can-and-cannot-guarantee).

## Secret files

Bot RBAC keeps one list of names that usually hold secrets:

- `.env` and `.env.*`, but not `.env.example`, `.env.sample` or `.env.template`
- private keys: `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`
- `.netrc`, `.npmrc`, `.pypirc`, and everything in `.aws`, `.ssh` and `.gnupg`

| Where | Are they hidden? |
| --- | --- |
| In the [sandbox](sandbox-vm.md), `botrbac vm run` (Experimental) | **Yes**, without any rule. The agent cannot see, read or create them |
| Under a tool role, without the sandbox | **No.** A role says which tools run, not which files they open. An agent that may read can open `.env` |
| botrbac's own login and keys | Refused by the hook under every role |

See what the sandbox would do with a file. This runs nothing, and works without the sandbox's own set-up:

```bash
echo 'fs/read:**' > rules.txt
botrbac vm explain --rules rules.txt .env README.md
```

```
1 file rule from rules.txt
.env: hidden by the built-in rule for secrets (**/.env)
README.md: read by fs/read:**
```

To let the sandbox open one, add its name: `fs/allow-secret:.env.test`. It still needs an `fs/read` or `fs/write` rule.

The list goes by name. A password in `config.yaml` is not hidden anywhere: add `fs/deny:config.yaml` in the sandbox.
Without the sandbox, keep secrets out of folders where an agent works.

## When something isn't working

Start with `botrbac doctor`. Each `✗` line is followed by a `fix:` line with the command to run.

| What you see | What to do |
| --- | --- |
| `botrbac: command not found` after installing | Open a new terminal window, or run `uv tool update-shell` (uv) or `pipx ensurepath` (pipx), so `~/.local/bin` is on your `PATH` |
| `✗ not logged in`, or every tool is blocked with `not logged in` | `botrbac login`, then approve the code in the browser |
| `✗ this terminal was disconnected on the website` (`botrbac status` says the same, and exits 1) | The computer was disconnected on **Terminal → Terminals**, or its login ended. Its saved role still applies offline until the grace runs out. `botrbac login` connects it again |
| `botrbac's credentials.json (…) is damaged`, or the same for `policy.json` or `state.json`; every tool is blocked | The file can't be read. `credentials.json`: `botrbac login`. `policy.json`: `botrbac sync`. `state.json`: rename it (for example to `state.json.damaged`), then `botrbac sync`. The hook blocks every call until then |
| "The code expired before it was approved" | The code is good for 10 minutes. Run `botrbac login` again and approve straight away |
| `✗ no policy cached`, or `offline for more than N days` | `botrbac sync` while online. The role's offline grace sets N ([Offline](terminal-reference.md#offline)) |
| The agent can read but not edit or run commands | New computers start as **Look only**. Pick a wider role for the computer on **Terminal → Terminals** |
| One tool you want is blocked | Tell the agent to [ask you](#asking-you-when-something-is-blocked), or open **Terminal → Agent activity** and use the call's "To allow it" link ([what a blocked agent is told](#what-a-blocked-agent-is-told)) |
| `✗ … is not behind botrbac` | Run the `botrbac wrap …` command doctor prints, then restart the agent |
| `✗ <agent> hook is missing` | `botrbac hooks install <agent> --user --allow-unguarded` (`--allow-unguarded` checks MCP tools outside the gateway against the role rather than blocking them; it turns no check off). In Codex, also run `/hooks` once to trust it |
| Hooks stopped working after reinstalling or moving botrbac | The hook holds botrbac's full path. Run `botrbac hooks install <agent> --user --allow-unguarded` again (leave out the last part only if you did before), then `botrbac doctor` |
| Changed the role on the website, nothing changed here | An online terminal checks in about once a minute. `botrbac sync` fetches it now; `botrbac status` shows the role in force |

## Out of tokens: hand the work over

When your coding agent stops at its usage limit, someone else can go on with the work and send it back:

```bash
botrbac handoff create --to ben@example.com --note "sub() is half done"   # you
botrbac handoff accept ho_abc123 -- claude                                # Ben, in his copy
botrbac handoff return ho_abc123 --changed calc.py --note "Done, tests pass"   # Ben, or his agent
botrbac handoff apply ho_abc123                                           # you
```

`--changed` names a file Ben says he changed, once for each file. `apply` compares that with what came back. Without it
Ben is shown the list and asked whether it is right, and his agent is told to say it. `accept … -- claude` needs [the hook](terminal-reference.md#an-agents-own-tools-hooks), and a role that may edit
and run commands: on a **Look only** computer Ben can run every command himself, but his agent can only read.

Each step shows everything first and asks. To another person, `create` and `return` also print a link: press **Send** or **Send result** there.
Handing work to another person is Experimental. Your files stay as they are until you say yes to `apply`. What is
sent, what is refused and what an agent may do by itself: [Handing work
over](terminal-reference.md#handing-work-over).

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
| `botrbac add-gateway --agent A` | Add the gateway to Claude Code's (by `claude mcp add`), Cursor's, Codex's or Gemini CLI's config (others kept, backed up) |
| `botrbac status` | Account, role, policy age, rows waiting, current session. Without a saved role it says that every tool is blocked. `--json` prints one JSON object (`"policy_age_seconds": null` without a saved role; `"fix"` names the command to run when there is one); exit code 1 when not logged in or disconnected on the website (`"disconnected": true`) |
| `botrbac roles [NAME]` | This computer's role and the roles `--role` can use; with a name, that role's patterns. `--json` prints `{"role", "narrowed_to", "roles": [{"id", "name", "patterns", "this_computer"}]}` with every pattern of every role, or `{"error": "not_logged_in"\|"no_policy"\|"no_such_role", …}` with exit code 1 |
| `botrbac servers add/remove/list [--url U] [--template croncierge]` | The MCP servers the gateway sits in front of. `add` does not replace a server that is already there. `--template` also has agents act there only [under their own name](terminal-reference.md#sender-names). `list --json` prints `{"servers": [{"name", "url"}, {"name", "command", "args"}]}` |
| `botrbac gateway [--agent NAME]` | The MCP server your agent starts. Besides your servers' tools it offers `botrbac__vault_list` and `botrbac__vault_read` when the role allows `botrbac/vault_*` ([Vault](vault.md#from-a-computer-bot-rbac-terminal)), and always `botrbac__ask_permission` ([asking you](#asking-you-when-something-is-blocked)) |
| `botrbac listen [--server S] [--event E] [--arguments JSON] [--agent NAME]` | Print the [events](terminal-reference.md#events-eventservername) your servers send and the role allows, one JSON line each, until Ctrl-C |
| `botrbac wrap <agent> [--user] [--file F] [--dry-run]` | Move an agent's MCP servers behind the gateway |
| `botrbac doctor` | Login (it asks the website, so a disconnected terminal shows as one), policy age, each agent's hook and gateway, servers that bypass Bot RBAC, each with the command that fixes it. `--json` prints `{"ok", "checks": [{"status", "message", "fix"}], "unguarded"}`; exit code 1 when something needs fixing |
| `botrbac run --role R [--task T] [--agent A] -- cmd …` | Run a command in a narrower session. Ctrl-C goes to the command (an interrupt from elsewhere, such as `kill -INT`, ends it after 3 seconds), and its exit code is returned (126: it could not be started, 127: not found) |
| `botrbac chrome-policy [--browser B] [--format F] [--extension ID] [--out FILE]` | Print a Chrome policy that limits a browser extension to the role's `site/` and `site-off/` hosts, and how to install it ([browser extensions](terminal-reference.md#browser-extensions-sitehost)) |
| `botrbac tab-guard install` (`remove`, `path`) `[--browser B]` | Link the [Tab Guard](tab-guard.md) extension to this computer's role, and say where the extension is to load |
| `botrbac shell-init` | Shell functions for `<agent> --botrbac --role R` |
| `botrbac hooks install A [--user] [--allow-unguarded]` | Check the agent's own tools too: `claude-code`, `codex`, `gemini`, `cursor`. Any other agent exits 2 and says how to set its hook up by hand |
| `botrbac hooks remove A [--user]` | Take botrbac's hook out of that agent's file (others kept, backed up) |
| `botrbac check --agent A [--tool T] [--format json] [--block-unguarded]` | The hook adapter (reads the tool call on stdin) |
| `botrbac handoff create --to WHO [--note T] [--file F] [--test C --exit N] [--until 2h] [--read-only]` | Show the unfinished work here, ask, and hand it to a person, an assistant or a computer ([Handing work over](terminal-reference.md#handing-work-over)) |
| `botrbac handoff accept ID [--into FOLDER] [-- claude]` | Put the work in a new folder on a new branch; with `-- claude`, start the agent there |
| `botrbac handoff return [ID] [--note T] [--changed F] [--test C --exit N]` | Send it back |
| `botrbac handoff apply ID [--run-tests]` | Show and check what came back, ask, and put it in your folder |
| `botrbac handoff list` / `show ID` / `stop ID` / `decline ID` / `again ID --note T` | Your handoffs, one of them, ending it, saying no, and sending it back for more work |
| `botrbac handoff keys` (`show ID`, `accept ID`, `allow ID`, `ask ID`) | The computers this one can seal a handoff to, the twelve words to compare with the other screen, and accepting a key after you compared them. `allow` lets agents on this computer take that computer's sealed handoffs without you, and `ask` undoes it. `accept` and `allow` need a person at the keyboard ([Sealed handoffs](security-details.md#sealed-handoffs)) |
| `botrbac sync [--retry-rejected]` | Send waiting rows and fetch the role now (`--retry-rejected` also resends rows the site refused). Exit code 1 when it could not: `Offline` means the site was not reached, `Not sent` that it answered but did not take the rows; it also says when nobody is logged in, the terminal was disconnected or the role could not be fetched |
| `botrbac log [-n N] [--json]` | Show the last N rows (20) |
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
`terminal_key.json` (the terminal's signing and sealing keys, mode 0600), `handoff_keys.json` (other computers' keys it has met), `handoffs/` (the work you handed over or accepted), `policy.json`, `config.json`, `audit.db`,
`handoff.db` (the hook's ids for gateway calls, mode 0600, kept two minutes), `sessions/`, `state.json`,
`git-cache.json` and `repeats.json` (a digest of each agent session's last call and how often it failed
in a row, mode 0600) and `approvals.json` (blocked calls you can be asked about, with their text, for up to a
day, and approvals not used yet, mode 0600).
