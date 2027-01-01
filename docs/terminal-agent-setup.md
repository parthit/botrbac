# Set up Bot RBAC Terminal (instructions for a coding agent)

You are setting up Bot RBAC Terminal for the person you are working with. If botrbac is already
installed here (`botrbac --version` works), skip to [Already set up](#already-set-up-check-or-update). Bot RBAC Terminal lets them
decide, on the website https://botrbac.com, which tools the AI agents on this computer may use. You will
install the `botrbac` command, connect this computer to their account, and add `botrbac gateway` to
your own MCP configuration. The person only has to approve one login code in their browser.

## What this is (read first, and explain it to the person in these terms)

```
agent (you) ──tool call──► botrbac on this computer ──checks the role──► runs the tool, or blocks it
```

- **Terminal**: this computer, once it is connected to the person's account.
- **Role**: a list of allowed tools, such as `claude-code/Edit`, `github/get_*` or `cmd/git`. Anything not
  on the list is blocked. Each computer has exactly one role, chosen on https://botrbac.com/terminal in the
  **Role** column (pick, then **Change**). That is the only place a role is tied to a computer.
- **Built-in roles**: **Look only** (look, don't change; every new computer starts here), **No limits**
  (nothing blocked) and **No tools** (pause). The person can make their own on https://botrbac.com/terminal/roles,
  starting from a template such as *Coding* or *Reviewer*.
- **Activity** (https://botrbac.com/terminal/activity): every call, allowed or blocked, with the exact tool name.
- **Unguarded server**: an MCP server the agent talks to directly, not through botrbac, so the role does
  not cover it. `botrbac doctor` lists them and prints the fix.
- **`--role`**: `botrbac run --role NAME -- claude` limits one session further. It can only narrow the
  computer's role, never widen it.

The goal state: every computer on a role that fits its work (not No limits), and no unguarded servers.

Rules:

- **Never print, log or paste tokens.** `botrbac login` stores its tokens in
  `~/.config/botrbac/credentials.json`; do not read that file out.
- **Never edit or delete the person's existing MCP servers without asking.** Add the `botrbac` entry
  next to them.
- **Back up every config file before you change it:** `cp FILE FILE.botrbac-backup-$(date +%s)`, and tell
  the person where the backup is.
- Run each command yourself. Stop and ask the person only where a step below says so.

## 1. Install botrbac

Check what is available, then install with the first that works:

```sh
uv --version && uv tool install git+https://github.com/parthit/botrbac
# or, without uv:
pipx --version && pipx install git+https://github.com/parthit/botrbac
```

If uv answers `Executable already exists: botrbac`, an install from before 0.2.0 is still there under
the package's old name, `scoped-drive-mcp`. Do not uninstall it: that deletes the `botrbac` command, and
an agent whose hook command is missing runs unguarded (botrbac's hook refuses the uninstall from an agent
for that reason). Ask the person to run the one-line installer themselves,
`curl -fsSL https://botrbac.com/terminal/install.sh | sh -s -- --agent <agent>`: it puts the new package in over
the old one, keeps the command in place throughout, and then removes the old package.

If neither `uv` nor `pipx` is installed, ask the person whether to install uv with Astral's installer
(`curl -LsSf https://astral.sh/uv/install.sh | sh`, into `~/.local/bin`, no sudo), then open a new shell
or use `~/.local/bin/uv`. (The one-line installer at https://botrbac.com/terminal/install.sh, which the person
runs themselves, does this step without asking, after printing what it installs and from where.)

Check it worked: `botrbac --version`. If the command is not found, run `uv tool update-shell` (or
`pipx ensurepath`) and use the full path, usually `~/.local/bin/botrbac`. Note the full path for step 3:

```sh
command -v botrbac
```

## 2. Log in (the person approves one code)

```sh
botrbac login
```

It prints, each on its own line:

```
Link: https://botrbac.com/device?code=ABCD-EFGH
Code: ABCD-EFGH
Waiting for approval…
```

Tell the person, with the link and code from the output: **"Open this link and approve the code
ABCD-EFGH."** That is the only thing they do. Leave the command running until it ends; it waits up to
10 minutes. Success is a last line like `Logged in as person@example.com, role Look only` and exit
code 0.

If your shell tool stops a command after a minute or two, run `botrbac login` in the background (or with a
10-minute timeout) and read its output for the link. Do not start it twice: each run makes a new code.
Afterwards `botrbac status --json` prints `"logged_in": true` when it worked.

## 3. Add the gateway to the agent's MCP configuration

The commands below write the full path of what runs, so it does not matter whether `botrbac` is on the
agent's PATH. Do only the section for the agent you are, unless the person asks for more.

### Claude Code

```sh
botrbac add-gateway --agent claude-code
```

It runs `claude mcp add --scope user`, which adds the gateway for every project (`--dry-run` shows the
command). If that does not know `--scope`, update Claude Code.
If Claude Code already has a server called `botrbac`, leave it and let step 4 (`botrbac doctor`) say
whether it needs updating. Check with `claude mcp list`.

Every agent also gets a hook so its own shell and file edits follow the role. Add it in step 6, last:
once it is in place and the role is Look only, your own shell commands are blocked.

### Cursor, Codex or Gemini CLI

```sh
botrbac add-gateway --agent cursor    # ~/.cursor/mcp.json
botrbac add-gateway --agent codex     # ~/.codex/config.toml
botrbac add-gateway --agent gemini    # ~/.gemini/settings.json
```

It adds the `botrbac` entry and keeps every other server, backs the file up first
(`<file>.botrbac-backup-<time>`; tell the person where), and changes nothing when the entry is already
there and current. Add `--dry-run` to see what it would do. If it says the file is not valid JSON or TOML,
do not edit the file yourself: show the person the error and ask.

## 4. Check it

```sh
botrbac status
botrbac doctor
```

Both take `--json` and print one JSON object, which is easier to check than the text:

```sh
botrbac status --json   # {"logged_in": true, "account": "…", "role": "Look only", "online": true, …}
botrbac doctor --json   # {"ok": false, "checks": [{"status": "ok|fail|warn|info", "message": "…", "fix": ["…"]}], "unguarded": []}
```

Exit codes: `status` is 0 when logged in and 1 when not. `doctor` is 0 when nothing needs fixing and 1
when a check has status `fail` or a server is unguarded; `warn` lines alone leave it at 0.

Good output (the text form):

- `status` shows `Account:` with the person's email, `Role:` with a role name, and `Policy: … online`.
- `doctor` starts with `✓ logged in to https://botrbac.com` and `✓ policy is 0.0 days old`.
- `! no servers yet` is fine: no MCP servers sit behind the gateway yet (see step 7).
- Any other line followed by `fix: …` (for example "the botrbac hook in … is from an older botrbac"):
  run that `fix:` command. Those are safe to run without asking, except `botrbac wrap` (below) and,
  at this point, `botrbac hooks install …`: a line `! <agent> found: no hook` is expected until step 6.
  Leave that fix for step 6, or your own shell is blocked before you finish.
- A line `✗ <agent>: <name> in <file> is not behind botrbac` means that MCP server is used directly,
  without Bot RBAC (the website shows it as an **unguarded server**). Tell the person which ones, and
  offer to move them with the `fix:` command `doctor` prints below that line, usually
  `botrbac wrap claude-code --user`. Run it with `--dry-run` first, show the result, and run it for real
  only if they agree.

## 5. Tell the person what to do next

Say this, in your own words, with their real links:

1. This computer is now listed on https://botrbac.com/terminal with the role **Look only**.
2. To let agents edit files and run commands, open https://botrbac.com/terminal/roles/new, pick a template
   (**Coding** is a good start), save it, then on https://botrbac.com/terminal choose it in the **Role** column and
   press **Change**. **No limits** also works, but blocks nothing.
3. Restart the agent (or open a new session) so it loads the `botrbac` MCP server and the hook.
4. When something is blocked, https://botrbac.com/terminal/activity shows the exact tool name to add to the role.
   If the block gave you a `request_id`, call the botrbac server's `ask_permission` tool with it instead: the
   person chooses in the terminal, or by a link you show them.

## 6. Add the hook (last)

So your own tools (your shell, file edits, web fetch) follow the role too. Without it, Bot RBAC only sees
MCP tools, and `cmd/gh`-style rules have no effect. Use the line for the agent you are:

```sh
botrbac hooks install claude-code --user --allow-unguarded   # Claude Code: ~/.claude/settings.json
botrbac hooks install codex --user --allow-unguarded         # Codex CLI: ~/.codex/hooks.json
botrbac hooks install gemini --user --allow-unguarded        # Gemini CLI: ~/.gemini/settings.json
botrbac hooks install cursor --user --allow-unguarded        # Cursor: ~/.cursor/hooks.json
```

Run this as your last command: from now on, a role without your shell tool (`claude-code/Bash`,
`codex/Bash`, `gemini/run_shell_command`, `cursor/Shell`) blocks your shell, and Look only does. Codex
runs a new hook only after the person trusts it: tell them to run `/hooks` in Codex. Cursor and Gemini
CLI load it when restarted. Undo it with `botrbac hooks remove <agent> --user` (the person runs that
themselves; the hook refuses it from an agent). Skip this step only if the person says so.

## 7. Optional extras: only if the person asks

- **Put existing MCP servers behind Bot RBAC** (so their tools follow the role):
  `botrbac servers add NAME -- <the server's command and arguments>` for each one the person names, or
  `botrbac wrap claude-code` (also `cursor`, `gemini`, `codex`), which moves every server in that file
  and keeps a `.botrbac-backup-<time>` copy. Run with `--dry-run` first and show the person the result.
- **Limit shell commands such as gh:** with the hook installed, a role can list programs with
  `cmd/<program>` patterns, for example `cmd/gh` and `cmd/git`. The person edits roles on
  https://botrbac.com/terminal/roles.
- **Narrower roles for one run:** `botrbac run --role NAME -- claude`, or add
  `eval "$(botrbac shell-init)"` to the shell's startup file (ask first) so `claude --botrbac --role NAME`
  works.

## Already set up: check or update

When botrbac is already installed (the person asks you to check it, something seems off, or they
updated botrbac):

1. Update it if they ask, by asking **them** to run the update in their own terminal:
   `uv tool install --upgrade git+https://github.com/parthit/botrbac` (or `pipx install --force git+https://github.com/parthit/botrbac`), or the site's
   one-line installer again. Once botrbac's hook is installed it refuses these from an agent, as it
   refuses any change to botrbac's own files (an agent that could reinstall it could replace it). This
   installs the version this site names. `uv tool upgrade` and `pipx upgrade` do not move a
   pinned install. The package and the command are both named `botrbac`; installs from before 0.2.0
   are listed as `scoped-drive-mcp` (`uv tool list`); section 1 says how to move one over.
2. `botrbac status`: which account and site, the role, and how many rows are waiting to be sent.
3. `botrbac doctor`: run each `fix:` command it prints (ask first only for `botrbac wrap`). After an
   update it usually asks to run `botrbac hooks install <agent> --user --allow-unguarded` and
   `botrbac add-gateway --agent <agent>` again, so their entries match the new version.
4. Run `botrbac doctor` again until it has no `✗` lines (exit code 0, or `"ok": true` with `--json`),
   then tell the person to restart the agent.

If `status` shows a different site than https://botrbac.com, run `botrbac login` to connect this computer
to https://botrbac.com instead.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| No `uv` or `pipx` | Ask the person, then install uv: `curl -LsSf https://astral.sh/uv/install.sh \| sh`. |
| `The code expired before it was approved` | Run `botrbac login` again and give the person the new link. |
| `Login refused on the website` | The person pressed Deny. Ask whether to try again. |
| `This terminal was disconnected on the website` | Run `botrbac login` again. |
| Bot RBAC tools do not show in the agent | Restart the agent. Check `claude mcp list` or the config file, and that the command path works. |
| `botrbac: command not found` in the agent | Run `botrbac add-gateway --agent <agent>` again: it writes the full path. For Claude Code run `botrbac doctor`, which prints the command. |
| A tool call fails with `Blocked by Bot RBAC: …` | Working as intended: the role does not allow that tool. Do not try to get around it. Tell the person the exact pattern the error names (such as `claude-code/Bash` or `cmd/npm`) and that they can add it to the role on https://botrbac.com/terminal/roles, or give this computer another role on https://botrbac.com/terminal. |
| `Blocked by Bot RBAC: … a role this run was narrowed to with botrbac run --role` | The computer's role allows the tool; the `--role` this run was started with does not. Changing the computer's role will not help. Tell the person the role and pattern the error names: they start the run again with a wider `--role`, or add the pattern to that role. |
| `Blocked by Bot RBAC: not logged in …`, `… offline for more than …`, `… this session was revoked …`, ending "Every tool is blocked until that is fixed" | Not about the role. Tell the person what the message says (`botrbac login`, `botrbac sync`, a new run); do not ask for a wider role. |
| `Blocked by Bot RBAC: … does not go through the botrbac gateway` | That MCP server is unguarded. You may not change the agent's MCP settings yourself: ask the person to run the `fix:` command `botrbac doctor` prints. |
| `Blocked by Bot RBAC: … botrbac does not run commands that use …`, `… could not read this command`, `… does not read $'…'` and similar | The role has `cmd/` rules, so each program in a shell command must be readable. Run simpler commands: one program per command or joined with `&&`/`\|`, no `$(…)`, backticks, heredocs or `bash -c`. No role change is needed. The message lists the programs the shell may run ("The shell here runs only: …"); each one in the command, `cd` included, must be on that list. Write files with your file-editing tool instead of `cat <<EOF`. |
| `Blocked by Bot RBAC: … which Bot RBAC protects` | You tried to change an agent's settings, skills or MCP servers, botrbac's own files, a startup file or git config, or a folder on PATH. Tell the person what you wanted to change; they make that change themselves. |
| `Blocked by Bot RBAC: … copies a folder's or an archive's contents into …` | Copy or extract into a new folder instead (`mkdir out && tar -xf a.tar -C out`, `cp -r dir .`). |
| `Blocked by Bot RBAC: … botrbac does not run git with …` | The role has `cmd/` rules, and that git option or variable can make git run another program. Run git without it; ask the person if you need that setting. |
| `status` shows rows waiting that do not go down | Run `botrbac sync`. `Offline: …` means the website could not be reached. `Not sent: … (… row_budget_exceeded …)` means this computer sent its rows for today; they go out by themselves tomorrow. `busy` means another upload was running: try again in a minute. `This terminal was disconnected` means: run `botrbac login` again. |
| A command `botrbac` printed refers to `--home` | That is botrbac's folder, normally `~/.config/botrbac`. Keep it in commands as printed. |
| The website shows "unguarded servers" | Run `botrbac doctor`; it names each one and the `fix:` command. Ask before running it. |

More problems and their fixes are under "When something isn't working" in the full documentation, and
"Uninstall" there lists how to undo each step above (the person runs `botrbac hooks remove` themselves).

Full documentation: https://github.com/parthit/botrbac/blob/main/docs/terminal.md
