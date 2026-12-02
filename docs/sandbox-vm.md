# Sandbox VM (prototype)

**Status: prototype.** Not wired to the website yet: rules come from a local file, not from the
signed role, and audit rows stay in a local folder. Everything else in [terminal.md](terminal.md)
works as before.

Terminal's hooks read what an agent *asks for*: tool names, programs in a shell command, paths
written in the call. A path built at run time (`f=.e; cat ${f}nv`, a script, a compiled
program) gets past them ([What it can and cannot guarantee](terminal.md#what-it-can-and-cannot-guarantee)).
The sandbox checks what the agent *does*: the agent runs in a Linux sandbox and sees your folder
only through a filesystem that checks every lookup, listing, open, create, rename and delete
against file rules. However the path was built, the kernel sends the operation there.

```
your computer (macOS / Windows / Linux)
 └─ folder ──bind mount──► /srv/raw           only root in the sandbox can open /srv
                              │
                    botrbac vm fs (root)      checks each operation, writes audit rows
                              │
                           /work              what the agent sees
                              │
          the agent, as user `agent`          no capabilities, no sudo, no new privileges
```

The sandbox is a container (Docker or Podman). On macOS and Windows those run in a small Linux VM
(Docker Desktop, Podman Desktop, Colima, OrbStack, WSL2), so the image and the rules are the same
on every computer.

## Try it

```
docker build -f vm/Dockerfile -t botrbac-vm .           # from the repository root
uv sync --extra vm                                      # only for running `vm fs` outside the image
mkdir -p ~/.config/botrbac/vm-rules
cp vm/example-rules.txt ~/.config/botrbac/vm-rules/rules.txt
cd ~/code/myproject
botrbac vm run --rules ~/.config/botrbac/vm-rules/rules.txt -- bash
```

The command after `--` runs as user `agent` in `/work` (default `bash`). Build with
`--build-arg INSTALL_AGENTS=1` to add Claude Code, Codex and Gemini CLI, then
`botrbac vm run --rules … -e ANTHROPIC_API_KEY -- claude`.

- `--folder DIR` shares another folder (default: the current one).
- `--no-network` gives the sandbox no network.
- `--dry-run` prints the `docker run` line without running it.
- `--clone` lets the agent work on a copy and gives you a patch to review; see
  [Clone mode](#clone-mode).
- `botrbac vm explain --rules FILE PATH…` says what the rules let the agent do with each path,
  and which rule decides.

## Rules

One per line, `#` for comments. Globs are relative to the shared folder.

| Rule | The agent may |
| --- | --- |
| `fs/read:<glob>` | see, list and read matching paths |
| `fs/write:<glob>` | also create, change, rename and delete them |
| `fs/deny:<glob>` | nothing: the path does not exist for it, whatever else matches |
| `fs/allow-secret:<glob>` | nothing by itself; lifts the built-in secrets rule (below) for matching paths |

- Anything no rule matches is hidden. `fs/deny` beats `fs/write`, which beats `fs/read`; order does
  not matter.
- `**` is any number of path parts, none included (`src/**` matches `src` too); `*` and `?` stay in
  one part. There is no "at any depth" for a bare name: write `**/.env`, not `.env`.
- A folder no rule matches is still listed when a rule could match something in it
  (`fs/read:docs/api/**` shows `docs`, holding only `api`).
- Names a Windows disk can read as another file are always hidden: a trailing dot or space
  (`.env.`), an 8.3 short name (`ENV~1`) or a `:` stream (`.env:$DATA`). They could otherwise open
  a file an `fs/deny` rule hides. This applies on every disk, Linux included, so ordinary files
  named like `draft~3` or `10:30.log` are hidden too; `botrbac vm explain` names this rule.
- `fs/deny` globs ignore case and Unicode normalization, because the folder may sit on a macOS or
  Windows disk where `.ENV` opens `.env`. Allow globs do not, which only ever refuses more.
- The rules use the same `fs/…` form as a role's tool patterns, so a role can carry them later.
- Two more sets of built-in rules apply on top of the file; see [Built-in rules](#built-in-rules).
- Every line of a rules file that is not blank or a `#` comment must be a valid rule: a typo such as
  `FS/deny:` or `fs:deny:` is an error, never a rule quietly left out. `vm run` and `vm explain`
  print how many rules they loaded.

Keep the rules file in a folder of its own, outside the shared folder: that folder is shared into
the sandbox read-only (only root there can open it), and `vm run` refuses rules inside the shared
folder, where an agent with `fs/write` could change them. It refuses an audit folder inside the
shared folder (or the other way round) for the same reason.

## Built-in rules

Some paths are treated the same way whatever the rules file says. `botrbac vm explain` names the
built-in rule when one decides, for example
`.git/hooks/pre-commit: protected by the built-in rule for files that run code later
(**/.git/hooks/**); fs/write:** does not apply`. Like `fs/deny`, they ignore case and Unicode
normalization, and they apply at any depth (in a nested project or a submodule too).

**Read-only: files that make code run later.** The agent can read them when a rule allows it,
but cannot change, create, delete or rename them, even under `fs/write`, and no rule switches
this off. Each of them makes something run on your computer, outside the sandbox, the next time
you use git, open the folder in an editor or agent, push, or `cd` into it:

| Paths (at any depth) | Why |
| --- | --- |
| `.git/hooks/**`, `.git/config`, `.git/config.worktree`; the same under `.git/modules/**` (submodules) and `.git/worktrees/*/config.worktree` | hooks, and config settings such as `core.hooksPath`, `core.fsmonitor`, filter and diff drivers |
| `.git` itself | a `.git` *file* (`gitdir: elsewhere`) points git at a config the agent wrote. Inside a `.git` folder, ordinary git work (objects, refs, the index, commits) is allowed |
| `.gitmodules`, `.gitattributes` | submodule `update = !command`; filter and diff drivers |
| `.claude/**`, `.mcp.json` | agent settings, hooks and MCP servers |
| `.vscode/**`, `.idea/**`, `.devcontainer/**` | editor tasks, launch and settings, dev containers |
| `.github/workflows/**` | CI that runs when you push |
| `.envrc`, `.husky/**`, `.pre-commit-config.yaml` | direnv, and git hook managers |

A rename cannot get around this: moving a file onto one of these names, or moving a folder that
holds one (or would hold one where it lands), is refused like any other move of a read-only
file.

What this costs inside the sandbox: `git config …`, `git remote add`, `git push -u` and anything
else that writes `.git/config` fail, and so do `git init`, `git clone` and `git submodule update`
inside `/work` (they create a `.git`). Commits, branches, `git add`, `git stash` and the like
work. Set up remotes and clones outside the sandbox, or clone into `/tmp` inside it.

Not in the list, on purpose: `package.json` scripts, `Makefile`, `pyproject.toml`, `setup.py`,
`Cargo.toml` build scripts, `conftest.py`, and the code itself. They also run code when you build
or test, but they are the project's ordinary files, which an agent is there to change; making them
read-only would stop most work. Review the diff before you run what the agent wrote, as with any
change. Two gaps remain in git itself: a folder the agent fills with `HEAD`, `config`, `objects/`
and `refs/` is a bare repository, and git run *inside that folder* reads its config. Setting
`git config --global safe.bareRepository explicit` on your computer closes that.

**Hidden: common secret files.** These are hidden as if an `fs/deny` rule named them, so the agent
cannot see, read or create them, and everything inside the folders is hidden too:

- `.env` and `.env.*` (but not `.env.example`, `.env.sample` or `.env.template`)
- private keys: `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`
- `.netrc`, `.npmrc`, `.pypirc`, and the folders `.aws`, `.ssh` and `.gnupg`

When the agent really needs one of them (a test `.env.test`, Keynote files, which end in `.key`),
lift the rule for those paths only with `fs/allow-secret:<glob>`, for example
`fs/allow-secret:.env.test` or `fs/allow-secret:slides/*.key`. It grants nothing by itself: the
path still needs an `fs/read` or `fs/write` rule, and an `fs/deny` rule still hides it. It names
the hidden path itself, so to show a file in `.ssh` both `fs/allow-secret:.ssh` and the file's own
name (if it is a key) must be lifted. Only this secrets rule can be lifted; the read-only rule and
the Windows names rule cannot.

## Layers: organisation rules the local ones cannot widen

`vm run` and `vm explain` can take more than one rules file. Each is a **layer**:

| Layer | Where it comes from |
| --- | --- |
| org | `--org-rules FILE`, else `<botrbac home>/vm-rules/org.txt` when that file exists |
| role | the `fs/` rules of the signed role in force (below), one layer per role |
| local | `--rules FILE`, as before |

- An `fs/deny` in any layer hides the path.
- Otherwise the agent gets the **least** any layer gives: writable only if every layer allows
  writing, readable only if every layer allows reading. Each layer is an **allowlist ceiling**:
  what the org file does not allow is hidden, however wide the local rules are. An org that only
  wants to forbid a few paths writes `fs/write:**` and its `fs/deny` rules.
- A layer that is **absent restricts nothing**: no org file, or a role without `fs/` rules. A layer
  that is there but cannot be read or parsed hides everything, as a single file does.
- A folder is listed only when every layer would list it.

```
$ botrbac vm explain --rules rules.txt --org-rules org.txt docs/a.md Makefile src/.env
docs/a.md: read by fs/read:docs/** (org rules); local allows write
Makefile: hidden: no fs/read or fs/write rule in the org rules matches
src/.env: hidden by fs/deny:**/.env (local rules)
```

Every layer's folder is shared read-only at `/srv/rules-<layer>` (beside `/srv/rules`, all under
root-only `/srv`) and read again when it changes, so each one narrows a running agent. Audit rows
name the layer that refused. The same placement rules apply as for the local file (outside the
shared folder), and a layer file may not sit directly in botrbac's own folder, which holds your
login. "Org" is a convention: on a computer you administer you can change the file, as with the
rest of Terminal. To make it binding, have device management install it where you cannot write
and pass `--org-rules`.

### Rules from the signed role

With `--role NAME`, `--use-role`, or inside a `botrbac run --role` session, the role layer holds
the `fs/` rules of each role in force: the computer's role, each `--role` the session was narrowed
to, and `NAME`. They come from the policy Terminal already caches and checks (the site's signature,
this terminal, no older than the newest one seen, the offline grace); nothing new is read from the
website. When that policy cannot be used (not logged in, offline too long, edited), `vm run`
refuses to start, and a running sandbox hides everything. `vm run` writes the rules to
`<botrbac home>/vm-role/run-<pid>/role.txt` and rewrites it every 5 seconds while the agent runs,
so a narrower role fetched by `botrbac sync` or the gateway narrows the agent.

Only role patterns of the form `fs/<read|write|deny>:<glob>` count, so a tool pattern such as
`fs/read_file` for an MCP server called `fs` is left alone. **Limit:** the website checks role
patterns as tool patterns, which allow one path part and a trailing `*` (`fs/read:*`,
`fs/deny:.env`) but not `fs/read:src/**`. Fuller rules in roles need the website to accept them;
until then, put them in an org or local file.

## What the agent sees

| The agent tries | It gets |
| --- | --- |
| a hidden path, however built (`cat .env`, `open("/work/.env")`, `cat ${f}nv`) | No such file or directory; it is left out of listings |
| writing a read-only path | Permission denied; `ls -l` already shows it without write bits |
| creating a hidden name where writes are allowed (`src/.env`) | Permission denied |
| changing, creating or renaming onto a [built-in read-only path](#built-in-rules) (`.git/hooks/pre-commit`, `.envrc`, `.claude/settings.json`) | Permission denied |
| moving a file out of the writable area, or onto a hidden name | Permission denied |
| moving a folder that holds a hidden or read-only file | Permission denied (past 10,000 entries: "cross-device", so `mv` copies file by file, each checked) |
| a FIFO, socket or device already in the folder | Permission denied: only regular files are opened |
| a hard link | Operation not permitted (it would give a file a second name under other rules) |
| a symlink pointing outside the shared folder (absolute, or `..` past its top), at a hidden path, or with `..` after the start | Operation not permitted: the link would stay on your disk, where your own tools follow it |
| a folder swapped for a symlink while it works (`src/d -> ..`) | Permission denied: paths are walked one folder at a time and symlinks on the way are never followed |
| setuid or setgid bits (`chmod u+s`, creating a file with them) | dropped |
| `unshare`, `setns`, `mount`, or `clone` with new namespaces | Operation not permitted (a seccomp filter on the agent) |
| the raw share, `/srv` | Permission denied |
| `umount /work`, `mount`, `sudo`, capabilities | refused: the agent has none and cannot gain any |

Files appear to belong to the agent, so `git` works without `safe.directory`; on the shared disk,
new files belong to you.

### Why was that refused?

The agent only gets an error number ("No such file or directory", "Permission denied"), which does
not say a rule is behind it. So the filesystem also keeps its last 50 refusals in
`/run/botrbac/denials` (named in the agent's `BOTRBAC_DENIALS` variable), and `botrbac vm why`
prints the last 20 (`--last N` for more):

```
$ botrbac vm why
# botrbac: the file operations the sandbox refused lately, newest last.
# Paths are relative to /work. The rules are the person's; ask them to change one.
22:53:40Z  ENOENT  lookup      ".env": hidden by the built-in rule for secrets (**/.env)
22:53:40Z  EACCES  open        "README.md": read-only: read by fs/read:**
22:53:40Z  EACCES  rename      "box -> box2": something inside the folder is hidden or read-only; move the files one by one
```

The image tells the agent about it: interactive shells print a one-line hint, and the agents'
user-level instruction files (`~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/GEMINI.md`
in the agent's home, not in your folder) say to run `botrbac vm why`.

- **It names only paths the agent asked for.** Each row is the path of an operation the agent
  made, so it already knows the name. Where the reason would name another path (a folder move
  refused because of a hidden file inside), the row says "something inside" instead; your audit
  file keeps the full reason. A row for a hidden path reads the same whether the file exists or
  not, so the list is no way to find out. It does show the rule's text, so the agent learns the
  shape of the rule that matched (`fs/deny:**/*merger*`), not only that one did.
- **It is outside `/work` and not on your disk.** It sits in a folder of the sandbox that root
  owns: the agent can read it but not change, rename or delete it, and no file in your folder
  (a `.botrbac` of your own, say) is shadowed or hidden by it. A file in `/work` served by the
  filesystem itself would have needed a reserved name in your folder and an exception in every
  operation; a plain root-owned file is simpler and has nothing to get wrong.
- It is written at most five times a second; a refusal shows up within 0.2 s. git's own attempts
  at hard links inside `.git` (it falls back to renaming) are left out, so they do not crowd out
  the rest. If the file cannot be written, the list stops; file operations are never affected.

**Rule changes apply live.** The rules file is read again when it changes (checked at most once a
second; the kernel may keep a looked-up name for another second). Editing it on your computer
narrows a running agent from its next file operation, including reads and writes on files it
already has open. A file that cannot be read or parsed hides everything until it is fixed.

Two things a narrower rule cannot take back: what the agent already read, and a file it has
mapped into memory (`mmap`) or whose pages the kernel still has cached, which can keep serving
reads without asking the filesystem. An open file is checked against its path at the last
rename the agent made; a rename you make on your own computer meanwhile is not seen.

## Clone mode

`botrbac vm run --clone --rules FILE -- claude` keeps the agent's changes off your folder until
you have read them:

1. Your folder is shared read-only (at `/srv/raw`, root's only). Before the agent starts, root
   copies into the sandbox (`/srv/work`, root's only) what the rules let the agent see. Hidden
   paths (`fs/deny`, or no rule) are not copied at all: the filesystem would hide them anyway, but
   a file that is not there cannot leak through a bug in it, nor end up in the patch. Symlinks are
   copied as links, never followed; FIFOs, sockets and devices are left out; setuid bits dropped.
   `.git` is copied like any other folder (when the rules show it), so `git` works on the copy.
2. Root takes a snapshot of the copy in a git folder of its own (never the copy's `.git`).
3. The agent works in `/work` as usual: `botrbac vm fs` serves the copy, with every rule applied.
4. When the agent exits (Ctrl-C included), the filesystem stops and root snapshots the copy again
   and writes the difference to the output folder, `--clone-out DIR` (default
   `~/.config/botrbac/vm-clones/<date-time>/`):
   - `changes.patch`: every file the agent created, changed (mode included) or deleted, binary
     files too, as a `git apply` patch. Ignored files count; `.git` never does, so the agent's
     commits come back as the file changes they made.
   - `files.txt`: one line per file, `A`, `M` or `D` and the path. `vm run` prints it.
   - `commits.bundle`, when the folder is a git repository and the agent committed: its new
     branches and commits. `git fetch DIR/commits.bundle 'refs/heads/*:refs/remotes/botrbac-vm/*'`
     shows them as `botrbac-vm/<branch>`. The bundle is made as the agent, through `/work`: the
     copy's `.git` is the agent's to change, so root never runs git on it after the agent.
   - `not-in-patch.txt`, if git refused a name the agent created (such as `.GIT/config`).

Then:

```
botrbac vm apply ~/.config/botrbac/vm-clones/20261202-101500/changes.patch --folder ~/code/myproject
```

prints the patch and its summary (control characters shown as `\x1b`, so the agent's text cannot
drive your terminal) and applies it after you answer `y` (or with `--yes`). It refuses a patch
that touches a path outside the folder, anything in `.git` (in any case: hooks and config there
run code), a name a Windows disk reads as another file, or a symlink, and runs `git apply --check`
first. `--rules FILE` also refuses paths those rules do not let the agent write. It applies to the
folder as a plain folder, so it works in a repository's subfolder too; plain `git apply` from a
subfolder skips the patch without a word (run it at the top with `--directory=<subfolder>`).

Limits: the copy is made when the sandbox starts, from the rules then (a rule widened later does
not bring a file in); it costs disk in the container and time on a large folder (this repository
with its `.venv`, 7,500 files and 300 MB: about 2 s to copy and 2 s to snapshot). Changes inside
a nested repository or submodule are not in the patch. If the container is killed (`docker kill`,
or `docker stop` past its 10 seconds), the copy is lost and no patch is written; your folder is
unchanged either way.

## Audit

`botrbac vm run --audit-dir DIR` (default `~/.config/botrbac/vm-audit/`) gets `fs-audit.jsonl`,
one JSON object per line:

```
{"decision": "deny", "op": "lookup", "path": ".env", "reason": "hidden by fs/deny:**/.env", "ts": …}
{"decision": "deny", "op": "open", "path": "README.md", "reason": "read-only: read by fs/read:**", "ts": …}
{"decision": "allow", "op": "create", "path": "src/new.py", "ts": …}
```

Every refusal and every change is kept; a read and a lookup once per path for each run. The agent
decides how many operations it makes, so the file is limited: at most 200 rows a second (bursts of
1,000), with a `suppressed` row counting the rest, and nothing past 50 MB but one `audit-full`
row. A write that fails (a full disk) stops the audit with a message in `fs.log`; it never turns
into an error on the agent's file operation. The filesystem's own messages go to `fs.log` in the
same folder.

`botrbac vm policy log` reads the audit folder on your computer and prints the latest denials:

```
$ botrbac vm policy log --since 1h
2026-12-02 23:00:01  deny   open    docs/g.md   read-only: read by fs/read:docs/** (org rules); local allows write
2026-12-02 23:00:01  deny   lookup  .env        hidden by fs/deny:**/.env (local rules)
2 denials. From /home/me/.config/botrbac/vm-audit
```

`--since 10m|2h|3d|1w|<date>`, `--op lookup,open`, `--decision deny|allow|any` (default `deny`),
`--path GLOB`, `-n N` (default the latest 50, `0` for all), `--json` (JSON lines as in the file),
`--audit-dir DIR`. It reads every `*.jsonl` file in the folder and never prints control characters
from a path.

## Safe defaults

The sandbox gets nothing from your computer but the folder, the rules and the audit folder:

- **No SSH agent, no Docker or Podman socket, no other host socket.** `vm run` never shares
  `SSH_AUTH_SOCK` and refuses `-e SSH_AUTH_SOCK`: it would let the agent sign in to servers as
  you. Give it a deploy key or token of its own. Every `docker run` line `vm run` builds is
  checked, and one that would share a socket (`/var/run/docker.sock`, Docker Desktop's, Colima's,
  OrbStack's, the SSH agent's), a folder holding one, `--privileged`, the host's network (where
  abstract Unix sockets live), PID, IPC or user namespace, or an `--env-file`, is refused.
- **No environment** but what `-e` names. Naming a variable that only points at a host socket
  (`DOCKER_HOST`, `DBUS_SESSION_BUS_ADDRESS`, `XDG_RUNTIME_DIR`, ...) gets a warning: the socket is
  not there.
- **Only the project folder.** `vm run` refuses a shared folder that is or holds your home folder
  or botrbac's folder, or is inside botrbac's folder; `--unsafe-folder` shares it anyway and says
  so. It always refuses one that holds a rules folder or the audit folder. Folders are compared by
  path and by device and inode, so another spelling of the same folder (a disk that ignores case,
  a bind mount, a symlink) is caught. A folder that overlaps a coding agent's settings (`~/.claude`,
  `~/.codex`, `~/.gemini`, `~/.cursor`, `~/.config/opencode`, ...) gets a warning but runs: with
  `fs/write` there, the agent could change hooks that run on your computer.
- **MCP servers on your computer are not covered.** An agent in the sandbox that is configured
  with a stdio MCP server started on your computer, or an HTTP one it reaches there, gets whatever
  that server can do, outside the sandbox and its rules. Configure MCP servers inside the sandbox
  (they then see `/work` through the rules), or put them behind `botrbac gateway` with a role.

## What it can and cannot guarantee

- **The agent cannot get out.** It runs without capabilities, cannot unmount `/work` or open
  `/srv`, and every file operation inside `/work` goes through the rules. It is not a guarantee
  against a bug in the kernel, FUSE or the container runtime.
- **The container keeps more than the agent.** Mounting FUSE needs `--cap-add SYS_ADMIN` and, on
  Ubuntu hosts, `apparmor=unconfined`. Docker decides its seccomp profile from the container's
  capabilities, so that would let any process create namespaces; `botrbac vm confine` puts a
  seccomp filter on the agent that refuses namespaces and mounts again (x86-64 and arm64 only; on
  other machines the agent is not started). A tailored AppArmor profile instead of `unconfined`
  is still to do.
- **It must be started in the sandbox.** An agent started on your computer, outside it, is not
  covered. Making that pointless (model and tool credentials only inside the sandbox), easy to
  avoid (launchers) and visible (the commit trailer, `doctor`) is the next step, not built yet.
- **The person who owns the computer** can still change the rules or skip the sandbox, as with the
  rest of Terminal.
- **Network.** Without `--no-network`, the agent can send what it is allowed to read anywhere.
  An allowlist proxy is a next step.
- **Within the rules, it is passthrough:** an allowed script can still be run, an allowed file can
  still hold a secret.

## Not built yet

- Roles holding full file rules: the role layer works, but the website accepts only one path part
  per pattern (above). Audit rows into `audit.db` and the website's Activity page.
- A VM per sandbox instead of a container in a shared VM: designed in
  [sandbox-microvm.md](sandbox-microvm.md), with an untested `--backend lima` prototype.
- The gateway on the host, outside the agent's reach, with tool credentials only issued to it.
- An image published per release, instead of building it from the repository.
- Speed: see [Speed](#speed). Commands that touch many files are still 2-20 times slower than
  outside the sandbox (they were 7-45 times).

## Speed

The filesystem is Python ([mfusepy](https://pypi.org/project/mfusepy/)), so each file operation the
agent makes costs a round trip into a Python process. What keeps that cheap, and what it costs:

- **Decisions are remembered per path, for one version of the rules.** `access`, `denied`, `visible`
  and `explain` remember their answer for each path on the rules object that gave it. A changed rules
  file makes a new rules object with an empty memory, so a narrowed rule is never answered from an
  older decision (`tests/test_vm_speed.py`). At most 100,000 answers are kept (about 40 MB), then the
  memory starts again. New rule kinds added inside these methods are remembered the same way.
- **The kernel keeps answers for 1 s, as before.** A looked-up name, its attributes and "no such file"
  are kept for at most `KERNEL_CACHE_SECONDS` (1 s), and the rules file is checked at most once a
  second, so a narrowed rule reaches every path within about 2 s; measured in the sandbox, a file kept
  open in a loop was refused 0.75 s after the rules file changed. mfusepy has no way to tell the
  kernel to forget its answers when the rules change, so these stay short. Creating a file through
  the filesystem replaces a remembered "no such file". The page-cache options (`kernel_cache`,
  `auto_cache`, `writeback_cache`) stay off: they would let reads on a file opened before a narrowing
  skip the check for longer.
- **Listings carry each name's type and inode number**, read from the folder itself, so `find -type f`
  does not look up every name. Hidden names are left out as before.
- **Real inode numbers** (`use_ino`): `git` keeps them in its index and re-reads every file whose
  number changed. Files still appear to belong to the agent, so the first `git status` after you ran
  `git` on your computer still re-reads files once (the owner in the index differs).
- **One thread** (`nothreads`): Python runs one thread at a time anyway, and handing each request
  between libfuse's threads made every workload measured 2-3 times slower.
- **Not cached:** the walk to each file, one folder at a time without following symlinks, is still
  done on every operation. It is the defence against a folder swapped for a symlink, and keeping
  folder handles open would tie them to folders that may since have been moved or replaced. It costs
  a tenth to a sixth of the Python time. Audit rows for reads are deduplicated in memory (a set lookup).

Measured on a copy of this repository (770 files, 150 folders) on a 4-core Linux machine that other
work was also using, so single numbers vary by up to 2x; each is the median of 7 runs after one
warm-up, and the table gives the median of 3 rounds (ms):

| Command | outside | sandbox before | sandbox now |
| --- | --- | --- | --- |
| `git status` | 4 | 31 | 14 |
| `git status`, index last written outside the sandbox (`GIT_OPTIONAL_LOCKS=0`) | 3 | 138 | 66 |
| `find . -type f \| wc -l` | 6 | 68 | 20 |
| `grep -rI -c def .` | 5 | 143 | 76 |
| `cat` of all 240 `.py` files | 10 | 137 | 57 |
| 1,000 small files: mkdir, create, write, chmod, rename, then `rm -r` | 386 | 2,692 | 918 |

Rewriting the filesystem in Rust or Go was left out. After the changes above, the Python rules work
and system calls in `PolicyOps` take about a quarter to a third of the time an operation takes (a
profile of the same workloads calling it directly); the rest is mfusepy's ctypes layer, the Python
interpreter and the kernel round trip. A compiled, multi-threaded filesystem would likely bring
these to 1.5-3 times the time outside (an estimate, not measured), mostly helping package installs and builds; for an agent
that mostly reads and searches, the gain is smaller than the cost of keeping two implementations
of the rules in step.

## Code

`src/botrbac_cli/fsrules.py` (the rules, pure Python), `src/botrbac_cli/policyfs.py` (the
filesystem; its logic runs without FUSE, so `tests/test_vm_sandbox.py` calls it directly),
`src/botrbac_cli/vm.py` (`botrbac vm`), `src/botrbac_cli/confine.py` (the seccomp filter),
`src/botrbac_cli/denials.py` (the agent's list of refusals; `tests/test_vm_guard.py` with the
built-in rules), `src/botrbac_cli/vmclone.py` (clone mode),
`src/botrbac_cli/fslayers.py` (layers), `src/botrbac_cli/vmsafe.py` (safe defaults),
`src/botrbac_cli/vmlog.py` (`vm policy log`), `src/botrbac_cli/vmlima.py` and
`vm/lima/botrbac.yaml` (the Lima prototype), `vm/Dockerfile` and `vm/entrypoint.sh` (the image).
The FUSE binding is [mfusepy](https://pypi.org/project/mfusepy/), the `vm` extra.
