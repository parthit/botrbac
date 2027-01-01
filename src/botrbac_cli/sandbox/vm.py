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

Two more things ride on the same filesystem and proxy: marked files (`marks.py`: reading one
narrows the network) and the effects of each tool call (`calls.py`: what a call changed,
reached and was refused, one row per call, handed to the audit queue when the run ends).
"""

import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
import secrets as secrets_module
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import child, state
from ..words import count
from . import fslayers, netrules, vmsafe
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
# Clone mode: where the patch goes (a host folder, root's only in the sandbox).
CLONE_OUT_IN_SANDBOX = "/srv/clone-out"
# Each further layer of rules (fslayers): its folder, read-only, at /srv/rules-<layer>.
LAYER_IN_SANDBOX = "/srv/rules-{}"
# The marked paths of this folder (marks.py): a host folder outside the shared one.
MARKS_IN_SANDBOX = "/srv/marks"
MARKS_FILE = "marks.jsonl"
# At most this many `effects` rows from one run go to the website (ingest keeps a daily budget).
MAX_EFFECT_ROWS = 2000


def marks_dir(folder: Path) -> Path:
    """Where the marks of one shared folder are kept, in botrbac's own folder."""
    name = hashlib.sha256(str(folder).encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return state.home_path() / "vm-marks" / name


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


# Processes and threads at once: far above what a big build with several agents uses.
PIDS_LIMIT = 8192
ROOT_CAPABILITIES = (
    "CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL", "SETGID", "SETPCAP", "SETUID",
)  # fmt: skip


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
    layers: dict[str, Path] | None = None,
    marks: Path | None = None,
    extra: Sequence[str] = (),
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
        # Of Docker's usual capabilities, root in the sandbox keeps only what it uses: to
        # become the agent, to act on the shared folder's files, and to stop its helpers.
        "--cap-drop", "ALL",
        *(word for name in ROOT_CAPABILITIES for word in ("--cap-add", name)),
        "--security-opt", "no-new-privileges",
        # A runaway loop of processes stops here, not at the computer's own limit.
        "--pids-limit", str(PIDS_LIMIT),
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
    for layer, path in (layers or {}).items():
        where = LAYER_IN_SANDBOX.format(layer)
        args += [*bind(path.parent, where, read_only=True)]
        args += ["-e", f"BOTRBAC_{layer.upper()}_RULES={where}/{path.name}"]
    if marks is not None:
        args += [*bind(marks, MARKS_IN_SANDBOX), "-e", f"BOTRBAC_MARKS={MARKS_IN_SANDBOX}"]
    for item in env:
        args += ["-e", item]
    if not network:
        # The entrypoint reads this too: with no network a marked file has nowhere to go.
        args += ["--network", "none", "-e", "BOTRBAC_NETWORK=none"]
    args += extra
    vmsafe.check_docker_args(args)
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
    return "rules" if net.rules or args.bind else "open"


def _secrets(args: argparse.Namespace) -> list[dict[str, Any]]:
    """[{name, hosts, paths, methods, value, placeholder}] from --secret NAME=HOSTS,
    --secret-methods NAME=METHODS and --secret-file NAME=PATH."""
    from .egress import (
        check_secret_value,
        new_placeholder,
        parse_binding,
        parse_bound_methods,
    )

    methods: dict[str, tuple[str, ...]] = {}
    for item in args.bind_methods or []:
        name, sep, listed = item.partition("=")
        if not sep or not listed:
            raise ValueError(f"--secret-methods {item!r}: use NAME=METHOD[,METHOD…]")
        if name in methods:
            raise ValueError(f"--secret-methods {name} is given twice")
        methods[name] = parse_bound_methods(name, listed)

    files: dict[str, str] = {}
    for item in args.bind_file or []:
        name, sep, path = item.partition("=")
        if not sep or not path:
            raise ValueError(f"--secret-file {item!r}: use NAME=PATH")
        files[name] = path
    out: list[dict[str, Any]] = []
    for item in args.bind or []:
        name, sep, hosts = item.partition("=")
        if not sep or not hosts:
            raise ValueError(f"--secret {item!r}: use NAME=host[/path][,host[/path]…]")
        bound, paths = parse_binding(name, hosts)
        if name in files:
            value = Path(files.pop(name)).expanduser().read_text(encoding="utf-8").rstrip("\r\n")
        elif name in os.environ:
            value = os.environ[name]
        else:
            raise ValueError(f"--secret {name}: set ${name} or give --secret-file {name}=PATH")
        check_secret_value(name, value)
        if any(s["name"] == name for s in out):
            raise ValueError(f"--secret {name} is given twice")
        out.append({"name": name, "hosts": list(bound), "paths": [list(p) for p in paths],
                    "methods": list(methods.pop(name, ())), "value": value,
                    "placeholder": new_placeholder()})  # fmt: skip
    if files:
        raise ValueError(f"--secret-file for {', '.join(files)} without --secret NAME=HOSTS")
    if methods:
        raise ValueError(f"--secret-methods for {', '.join(methods)} without --secret NAME=HOSTS")
    for item in args.env or []:
        if item.partition("=")[0] in {s["name"] for s in out}:
            raise ValueError(f"-e {item.partition('=')[0]}: that name is a --secret")
    return out


def _bindings(args: argparse.Namespace) -> list[tuple[str, list[str], str]]:
    """(name, hosts, what the start-up line says) for each --secret, read from the flags alone.
    Nothing here has touched a value, so it is what gets printed. Call after `_secrets`, which
    has checked the flags."""
    from .egress import parse_binding, parse_bound_methods

    methods = {}
    for item in args.bind_methods or []:
        name, _, listed = item.partition("=")
        methods[name] = parse_bound_methods(name, listed)
    out = []
    for item in args.bind or []:
        name, _, text = item.partition("=")
        hosts, paths = parse_binding(name, text)
        limited = {h for h, _ in paths}
        shown = ", ".join([h for h in hosts if h not in limited] + [h + p for h, p in paths])
        if name in methods:
            shown += f" ({', '.join(methods[name])} only)"
        out.append((name, list(hosts), shown))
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
    clone_out = None
    if args.clone or args.clone_out:
        clone_out = _clone_out(args.clone_out)
        if _inside(clone_out, folder) or _inside(folder, clone_out):
            print("Keep the clone output folder apart from the shared folder.", file=sys.stderr)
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
    for name, hosts, shown in _bindings(args):
        print(f"Secret {name}: the agent sees a placeholder; the proxy puts the value "
              f"in for {shown}", file=sys.stderr)  # fmt: skip
        for host in hosts:
            if mode == "rules" and not net.decide(host, 443).allowed:
                print(f"  note: no net/allow rule lets the agent reach {host}", file=sys.stderr)
    layers = _layers_for_run(args, folder, rules, audit_dir)
    if layers is None:
        return 2
    marks = marks_dir(folder)
    if not _marks_fit(args, loaded, net, mode, marks):
        return 2
    if args.backend == "lima":
        if clone_out is not None:
            print("--clone does not work with --backend lima yet.", file=sys.stderr)
            return 2
        if mode in ("rules", "learn"):
            print("--backend lima has no network proxy yet: use --network open or none.",
                  file=sys.stderr)  # fmt: skip
            return 2
        return _run_lima(args, folder, rules, audit_dir, layers)
    engine = _engine(args.engine)
    if engine is None and not args.dry_run:
        print("Needs Docker or Podman (Docker Desktop on macOS and Windows).", file=sys.stderr)
        return 2
    secret_dir: Path | None = None
    # Names this run's call rows in the shared audit file (two runs can write to it at once).
    run_id = secrets_module.token_hex(8)
    extra: list[str] = ["-e", f"BOTRBAC_RUN={run_id}"]
    env = list(args.env or [])
    if args.talk:
        from ..handoffs import launcher  # with its keys and seals, which few runs need

        extra += [*bind(Path(args.talk), launcher.IN_SANDBOX),
                  "-e", f"{launcher.VARIABLE}={launcher.IN_SANDBOX}"]  # fmt: skip
    if args.ready:
        from . import ready

        if _inside(Path(args.ready).resolve(), folder):
            print("Keep the --ready folder outside the shared folder.", file=sys.stderr)
            return 2
        extra += [*bind(Path(args.ready) / ready.SHARED, ready.IN_SANDBOX),
                  "--cidfile", str(Path(args.ready) / ready.CONTAINER),
                  "-e", f"{ready.VARIABLE}={ready.IN_SANDBOX}"]  # fmt: skip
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
    try:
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
            clone_out=clone_out,
            layers=layers,
            marks=marks,
            extra=extra,
        )
    except vmsafe.UnsafeArgs as exc:
        if secret_dir is not None and not args.dry_run:
            shutil.rmtree(secret_dir, ignore_errors=True)
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(shlex.join(line))
        return 0
    audit_dir.mkdir(parents=True, exist_ok=True)
    marks.mkdir(parents=True, exist_ok=True, mode=0o700)
    if clone_out is not None:
        clone_out.mkdir(parents=True, exist_ok=True)
    fs_audit = audit_dir / "fs-audit.jsonl"
    try:
        offset = fs_audit.stat().st_size
    except OSError:
        offset = 0
    try:
        with _role_file(args, layers):
            status = child.call(line)
    finally:
        if secret_dir is not None:
            shutil.rmtree(secret_dir, ignore_errors=True)
    _queue_effects(fs_audit, offset, run_id)
    if clone_out is not None:
        _report_clone(clone_out, folder)
    return status


def _marks_fit(
    args: argparse.Namespace,
    rules: FileRules,
    net: netrules.NetRules,
    mode: str,
    marks: Path,
) -> bool:
    """Say what marks will do in this run; False when the run must not start.

    With an open network nothing could narrow after a marked read, so a run whose own rules
    mark files is refused up front rather than left to fail at the first such read."""
    from .marks import MarkStore

    store = MarkStore(marks / MARKS_FILE) if (marks / MARKS_FILE).is_file() else None
    kept = bool(store)
    if rules.has_marks and mode == "open":
        print(
            "Refused: the rules mark files (fs/mark), but the network is open, so nothing "
            "could narrow after one is read. Use --network rules (with net/allow-marked "
            "lines for the hosts that may still be reached) or --network none.",
            file=sys.stderr,
        )
        return False
    if not rules.has_marks and not kept:
        return True
    still = [r.text for r in net.rules if r.kind == "allow-marked"]
    if mode == "none":
        after = "there is no network, so nothing changes"
    elif mode == "open":
        after = "the network is open, so those files cannot be read in this run"
    elif still:
        after = f"then only {', '.join(still)} can be reached"
    else:
        after = "then no host can be reached (no net/allow-marked rule)"
    what = []
    if rules.has_marks:
        n = sum(1 for r in rules.rules if r.kind == "mark")
        what.append(count(n, "fs/mark rule"))
    if kept and store is not None:
        what.append(
            "every file from earlier runs" if store.everything
            else f"{count(len(store), 'file')} marked in earlier runs"
        )  # fmt: skip
    print(f"Marked files: {' and '.join(what)}; once one is read, {after}", file=sys.stderr)
    return True


def _queue_effects(fs_audit: Path, offset: int, run_id: str) -> None:
    """Hand this run's call rows (calls.py) to the audit queue, for the website's Activity.
    Only on a computer that is logged in; never fails the run."""
    from . import calls

    try:
        rows = [r for r in calls.read_calls(fs_audit, offset) if r.get("run") == run_id]
        if not rows or not state.read_json("credentials.json", {}):
            return
        from ..policy import session_fields
        from ..queue import AuditQueue

        queue = AuditQueue()
        extra = session_fields()
        for call in rows[:MAX_EFFECT_ROWS]:
            row, names = calls.effects_row(call)
            queue.add(sealed={"effects": names}, **row, **extra)
        if len(rows) > MAX_EFFECT_ROWS:
            print(
                f"botrbac: {len(rows) - MAX_EFFECT_ROWS} more calls are only in {fs_audit}",
                file=sys.stderr,
            )
    except Exception as exc:  # noqa: BLE001 - said below
        print(f"botrbac: could not record what the calls did: {exc}", file=sys.stderr)


def _clone_out(given: str | None) -> Path:
    if given:
        return Path(given).expanduser().resolve()
    base = state.home_path() / "vm-clones" / datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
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
    rows = [r for r in files.read_text(encoding="utf-8", errors="replace").splitlines() if r]
    if not rows:
        print(f"botrbac: the agent changed no files. Your folder is unchanged ({out}).")
    else:
        print(f"botrbac: the agent changed {count(len(rows), 'file')}:")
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


def _network_line(mode: str, net: netrules.NetRules) -> str:
    n = len(net.rules)
    rules = count(n, "network rule")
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
    found = _outer_layers(args)
    if found is None:
        return 2
    if found:
        named = [(name, layer) for name, layer, _path in found]
        rules = fslayers.combine([*named, ("local", rules)])
    for path in args.paths:
        mark = rules.marked(path)
        marked = f"; marked by {mark.text}: reading it narrows the network" if mark else ""
        print(f"{path}: {rules.explain(path)}{marked}")
    for host in args.host or []:
        try:
            print(f"{host}: {net.explain(host, marks=rules.has_marks)}")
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
    return count(n, "file rule")


def cmd_confine(args: argparse.Namespace) -> int:
    from .confine import run

    return run(list(args.command_line))


def cmd_ready(args: argparse.Namespace) -> int:
    from .ready import run

    return run(list(args.command_line))


def cmd_why(args: argparse.Namespace) -> int:
    from . import denials

    # The filesystem writes the list at most every 0.2 s: a refusal from just now may still be
    # waiting, so give it that long before reading.
    time.sleep(0.25)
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

    # Further layers (fslayers): from the options, else from what `vm run` passed in.
    org = args.org_rules or os.environ.get("BOTRBAC_ORG_RULES")
    role = args.role_rules or os.environ.get("BOTRBAC_ROLE_RULES")
    source: Any = RulesFile(args.rules)
    if org or role:
        source = fslayers.sources(args.rules, org=org, role=role).current
    audit = Audit(args.audit)
    book = None
    if args.calls:
        from .calls import CallBook

        run_id = args.run or os.environ.get("BOTRBAC_RUN") or ""

        def emit(row: dict[str, Any]) -> None:
            audit.row({**row, "run": run_id} if run_id else row)

        book = CallBook(emit, args.net_audit)
        audit.watch = book.effect
        book.serve(args.calls, owner=pair(args.present_as))
    ops = PolicyOps(
        args.root,
        source,
        audit,
        owner=pair(args.owner),
        present_as=pair(args.present_as),
        denials=Denials(args.denials),
        marks=_marks_for_fs(args),
    )
    try:
        mount(ops, args.mountpoint, foreground=True)
    except ModuleNotFoundError as exc:
        print(
            f"botrbac vm fs needs the `vm` extra, which this install does not have (missing: "
            f"{exc.name}). The sandbox image has it: docs/sandbox-vm.md.",
            file=sys.stderr,
        )
        return 1
    except RuntimeError:
        # libfuse reports an error when stopped by a signal after the unmount; that is the end.
        if os.path.ismount(args.mountpoint):
            raise
    finally:
        if book is not None:
            book.close()
    return 0


def _marks_for_fs(args: argparse.Namespace) -> Any:
    """The run's marks (marks.py). Without `--marks-network` a marked file is not read at
    all: that is the answer when nothing is known to narrow the network."""
    from .marks import Marks, MarkStore, proxy_notifier, refuse_reads

    store = MarkStore(args.marks) if args.marks else None
    if args.marks_network == "none":
        return Marks(store, None)
    if args.marks_network == "proxy" and args.marks_socket:
        return Marks(store, proxy_notifier(args.marks_socket))
    return Marks(store, refuse_reads)


def cmd_note(args: argparse.Namespace) -> int:
    from .calls import run_note

    return run_note(args.agent)


def cmd_marks(args: argparse.Namespace) -> int:
    from .marks import MarkStore

    folder = Path(args.folder).expanduser().resolve()
    path = marks_dir(folder) / MARKS_FILE
    store = MarkStore(path if path.is_file() else None)
    if getattr(args, "marks_cmd", None) == "clear":
        if not args.all and not args.paths:
            print("Give paths, or --all", file=sys.stderr)
            return 2
        gone = store.clear(None if args.all else list(args.paths))
        print(f"Forgot {count(gone, 'mark')} for {folder}")
        return 0
    if store.everything:
        print(f"Every file in {folder} counts as marked (the list was unreadable or too long).")
        print("botrbac vm marks clear --all forgets that.")
        return 0
    if not store:
        print(f"No files in {folder} were marked by a sandbox run.")
        return 0
    for rel in store.paths():
        print(rel)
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
        # The org and role layers `vm fs` will apply (fslayers): copy only what they all show.
        org, role = os.environ.get("BOTRBAC_ORG_RULES"), os.environ.get("BOTRBAC_ROLE_RULES")
        if org or role:
            layered = fslayers.sources(args.rules, org=org, role=role)
            rules = layered.current()
            if layered.error:
                raise RuntimeError(f"the rules layers could not be read: {layered.error}")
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
    print(f"botrbac: {count(n, 'changed file')} written to the patch", file=sys.stderr)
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
    # The parts the sandbox starts itself (confine, ready, egress, isolate, fs, note, clone-*) get
    # no `help`, and this metavar instead of every name, so `vm --help` lists only commands
    # a person runs.
    vm_sub = p.add_subparsers(dest="vm_cmd", required=True, metavar="COMMAND")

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
        dest="bind",
        action="append",
        metavar="NAME=HOST[/PATH][,HOST[/PATH]…]",
        help="keep $NAME out of the sandbox: the agent gets a placeholder, the proxy puts the "
        "value in request headers to these hosts (HTTPS only). With a path (api.github.com/"
        "repos/me/project), only for requests under it; other requests to that host are refused",
    )
    run.add_argument(
        "--secret-methods",
        dest="bind_methods",
        action="append",
        metavar="NAME=METHOD[,METHOD…]",
        help="limit --secret NAME to these HTTP methods (GET,HEAD); other requests to its hosts "
        "are refused",
    )
    run.add_argument(
        "--secret-file",
        dest="bind_file",
        action="append",
        metavar="NAME=PATH",
        help="read --secret NAME from a file",
    )
    run.add_argument("--upstream-proxy", metavar="URL", help="the proxy's own way out (http://)")
    run.add_argument("--upstream-ca", metavar="FILE", help="trust this CA for the upstream proxy")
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

    apply = vm_sub.add_parser(
        "apply", help="check, show and apply a patch from a --clone run to the folder"
    )
    apply.add_argument("patch", help="changes.patch from the clone output folder")
    apply.add_argument("--folder", default=".", help="the folder to change (default: here)")
    apply.add_argument("--rules", help="also refuse paths these rules do not let the agent write")
    apply.add_argument("--yes", action="store_true", help="apply without asking")
    apply.set_defaults(fn=cmd_apply)

    explain = vm_sub.add_parser("explain", help="what the rules let the agent do with paths")
    explain.add_argument("--rules", required=True, help="the fs/ rules file")
    explain.add_argument("paths", nargs="*", help="paths relative to the shared folder")
    explain.add_argument(
        "--host", action="append", metavar="HOST[:PORT]", help="what net/ rules say about a host"
    )
    _add_layer_options(explain)
    explain.set_defaults(fn=cmd_explain)

    why = vm_sub.add_parser(
        "why", help="(inside the sandbox) why recent file operations were refused"
    )
    why.add_argument("--last", type=int, default=20, help="how many refusals (default 20)")
    why.add_argument("--file", help=argparse.SUPPRESS)
    why.set_defaults(fn=cmd_why)

    confine = vm_sub.add_parser(
        "confine", description="Inside the sandbox: run a command with no namespaces or mounts."
    )
    confine.set_defaults(fn=cmd_confine)

    ready = vm_sub.add_parser(
        "ready",
        description="Inside the sandbox, as the agent: say that all is in place, then run a "
        "command.",
    )
    ready.set_defaults(fn=cmd_ready)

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

    egress = vm_sub.add_parser("egress", description="Inside the sandbox: the network proxy.")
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
    egress.add_argument("--marks", help="root-only Unix socket: the filesystem says a marked "
                        "file is read")  # fmt: skip
    egress.set_defaults(fn=cmd_egress)

    isolate = vm_sub.add_parser(
        "isolate",
        description="Inside the sandbox, as root: run a command in a namespace with only the "
        "proxy.",
    )
    isolate.add_argument("--control", required=True, help="the proxy's Unix socket")
    isolate.add_argument("--port", type=int, default=3128)
    isolate.add_argument("--audit", help="JSON-lines audit file")
    isolate.add_argument("--trust-dir", help="where the proxy wrote the run's CA")
    isolate.set_defaults(fn=cmd_isolate)

    fs = vm_sub.add_parser(
        "fs", description="Inside the sandbox: serve the rules-checked filesystem."
    )
    fs.add_argument("--root", required=True, help="the shared folder as root sees it")
    fs.add_argument("--mountpoint", required=True)
    fs.add_argument("--rules", required=True)
    fs.add_argument("--audit", help="JSON-lines audit file")
    fs.add_argument("--owner", help="UID:GID that new files belong to on the shared disk")
    fs.add_argument("--present-as", help="UID:GID files appear to belong to")
    fs.add_argument("--denials", help="a file (outside the mount) listing recent refusals")
    fs.add_argument("--org-rules", help="org layer (default: $BOTRBAC_ORG_RULES)")
    fs.add_argument("--role-rules", help="role layer file (default: $BOTRBAC_ROLE_RULES)")
    fs.add_argument("--marks", help="the file that keeps marked paths between runs")
    fs.add_argument(
        "--marks-network",
        choices=["proxy", "open", "none"],
        default="open",
        help="what a marked read does: proxy narrows the network first (--marks-socket), "
        "none has no network to narrow, open (default) refuses the read",
    )
    fs.add_argument("--marks-socket", help="the proxy's socket (vm egress --marks)")
    fs.add_argument(
        "--calls",
        help="Unix socket for `vm note`: effects are counted per call (it belongs to --present-as)",
    )
    fs.add_argument("--net-audit", help="the proxy's audit file, for the hosts a call reached")
    fs.add_argument("--run", help="an id for this run's call rows (default: $BOTRBAC_RUN)")
    fs.set_defaults(fn=cmd_fs)

    note = vm_sub.add_parser(
        "note",
        description="Inside the sandbox: an agent's hook, telling the sandbox a call began or "
        "ended.",
    )
    note.add_argument("--agent", default="claude-code")
    note.set_defaults(fn=cmd_note)

    marks = vm_sub.add_parser("marks", help="the files a sandbox run marked in a folder")
    marks.add_argument("--folder", default=".", help="the shared folder (default: here)")
    marks.set_defaults(fn=cmd_marks)
    marks_sub = marks.add_subparsers(dest="marks_cmd")
    clear = marks_sub.add_parser("clear", help="forget marks: paths (and what is under them)")
    clear.add_argument("paths", nargs="*", help="paths relative to the shared folder")
    clear.add_argument("--all", action="store_true", help="forget every mark of the folder")
    clear.add_argument("--folder", default=argparse.SUPPRESS, help="the shared folder")
    clear.set_defaults(fn=cmd_marks)

    for name, fn, text in [
        ("clone-prepare", cmd_clone_prepare, "copy the folder for the agent and snapshot it"),
        ("clone-bundle", cmd_clone_bundle, "bundle the agent's new commits, as the agent"),
        ("clone-finish", cmd_clone_finish, "write the patch of what the agent changed"),
    ]:
        c = vm_sub.add_parser(name, description=f"Inside the sandbox, for vm run --clone: {text}.")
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
    p.add_argument("--talk", metavar="FOLDER", help=argparse.SUPPRESS)  # handoffs/launcher.py
    p.add_argument("--ready", metavar="FOLDER", help=argparse.SUPPRESS)  # ready.py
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
    from ..policy import SESSION_ENV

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
