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
import contextlib
import csv
import io
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import fslayers, state, vmsafe
from .fsrules import FileRules, RuleError

DEFAULT_IMAGE = "botrbac-vm"
# All under /srv, which only root can open: the agent cannot see what else sits next to the
# rules file on the host, nor touch the audit rows.
RULES_IN_SANDBOX = "/srv/rules"
AUDIT_IN_SANDBOX = "/srv/audit"
RAW_IN_SANDBOX = "/srv/raw"
# Each further layer of rules (fslayers): its folder, read-only, at /srv/rules-<layer>.
LAYER_IN_SANDBOX = "/srv/rules-{}"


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
    layers: dict[str, Path] | None = None,
) -> list[str]:
    """The `docker run` line for one sandboxed agent. Pure, so tests can read it.

    `layers` are further rules files (`org`, `role`: fslayers), each shared read-only.
    Raises `vmsafe.UnsafeArgs` for a line that would share a host socket or namespace."""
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
    for layer, path in (layers or {}).items():
        where = LAYER_IN_SANDBOX.format(layer)
        args += [*bind(path.parent, where, read_only=True)]
        args += ["-e", f"BOTRBAC_{layer.upper()}_RULES={where}/{path.name}"]
    for item in env:
        args += ["-e", item]
    if not network:
        args += ["--network", "none"]
    vmsafe.check_docker_args(args)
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
    layers = _layers_for_run(args, folder, rules, audit_dir)
    if layers is None:
        return 2
    if args.backend == "lima":
        return _run_lima(args, folder, rules, audit_dir, layers)
    engine = _engine(args.engine)
    if engine is None and not args.dry_run:
        print("Needs Docker or Podman (Docker Desktop on macOS and Windows).", file=sys.stderr)
        return 2
    try:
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
            layers=layers,
        )
    except vmsafe.UnsafeArgs as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(shlex.join(line))
        return 0
    audit_dir.mkdir(parents=True, exist_ok=True)
    with _role_file(args, layers):
        return subprocess.call(line)  # noqa: S603 - our own argument list, no shell


def cmd_explain(args: argparse.Namespace) -> int:
    try:
        rules = FileRules.from_text(Path(args.rules).read_text(encoding="utf-8"))
    except (OSError, RuleError) as exc:
        print(f"Cannot use the rules in {args.rules}: {exc}", file=sys.stderr)
        return 2
    print(f"{_count(rules)} from {args.rules}")
    found = _outer_layers(args)
    if found is None:
        return 2
    if found:
        named = [(name, layer) for name, layer, _path in found]
        rules = fslayers.combine([*named, ("local", rules)])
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


def cmd_fs(args: argparse.Namespace) -> int:
    from .policyfs import Audit, PolicyOps, RulesFile, mount

    def pair(text: str | None) -> tuple[int, int] | None:
        if not text:
            return None
        uid, _, gid = text.partition(":")
        return int(uid), int(gid or uid)

    # Further layers (fslayers): from the options, else from what `vm run` passed in.
    org = args.org_rules or os.environ.get("BOTRBAC_ORG_RULES")
    role = args.role_rules or os.environ.get("BOTRBAC_ROLE_RULES")
    source: Any = RulesFile(args.rules)
    if org or role:
        source = fslayers.sources(args.rules, org=org, role=role).current
    ops = PolicyOps(
        args.root,
        source,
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
    run.add_argument("--no-network", action="store_true", help="no network in the sandbox")
    run.add_argument(
        "-e", "--env", action="append", metavar="NAME[=VALUE]", help="pass a variable in"
    )
    run.add_argument("--dry-run", action="store_true", help="print the command, run nothing")
    _add_layer_options(run)
    run.add_argument(
        "--unsafe-folder",
        action="store_true",
        help="share a folder that is or holds your home folder or botrbac's anyway",
    )
    run.add_argument(
        "--backend",
        choices=["docker", "lima"],
        default="docker",
        help="docker (default), or lima: a Linux VM of its own (prototype, untested)",
    )
    run.set_defaults(fn=cmd_run)

    explain = vm_sub.add_parser("explain", help="what the rules let the agent do with paths")
    explain.add_argument("--rules", required=True)
    explain.add_argument("paths", nargs="+", help="paths relative to the shared folder")
    _add_layer_options(explain)
    explain.set_defaults(fn=cmd_explain)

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
    fs.add_argument("--org-rules", help="org layer (default: $BOTRBAC_ORG_RULES)")
    fs.add_argument("--role-rules", help="role layer file (default: $BOTRBAC_ROLE_RULES)")
    fs.set_defaults(fn=cmd_fs)

    from .vmlog import add_parser as add_policy_parser

    add_policy_parser(vm_sub)


# -- layers of rules, safe defaults and the Lima backend (fslayers, vmsafe, vmlima) ----------


def _add_layer_options(p: Any) -> None:
    p.add_argument(
        "--org-rules",
        help="organisation rules the local ones cannot widen "
        "(default: <botrbac home>/vm-rules/org.txt if it exists)",
    )
    p.add_argument(
        "--role", help="also apply the fs/ rules of this role and of the computer's signed role"
    )
    p.add_argument(
        "--use-role",
        action="store_true",
        help="apply the fs/ rules of the computer's signed role (automatic inside botrbac run)",
    )


def _org_path(args: argparse.Namespace) -> Path | None:
    if args.org_rules:
        return Path(args.org_rules).expanduser().resolve()
    default = state.home_path() / "vm-rules" / "org.txt"
    return default.resolve() if default.is_file() else None


def _wants_role(args: argparse.Namespace) -> bool:
    from .policy import SESSION_ENV

    return bool(args.role or args.use_role or os.environ.get(SESSION_ENV))


def _outer_layers(args: argparse.Namespace) -> list[tuple[str, FileRules, Path | None]] | None:
    """The org and role layers as (name, rules, file), outermost first; None after an error."""
    out: list[tuple[str, FileRules, Path | None]] = []
    org = _org_path(args)
    if org is not None:
        try:
            rules = FileRules.from_text(org.read_text(encoding="utf-8"))
        except (OSError, RuleError) as exc:
            print(f"Cannot use the org rules in {org}: {exc}", file=sys.stderr)
            return None
        print(f"{_count(rules)} from {org} (org: local rules cannot widen these)", file=sys.stderr)
        out.append(("org", rules, org))
    if _wants_role(args):
        try:
            roles = fslayers.role_layers(args.role)
            for name, lines in roles:
                if lines:
                    out.append((f"role {name!r}", FileRules.parse(lines, strict=True), None))
        except (fslayers.LayerError, RuleError) as exc:
            print(f"Cannot use the role's file rules: {exc}", file=sys.stderr)
            return None
        with_rules = [repr(name) for name, lines in roles if lines]
        print(
            f"File rules from role {', '.join(with_rules)}"
            if with_rules
            else "The role in force has no fs/ rules, so it does not limit files",
            file=sys.stderr,
        )
    return out


def _layers_for_run(
    args: argparse.Namespace, folder: Path, rules: Path, audit_dir: Path
) -> dict[str, Path] | None:
    """The further rules files to share, after the safety checks; None when refused."""
    found = _outer_layers(args)
    if found is None:
        return None
    layers: dict[str, Path] = {}
    org = next((path for name, _r, path in found if name == "org"), None)
    if org is not None:
        layers["org"] = org
    if _wants_role(args):
        # A folder of its own, written when the run starts and kept in step (_role_file).
        layers["role"] = state.home_path() / "vm-role" / f"run-{os.getpid()}" / "role.txt"
    botrbac_home = state.home_path().resolve()
    for name, path in layers.items():
        if path.parent == botrbac_home:
            print(
                f"Keep the {name} rules in a folder of their own, not in {botrbac_home}: "
                "the folder is shared into the sandbox.",
                file=sys.stderr,
            )
            return None
        if _inside(path, folder):
            print(f"Keep the {name} rules outside the shared folder.", file=sys.stderr)
            return None
    hard, soft, warn = vmsafe.folder_problems(
        folder,
        botrbac_home=botrbac_home,
        rules_dirs=[rules.parent, *(p.parent for p in layers.values())],
        audit_dir=audit_dir,
    )
    for text in warn:
        print(f"Warning: {text}.", file=sys.stderr)
    if hard:
        print(f"Refused: {hard[0]}.", file=sys.stderr)
        return None
    if soft and not args.unsafe_folder:
        print(f"Refused: {soft[0]}. --unsafe-folder shares it anyway.", file=sys.stderr)
        return None
    for text in soft:
        print(f"Sharing anyway (--unsafe-folder): {text}.", file=sys.stderr)
    refused, warned = vmsafe.env_problems(args.env or [])
    for text in warned:
        print(f"Warning: {text}", file=sys.stderr)
    if refused:
        print(f"Refused: {refused[0]}", file=sys.stderr)
        return None
    return layers


@contextlib.contextmanager
def _role_file(args: argparse.Namespace, layers: dict[str, Path]) -> Iterator[None]:
    """Write the role file and keep it in step with the cached role while the agent runs."""
    path = layers.get("role")
    if path is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    writer = fslayers.RoleFileWriter(path, args.role)
    writer.write_once()
    writer.start()
    try:
        yield
    finally:
        writer.stop()
        shutil.rmtree(path.parent, ignore_errors=True)


def _run_lima(
    args: argparse.Namespace, folder: Path, rules: Path, audit_dir: Path, layers: dict[str, Path]
) -> int:
    from . import vmlima

    def guest(kind: str, path: Path) -> Path:
        return Path(vmlima.guest_path(kind)) / path.name

    # `-e NAME` would take NAME from the VM's environment there; take it from this one
    # (not for --dry-run, which would print the value).
    env = [
        item if "=" in item or args.dry_run else f"{item}={os.environ[item]}"
        for item in args.env or []
        if "=" in item or args.dry_run or item in os.environ
    ]

    try:
        line = docker_args(
            engine="docker",
            image=args.image,
            folder=Path(vmlima.guest_path("raw")),
            rules=guest("rules-local", rules),
            audit_dir=Path(vmlima.guest_path("audit")),
            command=list(args.command_line),
            network=not args.no_network,
            tty=sys.stdin.isatty() and sys.stdout.isatty(),
            env=env,
            layers={name: guest(f"rules-{name}", path) for name, path in layers.items()},
        )
    except vmsafe.UnsafeArgs as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    rules_dirs = {"local": rules.parent, **{n: p.parent for n, p in layers.items()}}
    with _role_file(args, {} if args.dry_run else layers):
        return vmlima.run(
            folder=folder,
            rules_dirs=rules_dirs,
            audit_dir=audit_dir,
            image=args.image,
            docker_line=line,
            dry_run=args.dry_run,
            source=vmlima.source_dir(),
        )
