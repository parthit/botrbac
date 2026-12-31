"""botrbac: roles from the Bot RBAC website, enforced for agents on this computer."""

import argparse
import asyncio
import contextlib
import importlib
import importlib.util
import json
import os
import platform
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import __version__, policy, runs, state, versions
from .api import (
    DEFAULT_SERVER,
    NOT_LOGGED_IN,
    Api,
    ApiError,
    KeyChanged,
    NotLoggedIn,
    NotTheWebsite,
    disconnected,
)
from .handoffs import keys as handoff_keys
from .patterns import (
    RESERVED_SERVERS,
    chain_allows_command,
    has_command_rules,
    normalize_server,
)
from .queue import KEEP_SENT, AuditQueue
from .sandbox import vm
from .words import count

_NO_ROLE = "No role is saved on this computer, so every tool is blocked. Run: botrbac sync"


def _api(_args: argparse.Namespace) -> Api:
    """The server this computer logged in to. BOTRBAC_SERVER only picks where `botrbac
    login` goes: honouring it here would send the saved tokens to whatever an agent
    sets it to."""
    return Api()


def _port(value: str) -> int:
    """A TCP port from the command line: a whole number from 1 to 65535."""
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{value!r} is not a port: use a number from 1 to 65535")
    return port


def _at_least_one(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number of 1 or more")
    return number


def _say(*lines: str) -> None:
    """Printed and flushed at once: an agent running `botrbac login` reads the link and
    code while the command is still waiting."""
    for line in lines:
        print(line, flush=True)


def _safe_server(server: str) -> bool:
    """https, or plain http to this computer itself (local development)."""
    parts = urlsplit(server)
    if parts.scheme == "https":
        return bool(parts.hostname)
    return parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")


def _refuse_server(server: str) -> str:
    """Why `botrbac login` does not go to this address, and what to type instead."""
    if "://" not in server:
        local = server.partition(":")[0].partition("/")[0] in ("localhost", "127.0.0.1")
        full = f"{'http' if local else 'https'}://{server}"
        return (
            f"{server} is not a full web address. Run: botrbac login --server {shlex.quote(full)}"
        )
    return (
        f"Refusing to sign in to {server}: it is not https.\n"
        "This computer's sign-in would travel unencrypted. Use the https address."
    )


def _interactive() -> bool:
    """A person at a terminal, not an agent's shell tool or a `botrbac run` session."""
    try:
        tty = sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        tty = False
    return tty and not os.environ.get(policy.SESSION_ENV)


def _confirm_new_key(server: str) -> Any:
    if not _interactive():
        return None

    def confirm(key: str) -> bool:
        import hashlib

        print(
            f"{server} signs roles with a key this computer has not trusted before "
            f"(fingerprint {hashlib.sha256(key.encode()).hexdigest()[:16]}).\n"
            "Accept it only if you switched servers or the website told you its key "
            "changed. Whoever holds this key decides what agents may do here.",
            flush=True,
        )
        try:
            return input("Type 'trust' to accept it: ").strip().lower() == "trust"
        except EOFError:
            return False

    return confirm


def cmd_login(args: argparse.Namespace) -> int:
    server = args.server or os.environ.get("BOTRBAC_SERVER") or DEFAULT_SERVER
    if not _safe_server(server):
        print(_refuse_server(server), file=sys.stderr)
        return 1
    confirm = _confirm_new_key(server) if getattr(args, "new_key", False) else None
    if getattr(args, "new_key", False) and confirm is None:
        print(
            "--new-key needs a person at the keyboard: run it yourself in a terminal,\n"
            "not through an agent (botrbac refuses it without one, or inside a botrbac run).",
            file=sys.stderr,
        )
        return 1
    api = Api(server)
    started = api.start_login(socket.gethostname(), f"{platform.system()} {platform.release()}")
    _say(
        "To connect this computer, open this link and approve the code:",
        f"Link: {started['verification_uri_complete']}",
        f"Code: {started['user_code']}",
        "Waiting for approval…",
    )
    interval = int(started.get("interval") or 5)
    deadline = time.time() + int(started.get("expires_in") or 600)
    while time.time() < deadline:
        time.sleep(interval)
        try:
            result = api.poll_login(started["device_code"], confirm)
        except KeyChanged as exc:
            print(str(exc), file=sys.stderr)
            print(
                "The website still lists this login: disconnect it there if you did not start it.",
                file=sys.stderr,
            )
            return 1
        if isinstance(result, dict):
            fresh = policy.refresh(api)
            if not fresh:
                _say("Logged in, but the role could not be fetched. Run: botrbac sync")
                return 0
            from .sync import share_sealing_key

            share_sealing_key(api)
            role = fresh.get("role", {}).get("name", "?")
            _say(f"Logged in as {fresh.get('email', '?')}, role {role}")
            return 0
        if result == "slow_down":
            interval += 5
        elif result == "rate_limited":
            time.sleep(60)
        elif result == "access_denied":
            print("Login refused on the website. Run botrbac login again.", file=sys.stderr)
            return 1
        elif result != "authorization_pending":
            print(f"Login did not complete: {result}", file=sys.stderr)
            return 1
    print("The code expired before it was approved. Run botrbac login again.", file=sys.stderr)
    return 1


def cmd_logout(_args: argparse.Namespace) -> int:
    from . import identity

    for name in ("credentials.json", "policy.json"):
        state.remove(name)
    identity.forget()
    print("Logged out on this computer. Disconnect it on the website to end it there too.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    creds = state.read_json("credentials.json", {}) or {}
    cached = policy.load_cached()
    queue = AuditQueue()
    as_json = bool(getattr(args, "json", False))
    if not creds:
        if as_json:
            print(json.dumps({"logged_in": False, "fix": "botrbac login"}))
        else:
            print(NOT_LOGGED_IN)
        return 1
    online = policy.refresh(_api(args)) is not None
    gone = disconnected()
    cached = policy.load_cached() or cached
    pol = (cached or {}).get("policy", {})
    age = time.time() - float(cached.get("fetched_at") or 0) if cached else None
    fix = "botrbac login" if gone else "botrbac sync" if not cached else None
    if as_json:
        session = policy.load_session(os.environ.get(policy.SESSION_ENV))
        print(
            json.dumps(
                {
                    "logged_in": True,
                    "disconnected": gone,
                    **({"fix": fix} if fix else {}),
                    "server": creds.get("server"),
                    "account": pol.get("email"),
                    "terminal": (pol.get("terminal") or {}).get("name"),
                    "role": pol.get("role", {}).get("name"),
                    "patterns": list(pol.get("role", {}).get("patterns") or []),
                    "policy_version": pol.get("version"),
                    "policy_age_seconds": None if age is None else int(age),
                    "online": online,
                    "waiting": queue.waiting(),
                    "rejected": queue.rejected(),
                    "session": (
                        {"id": session.get("id"), "role": session.get("role_name")}
                        if session
                        else None
                    ),
                    "servers": sorted(load_servers()),
                }
            )
        )
        return 1 if gone else 0
    print(f"Server:   {creds.get('server')}")
    if gone:
        print("Login:    disconnected on the website. Run: botrbac login")
    if age is None:
        print("Policy:   none saved, so every tool is blocked. Run: botrbac sync")
    else:
        terminal = (pol.get("terminal") or {}).get("name", "?")
        print(f"Account:  {pol.get('email', '?')} · terminal {terminal}")
        role = pol.get("role", {})
        patterns = ", ".join(role.get("patterns") or []) or "no tools"
        print(f"Role:     {role.get('name', '?')} ({patterns})")
        reach = "disconnected" if gone else "online" if online else "offline"
        print(f"Policy:   v{pol.get('version', '?')}, {int(age // 60)} min old · {reach}")
    refused = queue.rejected()
    note = f", {refused} refused (botrbac sync --retry-rejected)" if refused else ""
    print(f"Waiting:  {count(queue.waiting(), 'audit row')} to send{note}")
    session = policy.load_session(os.environ.get(policy.SESSION_ENV))
    if session:
        print(f"Session:  {session.get('id')} as {session.get('role_name')}")
    servers = load_servers()
    print(f"Servers:  {', '.join(servers) or 'none (botrbac servers add …)'}")
    return 1 if gone else 0


def _role_line(patterns: list[str], limit: int = 6) -> str:
    """A role's patterns on one line: tools first, then the shell's programs."""
    if not patterns:
        return "no tools"
    if "*" in patterns:
        return "every tool"
    tools = [p for p in patterns if not p.startswith("cmd/")]
    programs = [p[4:] for p in patterns if p.startswith("cmd/")]
    shown = ", ".join(tools[:limit]) + (
        f", +{len(tools) - limit} more" if len(tools) > limit else ""
    )
    if programs:
        shown += ("; " if shown else "") + "shell runs only " + ", ".join(programs[:limit])
        if len(programs) > limit:
            shown += f", +{len(programs) - limit} more"
        free = runs.open_ended(patterns)
        if free:
            shown += f" ({', '.join(free[:3])}{' …' if len(free) > 3 else ''} can run anything)"
    return shown


def _roles_json(name: str | None, mine: dict[str, Any], roles: list[dict[str, Any]]) -> int:
    """`botrbac roles --json`: every role with all its patterns, or the one named."""
    session = policy.load_session(os.environ.get(policy.SESSION_ENV))
    out = [
        {
            "id": role.get("id"),
            "name": role.get("name"),
            "patterns": list(role.get("patterns") or []),
            "this_computer": role.get("id") == mine.get("id"),
        }
        for role in roles
    ]
    if name:
        wanted = name.strip().lower()
        out = [r for r in out if wanted in (str(r["name"] or "").lower(), str(r["id"]))]
        if not out:
            print(json.dumps({"error": "no_such_role", "name": name}))
            return 1
    narrowed = [n for n in (session or {}).get("role_names") or [] if n]
    print(json.dumps({"role": mine.get("name"), "narrowed_to": narrowed, "roles": out}))
    return 0


def cmd_roles(args: argparse.Namespace) -> int:
    """The roles this computer knows: its own, and the ones `--role` can narrow a run to."""
    as_json = bool(getattr(args, "json", False))
    if not state.read_json("credentials.json", {}):
        if as_json:
            print(json.dumps({"error": "not_logged_in", "fix": "botrbac login"}))
        else:
            print(NOT_LOGGED_IN, file=sys.stderr)
        return 1
    cached = policy.load_cached()
    policy.refresh(_api(args))  # offline: the last list kept here
    cached = policy.load_cached() or cached
    pol = (cached or {}).get("policy") or {}
    roles = [r for r in pol.get("roles") or [] if isinstance(r, dict)]
    mine = pol.get("role") or {}
    if not mine and not roles:
        if as_json:
            print(json.dumps({"error": "no_policy", "fix": "botrbac sync"}))
        else:
            print(_NO_ROLE, file=sys.stderr)
        return 1
    if as_json:
        return _roles_json(args.name, mine, roles)
    if args.name:
        wanted = args.name.strip().lower()
        found = next(
            (r for r in roles if wanted in (str(r.get("name", "")).lower(), str(r.get("id")))),
            None,
        )
        if found is None:
            names = ", ".join(str(r.get("name")) for r in roles) or "none"
            print(f"No role called {args.name!r}. Roles: {names}", file=sys.stderr)
            return 1
        print(
            f"{found.get('name')}"
            + (" (this computer's role)" if found.get("id") == mine.get("id") else "")
        )
        for pattern in found.get("patterns") or ["(no tools)"]:
            print(f"  {pattern}")
        return 0
    print(f"This computer's role: {mine.get('name', '?')}")
    session = policy.load_session(os.environ.get(policy.SESSION_ENV))
    if session:
        narrowed = [n for n in session.get("role_names") or [session.get("role_name")] if n]
        if narrowed:
            print(f"This run is narrowed to: {', then '.join(str(n) for n in narrowed)}")
    print("Roles (narrow one run with: botrbac run --role NAME -- claude):")
    width = max((len(str(r.get("name", ""))) for r in roles), default=0)
    for role in roles:
        mark = "*" if role.get("id") == mine.get("id") else " "
        name = str(role.get("name", "?"))
        print(f"{mark} {name:<{width}}  {_role_line(list(role.get('patterns') or []))}")
    print("A run gets only what both its role and this computer's role allow.")
    print(f"Make or change roles: {policy.site()}/terminal/roles")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from .sync import sync

    queue = AuditQueue()
    if not state.read_json("credentials.json"):
        print(f"{NOT_LOGGED_IN} ({count(queue.waiting(), 'row')} waiting)", file=sys.stderr)
        return 1
    if args.retry_rejected:
        print(f"Sending {count(queue.requeue_rejected(), 'refused row')} again.")
    result = sync(_api(args), queue)
    waiting = count(result["waiting"], "row") + " waiting"
    if result.get("logged_out"):
        print(f"{result['error']} ({waiting})", file=sys.stderr)
        return 1
    if result.get("error"):
        what = "Offline" if result.get("offline") else "Not sent"
        print(f"{what}: {waiting} ({result['error']})", file=sys.stderr)
        return 1
    print(f"Sent {count(result['sent'], 'row')}. {result['waiting']} waiting.")
    if not result["policy"]:
        now = (
            "the one saved here still applies" if policy.load_cached() else "every tool is blocked"
        )
        print(f"The role could not be fetched: {now}. Try again later.", file=sys.stderr)
        return 1
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    if getattr(args, "json", False):
        # One JSON object a line (JSON Lines), newest first like the text form.
        for row in AuditQueue().recent(args.limit):
            print(json.dumps(row, default=str, sort_keys=True))
        return 0
    rows = AuditQueue().recent(args.limit)
    if not rows:
        # Stderr, so a script reading the rows still gets an empty stdout.
        print("No tool calls recorded on this computer yet.", file=sys.stderr)
    for row in rows:
        when = datetime.fromtimestamp(row["ts"]).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        decision = row["decision"]
        if decision == "prompt":
            what = f"prompt {str(row.get('prompt_id') or '')[-8:]}".rstrip()
        elif decision == "result":
            facts = [str(row.get("outcome") or "")]
            if row.get("exit_code") is not None:
                facts.append(f"exit {row['exit_code']}")
            if row.get("duration_ms") is not None:
                facts.append(f"{row['duration_ms']} ms")
            what = f"{row.get('tool')}  {', '.join(f for f in facts if f)}"
        else:
            what = row.get("tool") or f"session {row.get('session_id')} as {row.get('role')}"
        mark = {"sent": "", "rejected": "  (refused by the server)"}.get(
            row.get("status", ""), "  (not sent yet)"
        )
        print(f"{when}  {decision:<7} {what}  {row.get('reason', '')}{mark}".rstrip())
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Walk audit.db's hash chain and check it against the website's signed checkpoint."""
    from . import chain

    queue = AuditQueue()
    rows, pruned, tip = queue.chain_rows()
    unverified = ""
    walked = chain.walk(rows, pruned, tip)
    problems = len(walked["problems"])
    if walked["count"]:
        note = f", rows up to {pruned} pruned after sending" if pruned else ""
        print(f"Local record: rows {walked['first']}-{walked['last']}{note}")
    else:
        print("Local record: no chained rows yet")
    for seq, what in walked["problems"]:
        print(f"✗ row {seq}: {what}")
    creds = state.read_json("credentials.json", {}) or {}
    if creds and not args.offline:
        try:
            chain.remember_checkpoint(_api(args).checkpoint())
        except httpx.HTTPError:
            print("! could not reach the website; checking the last checkpoint kept here")
        except (ApiError, NotLoggedIn) as exc:
            print(f"! the website gave no checkpoint ({str(exc).rstrip('.')});", end=" ")
            print("checking the last one kept here")
    checkpoint = (state.read_json("state.json", {}) or {}).get("checkpoint")
    # After `botrbac logout` the website's key is still kept in state.json, so the last
    # checkpoint can still be checked.
    key = creds.get("policy_key") or (None if creds else _kept_policy_key())
    compared = False
    if not checkpoint:
        print("! no checkpoint from the website yet (botrbac sync gets one)")
    elif not key and not creds:
        print("! not logged in, and no website key is kept here: the checkpoint was not checked")
        unverified = "there is no website key here to check the checkpoint with"
    elif not chain.verify_checkpoint(key, checkpoint):
        problems += 1
        print("✗ the checkpoint's signature does not match the website's key pinned at login")
    else:
        seq, signed = checkpoint["seq"], checkpoint["row_hash"]
        local = walked["hashes"].get(seq)
        made = datetime.fromtimestamp(float(checkpoint.get("ts") or 0)).astimezone()
        when = made.strftime("%Y-%m-%d %H:%M")
        if creds.get("terminal_id") and checkpoint.get("terminal_id") != creds["terminal_id"]:
            print(f"! the checkpoint is from an earlier login ({checkpoint.get('terminal_id')})")
        compared = True
        if local == signed:
            print(f"✓ row {seq} matches the website's signed checkpoint ({when})")
        elif local is None and seq <= pruned:
            print(f"! row {seq} (the checkpoint) was already pruned here; nothing to compare")
            unverified = f"row {seq} was pruned here, so the website's checkpoint was not checked"
            if queue.sent_kept() < KEEP_SENT:
                # Pruning keeps the newest KEEP_SENT sent rows: fewer means rows that
                # should still be here are gone (or the prune mark was raised by hand).
                problems += 1
                print("✗ fewer sent rows are kept here than pruning leaves: rows are missing")
        elif local is None:
            problems += 1
            print(
                f"✗ the website signed row {seq} ({when}), and it is not in this computer's record"
            )
        else:
            problems += 1
            print(f"✗ row {seq} here is not the row the website signed ({when})")
    if problems:
        print(f"{count(problems, 'problem')} found.")
    elif not walked["count"] and not compared:
        print("Nothing to verify yet: no rows have been recorded on this computer.")
    elif unverified:
        print(f"Not verified: {unverified}. Run botrbac sync for a newer checkpoint.")
    else:
        # Intact is not true: code running as you could still have written false rows
        # before they were sent (docs/terminal.md, record integrity).
        print("Record intact: no row missing, reordered or changed since it was written.")
    return 1 if problems else 0


def _kept_policy_key() -> str | None:
    """The website's key kept after logout (identity.remember_policy_key)."""
    data = state.read_json("state.json", {})
    key = data.get("policy_key") if isinstance(data, dict) else None
    return key if isinstance(key, str) and key else None


def cmd_gateway(args: argparse.Namespace) -> int:
    from .gateway import serve

    api = _api(args) if state.read_json("credentials.json") else None
    asyncio.run(serve(args.agent, api))
    return 0


def cmd_listen(args: argparse.Namespace) -> int:
    from .listen import ListenError, listen

    arguments: Any = {}
    if args.arguments is not None:
        if len(args.event or []) != 1:
            print("--arguments goes with one --event.", file=sys.stderr)
            return 2
        try:
            arguments = json.loads(args.arguments)
        except ValueError:
            arguments = None
        if not isinstance(arguments, dict):
            print(
                '--arguments is not a JSON object, such as \'{"key": "value"}\'.', file=sys.stderr
            )
            return 2
    api = _api(args) if state.read_json("credentials.json") else None
    try:
        asyncio.run(listen(args.server or [], args.event or [], arguments, args.agent, api))
    except ListenError as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
    return 1  # it runs until Ctrl-C: getting here means nothing is left to listen to


# ---- sessions and coverage -------------------------------------------------------


def cmd_run(args: argparse.Namespace) -> int:
    from .session import SessionError, run

    api = _api(args) if state.read_json("credentials.json") else None
    try:
        return run(args.role, args.command_line, args.agent, api, args.task)
    except SessionError as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
        return 2


def cmd_shell_init(args: argparse.Namespace) -> int:
    from .shell import DEFAULT_AGENTS, script

    shell = args.shell or os.path.basename(os.environ.get("SHELL", "bash"))
    agents = [a for a in (args.agents or ",".join(DEFAULT_AGENTS)).split(",") if a]
    try:
        print(script("fish" if shell == "fish" else "posix", agents), end="")
    except ValueError as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_wrap(args: argparse.Namespace) -> int:
    from pathlib import Path

    from . import genuine
    from .agents import AGENTS
    from .coverage import GATEWAY_NAME, AgentConfig, known_configs, wrap

    kind = "codex" if args.agent == "codex" else "json"
    path = Path(args.file).expanduser() if args.file else None
    if not (path and path.is_absolute()) and _folder_is_gone():
        return 1
    if path:
        targets = [AgentConfig(args.agent, path, kind)]
    else:
        targets = [c for c in known_configs() if c.agent == args.agent and c.path.exists()]
        if args.agent == "claude-code":
            # The project's .mcp.json; with --user, ~/.claude.json (user and per-project).
            wanted = ".claude.json" if args.user else ".mcp.json"
            targets = [c for c in targets if c.path.name == wanted] or (
                [] if args.user else [AgentConfig("claude-code", Path.cwd() / ".mcp.json", "json")]
            )
    failed = False
    if not targets:
        print(f"No {args.agent} config found. Give one with --file PATH.", file=sys.stderr)
        return 1
    for target in targets:
        try:
            result = wrap(target, dry_run=args.dry_run)
        except (OSError, ValueError) as exc:
            print(f"botrbac: {exc}", file=sys.stderr)
            return 1
        verb = "Would move" if args.dry_run else "Moved"
        print(f"{result['file']}:")
        for old, new in result["moved"]:
            print(f"  {verb} {old} behind botrbac (as {new})")
        if result["gateway"]:
            did = {"add": ("Would add", "Added"), "update": ("Would update", "Updated")}
            print(f"  {did[result['gateway']][not args.dry_run]} the botrbac gateway")
        elif not result["moved"] and not result.get("name_taken"):
            print("  Already set up: nothing to move")
        if result.get("replaced"):
            print(f"  The gateway takes the place of another server called {GATEWAY_NAME}")
        for name in result["kept"]:
            print(f"  Left {name} as it is (botrbac cannot run it): it stays unguarded")
        for name in result.get("assumed_http") or []:
            print(f"  {name} has a url and no type: treated as streamable HTTP. If it is an")
            print("    old SSE server it will fail behind botrbac; restore it from the backup.")
        if result.get("name_taken"):
            print(
                "  [mcp_servers.botrbac] is one of your own servers, so the gateway was not "
                "added. Rename that table, then run this again."
            )
        for table in result.get("delete_tables") or []:
            print(f"  Now delete {table} from that file so Codex only uses botrbac")
        if result["backup"]:
            print(f"  Backup: {result['backup']}")
        if args.dry_run or result.get("name_taken") or args.agent not in AGENTS:
            continue
        # What the hook will make of the file as it is now.
        for what, remedy in genuine.report(only=target):
            print(f"  Not put right: {what}. To fix it: {remedy}")
            failed = True
    return 1 if failed else 0


def _folder_is_gone() -> bool:
    """Whether the folder this command was started in was deleted, after saying so."""
    try:
        os.getcwd()
        return False
    except OSError:
        print(
            "botrbac: the folder you are in is not there any more. Go to another folder and "
            "run this again.",
            file=sys.stderr,
        )
        return True


def cmd_add_gateway(args: argparse.Namespace) -> int:
    from .coverage import GATEWAY_FILES, AgentConfig, add_gateway

    if args.agent == "claude-code":
        return _add_to_claude_code(args)
    relative, kind = GATEWAY_FILES[args.agent]
    path = Path(args.file).expanduser() if args.file else Path.home() / relative
    try:
        result = add_gateway(AgentConfig(args.agent, path, kind), dry_run=args.dry_run)
    except (OSError, ValueError) as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
        return 1
    if result.get("name_taken"):
        print(
            f"botrbac: {path} already has a server called botrbac that is not the gateway. "
            "Rename it, then run this again.",
            file=sys.stderr,
        )
        return 1
    if not result["changed"]:
        print(f"Already set up: {path}")
        return 0
    verb = "Would add" if args.dry_run else "Added"
    print(f"{verb} botrbac gateway to {path}. Other servers were not changed.")
    if result["backup"]:
        print(f"Backup: {result['backup']}")
    return 0


def _claude_code_entry() -> dict[str, Any] | None:
    """What Claude Code's own list for this user has under botrbac's name, None when there is
    nothing (or the file cannot be read: then Claude Code says so itself)."""
    from .coverage import GATEWAY_NAME, UnreadableConfig, known_configs, servers_in

    for config in known_configs():
        if config.agent == "claude-code" and config.path == Path.home() / ".claude.json":
            try:
                spec = servers_in(config).get(GATEWAY_NAME)
            except UnreadableConfig:
                return None
            return spec if isinstance(spec, dict) else None
    return None


def _add_to_claude_code(args: argparse.Namespace) -> int:
    """Claude Code adds the entry itself: it knows where its settings are."""
    from .agents import gateway_fix
    from .coverage import GATEWAY_NAME, installed_command, is_gateway

    if args.file:
        print(
            "botrbac: for a file of Claude Code's, use: "
            f"botrbac wrap claude-code --file {shlex.quote(args.file)}",
            file=sys.stderr,
        )
        return 2
    add = ["mcp", "add", "--scope", "user", GATEWAY_NAME, "--", *installed_command(), "gateway"]
    if args.dry_run:
        print("Would run: " + shlex.join(["claude", *add]))
        return 0
    there = _claude_code_entry()
    if there is not None:
        # Claude Code refuses a name it already has, whatever the entry says.
        words = [there.get("command"), *(there.get("args") or [])]
        if words == [*installed_command(), "gateway"]:
            print("Claude Code already has the botrbac gateway. Nothing to change.")
            return 0
        what = "from another install or version" if is_gateway(there) else "not the gateway"
        print(
            f"botrbac: Claude Code already has a server called {GATEWAY_NAME}, {what}. "
            f"To replace it: {gateway_fix('claude-code', update=True)}",
            file=sys.stderr,
        )
        return 1
    claude = shutil.which("claude")
    if claude is None:
        print("botrbac: Claude Code (claude) is not on PATH", file=sys.stderr)
        return 1
    return subprocess.call([claude, *add])  # noqa: S603 - fixed arguments, no shell


def _wrap_hint(config: Any) -> str:
    if config.agent == "claude-code" and config.path.name == ".claude.json":
        return "botrbac wrap claude-code --user"
    if config.path.parent.resolve() == Path.cwd().resolve() or config.agent == "codex":
        return f"botrbac wrap {config.agent}"
    return f"botrbac wrap {config.agent} --file {config.path}"


_DOCTOR_MARKS = {"✓": "ok", "✗": "fail", "!": "warn"}


def _doctor_checks(lines: list[str]) -> list[dict[str, Any]]:
    """The lines `botrbac doctor` prints, as one record per check: its status (ok, fail
    or warn), its message, and the `fix:` commands printed under it."""
    checks: list[dict[str, Any]] = []
    for line in lines:
        text = line.strip()
        if text.startswith("fix:") and checks:
            checks[-1]["fix"].append(text[4:].strip())
            continue
        mark, _, message = text.partition(" ")
        status = _DOCTOR_MARKS.get(mark)
        if status is None:
            status, message = "info", text
        checks.append({"status": status, "message": message, "fix": []})
    return checks


def _version_lines(creds: Any, cached: Any) -> list[str]:
    """Whether botrbac here is an older release than the website this computer uses."""
    site = cached["policy"].get("site_version") if creds and cached else None
    if not versions.older(__version__, site):
        return []
    server = str(creds.get("server") or "")
    return [
        f"! botrbac {__version__} is older than {server}, which runs {site}: it can miss "
        "security fixes",
        f"    fix: run the install command from {server}/terminal again",
    ]


def _shell_lines() -> list[str]:
    """What the role in force leaves open although it lists programs for the shell."""
    try:
        layers, _name, _why = policy.Enforcer().layers()
    except (state.Damaged, OSError):
        return []  # said elsewhere in the report
    limited = [patterns for _layer, patterns in layers if has_command_rules(patterns)]
    if not limited:
        return []  # the shell may run any program, or none: nothing is promised
    lines = []
    # A program runs only when every role in force allows it: the tightest one counts.
    free = min((runs.open_ended(patterns) for patterns in limited), key=len)
    if free:
        lines.append(
            f"! this role limits the shell to listed programs, but allowing {', '.join(free)} "
            "allows anything: they run whatever code or commands they are given"
        )
        lines.append(
            "    see https://github.com/parthit/botrbac/blob/main/docs/terminal-reference.md"
            "#programs-that-run-anything"
        )
    if all(chain_allows_command([patterns], "git") for patterns in limited) and not _safe_bare():
        lines.append(
            "! git here uses a bare repository it finds in any folder, with the programs its "
            "config names: an agent can write one as ordinary files"
        )
        lines.append("    fix: git config --global safe.bareRepository explicit")
    return lines


def _safe_bare() -> bool:
    """Whether git is told to use a bare repository only when it is named (or git is not
    here to ask)."""
    git = shutil.which("git")
    if git is None:
        return True
    try:
        answer = subprocess.run(  # noqa: S603 - git with fixed arguments
            [git, "config", "--global", "--get", "safe.bareRepository"],
            capture_output=True, text=True, timeout=5, check=False, cwd=Path.home(),
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return True
    return answer.stdout.strip() == "explicit"


def cmd_doctor(args: argparse.Namespace) -> int:
    """Exit code 0: nothing to fix. 1: a `fail` check, or an unguarded server."""
    from .coverage import GATEWAY_NAME, unguarded

    if _folder_is_gone():
        return 1
    as_json = bool(getattr(args, "json", False))
    lines: list[str] = []

    def say(line: str) -> None:
        if as_json:
            lines.append(line)
        else:
            print(line)

    problems = 0
    creds = state.read_json("credentials.json")
    if creds:
        # Ask the website: a terminal disconnected there must not look healthy here.
        policy.refresh(_api(args))
    cached = policy.load_cached()
    if creds and disconnected():
        say("✗ this terminal was disconnected on the website (its saved role still applies)")
        say("    fix: botrbac login")
        problems += 1
    else:
        say(("✓ logged in to " + str(creds.get("server", "?"))) if creds else "✗ not logged in")
        problems += 0 if creds else 1
    if not creds:
        say("    fix: botrbac login")
    if cached:
        days = int(cached["policy"].get("role", {}).get("offline_days") or 7)
        age = (time.time() - float(cached.get("fetched_at") or 0)) / 86400
        ok = age <= days
        say(f"{'✓' if ok else '✗'} policy is {age:.1f} days old (grace {days} days)")
        problems += 0 if ok else 1
        if not ok:
            say("    fix: botrbac sync (needs internet), then run doctor again")
    else:
        say("✗ no policy cached: every tool is blocked")
        first = "" if creds else "botrbac login, then "
        say(f"    fix: {first}botrbac sync (needs internet)")
        problems += 1
    for line in _version_lines(creds, cached):
        say(line)
    for line in _shell_lines():
        say(line)
    servers = load_servers()
    behind = count(len(servers), "server")
    say(f"✓ {behind} behind the gateway" if servers else "! no servers yet")
    from .hooks import hook_report, launcher_lines

    hooked = hook_report()
    if hooked:
        launcher, launcher_problems = launcher_lines()
        for line in launcher:
            say(line)
        problems += launcher_problems
    for agent, status in hooked.items():
        if status == "installed":
            say(f"✓ {agent} hook is installed")
            continue
        problems += 1
        what = "switched off (disableAllHooks)" if status == "disabled" else "missing"
        say(f"✗ {agent} hook is {what}: its own tools are not checked")
        say(f"    fix: botrbac hooks install {agent} --user --allow-unguarded")
    from .agents import doctor_report

    doctor_report(say)
    from . import chrome

    chrome_lines, chrome_problems = chrome.doctor_lines()
    for line in chrome_lines:
        say(line)
    problems += chrome_problems
    from . import tabguard

    for line in tabguard.doctor_lines():
        say(line)
    from . import genuine

    for what, remedy in genuine.report():
        say(f"✗ {what}")
        say(f"    fix: {remedy}")
        problems += 1
    found = unguarded()
    for config, name in found:
        if name == GATEWAY_NAME:
            continue  # said above, with why
        say(f"✗ {config.agent}: {name} in {config.path} is not behind botrbac")
        say(f"    fix: {_wrap_hint(config)}")
    state.note_seen(unguarded=sorted({name for _, name in found}))
    failed = bool(problems or found)
    if as_json:
        report = {
            "ok": not failed,
            "checks": _doctor_checks(lines),
            "unguarded": sorted({name for _, name in found}),
        }
        print(json.dumps(report, ensure_ascii=False))
    return 1 if failed else 0


def cmd_chrome_policy(args: argparse.Namespace) -> int:
    from . import chrome

    return chrome.run(args.browser, args.format, args.extension or [], args.out)


def cmd_tab_guard(args: argparse.Namespace) -> int:
    from . import tabguard

    return tabguard.run(args)


def cmd_check(args: argparse.Namespace) -> int:
    from . import check, deadline

    def run() -> int:
        return check.run(args.agent, args.tool, args.block_unguarded, args.format)

    if not args.own_process:
        return run()
    return deadline.in_child(run, lambda: check.too_slow(args.agent, args.format))


def cmd_hooks(args: argparse.Namespace) -> int:
    from pathlib import Path

    from .hooks import expect_hook, install_claude_code, login_note, remove_claude_code

    if args.agent != "claude-code":
        from .agents import cmd_hooks as other_agent_hooks

        return other_agent_hooks(args)
    base = Path.home() if args.user else Path.cwd()
    settings = base / ".claude" / "settings.json"
    try:
        if args.action == "remove":
            result = remove_claude_code(settings)
        else:
            result = install_claude_code(settings, not args.allow_unguarded)
    except (OSError, ValueError) as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
        return 1
    expect_hook("claude-code", args.action == "install")
    if args.action == "remove":
        if result["changed"]:
            print(f"Removed the botrbac hook from {result['file']}")
            print(f"Backup: {result['backup']}")
        else:
            print(f"No botrbac hook in {result['file']}")
        return 0
    if not result["changed"]:
        print(f"Already set up: {result['file']}")
    else:
        print(f"Claude Code now asks botrbac before every tool call: {result['file']}")
        if result["backup"]:
            print(f"Backup: {result['backup']}")
        print("Give the role claude-code/<Tool> patterns (claude-code/Read, claude-code/*) "
              "as needed.")  # fmt: skip
    if login_note():
        print(login_note())
    return 0


def cmd_trailer(args: argparse.Namespace) -> int:
    from .trailer import TrailerError, install, remove

    repo = Path(args.repo or ".").expanduser()
    try:
        if args.action == "remove":
            done = remove(repo)
            if not done["removed"]:
                print(f"No botrbac trailer hook in {done['hook']}")
            else:
                print(f"Removed the botrbac trailer hook: {done['hook']}")
                if done["restored"]:
                    print("Put the hook that was there before back in place.")
            return 0
        done = install(repo, args.site)
    except (OSError, TrailerError) as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
        return 1
    print(f"{'Installed' if done['changed'] else 'Already set up'}: {done['hook']}")
    if done["backup"]:
        print(f"The hook that was there runs first: {done['backup']}")
    print("Commits made inside `botrbac run` now name their session (Botrbac-Session: …).")
    return 0


# ---- upstream servers ------------------------------------------------------------


def load_servers() -> dict[str, Any]:
    from .gateway import load_config

    return load_config()["servers"]


def _forget_server(name: str) -> None:
    def change(data: dict[str, Any]) -> None:
        data["servers"] = {k: v for k, v in (data.get("servers") or {}).items() if k != name}

    state.update_json("config.json", change)


# `servers add --template`: servers whose agents type their own name, with the arguments
# they type it in (senders.py), and where such a server is by default.
SERVER_TEMPLATES: dict[str, dict[str, Any]] = {
    "croncierge": {
        "url": "http://127.0.0.1:8765/mcp",
        "sender_fields": ["from", "agent", "unread_by"],
    },
}


def _server_spec(args: argparse.Namespace) -> dict[str, Any]:
    """The server that `servers add` describes. Raises ValueError with what is wrong."""
    if args.template:
        template = SERVER_TEMPLATES[args.template]
        args.url = args.url or (None if args.command_line else template["url"])
        return {**_where(args), "sender_fields": list(template["sender_fields"])}
    return _where(args)


def _where(args: argparse.Namespace) -> dict[str, Any]:
    if args.url and args.command_line:
        raise ValueError("Give --url URL or a command after --, not both.")
    if args.url:
        parts = urlsplit(args.url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"{args.url} is not a web address (https://…).")
        return {"url": args.url}
    if not args.command_line:
        raise ValueError("Give --url URL or a command after --")
    return {"command": args.command_line[0], "args": args.command_line[1:]}


def cmd_servers(args: argparse.Namespace) -> int:
    from .coverage import add_server

    servers = load_servers()
    if args.action == "list":
        if getattr(args, "json", False):
            shown = ("url", "command", "args", "sender_fields")
            listed = [
                {"name": name, **{k: spec[k] for k in shown if k in spec}}
                for name, spec in sorted(servers.items())
            ]
            print(json.dumps({"servers": listed}))
            return 0
        if not servers:
            print("No MCP servers yet. Add one: botrbac servers add NAME (see --help).")
        for name, spec in sorted(servers.items()):
            command = [spec.get("command", ""), *(spec.get("args") or [])]
            print(f"{name:<16} {spec.get('url') or ' '.join(str(part) for part in command)}")
        return 0
    if args.action == "add":
        args.name = args.name or args.template
    if not (args.name or "").strip():
        print(f"Which server? Run: botrbac servers {args.action} NAME", file=sys.stderr)
        return 2
    name = normalize_server(args.name)
    if args.action == "remove":
        if name not in servers:
            print(f"No server called {name} here (botrbac servers list).", file=sys.stderr)
            return 1
        _forget_server(name)
        print(f"Removed {name}.")
        return 0
    if name in RESERVED_SERVERS:
        kind = {"cmd": "cmd/<program> patterns", "event": "event/<server>/<name> patterns"}.get(
            name, "websites and Tab Guard"
        )
        print(f"{name!r} is reserved for {kind}. Pick another name.", file=sys.stderr)
        return 2
    try:
        spec = _server_spec(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if servers.get(name) == spec:
        print(f"Already set up: {name}")
        return 0
    if add_server(name, spec) != spec:
        # Its entry may hold keys (env, headers) that this one does not have.
        print(
            f"There is already a server called {name}. Pick another name, or first run: "
            f"botrbac servers remove {name}",
            file=sys.stderr,
        )
        return 1
    print(f"Added {name}. Its tools appear as {name}__<tool> in botrbac gateway.")
    return 0


# The one door from the CLI to the server package, opened by name when `serve` runs: a
# CLI-only install has no server packages, and nothing else here may import them
# (tests/test_repo_guards.py).
_SERVE_MODULE = "botrbac_server.serve"
# Packages only the `server` extra installs (the CLI's own requirements bring some of the
# server's others along). Checked before anything runs, so a CLI-only install is told what
# to install, not shown a traceback from half-way through starting.
_SERVER_ONLY = ("itsdangerous", "jinja2", "googleapiclient", "psycopg", "upstash_redis")


def _server_extra_hint(missing: str) -> str:
    source = f"git+https://github.com/parthit/botrbac@v{__version__}"
    return (
        f"botrbac serve needs the server's packages, which this install does not have "
        f"(missing: {missing}).\n"
        "Install botrbac again with the `server` extra, from where you installed it.\n"
        "From PyPI:\n"
        f'  uv tool install --force "botrbac[server]=={__version__}"\n'
        f'  pipx install --force "botrbac[server]=={__version__}"\n'
        "From the repository:\n"
        f'  uv tool install --force "botrbac[server] @ {source}"\n'
        f'  pipx install --force "botrbac[server] @ {source}"'
    )


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the website and MCP server here. The work is in botrbac_server.serve."""
    if (args.push or args.cron) and not args.init:
        print("--push and --cron go with --init.", file=sys.stderr)
        return 2
    if args.init and args.check:
        print("--init and --check are separate steps: run --init, then --check.", file=sys.stderr)
        return 2
    absent = [name for name in _SERVER_ONLY if importlib.util.find_spec(name) is None]
    if absent:
        print(_server_extra_hint(", ".join(absent)), file=sys.stderr)
        return 1
    # Only the import: a module found missing once the server is running is some other
    # fault, and "install the server extra" would be the wrong advice for it.
    try:
        serve = importlib.import_module(_SERVE_MODULE)
    except ModuleNotFoundError as exc:
        print(_server_extra_hint(exc.name or "a server package"), file=sys.stderr)
        return 1
    return int(
        serve.main(
            host=args.host,
            port=args.port,
            env_file=args.env_file,
            do_init=args.init,
            do_check=args.check,
            push=args.push,
            cron=args.cron,
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="botrbac",
        description=f"{__doc__} `botrbac serve` runs your own copy of the website and MCP server.",
    )
    parser.add_argument("--version", action="version", version=f"botrbac {__version__}")
    parser.add_argument(
        "--home",
        metavar="PATH",
        help="botrbac's folder (default: BOTRBAC_HOME, else ~/.config/botrbac); "
        "hooks and the gateway are installed with it",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("login", help="connect this computer to your Bot RBAC account")
    p.add_argument(
        "--server",
        help=f"the website's address (default: BOTRBAC_SERVER, else {DEFAULT_SERVER})",
    )
    p.add_argument(
        "--new-key",
        action="store_true",
        help="accept a server whose role-signing key differs from the one this computer "
        "trusts (switching servers, or a key change the website announced); asks you "
        "to confirm, and refuses to run through an agent",
    )
    p.set_defaults(fn=cmd_login)
    sub.add_parser("logout", help="forget this computer's login").set_defaults(fn=cmd_logout)
    p = sub.add_parser("status", help="login, role, policy age, rows waiting")
    p.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser("roles", help="this computer's role and the roles --role can use")
    p.add_argument("name", nargs="?", help="show every pattern of one role")
    p.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    p.set_defaults(fn=cmd_roles)
    p = sub.add_parser("sync", help="send waiting audit rows and fetch the policy")
    p.add_argument(
        "--retry-rejected", action="store_true", help="send rows the server refused again"
    )
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("log", help="recent tool calls on this computer")
    p.add_argument(
        "-n",
        "--limit",
        type=_at_least_one,
        default=20,
        metavar="N",
        help="how many, newest first (default: 20)",
    )
    p.add_argument("--json", action="store_true", help="print one JSON object a line")
    p.set_defaults(fn=cmd_log)
    p = sub.add_parser(
        "verify", help="check this computer's audit record against the website's checkpoint"
    )
    p.add_argument("--offline", action="store_true", help="use the last checkpoint kept here")
    p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("gateway", help="run the MCP gateway (what your agent starts)")
    p.add_argument("--agent", help="name to record for the agent (default: from the client)")
    p.set_defaults(fn=cmd_gateway)
    p = sub.add_parser(
        "listen",
        help="print the events your MCP servers send, as far as the role allows",
        description="Print the events your MCP servers send and this computer's role "
        "allows, one JSON line each, until Ctrl-C.",
    )
    p.add_argument(
        "--server", action="append", metavar="NAME", help="only this server (repeat for more)"
    )
    p.add_argument(
        "--event",
        action="append",
        metavar="NAME",
        help="only this event, such as server__event (repeat for more)",
    )
    p.add_argument("--arguments", metavar="JSON", help="what to subscribe with, for one --event")
    p.add_argument("--agent", help="listen under this agent's name, where a server goes by names")
    p.set_defaults(fn=cmd_listen)
    p = sub.add_parser(
        "run",
        help="run an agent with a narrower role: run --role X -- claude",
        usage="botrbac run --role ROLE [--agent AGENT] [--task TASK] -- COMMAND [ARGS…]",
        epilog="The command after -- is started with the narrower role, for example: "
        'botrbac run --role "Look only" -- claude',
    )
    p.add_argument("--role", required=True, help="a role's name or id from the website")
    p.add_argument("--agent", help="name to record (default: the program's name)")
    p.add_argument(
        "--task", help="what this session is for (recorded sealed, with Record commands on)"
    )
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("shell-init", help="shell functions for `claude --botrbac --role X`")
    p.add_argument(
        "--shell",
        choices=["bash", "zsh", "fish"],
        help="the shell to print them for (default: yours, from $SHELL)",
    )
    p.add_argument("--agents", help="comma-separated commands to wrap")
    p.set_defaults(fn=cmd_shell_init)
    p = sub.add_parser("wrap", help="move an agent's MCP servers behind botrbac")
    p.add_argument("agent", choices=["claude-code", "cursor", "gemini", "codex", "other"])
    p.add_argument("--file", help="the agent's MCP config file (JSON with mcpServers)")
    p.add_argument(
        "--user", action="store_true", help="claude-code: ~/.claude.json instead of ./.mcp.json"
    )
    p.add_argument(
        "--dry-run", action="store_true", help="say what would change, and change nothing"
    )
    p.set_defaults(fn=cmd_wrap)
    p = sub.add_parser(
        "add-gateway", help="add botrbac gateway to an agent's MCP config (other servers kept)"
    )
    p.add_argument("--agent", required=True, choices=["claude-code", "cursor", "codex", "gemini"])
    p.add_argument("--file", help="the config file (default: the agent's file in your home)")
    p.add_argument(
        "--dry-run", action="store_true", help="say what would change, and change nothing"
    )
    p.set_defaults(fn=cmd_add_gateway)
    p = sub.add_parser("doctor", help="check login, policy and unguarded servers")
    p.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser(
        "chrome-policy",
        help="print a Chrome policy limiting a browser extension to the role's site/ hosts",
    )
    p.add_argument(
        "--browser",
        choices=["chrome", "chromium", "edge", "brave"],
        default="chrome",
        help="the browser the policy is for (default: chrome)",
    )
    p.add_argument(
        "--format",
        choices=["json", "mobileconfig", "reg"],
        help="json (Linux), mobileconfig (macOS) or reg (Windows); default: this computer's",
    )
    p.add_argument(
        "--extension",
        action="append",
        metavar="ID",
        help="an extension id to limit (repeat for more; * is every extension). "
        "Default: Claude in Chrome",
    )
    p.add_argument("--out", metavar="FILE", help="write the policy to FILE instead of printing it")
    p.set_defaults(fn=cmd_chrome_policy)
    p = sub.add_parser(
        "tab-guard",
        help="link the Tab Guard browser extension to this computer's role",
        description="Link the Tab Guard browser extension to this computer's role.",
    )
    p.add_argument(
        "action",
        choices=["install", "remove", "path", "host"],
        help="install: link the browser to botrbac and print the extension's folder; "
        "remove: take the link away; path: print the extension's folder again; "
        "host: the link itself, started by the browser (you do not run it)",
    )
    p.add_argument(
        "--browser",
        choices=["chrome", "chromium", "edge", "brave"],
        default="chrome",
        help="the browser to link (default: chrome)",
    )
    p.add_argument(
        "--extension-id",
        action="append",
        metavar="ID",
        help="the extension's id, if it is not the one this package ships (repeat for more)",
    )
    p.add_argument(
        "--dir",
        metavar="PROFILE",
        help="a browser profile folder, for a browser started with --user-data-dir",
    )
    # Chrome starts the host with the extension's address, and on some systems a window id.
    p.add_argument("origin", nargs="*", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_tab_guard)
    p = sub.add_parser("check", help="for an agent's pre-tool hook: allow or block one call")
    p.add_argument("--agent", required=True, help="the agent's name, e.g. claude-code")
    p.add_argument("--tool", help="the tool's name (default: read the hook's JSON on stdin)")
    p.add_argument(
        "--block-unguarded",
        action="store_true",
        help="block MCP tools that do not come through botrbac gateway",
    )
    p.add_argument(
        "--format",
        choices=["exit", "json"],
        default="exit",
        help="exit: allow with exit code 0, block with 2 and the reason on stderr "
        "(default); json: always exit 0 and print "
        '{"decision": "allow"|"deny", "reason": ...}',
    )
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser(
        "hooks", help="add or remove the pre-tool hook: claude-code, codex, gemini, cursor"
    )
    p.add_argument("action", choices=["install", "remove"])
    p.add_argument("agent", help="claude-code, codex, gemini or cursor")
    p.add_argument(
        "--user",
        action="store_true",
        help="every project: the agent's file in your home (~/.claude/settings.json, "
        "~/.codex/hooks.json, ~/.gemini/settings.json, ~/.cursor/hooks.json)",
    )
    p.add_argument(
        "--allow-unguarded",
        action="store_true",
        help="check MCP tools that bypass the gateway against the role, instead of blocking "
        "them all (no check is switched off)",
    )
    p.set_defaults(fn=cmd_hooks)
    p = sub.add_parser(
        "trailer", help="add a Botrbac-Session trailer to commits made in a session (opt-in)"
    )
    p.add_argument("action", choices=["install", "remove"])
    p.add_argument("--repo", help="the git repository (default: the current directory)")
    p.add_argument("--site", help="the website's address (default: from botrbac login)")
    p.set_defaults(fn=cmd_trailer)
    p = sub.add_parser(
        "servers",
        help="MCP servers the gateway sits in front of",
        epilog="Add a local server with: botrbac servers add NAME -- command args…",
    )
    p.add_argument("action", choices=["list", "add", "remove"])
    p.add_argument("name", nargs="?", help="add, remove: the server's name")
    p.add_argument("--url", help="a streamable HTTP MCP server")
    p.add_argument(
        "--template",
        choices=sorted(SERVER_TEMPLATES),
        help="add: settings for a known server; agents then act there only under their own name",
    )
    p.add_argument("--json", action="store_true", help="list: print one JSON object")
    p.set_defaults(fn=cmd_servers)
    p = sub.add_parser(
        "serve",
        help="run the Bot RBAC website and MCP server on this computer (the server extra)",
        description="Run your own copy of the Bot RBAC website and MCP server on this "
        "computer. Needs the server's packages: install botrbac with the `server` extra.",
        epilog="First time: botrbac serve --init, fill in the file it names, then botrbac serve.",
    )
    p.add_argument("--host", default="127.0.0.1", help="address to listen on (default: 127.0.0.1)")
    p.add_argument("--port", type=_port, default=8000, help="port to listen on (default: 8000)")
    p.add_argument(
        "--env-file",
        metavar="FILE",
        help="read settings from this file (default: .env in this folder, when there is one); "
        "a variable already set in the environment wins",
    )
    p.add_argument(
        "--init",
        action="store_true",
        help="write a starter settings file with new secrets (existing values are kept) and stop",
    )
    p.add_argument("--check", action="store_true", help="say which settings are missing and stop")
    p.add_argument(
        "--push", action="store_true", help="with --init: also make keys for push notifications"
    )
    p.add_argument(
        "--cron", action="store_true", help="with --init: also make CRON_SECRET (Vercel's cron)"
    )
    p.set_defaults(fn=cmd_serve)
    handoff_keys.add_parser(sub)
    vm.add_parser(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    own_process = argv is None  # started as a command, not called from Python
    argv = list(sys.argv[1:] if argv is None else argv)
    # Everything after the first `--` is a command to run, never botrbac's own options.
    tail: list[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, tail = argv[:cut], argv[cut + 1 :]
    parser = build_parser()
    if not argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    args.command_line = tail
    args.own_process = own_process
    try:
        if args.home:
            # Wins over BOTRBAC_HOME; children (an agent under `botrbac run`) get it too.
            state.set_home(args.home)
            os.environ["BOTRBAC_HOME"] = str(state.home_path())
        state.require_intact(*_NEEDS_INTACT.get(args.cmd, ()))
        return int(args.fn(args) or 0)
    except BrokenPipeError:
        # `botrbac roles | head`: the reader left. Not an error worth a traceback.
        with contextlib.suppress(OSError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        # A hook's answer that could not be written must not read as "allow" (exit 2 blocks).
        return 2 if args.cmd == "check" else 1
    except KeyboardInterrupt:
        print(file=sys.stderr)  # the shell's prompt starts on a line of its own
        return 2 if args.cmd == "check" else 130
    except (NotLoggedIn, NotTheWebsite) as exc:
        print(str(exc), file=sys.stderr)
        return _failed(args)
    except ApiError as exc:
        print(f"The server refused that: {exc}", file=sys.stderr)
        return _failed(args)
    except httpx.HTTPError as exc:
        print(f"Could not reach the Bot RBAC website: {type(exc).__name__}", file=sys.stderr)
        return _failed(args)
    except state.Damaged as exc:
        if args.cmd == "check":
            print(f"Blocked by Bot RBAC: {exc}", file=sys.stderr)
        else:
            print(str(exc), file=sys.stderr)
        return _failed(args)
    except sqlite3.DatabaseError as exc:
        print(
            f"botrbac's record of calls ({state.home_path() / 'audit.db'}) could not be read: "
            f"{exc}. Move that file aside and run the command again; a new one is started.",
            file=sys.stderr,
        )
        return _failed(args)
    except Exception as exc:
        if args.cmd == "check":
            # The hook: an agent reads any exit code but 2 as "go ahead" (a folder botrbac
            # cannot use, a damaged file). Whatever went wrong, the call is not allowed.
            print(f"Blocked by Bot RBAC: the check could not run ({type(exc).__name__}: {exc}).",
                  file=sys.stderr)  # fmt: skip
            return 2
        if not isinstance(exc, OSError):
            raise
        # A folder that cannot be written, a full disk: the name and the reason are enough.
        where = f"{exc.filename}: " if exc.filename else ""
        print(f"botrbac: {where}{exc.strerror or exc}", file=sys.stderr)
        return 1


# The files each command cannot do without, checked before it runs, so a damaged one
# is named with what to do rather than ending in a traceback. `check` and `gateway`
# block every call instead (policy.Enforcer); `logout` removes the login whatever it
# holds; `login` and `sync` write a new credentials.json and policy.json.
_ALL = ("credentials.json", "policy.json", "state.json")
_CONFIG = "config.json"
_NEEDS_INTACT: dict[str, tuple[str, ...]] = {
    "status": (*_ALL, _CONFIG),
    "roles": _ALL,
    "doctor": (*_ALL, _CONFIG),
    "servers": (_CONFIG,),
    "wrap": (_CONFIG,),
    "verify": ("credentials.json", "state.json"),
    "run": _ALL,
    "sync": ("credentials.json", "state.json"),
    "login": ("state.json",),
    "hooks": ("state.json",),
    "trailer": ("credentials.json",),
    "handoff": ("credentials.json", "policy.json"),
}


def _failed(args: argparse.Namespace) -> int:
    """Exit code for a command that failed: 2 for the hook, where 1 would read as allow."""
    return 2 if args.cmd == "check" else 1


if __name__ == "__main__":
    sys.exit(main())
