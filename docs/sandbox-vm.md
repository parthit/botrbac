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

- Rules from the signed role (and `--role` narrowing, which already works the same way for tools)
  instead of a local file; audit rows into `audit.db` and the website's Activity page.
- The gateway on the host, outside the agent's reach, with tool credentials only issued to it.
- An image published per release, instead of building it from the repository.
- Speed: the filesystem is Python. `git status` on this repository takes about 0.3 s inside the
  sandbox against 0.04 s outside; caching decisions per path and rules version is the first fix.

## Code

`src/botrbac_cli/fsrules.py` (the rules, pure Python), `src/botrbac_cli/policyfs.py` (the
filesystem; its logic runs without FUSE, so `tests/test_vm_sandbox.py` calls it directly),
`src/botrbac_cli/vm.py` (`botrbac vm`), `src/botrbac_cli/vmclone.py` (clone mode), `src/botrbac_cli/confine.py` (the seccomp filter),
`vm/Dockerfile` and `vm/entrypoint.sh` (the image).
The FUSE binding is [mfusepy](https://pypi.org/project/mfusepy/), the `vm` extra.
