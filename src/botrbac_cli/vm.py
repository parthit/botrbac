"""`botrbac vm`: run an agent in a Linux sandbox that sees a folder only through file rules.

Prototype. The sandbox is a container (Docker or Podman), which runs in a small Linux VM on
macOS and Windows, so the same image and rules work everywhere:

    host folder ──bind mount──► /srv/raw     (only root in the sandbox can open /srv)
                                   │
                          botrbac vm fs      (root; checks every operation against the rules)
                                   │
                                /work        (what the agent sees)
                                   │
                          the agent, as user `agent`: no capabilities, no sudo, no new privileges

The rules file's folder is shared read-only (keep the file in a folder of its own). The file
is read again when it changes, so editing the rules on the host narrows a running agent from
its next file operation. Audit rows
go to a host folder (default: botrbac's folder, `vm-audit/`).
"""

import argparse
import csv
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import netrules, state
from .fsrules import FileRules, RuleError

DEFAULT_IMAGE = "botrbac-vm"
# All under /srv, which only root can open: the agent cannot see what else sits next to the
# rules file on the host, nor touch the audit rows.
RULES_IN_SANDBOX = "/srv/rules"
AUDIT_IN_SANDBOX = "/srv/audit"
RAW_IN_SANDBOX = "/srv/raw"
SECRETS_IN_SANDBOX = "/srv/secrets"
UPSTREAM_CA_IN_SANDBOX = "/srv/upstream-ca.pem"
NETWORK_MODES = ("rules", "open", "none", "learn")


def _engine(name: str | None) -> str | None:
    for candidate in [name] if name else ["docker", "podman"]:
        if candidate and shutil.which(candidate):
            return candidate
    return None


def bind(src: Path, dst: str, *, read_only: bool = False) -> list[str]:
    """`--mount type=bind,…` (not `-v`, which breaks on a `:` in the folder's name).

    Docker reads `--mount` as one CSV record, so a field holding `,` or `"` is quoted."""
    fields = ["type=bind", f"src={src}", f"dst={dst}"] + (["readonly"] if read_only else [])
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow(fields)
    return ["--mount", out.getvalue()]


def docker_args(
    *,
    engine: str,
    image: str,
    folder: Path,
    rules: Path,
    audit_dir: Path,
    command: list[str],
    network: bool,
    tty: bool,
    env: list[str],
    extra: Sequence[str] = (),
) -> list[str]:
    """The `docker run` line for one sandboxed agent. Pure, so tests can read it."""
    args = [engine, "run", "--rm", "-i"]
    if tty:
        args.append("-t")
    args += [
        "--device", "/dev/fuse",
        # Mounting FUSE needs CAP_SYS_ADMIN in the sandbox. Only the filesystem (root) keeps
        # it; the entrypoint drops every capability before it starts the agent.
        "--cap-add", "SYS_ADMIN",
        # Docker's default AppArmor profile refuses the FUSE mount on Ubuntu hosts.
        "--security-opt", "apparmor=unconfined",
        *bind(folder, RAW_IN_SANDBOX),
        *bind(rules.parent, RULES_IN_SANDBOX, read_only=True),
        *bind(audit_dir, AUDIT_IN_SANDBOX),
        "-e", f"BOTRBAC_RULES={RULES_IN_SANDBOX}/{rules.name}",
        "-e", f"BOTRBAC_HOST_UID={os.getuid() if hasattr(os, 'getuid') else 1000}",
        "-e", f"BOTRBAC_HOST_GID={os.getgid() if hasattr(os, 'getgid') else 1000}",
    ]  # fmt: skip
    for item in env:
        args += ["-e", item]
    if not network:
        args += ["--network", "none"]
    args += extra
    args.append(image)
    args += command or ["bash"]
    return args


def _read_rules(path: Path) -> tuple[FileRules, netrules.NetRules]:
    text = path.read_text(encoding="utf-8")
    return FileRules.from_text(text), netrules.NetRules.from_text(text)


def _network_mode(args: argparse.Namespace, net: netrules.NetRules) -> str:
    if args.no_network:
        if args.network not in (None, "none"):
            raise ValueError("--no-network and --network disagree")
        return "none"
    if args.network:
        return str(args.network)
    return "rules" if net.rules or args.secret else "open"


def _secrets(args: argparse.Namespace) -> list[dict[str, Any]]:
    """[{name, hosts, value, placeholder}] from --secret NAME=HOSTS and --secret-file NAME=PATH."""
    from .egress import check_secret_value, new_placeholder, parse_secret_hosts

    files: dict[str, str] = {}
    for item in args.secret_file or []:
        name, sep, path = item.partition("=")
        if not sep or not path:
            raise ValueError(f"--secret-file {item!r}: use NAME=PATH")
        files[name] = path
    out: list[dict[str, Any]] = []
    for item in args.secret or []:
        name, sep, hosts = item.partition("=")
        if not sep or not hosts:
            raise ValueError(f"--secret {item!r}: use NAME=host[,host…]")
        bound = parse_secret_hosts(name, hosts)
        if name in files:
            value = Path(files.pop(name)).expanduser().read_text(encoding="utf-8").rstrip("\r\n")
        elif name in os.environ:
            value = os.environ[name]
        else:
            raise ValueError(f"--secret {name}: set ${name} or give --secret-file {name}=PATH")
        check_secret_value(name, value)
        if any(s["name"] == name for s in out):
            raise ValueError(f"--secret {name} is given twice")
        out.append({"name": name, "hosts": list(bound), "value": value,
                    "placeholder": new_placeholder()})  # fmt: skip
    if files:
        raise ValueError(f"--secret-file for {', '.join(files)} without --secret NAME=HOSTS")
    for item in args.env or []:
        if item.partition("=")[0] in {s["name"] for s in out}:
            raise ValueError(f"-e {item.partition('=')[0]}: that name is a --secret")
    return out


def cmd_run(args: argparse.Namespace) -> int:
    folder = Path(args.folder).expanduser().resolve()
    rules = Path(args.rules).expanduser().resolve()
    if not folder.is_dir():
        print(f"No such folder: {folder}", file=sys.stderr)
        return 2
    try:
        loaded, net = _read_rules(rules)
    except (OSError, RuleError, netrules.RuleError) as exc:
        print(f"Cannot use the rules in {rules}: {exc}", file=sys.stderr)
        return 2
    if _inside(rules, folder):
        # Inside the shared folder an agent with fs/write could change its own rules.
        print("Keep the rules file outside the shared folder.", file=sys.stderr)
        return 2
    audit_dir = Path(args.audit_dir or state.home_path() / "vm-audit").expanduser().resolve()
    if _inside(audit_dir, folder) or _inside(folder, audit_dir):
        # The agent could change its own audit rows, or the audit folder would hold its files.
        print("Keep the audit folder apart from the shared folder.", file=sys.stderr)
        return 2
    try:
        mode = _network_mode(args, net)
        secrets = _secrets(args)
    except (OSError, ValueError, netrules.RuleError) as exc:
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 2
    if secrets and mode not in ("rules", "learn"):
        print("--secret needs --network rules (the proxy keeps the value).", file=sys.stderr)
        return 2
    print(f"{_count(loaded)} from {rules}", file=sys.stderr)
    print(_network_line(mode, net), file=sys.stderr)
    for secret in secrets:
        hosts = ", ".join(secret["hosts"])
        print(f"Secret {secret['name']}: the agent sees a placeholder; the proxy puts the value "
              f"in for {hosts}", file=sys.stderr)  # fmt: skip
        for host in secret["hosts"]:
            if mode == "rules" and not net.decide(host, 443).allowed:
                print(f"  note: no net/allow rule lets the agent reach {host}", file=sys.stderr)
    engine = _engine(args.engine)
    if engine is None and not args.dry_run:
        print("Needs Docker or Podman (Docker Desktop on macOS and Windows).", file=sys.stderr)
        return 2
    secret_dir: Path | None = None
    extra: list[str] = []
    env = list(args.env or [])
    if mode in ("rules", "learn"):
        # Root in the sandbox brings up loopback in the agent's own network namespace;
        # the agent never holds this capability.
        extra += ["--cap-add", "NET_ADMIN", "-e", f"BOTRBAC_NETWORK={mode}"]
        if args.upstream_proxy:
            extra += ["-e", f"BOTRBAC_UPSTREAM_PROXY={args.upstream_proxy}"]
        if args.upstream_ca:
            ca = Path(args.upstream_ca).expanduser().resolve()
            if not ca.is_file():
                print(f"No such file: {ca}", file=sys.stderr)
                return 2
            extra += [*bind(ca, UPSTREAM_CA_IN_SANDBOX, read_only=True),
                      "-e", f"BOTRBAC_UPSTREAM_CA={UPSTREAM_CA_IN_SANDBOX}"]  # fmt: skip
        if secrets:
            if args.dry_run:
                secret_dir = Path("/a-private-folder-made-when-the-sandbox-starts")
            else:
                base = state.home_path() / "vm-secrets"
                base.mkdir(parents=True, exist_ok=True, mode=0o700)
                secret_dir = Path(tempfile.mkdtemp(prefix="run-", dir=base))
                path = secret_dir / "secrets.json"
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(secrets, fh)
            extra += [*bind(secret_dir, SECRETS_IN_SANDBOX, read_only=True),
                      "-e", f"BOTRBAC_SECRETS={SECRETS_IN_SANDBOX}/secrets.json"]  # fmt: skip
            env += [f"{s['name']}={s['placeholder']}" for s in secrets]
    line = docker_args(
        engine=engine or "docker",
        image=args.image,
        folder=folder,
        rules=rules,
        audit_dir=audit_dir,
        command=list(args.command_line),
        network=mode != "none",
        tty=sys.stdin.isatty() and sys.stdout.isatty(),
        env=env,
        extra=extra,
    )
    if args.dry_run:
        print(shlex.join(line))
        return 0
    audit_dir.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.call(line)  # noqa: S603 - our own argument list, no shell
    finally:
        if secret_dir is not None:
            shutil.rmtree(secret_dir, ignore_errors=True)


def _network_line(mode: str, net: netrules.NetRules) -> str:
    n = len(net.rules)
    rules = f"{n} network rule{'s' if n != 1 else ''}"
    return {
        "rules": f"Network: only through the proxy, {rules} (anything not allowed is refused)",
        "learn": f"Network: learn mode, every public host allowed and recorded ({rules})",
        "open": "Network: open (no net/ rules; the agent can reach any host)",
        "none": "Network: none",
    }[mode]


def cmd_explain(args: argparse.Namespace) -> int:
    try:
        rules, net = _read_rules(Path(args.rules))
    except (OSError, RuleError, netrules.RuleError) as exc:
        print(f"Cannot use the rules in {args.rules}: {exc}", file=sys.stderr)
        return 2
    if not args.paths and not args.host:
        print("Give paths, or --host HOST[:PORT]", file=sys.stderr)
        return 2
    print(f"{_count(rules)} from {args.rules}")
    for path in args.paths:
        print(f"{path}: {rules.explain(path)}")
    for host in args.host or []:
        try:
            print(f"{host}: {net.explain(host)}")
        except netrules.RuleError as exc:
            print(f"{host}: {exc}")
    return 0


def cmd_egress(args: argparse.Namespace) -> int:
    from .egress import run_proxy

    return run_proxy(args)


def cmd_isolate(args: argparse.Namespace) -> int:
    from .egress import run_isolate

    return run_isolate(args)


def _net_rows(audit_dir: str | None) -> list[dict[str, Any]]:
    folder = Path(audit_dir or state.home_path() / "vm-audit").expanduser()
    try:
        lines = (folder / "net-audit.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("op") == "net":
            rows.append(row)
    return rows


def cmd_network_log(args: argparse.Namespace) -> int:
    for row in _net_rows(args.audit_dir):
        if args.blocked and row.get("decision") != "deny":
            continue
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(row.get("ts", 0))))
        print(f"{when}  {row.get('decision', '?'):5}  {row.get('path', '?')}  "
              f"{row.get('reason', '')}")  # fmt: skip
    return 0


def cmd_network_lock(args: argparse.Namespace) -> int:
    """net/allow lines for every host the audit shows allowed (after a `--network learn` run)."""
    seen: dict[str, None] = {}
    for row in _net_rows(args.audit_dir):
        target = str(row.get("path", ""))
        if row.get("decision") != "allow" or target in ("", "-"):
            continue
        try:
            host, port = netrules.split_host_port(target)
        except netrules.RuleError:
            continue
        text = f"[{host}]" if ":" in host else host
        line = f"net/allow:{text}" + (f":{port}" if port and not args.any_port else "")
        try:
            netrules.parse_rule(line)
        except netrules.RuleError:
            continue
        seen[line] = None
    if not seen:
        print("No allowed connections in the audit yet.", file=sys.stderr)
        return 1
    for line in sorted(seen):
        print(line)
    return 0


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _count(rules: FileRules) -> str:
    n = len(rules.rules)
    if n == 0:
        return "No file rules: the agent will see an empty folder"
    return f"{n} file rule{'s' if n != 1 else ''}"


def cmd_confine(args: argparse.Namespace) -> int:
    from .confine import run

    return run(list(args.command_line))


def cmd_fs(args: argparse.Namespace) -> int:
    from .policyfs import Audit, PolicyOps, RulesFile, mount

    def pair(text: str | None) -> tuple[int, int] | None:
        if not text:
            return None
        uid, _, gid = text.partition(":")
        return int(uid), int(gid or uid)

    ops = PolicyOps(
        args.root,
        RulesFile(args.rules),
        Audit(args.audit),
        owner=pair(args.owner),
        present_as=pair(args.present_as),
    )
    try:
        mount(ops, args.mountpoint, foreground=True)
    except RuntimeError:
        # libfuse reports an error when stopped by a signal after the unmount; that is the end.
        if os.path.ismount(args.mountpoint):
            raise
    return 0


def add_parser(sub: Any) -> None:
    p = sub.add_parser("vm", help="run an agent in a sandbox that sees files only through rules")
    vm_sub = p.add_subparsers(dest="vm_cmd", required=True)

    run = vm_sub.add_parser(
        "run",
        help="start an agent in the sandbox: vm run --rules FILE -- claude",
        epilog="The command after -- runs as user `agent` in /work (default: bash).",
    )
    run.add_argument("--rules", required=True, help="the fs/ rules file (outside the folder)")
    run.add_argument("--folder", default=".", help="the folder to share (default: here)")
    run.add_argument("--image", default=DEFAULT_IMAGE, help=f"default: {DEFAULT_IMAGE}")
    run.add_argument("--engine", help="docker or podman (default: whichever is installed)")
    run.add_argument("--audit-dir", help="where audit rows go (default: <botrbac home>/vm-audit)")
    run.add_argument("--no-network", action="store_true", help="no network (--network none)")
    run.add_argument(
        "--network",
        choices=NETWORK_MODES,
        help="rules: only hosts net/ rules allow, through a proxy (the default when the rules "
        "file has net/ rules); open: any host; none: no network; learn: every public host, "
        "recorded for `vm network lock`",
    )
    run.add_argument(
        "--secret",
        action="append",
        metavar="NAME=HOST[,HOST…]",
        help="keep $NAME out of the sandbox: the agent gets a placeholder, the proxy puts the "
        "value in request headers to these hosts (HTTPS only)",
    )
    run.add_argument(
        "--secret-file", action="append", metavar="NAME=PATH", help="read --secret NAME from a file"
    )
    run.add_argument("--upstream-proxy", metavar="URL", help="the proxy's own way out (http://)")
    run.add_argument("--upstream-ca", metavar="FILE", help="trust this CA for the upstream proxy")
    run.add_argument(
        "-e", "--env", action="append", metavar="NAME[=VALUE]", help="pass a variable in"
    )
    run.add_argument("--dry-run", action="store_true", help="print the command, run nothing")
    run.set_defaults(fn=cmd_run)

    explain = vm_sub.add_parser("explain", help="what the rules let the agent do with paths")
    explain.add_argument("--rules", required=True)
    explain.add_argument("paths", nargs="*", help="paths relative to the shared folder")
    explain.add_argument(
        "--host", action="append", metavar="HOST[:PORT]", help="what net/ rules say about a host"
    )
    explain.set_defaults(fn=cmd_explain)

    confine = vm_sub.add_parser(
        "confine", help="(inside the sandbox) run a command with no namespaces or mounts"
    )
    confine.set_defaults(fn=cmd_confine)

    network = vm_sub.add_parser("network", help="the network audit: what the agent reached")
    net_sub = network.add_subparsers(dest="network_cmd", required=True)
    log = net_sub.add_parser("log", help="print the proxy's decisions")
    log.add_argument("--audit-dir", help="default: <botrbac home>/vm-audit")
    log.add_argument("--blocked", action="store_true", help="only refusals")
    log.set_defaults(fn=cmd_network_log)
    lock = net_sub.add_parser("lock", help="print net/allow rules for every host reached so far")
    lock.add_argument("--audit-dir", help="default: <botrbac home>/vm-audit")
    lock.add_argument("--any-port", action="store_true", help="leave the ports out")
    lock.set_defaults(fn=cmd_network_lock)

    egress = vm_sub.add_parser("egress", help="(inside the sandbox) the network proxy")
    egress.add_argument("--rules", required=True)
    egress.add_argument("--control", help="Unix socket that receives listening sockets")
    egress.add_argument("--listen", help="also listen on HOST:PORT (for tests)")
    egress.add_argument("--audit", help="JSON-lines audit file")
    egress.add_argument("--secrets", help="the root-only secrets file")
    egress.add_argument("--trust-dir", help="where to write the run's CA for the agent")
    egress.add_argument("--state-dir", help="root-only folder for certificate keys")
    egress.add_argument("--upstream-proxy", help="default: $BOTRBAC_UPSTREAM_PROXY, $HTTPS_PROXY")
    egress.add_argument("--upstream-ca", help="default: $BOTRBAC_UPSTREAM_CA")
    egress.add_argument("--learn", action="store_true", help="allow every public host")
    egress.set_defaults(fn=cmd_egress)

    isolate = vm_sub.add_parser(
        "isolate",
        help="(inside the sandbox, root) run a command in a namespace with only the proxy",
    )
    isolate.add_argument("--control", required=True, help="the proxy's Unix socket")
    isolate.add_argument("--port", type=int, default=3128)
    isolate.add_argument("--audit", help="JSON-lines audit file")
    isolate.add_argument("--trust-dir", help="where the proxy wrote the run's CA")
    isolate.set_defaults(fn=cmd_isolate)

    fs = vm_sub.add_parser("fs", help="(inside the sandbox) serve the rules-checked filesystem")
    fs.add_argument("--root", required=True, help="the shared folder as root sees it")
    fs.add_argument("--mountpoint", required=True)
    fs.add_argument("--rules", required=True)
    fs.add_argument("--audit", help="JSON-lines audit file")
    fs.add_argument("--owner", help="UID:GID that new files belong to on the shared disk")
    fs.add_argument("--present-as", help="UID:GID files appear to belong to")
    fs.set_defaults(fn=cmd_fs)
