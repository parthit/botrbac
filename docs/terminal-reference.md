# Terminal reference

The detail behind [terminal.md](terminal.md): how commands and edits are checked, browser extensions, what
happens offline, and the limits.

On this page: [Which version gets installed](#which-version-gets-installed) · [Hooks](#an-agents-own-tools-hooks) ·
[Shell commands](#shell-commands-cmdprogram) · [Events](#events-eventservername) ·
[Browser extensions](#browser-extensions-sitehost) · [Offline](#offline) ·
[What it can and cannot guarantee](#what-it-can-and-cannot-guarantee) · [Record commands](#record-commands) ·
[Server side](#server-side)

## Which version gets installed

`botrbac` holds this computer's login, so the installer does not take whatever is newest. The site puts an
exact version into `/terminal/install.sh`, `/terminal/setup.md` and the install command on the **Terminal**
page: `git+<repository>@<version>`. The script prints it (`Version: …`) before it installs anything.

Everything is installed from the repository, with git, unless a site turns PyPI on. Releases are on
[PyPI](https://pypi.org/project/botrbac/) as `botrbac` from 0.3.0. A site that names a release tag of
`https://github.com/parthit/botrbac` (`TERMINAL_INSTALL_REF=v0.3.0`) can set
`TERMINAL_INSTALL_FROM_PYPI=true`: its script then tries that exact release on PyPI first and says so, and
installs the same tag from the repository if PyPI does not have it or cannot be reached. A commit, a branch, another repository or a site that names no version is installed
from git whatever the setting ([settings.md](settings.md#reference-all-environment-variables)).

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

**Out of date.** The Terminal page marks a computer whose botrbac is an older release than the site's, and
`botrbac doctor` says the same there. The two compare releases with each other only; nothing asks PyPI or GitHub. Two
commits of one release count as the same. From 0.4.0 on, a computer sends its release each time it fetches its role; an older one sent it
only at login, so it stays marked until it is updated. It is the computer's own word: a hint, not a check.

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
the conversation. `StopFailure` runs it too, when the turn ended at a limit ([Out of
tokens](#out-of-tokens)). A hook installed before that was there gets it with `botrbac hooks install
claude-code --user`.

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

Each install keeps the rest of the file, backs it up first (`<file>.botrbac-backup-<time>`, with `-2`, `-3`…
for more in the same second, so no backup is ever replaced), changes nothing when run again, and refuses to touch a file it cannot parse. `botrbac hooks remove <agent>` takes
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
  @modelcontextprotocol/server-github` is `server-github`), and only a server whose command is the
  [real gateway's](#which-server-is-the-real-gateway) is treated as the gateway; one merely called `botrbac` is
  checked as `botrbac-upstream/<tool>`. Cursor reads the answer from stdout, `{"permission": "allow"}` or `{"permission": "deny",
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
Code's `Bash`, Codex's `Bash` (and `shell`, `exec_command`, `local_shell`), Gemini CLI's
`run_shell_command` and Cursor's `Shell` (`SHELL_TOOLS` in `src/botrbac_cli/shellcmd.py`). Any other tool of
the agent's own that is handed a `command` (a background or PowerShell runner, say) is checked the same
way, so a tool this list does not name is not a way around `cmd/`. The same rule (`runs_command`) decides
which calls are read as a command for the [protected files](#what-it-can-and-cannot-guarantee). A tool that takes its command under another name (`script`, `cmd`) is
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
alone is not enough: the hook reads the MCP config files described below and the list of tools the gateway
last offered. A call is treated as going around the gateway, and checked as `botrbac-upstream/…`, when any
server called `botrbac` there is not the real gateway, when the name belongs to another server such as
`botrbac__x`, or when the gateway never offered a tool with that name. The same goes for every such call while
one of those files is there and cannot be read or parsed. The refusal names the file and what to do, and so
does `botrbac doctor`.

#### Which server is the real gateway

Every server called `botrbac` that the agent could be using has to be the real one, whichever file the agent
prefers and whether or not the entry is switched off. The real one is what `botrbac add-gateway`,
`botrbac wrap` and `claude mcp add` as `botrbac doctor` prints it write: this botrbac's Python with
`-E -P -m botrbac_cli`, or, as older ones wrote, with `-P` only or this botrbac's program (by its full path, or
`botrbac` found on `PATH`); then `--home` with this botrbac's folder,
`gateway`, and maybe `--agent NAME`. A wrapper around it (`sh -c`, `env`, `uvx`, `uv run`, `pipx run`), a relative
path, other arguments, an address, another `--home` folder, or a variable that changes which code Python runs
is not.

How much else an entry may hold depends on whose file it is:

| File | What counts as the gateway |
| --- | --- |
| Yours: `~/.claude.json` (with the current project's block under `projects`), `~/.cursor/mcp.json`, `~/.gemini/settings.json`, `~/.codex/config.toml` | The above, and also another botrbac install outside the project. `env` may hold settings of yours, such as a proxy |
| The project's: `.mcp.json`, `.cursor/mcp.json`, `.gemini/settings.json`, `.codex/config.toml`, and subagents in `.claude/agents`, `.gemini/agents`, `.cursor/agents` and `.codex/agents`, in the working folder, the project's folder and every folder above | Only the exact entry: no `env`, no `cwd`, no other install, no key twice. A subagent may list `botrbac` by name, not define it |

Two entries that used to be left alone need the command that the refusal and `botrbac doctor` name: one an older
botrbac wrote without `-P` when `botrbac` was not on `PATH` (a file in the project could run in its place), and
one whose program is no longer there.

The hook reads only so much of a project: ordinary files, up to 1 MB each (250 KB for Codex's, 100 KB for the
front matter of a subagent), 8 MB and 5,000 entries in the subagents' folders in all. Past that, or for a pipe or
a device in a file's place, the gateway's tools are refused and the refusal names the file. `botrbac wrap` says
`Not put right`, with the fix, when the file it changed still holds a `botrbac` that is not the real one.

A server the agent gets from somewhere those files do not show
(a plugin, a command-line flag) is only held to the list of tools.

## Events: `event/<server>/<name>`

Some MCP servers send events by themselves, such as "a task is ready" (MCP's Events extension). `botrbac gateway`
passes on the ones the role allows. An event appears to the agent as `<server>__<event>`.

| Pattern | Meaning |
| --- | --- |
| `event/croncierge/tasks` | One event of one server |
| `event/croncierge/*`, `event/croncierge/ta*` | All of them, or those whose name starts with `ta` |
| `event/*/tasks` | That event from any server |
| `*` | Every tool and every event |

Tool patterns never allow an event: not `croncierge/*`, not `*/*`, not `*/read*`. So **Look only** has none. Event
patterns never allow a tool. An event the role does not list is hidden, refused and logged like a tool, with the same
"To allow it" link. `--role`, a revoked session and the days offline count for events as they do for tools. A botrbac
from before events ignores `event/` patterns. A server cannot be called `event`; one in `config.json` with that name
is used as `event-upstream`.

- The role is read again for each event, and at least every 30 seconds on a quiet stream. Once the role no longer
  allows the event, nothing more is passed on and the stream ends.
- The agent needs a client with MCP protocol 2026-07-28 and this extension. Others work as before, without events.
  Servers are asked in the protocol they speak. Polling and streaming work; webhooks do not pass the gateway.
- A cursor works only for the server, event and arguments it came with. After `botrbac logout` or a new login, old
  cursors are refused; leave the cursor out to start from now.
- An event that was not asked for, is malformed or is larger than 256 KB is dropped.
- Activity gets a row when a stream starts, for each event passed on, for each poll that brought any, and for each
  refusal: the event's name, never what it says. What an event says comes from the server, not from you: agents should
  read it as they read a tool's result.

`botrbac listen` prints events in a terminal, under the same rules. `--server` and `--event` narrow it. An event that
needs arguments takes them from `--arguments`, with one `--event`.

### Sender names

Some servers let an agent type its own name. In such a server's entry in `config.json`, `sender_fields` lists those
arguments, and the gateway writes the agent's and computer's real name over them, on tools and events:

```json
{"servers": {"croncierge": {"url": "http://127.0.0.1:8765/mcp", "sender_fields": ["from", "agent", "unread_by"]}}}
```

`all: true` is refused where one of these arguments applies, and so is a name that only looks like one (`From`,
`from_`). Only arguments at the top level are covered. The agent's part of the name is `--agent`, or what the client
calls itself. A server with unusable `sender_fields` is not started. [Croncierge](croncierge.md) has a template.

## Handing work over

`botrbac handoff` gives unfinished code to another person or agent and takes it back
(`src/botrbac_cli/handoffs/`). Both sides need `git`, a copy of the same project, and `botrbac login`.

**`create`** collects what differs from the base commit: the newest commit of your branch that a remote also
has (`--base` names another). Commits you did not push are part of the difference. New files that git does not know
are listed and stay here unless you name them with `--file`. The brief is written without a model: branch, base,
files with counts, your `--test` command and how it ended, your note. Without `--test` it says the last test program the
hook saw here and its exit code, if your role limits commands (only then is the program's name kept), and otherwise "not known".
What you typed to your agent goes along only with `--include-prompts` (Claude Code only). You see all of it, the size, and
one of two lines, then you are asked:

- **Sealed: only their computer can open it.** Between two computers that run botrbac: name the computer (`--to ADDRESS
  --to-computer t_…`, or your own by its name). After that its owner's address is enough. If its key changed or is gone, it stops;
  it is never sent unsealed instead. The website gives out another person's key only for a handoff between you two, so an
  empty draft is made before you are asked, and stopped if the key is not right or you say no. [Compare the words](security-details.md#sealed-handoffs) once.
- **Encrypted: our server can open it.** To anyone else, or with `--not-sealed`. `--sealed` stops instead.

What goes to another person also waits for your OK on the website, and the command prints the link. New work goes at once only
to a receiver with **Send without asking**; what is sent back, only while the two of you **run freely** and your side runs [where you allowed it](handoffs.md#run-freely). A secret you let through here is asked about again there when the
website can read the work.

**`accept`** gets the work and checks it before it asks. If the base commit is not in your copy, it says how to get it and
stops. The work goes into a new folder beside your project, `<project>-handoff-<id>`, on the new branch `handoff/<id>`, as
uncommitted changes. Your own folder is not touched. With `-- claude` (or `codex`, `gemini`, `cursor-agent`) it starts the
agent there with the brief. The agent has this computer's role, and no more than its own tools: no MCP servers, and
only reading with `--read-only`. That role needs [the hook](#an-agents-own-tools-hooks): without it, `accept` offers to put it
in and goes on. When this computer's role only lets the agent look, it says so before anything is accepted.
With Docker or Podman, the [sandbox's](sandbox-vm.md) image and the agent's API key in the environment, it runs in the
sandbox: that folder, its model's host, and [the talk and the return](#talking-while-it-runs) of this handoff, nothing else. Git does not work in there. Otherwise it says what is not protected: whatever the agent
runs, runs as you.

**`return`** sends back everything that changed since, and new files git does not ignore (`--leave-out` keeps one).
`--changed` says which files you say you changed. Without it you see the list and are asked whether it is right; an agent has to
give `--changed`. That is what `apply` compares with. `--test`, `--exit` and `--output` say how you tested. Nothing is run.
**`apply`** shows their note and the whole diff, and [checks](security-details.md#handoffs-of-code) it against what you sent.
If your folder is no longer as it was, it names the files and stops. Changes you committed since, in other files, are fine. Then
it asks and writes all of the files, or none. It runs nothing, commits nothing and leaves git's index alone. `--run-tests`
also runs your own test command on a copy, after asking. Of a sealed handoff the website is told only the answer: matches,
doesn't match or couldn't check. The details stay on your computer, and `show` prints them again.
After **Accept result** on the website, `apply` still works for 7 days; the files are deleted once it is done.
**`again`** sends it back with a note (`--note`, or you are asked for it). In a sealed handoff the note is sealed too.
They see it with `show` or `accept`, and an agent that `accept` starts again gets it with the brief. The note is always
checked for secrets. While your side [runs freely](handoffs.md#run-freely), it also counts as a message for the limit and for the pause when the two
go round in circles, also when you type it yourself. If a newer result came while the
note was on its way, nothing is sent back.

**What is refused**, by both computers: names outside the project, in `.git`, or that mean something else on another
system; links and submodules; more than 5 MB or 1,000 files. Files that run by themselves or steer agents and CI
(`.github/`, `.claude/`, `.gitattributes`, `AGENTS.md`, …) need `--allow-file` with the exact name, on each computer. Any case and
any folder counts. A list like this can't be complete, which is why `apply` shows the whole diff before it asks: read it.
[Secret files](security-details.md#secrets-in-what-is-handed-over), and text that looks like a key, stop it with the file and the line; `--allow-secret`
with the exact name lets one through. Files travel as they are on disk: Git LFS and line-end filters are not run.

**What an agent may do.** The hook refuses it `apply`, `stop`, `decline`, `--yes`, `--allow-file`, `--allow-secret`,
`--include-prompts`, `keys accept` and `keys allow`, and `accept` for anything but sealed handoffs from a computer you
[allowed](security-details.md#sealed-handoffs) (`botrbac handoff keys allow ID`, after you compared the words): your own, and
those that **Accept by itself** took. The rest asks for a person when there is one to ask, and stops when there is none; `return` goes without asking
only between your own computers or while both of you **run freely** and your side runs [where you allowed it](handoffs.md#run-freely). `again` goes without asking only while both of you run freely and you chose **Any assistant** for
your side; your own computers do not count. The hook lets it through only as `botrbac handoff again ID --note 'TEXT'`: the id
written out, no other option, nothing else in the command. The hook reads the command's text. A `botrbac` command
whose subcommand, handoff action or an option there is a variable (`$A`), `$(…)` or a pattern is refused:
write it out. A message or a note may be a variable, in quotes. A command that an MCP tool takes as a list of words is
read the same way. The hook does not see an alias, a function or a script written
earlier, so an agent whose role lets it run any program can get past it.

### Talking while it runs

```
botrbac handoff message ID TEXT [--kind status|question|answer|message]
botrbac handoff messages ID [--follow]
```

`messages` shows the whole conversation; `--follow` stays and shows what comes next, looking every five seconds.
What the other side says is marked as their words, with control characters written out; every other command does the same with
titles, briefs, notes and names of files (`  > ` before each line). It gives no permission for anything.

- **Neither asks at the keyboard,** so an agent may use them. With **Ask me**, the website decides as it does for an
  assistant's messages: a `status` goes at once, a `question` or an `answer` waits for a person's OK there, and a `message` is refused.
- **Sealed.** Each message is sealed on the computer that sends it and opened on the other. Nobody could look at one before it
  goes, so they work between your own computers, or once both of you **run freely** and the side that writes runs
  [where its person allowed](handoffs.md#run-freely), and are refused otherwise.
- **Secrets.** Text that looks like a key or token is not sent.
- **In the sandbox** there is no login and no way to our server. Both commands, and `return` with only `--note`, `--changed`,
  `--test` and `--exit`, work there all the same, for this handoff only:
  they ask the `accept` outside the sandbox through a shared folder that holds nothing else, and it makes the same checks.
  So text and the work can leave the sandbox this way, to the other side of the handoff. `return` goes only while both of you
  run freely, and this run is isolated or you chose [**Any assistant**](handoffs.md#run-freely); otherwise the person outside sends it.
- **Look only, outside the sandbox:** the agent has no shell, so it cannot type them. You can.
- **After Stop** both are refused on the next call. What was read before stays on the computer that read it.

### Out of tokens

| Agent | A documented hook for the usage limit | So |
| --- | --- | --- |
| Claude Code | [`StopFailure`](https://code.claude.com/docs/en/hooks), for `rate_limit` and `billing_error` | A notification in the terminal with the command |
| Codex | None among the hook events in its source (`codex-rs/hooks`) | Type the command |
| Gemini CLI | None in its [hooks reference](https://github.com/google-gemini/gemini-cli/blob/main/docs/hooks/reference.md) | Type the command |
| Cursor | None that we know of: its `stop` hook does not say why | Type the command |

Terminals differ in which notifications they show, and Claude Code's `rate_limit` can also be a short "too many
requests". Nothing is sent by itself, unless you turned on **Send without asking** for one receiver on the website. Then the
work goes to them when the error speaks of a usage limit, once for the same state, without new files, and not
at all when there is a secret in it. Nobody looks at it first, so it only goes sealed, to the one computer of theirs that you compared the words with and allowed
(`botrbac handoff keys allow ID`).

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
- When the role has never-sites and no such policy is found on the computer, `botrbac doctor`,
  `botrbac tab-guard install` and Tab Guard's popup say so. They read the policy files on Linux and the
  managed preferences on macOS (not tried on a Mac). Where that cannot tell (Windows, a policy a company
  sends over the network) they say nothing. The popup and `install` do not check that the policy is up to date.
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
rows wait on the computer and are sent later. Only one sync runs at a time on a computer. **Terminal → Agent activity** marks rows that were recorded offline and
sent later. Rows are chained as they are written (below), so rows deleted or changed on the computer while
it was offline show up as missing or altered once it syncs.

## What it can and cannot guarantee

Bot RBAC Terminal sees only tool calls that go through `botrbac gateway` or a hook that calls
`botrbac check`. It is built to stop an **agent** from going around your rules, within the limits below. It cannot stop the **person who owns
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
- **Signed approvals.** "Just this time" ([asking you](terminal.md#asking-you-when-something-is-blocked)) is a
  note the site signs for one exact call on one computer. The hook checks it like the role and uses it once, so
  one written into botrbac's folder by hand does nothing. The answer itself is only as good as the terminal it
  was given in: an agent that can run any program (`python3`, `npm`) could start the gateway and answer for you,
  and so can a Claude Code `Elicitation` hook. That gets it one call at a time, each listed in the site's
  Activity. It cannot change a role that way: that takes the signed-in click on the website.
- **Pinned folder.** The hooks and the gateway are installed as `botrbac --home <absolute folder> …`, and
  `--home` wins over `BOTRBAC_HOME`, so an agent that starts a child with `BOTRBAC_HOME` pointing at a
  folder holding a policy it wrote does not change what the installed hook checks. Run `botrbac hooks
  install` and `botrbac wrap` again after upgrading so the entries get `--home`.
- **Its own code only.** The hooks and the gateway are installed as botrbac's Python by its full path with
  `-E -P -m botrbac_cli`, so `PYTHONPATH`, `PYTHONHOME` and the folder the agent works in do not choose what
  they load. A project may set `PYTHONPATH` for its own code, and MCP servers behind the
  gateway still get it. `botrbac doctor` names an entry from an older botrbac and the command that updates it.
- **Protected files.** Whatever the role, a tool call that would change Claude Code's settings
  (`.claude/settings.json`, `.claude/settings.local.json`), `~/.claude.json`, `.mcp.json` (in the project
  or in home), the other agents' hook and MCP files (`.codex/hooks.json`, `.codex/config.toml`,
  `.gemini/settings.json`, `.cursor/hooks.json`, `.cursor/mcp.json`) or botrbac's own folder is refused, as is one that mentions `disableAllHooks`,
  `botrbac hooks remove`, `botrbac login` or `botrbac logout` (only you switch this computer's login;
  any command that names `botrbac` and then `login` or `logout` is refused, so a commit message such as
  `-m "document botrbac login"` is too). Text that Claude Code's Write, Edit or MultiEdit puts into a `.md`, `.rst` or
  `.adoc` file may mention any of these, since nothing runs it.
  Paths are followed through symlinks and `..`, and relative paths are read against the agent's own
  working folder (for a command, also against the folder the call says it runs in). A command gets the same
  checks in every agent's shell, and in any other tool of the agent's own that is handed a `command` or `cmd` (both, with different text, is refused by a role that lists programs). A patch
  from Codex's `apply_patch` is read by the files its headers name, not as a command. Reading those files with the agent's read tool is allowed (a shell command that names one is
  refused, even `cat`: words alone do not show what a command does with a file), except botrbac's login file and the terminal's signing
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
  touches none of these still pass. `gunzip ~/.bashrc.gz` counts as writing `~/.bashrc`.
  Whatever folder an archive is unpacked into, botrbac also reads the links in it, as if the command made them
  with `ln`, and names in it that lead out of the folder. Unpacking is refused when one leads to a protected file or a folder above
  one, and `tar -P` is refused for an archive botrbac cannot list. An archive that is not there yet when the hook
  runs, that comes from a pipe, or in a format other than tar and zip is checked only by the folder it goes to. The folder is
  read when the hook runs, so a program still running from an earlier call could change it afterwards.
  A link is followed when the hook reads the call, so making one in the same command as a write through
  it would not be: `ln -s ~/.claude x && cp evil x/settings.json`. Making a link (`ln`, `ln -s`, `link`,
  `cp -s`, `cp -l`, `rsync --link-dest`) to any of these files or folders, to a folder above them, or to
  your home, project or `/` is refused. Links elsewhere (`ln -s ../shared/node_modules node_modules`)
  stay allowed.
  <a id="env-files"></a>Gemini CLI loads a `.env` file when it starts and gives its variables to its hooks
  and MCP servers, so its hook also checks what the agent puts there. (The other agents do not load one
  into their hooks, and nothing changes for them.)
  - `.gemini/.env`, in the project or your home folder, is protected whole, like `.gemini/settings.json`.
  - In any other `.env`, in any folder, the agent may change everything except the variables that decide
    which code botrbac runs, where it reads its settings, or where Gemini reads its own: `LD_*`, `DYLD_*`,
    `BOTRBAC_*`, `GEMINI_CLI_*`, `GEMINI_SANDBOX*`, `BASH_ENV`, `SHELLOPTS`, `GCONV_PATH`,
    `PYTHONEXECUTABLE`, `PYTHONUSERBASE`, `__PYVENV_LAUNCHER__`, `OPENSSL_CONF`, `OPENSSL_MODULES`,
    `OPENSSL_ENGINES`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `GEMINI_RESTRICTED_MODE`, `SEATBELT_PROFILE`,
    `BUILD_SANDBOX`, `SANDBOX_FLAGS`, `SANDBOX_MOUNTS`, `SANDBOX_ENV` and `VITEST`. While the hook is still
    the one an older botrbac wrote, also the other `PYTHON*` variables, such as `PYTHONPATH`.
  - The file as it would be after the change is compared with the file now. A line like that which you put
    there stays, and the agent can edit the rest of the file. Only you can add or change one. Lines that
    set a `BOTRBAC_*` variable also cannot be removed.
  - A change botrbac cannot work out is refused, with the reason: a `replace` whose old text is not in the
    file exactly, or a command whose output is only known when it runs (`node make.js > .env`).
    `echo`, `printf`, a heredoc, `cp` and `mv` of a file that is there, and a plain `sed 's/^A=.*/A=1/'` or
    `sed '/^A=/d'` (with `-i` too) are read. A program that writes the file itself, or a `git` command that
    brings one in, is not followed.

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

**Projects you trust.** A role limits the agent, not a repository's own agent settings. Once you trust a
folder in your agent, its settings can start programs of their own and change or switch off hooks, with your
account's rights and without asking botrbac. Read a repository's agent settings before you trust it, and
use managed settings or a sandbox (below) for ones you do not.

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
row it accepted from that terminal. On **Terminal → Agent activity** a row that is not `ok` gets a badge:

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
the kept checkpoint, with the site's key that logout leaves in `state.json`. **Terminal → Agent activity → Checkpoints** downloads every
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

Turn it on under **Terminal → Agent activity** to see the exact command each agent ran, secrets included: a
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

What is typed after `botrbac handoff` is not recorded: a [sealed handoff](security-details.md#sealed-handoffs) is one our server
can't read. The record says which handoff command it was, and which other programs ran in the same line.

### A call that keeps failing

An agent can get stuck: it runs a command, the command fails, and it runs the very same command again,
paying for a model turn each time. AgentSight (Zheng et al., [*AgentSight: System-Level Observability for
AI Agents Using eBPF*](https://arxiv.org/abs/2508.02736), 2025) found such loops by handing a trace of the
agent to a second model. The hook can count them itself, since it sees every call's input and how each one
ended.

When a call fails, the hook counts how many times in a row that same call (same tool, same input) has now
failed, for that agent session and helper agent. Any other call that finishes, or the same call
succeeding, starts the count again. From the second failure the `result` row carries `repeat`, and
**Terminal → Agent activity** says "The same call failed 4 times in a row."

That only shows it. To stop it, turn on **Stop repeats** under **Terminal → Agent activity** (Recording,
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

**Terminal → Agent activity** exports CSV, JSON lines, or OpenTelemetry logs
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
| `POST /api/terminal/handoffs/key` | the same two | Register this computer's public [sealing key](security-details.md#sealed-handoffs), once |
| `POST /api/terminal/handoffs/keys` | the same two | The public keys of the person's own computers |
| `POST /api/terminal/requests`, `POST /api/terminal/requests/answer` | terminal access token **and** a signature from the terminal's key | A blocked call the person is asked about, and what they chose in the terminal (`once`, `no`, or `role`, which only marks it for the page to confirm). Answers with the state, and a signed approval once there is one |
| `GET /terminal/requests/{id}`, `POST /terminal/requests/{id}/{once\|role\|no}` | signed-in owner, CSRF | The request's page and its three answers. The only place a request changes a role |
| `GET /terminal/activity/checkpoints` | signed-in owner | Every terminal's checkpoint and chain state, as JSON |
| `GET /terminal/activity/export?format=csv\|jsonl\|otlp` | signed-in owner | Activity as CSV, JSON lines or OTLP/JSON logs |
| `POST /terminal/activity/webhook` | signed-in owner, CSRF | Set or remove the audit webhook (`url`, `include_commands`, `rotate`, `action=remove`) |

Terminal tokens work only on `/api/terminal/*`, and `/mcp` refuses them. Every key this feature writes
starts with `term:` (a computer's public sealing key: `handoff:key:`); roles, terminals, tokens, revocations and requests are signed like OAuth records. Each person's
terminal activity is kept for `TERMINAL_ACTIVITY_DAYS` (180), at most `TERMINAL_ACTIVITY_MAX_ROWS` (20,000)
rows.
