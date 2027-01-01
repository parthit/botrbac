# Sandbox VM (prototype)

**Status: experimental (prototype).** Barely wired to the website: rules come from a local file
(a role can add `fs/` rules on top), and the audit rows stay in a local folder, except one summary
row per tool call ([Which call did what](#which-call-did-what)). Everything else in
[terminal.md](terminal.md) works as before.

Terminal's hooks read what an agent *asks for*: tool names, programs in a shell command, paths
written in the call. A path built at run time (`f=.e; cat ${f}nv`, a script, a compiled
program) gets past them ([What it can and cannot guarantee](terminal-reference.md#what-it-can-and-cannot-guarantee)).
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
- `--secret NAME=host[/path][,host[/path]…]` keeps a credential out of the sandbox, and
  `--secret-methods NAME=GET,…` limits it to some methods ([Secrets](#secrets-the-agent-never-holds)).
- `--dry-run` prints the `docker run` line without running it.
- `--clone` lets the agent work on a copy and gives you a patch to review; see
  [Clone mode](#clone-mode).
- `botrbac vm explain --rules FILE PATH…` says what the rules let the agent do with each path,
  and which rule decides (`--host HOST[:PORT]` does the same for the network).

## Rules

One per line, `#` for comments. Globs are relative to the shared folder.

| Rule | The agent may |
| --- | --- |
| `fs/read:<glob>` | see, list and read matching paths |
| `fs/write:<glob>` | also create, change, rename and delete them |
| `fs/deny:<glob>` | nothing: the path does not exist for it, whatever else matches |
| `fs/allow-secret:<glob>` | nothing by itself; lifts the built-in secrets rule (below) for matching paths |
| `fs/mark:<glob>` | nothing by itself; once the agent reads a matching file, its network narrows ([Marked files](#marked-files)) |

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
| `.git/commondir`, and the same under `.git/modules/**` and `.git/worktrees/*` | it names the folder git takes config and hooks from, so it could point git at a folder the agent wrote |
| `.git` itself | a `.git` *file* (`gitdir: elsewhere`) points git at a config the agent wrote. Inside a `.git` folder, ordinary git work (objects, refs, the index, commits) is allowed |
| `.gitmodules`, `.gitattributes`, `.git/info/attributes` | submodule `update = !command`; filter and diff drivers |
| `.claude/**`, `.mcp.json`, `.gemini/settings.json`, `.cursor/mcp.json`, `.cursor/hooks.json`, `.codex/config.toml`, `.codex/hooks.json` | agent settings, hooks and MCP servers (Claude Code, Gemini CLI, Cursor, Codex) |
| `.vscode/**`, `*.code-workspace`, `.idea/**`, `.zed/**`, `.fleet/**`, `.vs/**`, `.devcontainer/**`, `.devcontainer.json` | editor tasks, launch and settings, dev containers |
| `.vimrc`, `.gvimrc`, `.lvimrc`, `.nvimrc`, `.exrc`, `.nvim.lua`, `.dir-locals.el`, `.dir-locals-2.el` | settings that Vim, Neovim and Emacs read from the folder |
| `.github/workflows/**`, `.gitlab-ci.yml`, `.circleci/**` | CI that runs when you push |
| `.envrc`, `.autoenv`, `.autoenv.zsh`, `mise.toml`, `.mise.toml`, `mise.*.toml`, `.mise.*.toml`, `.mise/**`, `.config/mise/**`, `mise/config*.toml`, `mise/conf.d/**` | direnv, autoenv and mise, which run commands when you `cd` in |
| `.husky/**`, `.githooks/**`, `.pre-commit-config.yaml`, `lefthook.*`, `lefthook-local.*` (also with a dot before), `.lefthook/**`, `.lefthook-local/**`, `.huskyrc*`, `.cargo-husky/**`, `.rusty-hook.toml`, `.git-hooks/**`, `.overcommit.yml`, `captainhook.json`, `simple-git-hooks.*`, `.lintstagedrc*`, `lint-staged.config.*`, `grumphp.yml`, `hk.pkl`, `prek.toml` | git hook managers, and the usual `core.hooksPath` folder |

A list like this can't be complete: any tool may start reading a file of its own. Read the diff before you use what an
agent changed.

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

Only role patterns of the form `fs/<read|write|deny|mark>:<glob>` count, so a tool pattern such as
`fs/read_file` for an MCP server called `fs` is left alone. **Limit:** the website checks role
patterns as tool patterns, which allow one path part and a trailing `*` (`fs/read:*`,
`fs/deny:.env`) but not `fs/read:src/**`. Fuller rules in roles need the website to accept them;
until then, put them in an org or local file.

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
| `net/allow-marked:<host>[:<port>]` | like `net/allow`, and still after the agent has read a marked file ([Marked files](#marked-files)) |

- `<host>` is a name (`pypi.org`), `*.<domain>` (any name under it, not the domain itself), `*`
  (every name), an IP address (`[2001:db8::1]:443` with a port) or a network (`10.1.0.0/16`).
  `*` and `*.<domain>` match names only: an address the agent dials directly needs an address or
  network rule, so a `net/deny:<name>` cannot be passed by connecting to that name's address.
  An IPv4 address written another way (`16843009`, `0x1010101`, `1.1.257`, `01.1.1.1`, or any
  host whose last part is a number) is refused, as a host and in a rule: write it as `1.1.1.1`.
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
   and the `Host` header must name the same one. A plain-HTTP connection carries one request: its
   body as its headers frame it, then the answer; anything more the agent sends ends the
   connection, so a second request with another `Host` never goes out unchecked. For TLS, a server name in the ClientHello (SNI)
   must be the CONNECT host too. A ClientHello without a server name is let through, and the
   `Host` header inside TLS the proxy does not open is not seen, so on a shared CDN an allowed
   name can still front for another (see Known gaps below);
2. resolves the name itself and refuses it if any answer is not a public address: loopback,
   private (10/8, 172.16/12, 192.168/16, fc00::/7), link-local (169.254/16, fe80::/10), CGNAT
   (100.64/10), the cloud metadata addresses (169.254.169.254, fd00:ec2::254), multicast, the old
   IPv6 site-local range (fec0::/10), and every IPv6 form that can carry an IPv4 address (mapped,
   compatible `::/96`, translated `::ffff:0:0:0/96`, NAT64, 6to4, Teredo). A `net/allow` rule naming the address or a network holding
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
- requires the `Host` header to name the bound host, and sends the request with a path as its
  target: a full URL in the request line naming another host is refused (a server takes the host
  from such a URL, not from `Host`), one naming the bound host is rewritten to its path;
- reads chunked bodies strictly (hex sizes only, no `0x`, `_`, signs or spaces, no bare line
  breaks) and writes each size out again in one form, so the proxy and the host agree on where a
  request ends. For the same reason a request or response head with a bare CR or LF (or a NUL)
  in a line, or a folded header line, is refused (also over plain HTTP);
- opens TLS to the real host and checks its certificate against the system CAs (plus the upstream
  proxy's CA, if given). A host it cannot verify gets nothing;
- replaces the value with the placeholder if it shows up in a response header.

**Limit a secret to paths and methods.** Give a host with a path, and the methods the key is for:

```
botrbac vm run --rules rules.txt \
  --secret GH_TOKEN=api.github.com/repos/me/project,api.github.com/user \
  --secret-methods GH_TOKEN=GET,HEAD -- claude
```

- `host/path` limits the secret, on that host, to requests whose path is that path or below it,
  by whole segments: `/repos/me/project` takes `/repos/me/project` and
  `/repos/me/project/issues`, not `/repos/me/project2`. Name a host several times for several
  paths. A host with no path takes any path (as before); one host cannot be given both ways.
  Write the path plain: no `%`, `;`, `?`, `#`, `*`, `\`, comma or space, and no wildcards.
- `--secret-methods NAME=METHOD[,METHOD…]` limits the secret to those methods on all its hosts.
  The method must match exactly, in upper case (`get` is not `GET`).
- A request to that host that is outside the limit is refused with 403 and the connection is
  closed, whether it carries the placeholder or not: nothing is sent to the host, and an audit
  row names the method, the path (without the query) and the secret. So a limit also narrows
  what the agent can ask that host for at all. When two secrets are bound to one host, a request
  goes through if it fits at least one of them and carries no placeholder of one it does not fit.
- Only the path counts, never the query, and upper and lower case differ. The request is sent
  as the agent wrote it, so a path that a host could read another way than the proxy fits no
  path limit: `.` and `..` segments (also as `%2e`, or with `;parameters`), `//`, `\`, an
  encoded slash or percent sign (`%2f`, `%25`), control characters, bytes that are not UTF-8 and
  text that Unicode normalization would change. So do requests with a header some servers take
  the method or path from instead (`X-HTTP-Method-Override`, `X-HTTP-Method`,
  `X-Method-Override`, `X-Original-URL`, `X-Rewrite-URL`).

The secret is used only over HTTPS. A placeholder sent anywhere else closes the connection, with
an audit row naming the secret: in a plain-HTTP request (to any host, the bound one too), in
clear text inside any tunnel, or another secret's placeholder inside a bound host's TLS session.
Inside a TLS session to a host no secret is bound to, the proxy cannot see a placeholder; it is
not the value, so nothing leaks.

The value goes only into the headers APIs read keys from: `Authorization`, `X-Api-Key`,
`Api-Key`, `X-Auth-Token`, `Private-Token` and `X-Goog-Api-Key`. A placeholder in any other header
is sent as it is, so a host that reflects its request headers cannot hand the value back through
a header of the agent's choosing.

Known gaps:

- A bound host that echoes its `Authorization` (or other key) header back in a response *body*,
  such as a debug or echo endpoint, hands the value to the agent. Bind secrets only to the API
  hosts that need them, never to an echo service.
- A bound host is also a way out: the agent can use the key for anything the key allows there
  (create a gist with what it read, for example). Give it a key limited to what it needs.
- An allowed host on a shared CDN can be asked, inside TLS the proxy does not open, for another
  site the CDN serves (domain fronting): the proxy checks the TLS name, not the `Host` header
  inside the encrypted stream.
- Requests go over HTTP/1.1 to bound hosts (the proxy offers no HTTP/2 there). After a protocol
  upgrade (WebSocket), the rest of the connection is passed through unchecked and unmasked.
- Through an upstream proxy, the name is looked up again by that proxy, so a name that changes to
  a private address between the two lookups is not caught there.
- A path or method limit is checked against the request line. A host that routes on something
  else (a GraphQL endpoint, an operation named in the body or the query, an override header not
  listed above) is not held to it; and after a protocol upgrade on a request that fits the
  limit, what follows is not checked (no key is put in there).

## Marked files

An allowed host can receive whatever the agent can read. If the agent needs both your customer
export and `pypi.org`, a file rule and a network rule cannot say "but not together". A mark can:

```
fs/read:**
fs/mark:customers/**
fs/mark:**/*.pem
net/allow:pypi.org
net/allow:github.com
net/allow-marked:api.anthropic.com
```

The agent can read everything here and reach all three hosts. The first time it reads a file
under `customers/` or a `.pem` file, the network narrows for the rest of the run: only
`net/allow-marked` hosts (here, the model's API) can still be reached, and connections already
open to any other host are closed before the read returns. With no `net/allow-marked` rule, no
host can be reached after a marked read.

The mark then follows the data through files:

- Reading a marked file marks the run. Not one process: every process in the sandbox descends
  from the agent, and what one read can reach another through a pipe, memory or `/tmp`, which the
  filesystem does not see.
- After that, every file a write succeeds on is marked, and stays marked for later runs. So a
  copy of `customers/list.csv` saved as `notes.txt` narrows the network of a later run that
  reads `notes.txt`, even if that run never opens the original.
- A rename keeps the mark with the file. Deleting the file drops it.

These are the rules of Agent-Warden (Cui et al., [*Agent-Warden: eBPF-Based Kernel-Native
Process-File Provenance Tracking for LLM Agents*](https://arxiv.org/abs/2609.38245), 2026), which
tracks them with eBPF probes in the kernel: a read of a marked file marks the reader, a write
that succeeds marks the file, a rename keeps the marker. The sandbox needs no eBPF for it, because
its filesystem already sees every read, write and rename. Two things differ from the paper. Its
labels only record, and enforcement is left as future work; here the mark changes what the proxy
allows. And its labels live in the kernel's memory and are lost on a reboot; these are kept in a
file on your computer, `<botrbac home>/vm-marks/<folder id>/marks.jsonl`, outside the shared
folder, listed by path.

```
$ botrbac vm marks                    # the files earlier runs marked in this folder
notes.txt
$ botrbac vm marks clear notes.txt    # forget one (or a folder; --all for every mark)
$ botrbac vm explain --rules rules.txt customers/a.csv --host pypi.org
customers/a.csv: read by fs/read:**; marked by fs/mark:customers/**: reading it narrows the network
pypi.org: port 443: allowed (allowed by net/allow:pypi.org), refused once a marked file is read; …
```

What to know before relying on it:

- **It is wider than what really flowed.** After a marked read every file the agent writes is
  marked, `.git` objects and build output included, whether or not any of the data went into
  them. The paper calls its own version conservative for the same reason. Read marked files late
  in a run, or in a run of their own, and use `vm marks clear` for files you know are clean.
- **The network mode matters.** With `--network none` there is nothing to narrow, and marks
  are still kept for later runs. With an open network (no `net/` rules, or `--network open`)
  nothing could narrow, so `vm run` refuses to start when the local rules mark files, and a file
  marked by an earlier run or by a role's or the org's rules is not readable in that run.
- **If the proxy cannot be told, the read is refused.** The filesystem waits for the proxy's
  answer before it hands out the first byte.
- **Idle connections are closed too.** A connection the agent has opened to the proxy but not
  yet sent a request on has no known host, so it is closed at the marked read like one to
  another host. A client that keeps such connections ready sees one reset and reconnects.
- **Marks are kept by path.** A file you rename or copy outside the sandbox loses its mark. If
  the list cannot be read, or passes 200,000 paths, every file counts as marked until you run
  `vm marks clear --all`.
- **The host you keep reachable can still receive the data.** `net/allow-marked` is for the
  model's API, which gets the file's contents the moment the agent reads it anyway. Do not list
  a host there that you would not hand the marked files to.
- **A mark is not proof** that data left or stayed. It is what this filesystem saw.
- `fs/mark` works in every layer (local, org, a role), and a mark in any layer counts.
  `net/allow-marked` goes in the local rules file, with the other `net/` rules.

## What the agent sees

| The agent tries | It gets |
| --- | --- |
| a hidden path, however built (`cat .env`, `open("/work/.env")`, `cat ${f}nv`) | No such file or directory; it is left out of listings |
| writing a read-only path | Permission denied; `ls -l` already shows it without write bits |
| creating a hidden name where writes are allowed (`src/.env`) | Permission denied |
| changing, creating or renaming onto a [built-in read-only path](#built-in-rules) (`.git/hooks/pre-commit`, `.envrc`, `.claude/settings.json`) | Permission denied |
| moving a file out of the writable area, or onto a hidden name | Permission denied |
| moving a folder that holds a hidden or read-only file | Permission denied (past 10,000 entries: "cross-device", so `mv` copies file by file, each checked) |
| a FIFO, socket or device already in the folder | Permission denied: only regular files are opened or truncated |
| a hard link | Operation not permitted (it would give a file a second name under other rules) |
| a symlink pointing outside the shared folder (absolute, or `..` past its top), at a hidden path (one a rule hides, or no rule allows), at a file that runs code later (`.git/hooks`, `.envrc`, ...), or with `..` after the start | Operation not permitted: the link would stay on your disk, where your own tools follow it |
| a symlink whose target goes through, or ends at, another symlink (`up -> ..`, then `key -> up/secret/key`), or a symlink put where a folder on the way of a link made earlier in this session was | Operation not permitted: on your disk it would land somewhere its check never saw. Links to plain files and folders are fine. This also stops chains made on purpose: the `.bin` links npm or yarn makes for workspace packages (they go through `node_modules/<workspace>`, itself a link), and versioned library links (`libfoo.so -> libfoo.so.1 -> libfoo.so.1.2`). Ordinary npm and pnpm dependencies are not affected. Run such a step outside the sandbox |
| moving a symlink, or a folder holding one, to where its relative target would land outside the folder or on such a path | Operation not permitted: the target is checked again from where the link lands |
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
you have read them. (As without `--clone`, the agent cannot run `git init`, `git clone`,
`git config` or `git remote add` in `/work`: `.git` and `.git/config` are protected; commits,
branches and stash work. See [Built-in rules](#built-in-rules).)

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

## Which call did what

The audit above says what happened to files. It does not say which of the agent's tool calls did
it. With Claude Code in the sandbox image, it now does: the image sets Claude Code's hooks to run
`botrbac vm note`, which tells the filesystem when a tool call begins and ends. Everything the
filesystem and the proxy see in between is counted for that call, and when the call ends one
`call` row goes to `fs-audit.jsonl`:

```
{"op": "call", "path": "claude-code/Bash", "tool_use_id": "toolu_01…", "outcome": "ok",
 "reads": 14, "writes": 3, "writes_unnamed": 2, "refused": 1, "refused_unnamed": 1,
 "hosts": 1, "hosts_unnamed": 0, "wrote": ["dist/app.js", …], "reached": ["pypi.org"],
 "not_named": [".env"], "reason": "changed 3 files (2 not named in the call); …"}
```

*Not named* means the call's own input did not mention that file or host, by its path, its name,
a folder above it or a glob. For a build or a test run that is normal. A **refusal** of something
the call never named is the thing to look at: that is what a path built at run time looks like
(`f=.e; cat ${f}nv` names neither `.env` nor anything like it), and it is what an instruction
hidden in a file the agent read tends to produce.

The idea is AgentSight's (Zheng et al., [*AgentSight: System-Level Observability for AI Agents
Using eBPF*](https://arxiv.org/abs/2508.02736), 2025): watch what the agent asks for and what the
system does, and join the two by process lineage, time and matching names. AgentSight gets both
streams from outside, by intercepting TLS and kernel events with eBPF. Here both ends are already
botrbac's (the hook and the sandbox), so the join needs neither. Like the paper, it merges many
events into one row per call (its example goes from 521 events to 37). Unlike the paper, nothing
is sent to a second model to judge: you get counts and names, and decide yourself.

The same row counts a call that keeps failing: `"repeat": 4` on the fourth failure in a row of the
same call with the same input (the paper's "try-fail-re-reason" loop). Terminal's own hooks count
this outside the sandbox too; see [terminal-reference.md](terminal-reference.md#a-call-that-keeps-failing).

**On the website.** When the run ends, `vm run` hands each `call` row to the audit queue as an
`effects` row, if the computer is logged in (at most 2,000 per run; the rest stay in the file).
Terminal > Agent activity shows it as a step marked "In the sandbox", with a line such as "In the
sandbox: changed 3 files (2 not named in the call); the sandbox refused 1 thing (1 not named in
the call)." The counts are always sent. The file and host names are sent only with **Record
commands** on, sealed to the site's key like commands are. The command itself is never sent from
the sandbox: there is no login inside it, so there is no key to seal to.

What it is not:

- **It is information, not a security signal.** Nothing should be allowed, refused or trusted
  because of a `call` row or its "not named" counts. The reasons follow.
- **The start, the end and the text of a call come from the agent's own hook**, inside the
  sandbox, in a settings file the agent can edit. An agent that removes the hook gets effects no
  call claims (they are still in the per-operation audit). One that runs `botrbac vm note` itself
  can claim effects for a call that never was. The effects themselves are the filesystem's and
  the proxy's.
- **Calls that ran at the same time share what neither named.** Such rows carry `"overlap":
  true`, and Activity says so.
- **Counts are files, not operations**: a file read or changed ten times in one call counts
  once, and each count stops at 5,000.
- **Claude Code only** for now. Other agents in the sandbox get the per-operation audit as before.
- It allows and refuses nothing. The rules do that.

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
  is still to do. Of the capabilities Docker gives root by default, the container keeps only the seven its
  root process uses, and nothing in it can gain more (`no-new-privileges`). It may run 8,192 processes and
  threads at once; memory and CPU are not limited.
- **What is tested.** CI builds the image and runs it (`tests/sandbox/run.py`): denied files stay hidden however
  their name is built, read-only files stay unchanged, the agent holds no capabilities and cannot make a namespace or
  mount, and with `net/` rules nothing gets out except through the proxy. The Lima version has never been started.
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
- **Symlinks on your disk.** A link the agent makes is checked where it lands on your disk, with
  no symlink on its way, and no folder on its way can become a symlink while it is there. Following
  a chain of links instead would also need every folder and file made on its way watched, so
  chains are refused (see the table above for what that stops). The second part is remembered for
  the session only: a link already in the folder when the sandbox
  started (yours, or the agent's from an earlier session) is not tracked.
- **Within the rules, it is passthrough:** an allowed script can still be run, an allowed file can
  still hold a secret.
- **Marked files** narrow the network from the first marked read, and only that: what the agent
  already sent before the read is gone, the hosts you keep reachable still receive what it
  reads, and data can leave by ways that are not the network (a file it may write in your
  folder, a commit you later push). See [Marked files](#marked-files).
- **In a handoff** (`botrbac handoff accept ID -- claude`) two more things can leave, both only to the other side of that handoff:
  messages, and with `return` the changes in the folder. The program outside sends them, after its own checks. The work goes
  without a person only while both people run freely, and this run is isolated or its person chose **Any assistant**
  ([security-details.md](security-details.md#work-an-agent-in-the-sandbox-sends-back)).

## Not built yet

- Roles holding full file rules: the role layer works, but the website accepts only one path part
  per pattern (above). The per-operation audit rows on the website (only the one row per tool
  call goes there), and `net/` rules from a role.
- Call tracking for agents other than Claude Code, and for `--backend lima`.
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

Everything is in the `src/botrbac_cli/sandbox/` package; nothing else in the CLI depends on it
except `main.py`, which adds the `vm` command. In it: `fsrules.py` (the rules, pure Python),
`policyfs.py` (the filesystem; its logic runs without FUSE, so `tests/test_vm_sandbox.py` calls it
directly), `vm.py` (`botrbac vm`), `confine.py` (the seccomp filter), `ready.py` (the signal to a handoff's `accept` that all is in
place before the agent starts, and the check of it from outside; `tests/test_vm_ready.py`), `denials.py` (the agent's
list of refusals; `tests/test_vm_guard.py` with the built-in rules), `vmclone.py` (clone mode),
`fslayers.py` (layers), `vmsafe.py` (safe defaults), `vmlog.py` (`vm policy log`), `vmlima.py`
(the Lima prototype), `netrules.py` (the `net/` rules, pure Python), `egress.py` (the proxy, the
run's CA and `vm isolate`), `marks.py` (marked files) and `calls.py` (which call did what);
`tests/test_vm_egress.py` runs the proxy in-process against local servers, with a fake resolver,
and `tests/test_vm_marks_calls.py` covers marks and calls the same way. Outside the package: `vm/lima/botrbac.yaml` (the Lima template),
`vm/Dockerfile` and `vm/entrypoint.sh` (the image).
The FUSE binding is [mfusepy](https://pypi.org/project/mfusepy/), the `vm` extra.
