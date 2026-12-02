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
from datetime import datetime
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
# Clone mode: where the patch goes (a host folder, root's only in the sandbox).
CLONE_OUT_IN_SANDBOX = "/srv/clone-out"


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
    clone_out: Path | None = None,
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
        # In clone mode the agent works on a copy, so the folder itself is never written.
        *bind(folder, RAW_IN_SANDBOX, read_only=clone_out is not None),
        *bind(rules.parent, RULES_IN_SANDBOX, read_only=True),
        *bind(audit_dir, AUDIT_IN_SANDBOX),
        "-e", f"BOTRBAC_RULES={RULES_IN_SANDBOX}/{rules.name}",
        "-e", f"BOTRBAC_HOST_UID={os.getuid() if hasattr(os, 'getuid') else 1000}",
        "-e", f"BOTRBAC_HOST_GID={os.getgid() if hasattr(os, 'getgid') else 1000}",
    ]  # fmt: skip
    if clone_out is not None:
        args += [*bind(clone_out, CLONE_OUT_IN_SANDBOX), "-e", "BOTRBAC_CLONE=1"]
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
    clone_out = None
    if args.clone or args.clone_out:
        clone_out = _clone_out(args.clone_out)
        if _inside(clone_out, folder) or _inside(folder, clone_out):
            print("Keep the clone output folder apart from the shared folder.", file=sys.stderr)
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
        clone_out=clone_out,
    )
    if args.dry_run:
        print(shlex.join(line))
        return 0
    audit_dir.mkdir(parents=True, exist_ok=True)
    if clone_out is not None:
        clone_out.mkdir(parents=True, exist_ok=True)
    status = subprocess.call(line)  # noqa: S603 - our own argument list, no shell
    if clone_out is not None:
        _report_clone(clone_out, folder)
    return status


def _clone_out(given: str | None) -> Path:
    if given:
        return Path(given).expanduser().resolve()
    base = state.home_path() / "vm-clones" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out, n = base, 1
    while out.exists():
        n += 1
        out = base.with_name(f"{base.name}-{n}")
    return out.resolve()


def _report_clone(out: Path, folder: Path) -> None:
    """After a clone-mode run: what the agent changed, and how to take it."""
    from .vmclone import BUNDLE, FILES, PATCH, SKIPPED, printable

    patch, files = out / PATCH, out / FILES
    if not patch.exists() or not files.exists():
        print(f"botrbac: no patch was written to {out}; your folder is unchanged.", file=sys.stderr)
        return
    rows = [r for r in files.read_text(errors="replace").splitlines() if r]
    if not rows:
        print(f"botrbac: the agent changed no files. Your folder is unchanged ({out}).")
    else:
        print(f"botrbac: the agent changed {len(rows)} file{'s' if len(rows) != 1 else ''}:")
        for row in rows[:50]:
            print("  " + printable(row.replace("\t", " ", 1)))
        if len(rows) > 50:
            print(f"  … and {len(rows) - 50} more (see {files})")
        print(f"Patch: {patch}")
        print(f"Review and apply: botrbac vm apply {shlex.quote(str(patch))} "
              f"--folder {shlex.quote(str(folder))}")  # fmt: skip
        print(f"  or with git, in that folder: git apply {shlex.quote(str(patch))}"
              " (at the top of a repository; in a subfolder git skips the patch)")  # fmt: skip
    if (out / BUNDLE).exists():
        print(f"The agent's commits: git fetch {shlex.quote(str(out / BUNDLE))} "
              "'refs/heads/*:refs/remotes/botrbac-vm/*'")  # fmt: skip
    if (out / SKIPPED).exists():
        print(f"Some files could not go into the patch: see {out / SKIPPED}", file=sys.stderr)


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


def _pair(text: str | None) -> tuple[int, int] | None:
    if not text:
        return None
    uid, _, gid = text.partition(":")
    return int(uid), int(gid or uid)


def cmd_clone_prepare(args: argparse.Namespace) -> int:
    from .vmclone import prepare

    try:
        rules = FileRules.from_text(Path(args.rules).read_text(encoding="utf-8"))
        stats = prepare(Path(args.src), Path(args.work), Path(args.state), rules)
    except (OSError, RuleError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"botrbac: cannot make the copy for clone mode: {exc}", file=sys.stderr)
        return 1
    print(
        f"botrbac: clone mode: the agent works on a copy ({stats.files} files, "
        f"{stats.bytes / 1e6:.1f} MB; {stats.skipped} hidden paths left out)",
        file=sys.stderr,
    )
    for line in stats.errors[:20]:
        print(f"botrbac: not copied: {line}", file=sys.stderr)
    return 0


def cmd_clone_bundle(args: argparse.Namespace) -> int:
    from .vmclone import write_bundle

    agent = _pair(args.agent)
    assert agent is not None
    try:
        write_bundle(agent, Path(args.state), Path(args.work), Path(args.out), _pair(args.owner))
    except OSError as exc:
        print(f"botrbac: no bundle of the agent's commits: {exc}", file=sys.stderr)
    return 0  # the patch is what counts; the bundle is extra


def cmd_clone_finish(args: argparse.Namespace) -> int:
    from .vmclone import finish

    try:
        result = finish(Path(args.work), Path(args.state), Path(args.out), _pair(args.owner))
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or b""
        print(f"botrbac: could not write the patch: {exc} {detail.decode(errors='replace')}",
              file=sys.stderr)  # fmt: skip
        return 1
    n = len(result.files)
    print(f"botrbac: {n} changed file{'s' if n != 1 else ''} written to the patch", file=sys.stderr)
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    from .vmclone import apply

    folder = Path(args.folder).expanduser().resolve()
    if not folder.is_dir():
        print(f"No such folder: {folder}", file=sys.stderr)
        return 2
    rules = None
    if args.rules:
        try:
            rules = FileRules.from_text(Path(args.rules).read_text(encoding="utf-8"))
        except (OSError, RuleError) as exc:
            print(f"Cannot use the rules in {args.rules}: {exc}", file=sys.stderr)
            return 2
    return apply(Path(args.patch).expanduser(), folder, yes=args.yes, rules=rules)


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
    run.add_argument(
        "--clone",
        action="store_true",
        help="the agent works on a copy; your folder is shared read-only and you get a patch",
    )
    run.add_argument(
        "--clone-out",
        help="where the patch goes (implies --clone; default: <botrbac home>/vm-clones/<time>)",
    )
    run.set_defaults(fn=cmd_run)

    apply = vm_sub.add_parser(
        "apply", help="check, show and apply a patch from a --clone run to the folder"
    )
    apply.add_argument("patch", help="changes.patch from the clone output folder")
    apply.add_argument("--folder", default=".", help="the folder to change (default: here)")
    apply.add_argument("--rules", help="also refuse paths these rules do not let the agent write")
    apply.add_argument("--yes", action="store_true", help="apply without asking")
    apply.set_defaults(fn=cmd_apply)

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

    for name, fn, text in [
        ("clone-prepare", cmd_clone_prepare, "copy the folder for the agent and snapshot it"),
        ("clone-bundle", cmd_clone_bundle, "bundle the agent's new commits, as the agent"),
        ("clone-finish", cmd_clone_finish, "write the patch of what the agent changed"),
    ]:
        c = vm_sub.add_parser(name, help=f"(inside the sandbox) clone mode: {text}")
        c.add_argument("--state", required=True, help="root's folder for the snapshots")
        c.add_argument(
            "--work", required=True, help="the copy (clone-bundle: as the agent sees it)"
        )
        if name == "clone-prepare":
            c.add_argument("--src", required=True, help="the shared folder, read-only")
            c.add_argument("--rules", required=True)
        else:
            c.add_argument("--out", required=True, help="the output folder")
            c.add_argument("--owner", help="UID:GID the output files belong to")
        if name == "clone-bundle":
            c.add_argument("--agent", required=True, help="UID:GID to run git as")
        c.set_defaults(fn=fn)
