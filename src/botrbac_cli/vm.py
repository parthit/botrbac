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
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import state
from .fsrules import FileRules, RuleError

DEFAULT_IMAGE = "botrbac-vm"
# All under /srv, which only root can open: the agent cannot see what else sits next to the
# rules file on the host, nor touch the audit rows.
RULES_IN_SANDBOX = "/srv/rules"
AUDIT_IN_SANDBOX = "/srv/audit"
RAW_IN_SANDBOX = "/srv/raw"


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
    args.append(image)
    args += command or ["bash"]
    return args


def cmd_run(args: argparse.Namespace) -> int:
    folder = Path(args.folder).expanduser().resolve()
    rules = Path(args.rules).expanduser().resolve()
    if not folder.is_dir():
        print(f"No such folder: {folder}", file=sys.stderr)
        return 2
    try:
        loaded = FileRules.from_text(rules.read_text(encoding="utf-8"))
    except (OSError, RuleError) as exc:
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
    print(f"{_count(loaded)} from {rules}", file=sys.stderr)
    engine = _engine(args.engine)
    if engine is None and not args.dry_run:
        print("Needs Docker or Podman (Docker Desktop on macOS and Windows).", file=sys.stderr)
        return 2
    line = docker_args(
        engine=engine or "docker",
        image=args.image,
        folder=folder,
        rules=rules,
        audit_dir=audit_dir,
        command=list(args.command_line),
        network=not args.no_network,
        tty=sys.stdin.isatty() and sys.stdout.isatty(),
        env=args.env or [],
    )
    if args.dry_run:
        print(shlex.join(line))
        return 0
    audit_dir.mkdir(parents=True, exist_ok=True)
    return subprocess.call(line)  # noqa: S603 - our own argument list, no shell


def cmd_explain(args: argparse.Namespace) -> int:
    try:
        rules = FileRules.from_text(Path(args.rules).read_text(encoding="utf-8"))
    except (OSError, RuleError) as exc:
        print(f"Cannot use the rules in {args.rules}: {exc}", file=sys.stderr)
        return 2
    print(f"{_count(rules)} from {args.rules}")
    for path in args.paths:
        print(f"{path}: {rules.explain(path)}")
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


def cmd_why(args: argparse.Namespace) -> int:
    from . import denials

    text = denials.read(args.file)
    if text is None:
        where = args.file or os.environ.get(denials.ENV) or denials.DEFAULT_PATH
        print(f"No list of refusals at {where}: this runs inside the sandbox.", file=sys.stderr)
        return 1
    lines = text.splitlines()
    header = [line for line in lines if line.startswith("#")]
    rows = [line for line in lines if not line.startswith("#")]
    if not rows:
        print("The sandbox has refused nothing so far.")
        return 0
    print("\n".join(header + rows[-args.last :]))
    return 0


def cmd_fs(args: argparse.Namespace) -> int:
    from .denials import Denials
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
        denials=Denials(args.denials),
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
    run.add_argument("--no-network", action="store_true", help="no network in the sandbox")
    run.add_argument(
        "-e", "--env", action="append", metavar="NAME[=VALUE]", help="pass a variable in"
    )
    run.add_argument("--dry-run", action="store_true", help="print the command, run nothing")
    run.set_defaults(fn=cmd_run)

    explain = vm_sub.add_parser("explain", help="what the rules let the agent do with paths")
    explain.add_argument("--rules", required=True)
    explain.add_argument("paths", nargs="+", help="paths relative to the shared folder")
    explain.set_defaults(fn=cmd_explain)

    why = vm_sub.add_parser(
        "why", help="(inside the sandbox) why recent file operations were refused"
    )
    why.add_argument("--last", type=int, default=20, help="how many refusals (default 20)")
    why.add_argument("--file", help=argparse.SUPPRESS)
    why.set_defaults(fn=cmd_why)

    confine = vm_sub.add_parser(
        "confine", help="(inside the sandbox) run a command with no namespaces or mounts"
    )
    confine.set_defaults(fn=cmd_confine)

    fs = vm_sub.add_parser("fs", help="(inside the sandbox) serve the rules-checked filesystem")
    fs.add_argument("--root", required=True, help="the shared folder as root sees it")
    fs.add_argument("--mountpoint", required=True)
    fs.add_argument("--rules", required=True)
    fs.add_argument("--audit", help="JSON-lines audit file")
    fs.add_argument("--owner", help="UID:GID that new files belong to on the shared disk")
    fs.add_argument("--present-as", help="UID:GID files appear to belong to")
    fs.add_argument("--denials", help="a file (outside the mount) listing recent refusals")
    fs.set_defaults(fn=cmd_fs)
