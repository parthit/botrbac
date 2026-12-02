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
- `botrbac vm explain --rules FILE PATH…` says what the rules let the agent do with each path,
  and which rule decides.

## Rules

One per line, `#` for comments. Globs are relative to the shared folder.

| Rule | The agent may |
| --- | --- |
| `fs/read:<glob>` | see, list and read matching paths |
| `fs/write:<glob>` | also create, change, rename and delete them |
| `fs/deny:<glob>` | nothing: the path does not exist for it, whatever else matches |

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
- Every line of a rules file that is not blank or a `#` comment must be a valid rule: a typo such as
  `FS/deny:` or `fs:deny:` is an error, never a rule quietly left out. `vm run` and `vm explain`
  print how many rules they loaded.

Keep the rules file in a folder of its own, outside the shared folder: that folder is shared into
the sandbox read-only (only root there can open it), and `vm run` refuses rules inside the shared
folder, where an agent with `fs/write` could change them. It refuses an audit folder inside the
shared folder (or the other way round) for the same reason.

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

**Rule changes apply live.** The rules file is read again when it changes (checked at most once a
second; the kernel may keep a looked-up name for another second). Editing it on your computer
narrows a running agent from its next file operation, including reads and writes on files it
already has open. A file that cannot be read or parsed hides everything until it is fixed.

Two things a narrower rule cannot take back: what the agent already read, and a file it has
mapped into memory (`mmap`) or whose pages the kernel still has cached, which can keep serving
reads without asking the filesystem. An open file is checked against its path at the last
rename the agent made; a rename you make on your own computer meanwhile is not seen.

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
- Speed: the filesystem is Python. `git status` on this repository takes about 0.3 s inside the
  sandbox against 0.04 s outside; caching decisions per path and rules version is the first fix.

## Code

`src/botrbac_cli/fsrules.py` (the rules, pure Python), `src/botrbac_cli/policyfs.py` (the
filesystem; its logic runs without FUSE, so `tests/test_vm_sandbox.py` calls it directly),
`src/botrbac_cli/vm.py` (`botrbac vm`), `src/botrbac_cli/confine.py` (the seccomp filter),
`vm/Dockerfile` and `vm/entrypoint.sh` (the image), `src/botrbac_cli/fslayers.py` (layers),
`src/botrbac_cli/vmsafe.py` (safe defaults), `src/botrbac_cli/vmlog.py` (`vm policy log`),
`src/botrbac_cli/vmlima.py` and `vm/lima/botrbac.yaml` (the Lima prototype).
The FUSE binding is [mfusepy](https://pypi.org/project/mfusepy/), the `vm` extra.
