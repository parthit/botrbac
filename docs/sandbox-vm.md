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
- `fs/deny` globs ignore case and Unicode normalization, because the folder may sit on a macOS or
  Windows disk where `.ENV` opens `.env`. Allow globs do not, which only ever refuses more.
- The rules use the same `fs/…` form as a role's tool patterns, so a role can carry them later.

Keep the rules file in a folder of its own, outside the shared folder: that folder is shared into
the sandbox read-only (only root there can open it), and `vm run` refuses rules inside the shared
folder, where an agent with `fs/write` could change them.

## What the agent sees

| The agent tries | It gets |
| --- | --- |
| a hidden path, however built (`cat .env`, `open("/work/.env")`, `cat ${f}nv`) | No such file or directory; it is left out of listings |
| writing a read-only path | Permission denied; `ls -l` already shows it without write bits |
| creating a hidden name where writes are allowed (`src/.env`) | Permission denied |
| moving a file out of the writable area, or onto a hidden name | Permission denied |
| moving a folder that holds a hidden or read-only file | Permission denied (past 10,000 entries: "cross-device", so `mv` copies file by file, each checked) |
| a hard link | Operation not permitted (it would give a file a second name under other rules) |
| the raw share, `/srv` | Permission denied |
| `umount /work`, `mount`, `sudo`, capabilities | refused: the agent has none and cannot gain any |

Files appear to belong to the agent, so `git` works without `safe.directory`; on the shared disk,
new files belong to you.

**Rule changes apply live.** The rules file is read again when it changes (checked at most once a
second; the kernel may keep a looked-up name for another second). Editing it on your computer
narrows a running agent from its next file operation. A file that cannot be read or parsed hides
everything until it is fixed.

## Audit

`botrbac vm run --audit-dir DIR` (default `~/.config/botrbac/vm-audit/`) gets `fs-audit.jsonl`,
one JSON object per line:

```
{"decision": "deny", "op": "lookup", "path": ".env", "reason": "hidden by fs/deny:**/.env", "ts": …}
{"decision": "deny", "op": "open", "path": "README.md", "reason": "read-only: read by fs/read:**", "ts": …}
{"decision": "allow", "op": "create", "path": "src/new.py", "ts": …}
```

Every refusal and every change is kept; a read and a lookup once per path for each run. The
filesystem's own messages go to `fs.log` in the same folder.

## What it can and cannot guarantee

- **The agent cannot get out.** It runs without capabilities, cannot unmount `/work` or open
  `/srv`, and every file operation inside `/work` goes through the rules. It is not a guarantee
  against a bug in the kernel, FUSE or the container runtime.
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
`src/botrbac_cli/vm.py` (`botrbac vm`), `vm/Dockerfile` and `vm/entrypoint.sh` (the image).
The FUSE binding is [mfusepy](https://pypi.org/project/mfusepy/), the `vm` extra.
