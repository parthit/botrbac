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
- `--network rules|open|none|learn`: only the hosts `net/` rules allow, through a proxy (the
  default when the rules file has `net/` rules; see [Network](#network)); any host (the default
  otherwise); none (`--no-network` does the same); or every public host, recorded.
- `--secret NAME=host[,host…]` keeps a credential out of the sandbox ([Secrets](#secrets-the-agent-never-holds)).
- `--dry-run` prints the `docker run` line without running it.
- `botrbac vm explain --rules FILE PATH…` says what the rules let the agent do with each path,
  and which rule decides (`--host HOST[:PORT]` does the same for the network).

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

## Network

Put `net/` rules in the same rules file and the agent reaches only the hosts they allow:

```
net/allow:api.anthropic.com
net/allow:pypi.org
net/allow:*.githubusercontent.com:443
net/deny:gist.githubusercontent.com
```

| Rule | The agent may |
| --- | --- |
| `net/allow:<host>[:<port>]` | connect to matching hosts (any port when none is given) |
| `net/deny:<host>[:<port>]` | never connect, whatever else matches |

- `<host>` is a name (`pypi.org`), `*.<domain>` (any name under it, not the domain itself), `*`
  (every name), an IP address (`[2001:db8::1]:443` with a port) or a network (`10.1.0.0/16`).
  Names ignore case and a trailing dot.
- Anything no rule allows is refused. `net/deny` beats `net/allow`; order does not matter.
- The same strict parsing as `fs/` rules: `NET/allow:` or `net:allow:` is an error, never a rule
  left out. An unreadable or broken file refuses every connection until it is fixed.
- Rule changes apply live, from the next connection (checked at most once a second). A connection
  already open stays open.

### How it works

With `net/` rules in the file, `vm run` picks `--network rules`. The agent then runs in a network
namespace of its own that holds only loopback: no route out, no DNS. Root creates it in the
sandbox (`botrbac vm isolate`) before it drops every privilege, opens a listening socket on
`127.0.0.1:3128` inside it, and hands that socket over a root-only Unix socket to the proxy
(`botrbac vm egress`), which runs in the sandbox's ordinary namespace. So the proxy accepts the
agent's connections on one side and makes its own on the other; there is no relay process for
the agent to change. Before the agent starts, `vm isolate` tries a direct connection to
`1.1.1.1:443` from the agent's namespace and refuses to start the agent if it works (an audit row,
op `net-self-check`, either way). The agent cannot leave its namespace: the seccomp filter refuses
`setns` and `unshare`, and it has no capabilities.

The agent gets `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` (and the lower-case forms) set to
`http://127.0.0.1:3128`, and `NO_PROXY=localhost,127.0.0.1,::1`. The proxy speaks HTTP CONNECT
(HTTPS and any other TCP), plain HTTP requests (`GET http://…`), and SOCKS5 CONNECT on the same
port (`socks5h://127.0.0.1:3128`). A tool that ignores the proxy variables, or resolves names
itself first, gets no network.

For each connection the proxy:

1. checks the host against the rules: the CONNECT or SOCKS host; for plain HTTP, the URL's host,
   and the `Host` header must name the same one; for TLS, the server name in the ClientHello (SNI)
   must be the CONNECT host too, so an allowed name cannot front for another on the same CDN;
2. resolves the name itself and refuses it if any answer is not a public address: loopback,
   private (10/8, 172.16/12, 192.168/16, fc00::/7), link-local (169.254/16, fe80::/10), CGNAT
   (100.64/10), the cloud metadata addresses (169.254.169.254, fd00:ec2::254), multicast, and
   IPv4 hidden in IPv6 forms of these. A `net/allow` rule naming the address or a network holding
   it lets it through (`net/allow:10.0.0.0/8:5432`);
3. connects to an address it checked, never to the name again, so a second DNS answer cannot swap
   in another address;
4. writes an audit row (below).

**Upstream proxy.** Where the sandbox itself must go out through a proxy, give
`--upstream-proxy http://host:port` (and `--upstream-ca FILE` if it intercepts TLS); the proxy
also honours `HTTPS_PROXY` passed with `-e`. The upstream then resolves names itself: botrbac
still refuses a name that resolves to a non-public address in the sandbox, but cannot pin the
address the upstream connects to, and a name the sandbox cannot resolve is left to the upstream.

**Learn mode.** `--network learn` allows every public name (still refusing non-public addresses
and `net/deny` rules) and records each one. `botrbac vm network lock` then prints `net/allow`
lines for every host the audit shows reached, to review and paste into the rules file.

`botrbac vm explain --rules FILE --host api.github.com` says what the rules do with a host (port
443 and 80 unless you give one), and which rule decides.

### Secrets the agent never holds

```
export ANTHROPIC_API_KEY=sk-…
botrbac vm run --rules rules.txt --secret ANTHROPIC_API_KEY=api.anthropic.com -- claude
```

`--secret NAME=host[,host…]` takes the value from `$NAME` on your computer (or
`--secret-file NAME=PATH`). The agent's `$NAME` is a placeholder such as
`botrbac-placeholder-3f9c…`; the value goes only to the proxy, in a file under `/srv` that only
root in the sandbox can open, written to a private folder under botrbac's folder and removed when
the sandbox ends. It is never on the `docker run` line or in the agent's environment.

For a host a secret is bound to (exact names only, no wildcards), the proxy ends the agent's TLS
itself, with a certificate from a CA made for this run: its key stays in the proxy's memory, it
can only sign for the bound names (X.509 name constraints) and it expires after a week. The
agent trusts it through `SSL_CERT_FILE`, `CURL_CA_BUNDLE`, `REQUESTS_CA_BUNDLE`, `GIT_SSL_CAINFO`,
`PIP_CERT`, `AWS_CA_BUNDLE`, `CARGO_HTTP_CAINFO` (the system CAs plus this one) and
`NODE_EXTRA_CA_CERTS`. The proxy then:

- replaces the placeholder in request headers only, and only in these shapes: the whole value
  (`x-api-key: <placeholder>`), `Bearer <placeholder>` or `Token <placeholder>`, and
  `Basic base64(user:<placeholder>)` (how git sends `x-access-token:<token>`). Anything else keeps
  the placeholder;
- requires the `Host` header to name the bound host;
- opens TLS to the real host and checks its certificate against the system CAs (plus the upstream
  proxy's CA, if given). A host it cannot verify gets nothing;
- replaces the value with the placeholder if it shows up in a response header.

The secret is used only over HTTPS. A placeholder sent anywhere else closes the connection, with
an audit row naming the secret: in a plain-HTTP request (to any host, the bound one too), in
clear text inside any tunnel, or another secret's placeholder inside a bound host's TLS session.
Inside a TLS session to a host no secret is bound to, the proxy cannot see a placeholder; it is
not the value, so nothing leaks.

Known gaps: a bound host that echoes request headers back in a response *body* (or a header in
another encoding) hands the value to the agent; bind secrets only to the API hosts that need
them. Requests go over HTTP/1.1 to bound hosts (the proxy offers no HTTP/2 there). Secrets
cannot yet be limited to a path or method.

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

The proxy writes the same kind of rows, op `net`, to `net-audit.jsonl` next to it (its own
messages to `net.log`), one per connection and one per request to a host with a secret, with the
same limits. Secret values are never written; a row names the secret.

```
{"decision": "allow", "op": "net", "path": "pypi.org:443", "reason": "allowed by net/allow:pypi.org, 151.101.0.223", "ts": …}
{"decision": "deny", "op": "net", "path": "169.254.169.254:80", "reason": "169.254.169.254 is not a public address (no net/allow rule names it)", "ts": …}
{"decision": "allow", "op": "net", "path": "api.anthropic.com:443", "reason": "POST: secret ANTHROPIC_API_KEY put in", "ts": …}
```

`botrbac vm network log [--blocked]` prints them; `botrbac vm network lock` turns the allowed ones
into `net/allow` rules.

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
- **Network.** With `net/` rules, the agent reaches only allowed hosts, and only through the
  proxy; an allowed host can still receive what the agent can read. Without `net/` rules (or with
  `--network open`) it can send it anywhere. The proxy runs as root in the sandbox and both parses
  the agent's bytes and holds the secrets; splitting it into an unprivileged parser and a small
  broker that holds secrets and opens connections is still to do. In `rules` mode the container
  also gets `--cap-add NET_ADMIN`, for root to bring up loopback in the agent's namespace; the
  agent never holds it.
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
`src/botrbac_cli/vm.py` (`botrbac vm`), `src/botrbac_cli/confine.py` (the seccomp filter),
`vm/Dockerfile` and `vm/entrypoint.sh` (the image).
`src/botrbac_cli/netrules.py` (the `net/` rules, pure Python) and `src/botrbac_cli/egress.py` (the
proxy, the run's CA and `vm isolate`); `tests/test_vm_egress.py` runs the proxy in-process
against local servers, with a fake resolver.
The FUSE binding is [mfusepy](https://pypi.org/project/mfusepy/), the `vm` extra.
