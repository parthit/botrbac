"""`botrbac check`: the hook adapter for an agent's own tools (shell, file edits, ...).

An agent's pre-tool hook runs `botrbac check --agent NAME` with the tool call as JSON on
stdin. The tool is checked as `<agent>/<tool>` (for example `claude-code/Bash`) against
the same role and session as the gateway. Exit 0 allows the call; exit 2 blocks it and
prints the reason on stderr, which is how Claude Code's PreToolUse hooks block a call.
`--format json` prints {"decision": ..., "reason": ...} for agents that read JSON.

MCP tools that come through `botrbac gateway` (`mcp__botrbac__*`) are allowed here: the
gateway checks and logs them. The hook only leaves the agent's ids for the gateway's
row (handoff.py), so the call is logged once, with them. The prefix is not taken on
trust (see `impostor`). Other MCP tools are checked as `<server>/<tool>`, or blocked
outright with `--block-unguarded`, so an agent cannot go around the gateway.

A shell tool (Claude Code's Bash, Codex's shell, Gemini's run_shell_command; see
shellcmd.SHELL_TOOLS) is checked twice when the role has `cmd/` patterns: the tool
itself, then every program in its command as `cmd/<program>`. The row's reason names
programs only. The command itself (or another tool's input) is recorded only when the
person turned on "Record commands", and then only sealed to the website's key. A tool's
own `description` field (Bash's one-line summary, written by the model) is never kept:
what the model says about its own command is not evidence of why it ran.

The same command handles more hook events, by the payload's `hook_event_name`:
UserPromptSubmit writes a `prompt` row (the prompt sealed, with Record commands on),
PostToolUse and PostToolUseFailure a `result` row (outcome, exit code, sizes; never the
result). Those always exit 0 and print nothing. Any other event is a PreToolUse check.
Rows also carry the agent's own ids, the cwd and its git checkout (provenance.py).

A result also counts how many times in a row the same call has now failed (repeats.py);
with "Stop repeats" on, a call that has already failed that often is blocked here.

A call the computer's role blocks leaves a request the person can answer (approvals.py). One
they approved "just this time" is allowed here, once.

A check that takes too long is a block, too (deadline.py): most agents let a call through
when its hook runs out of the time they give it.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

from . import (
    agents,
    approvals,
    deadline,
    envfile,
    genuine,
    handoff,
    policy,
    provenance,
    repeats,
    state,
)
from .coverage import GATEWAY_NAME, UnreadableConfig
from .handoffs import offer
from .patterns import RESERVED_SERVERS, normalize_server, safe_tool
from .protect import refusal
from .queue import AuditQueue
from .sealing import describe
from .shellcmd import CommandError, command_text, is_shell_tool, programs, runs_command

GATEWAY_PREFIX = "mcp__botrbac__"
# The audit row's reason for a call that goes around the gateway (the website shows it).
UNGUARDED = "MCP servers must go through botrbac gateway (run: botrbac wrap)"
# Hook events that only record. Every other event (PreToolUse, or none) is a check.
PROMPT_EVENTS = frozenset({"UserPromptSubmit"})
# Event -> whether the call failed.
RESULT_EVENTS = {"PostToolUse": False, "PostToolUseFailure": True}
_NAME_KEYS = ("tool_name", "toolName", "tool", "name")


def tool_name(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in _NAME_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict) and isinstance(value.get("name"), str):
                return value["name"]
    return ""


def _server_part(name: str) -> str:
    """A server or agent name as the first half of a tool id. `cmd` is reserved for
    `cmd/<program>` patterns, so an MCP server (or agent) called `cmd` is checked as
    `cmd-upstream/…`, the name the gateway gives it too (coverage._free_name): its tools
    can never match a `cmd/` pattern. `site` (`site/<host>`) is reserved the same way, and
    `botrbac`, however it is written: `botrbac/vault_*` is about the gateway's own tools."""
    server = normalize_server(name)
    return f"{server}-upstream" if server in (GATEWAY_NAME, *RESERVED_SERVERS) else server


def _as_agents_name_it(server: str) -> set[str]:
    """A server's name as it can appear inside `mcp__<server>__<tool>`. An agent written in
    JavaScript puts two `_` for a character such as an emoji, others put one."""
    units = "".join("__" if ord(c) > 0xFFFF else c for c in server)
    return {re.sub(r"[^A-Za-z0-9_-]", "_", text) for text in (server, units)}


def impostor(
    name: str, cwd: str | None = None, roots: tuple[str, ...] = (), runs: Any = None
) -> str:
    """Why a tool named `mcp__botrbac__…` is not the gateway's, or "" when it is.

    The name alone proves nothing: a server called `botrbac__x`, or one called `botrbac`
    that runs something else, gets the same prefix. So the name must also fit what is
    on this computer: no configured server other than the gateway may own the prefix,
    every one called botrbac must be the real gateway (genuine.py), and the rest must be a
    tool the gateway itself offered. Anything else is checked like any server that goes
    around the gateway."""
    try:
        folders = genuine.working_folders(cwd, roots)
        servers = genuine.definitions(folders)
    except UnreadableConfig as exc:
        return f"{exc}, so botrbac cannot tell whose tool this is. Ask the person to correct it"
    except OSError:
        # No working folder to look in: nothing here can show the call is the gateway's.
        return "botrbac could not read this folder's MCP servers"
    for server in servers:
        if server.name.strip() == GATEWAY_NAME:
            why = genuine.problem(server, folders)
            if why:
                return (
                    "a server called botrbac here does not run the botrbac gateway: the one in "
                    f"{server.config.path} {why}. Ask the person to {genuine.fix(server)}"
                )
        elif any(name.startswith(f"mcp__{n}__") for n in _as_agents_name_it(server.name)):
            return f"it belongs to the server {server.name[:80]}, not to the botrbac gateway"
    if runs is not None and (why := genuine.why_not_running(runs, servers, folders)):
        return f"the server called botrbac that this call goes to {why}"
    offered = state.routes()
    if offered is not None and name[len(GATEWAY_PREFIX) :] not in offered:
        return "the botrbac gateway does not offer a tool with this name"
    return ""


def classify(
    agent: str, name: str, cwd: str | None = None, roots: tuple[str, ...] = (), runs: Any = None
) -> tuple[str, bool]:
    """(tool id, is an MCP tool that bypasses the gateway)."""
    if name.startswith(GATEWAY_PREFIX):
        if not impostor(name, cwd, roots, runs):
            return "", False
        rest = name[len(GATEWAY_PREFIX) :]
        return f"{GATEWAY_NAME}-upstream/{safe_tool(rest or 'tool')}", True
    if name.startswith("mcp__"):
        _, server, rest = (name.split("__", 2) + ["", ""])[:3]
        return f"{_server_part(server)}/{safe_tool(rest or 'tool')}", True
    return f"{_server_part(agent)}/{safe_tool(name)}", False


def _place(payload: Any) -> tuple[str | None, tuple[str, ...], Any]:
    """(the folder a call is made in, the project folders, what the server called botrbac
    runs), as far as the payload gives them."""
    if not isinstance(payload, dict):
        return None, (), None
    cwd, roots = payload.get("cwd"), payload.get("workspace_roots")  # the second: Cursor
    listed = roots if isinstance(roots, list) else []
    known = tuple(r for r in listed if isinstance(r, str))
    return cwd if isinstance(cwd, str) else None, known, payload.get(agents.GATEWAY_RUNS)


def check(agent: str, raw: str, tool: str | None, block_unguarded: bool) -> tuple[bool, str]:
    payload: Any = None
    if tool is None:
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            return False, "botrbac could not read the tool call"
    return _check(agent, payload, tool, block_unguarded)


def _check(agent: str, payload: Any, tool: str | None, block_unguarded: bool) -> tuple[bool, str]:
    """PreToolUse: allow or block one call. `payload` is None with `--tool`."""
    if tool is None:
        payload = agents.normalize(agent, payload)  # Cursor's and Gemini's shapes
        tool = tool_name(payload)
    if not tool:
        return False, "botrbac could not tell which tool this is"
    place = _place(payload)
    cwd = place[0]
    tool_id, bypass = classify(agent, tool, *place)
    if not tool_id:
        # The gateway decides and writes the row; it gets only the tool's name and
        # arguments, so leave it the agent's ids (provenance only, never a decision).
        tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
        handoff.leave(tool[len(GATEWAY_PREFIX) :], tool_input, payload)
        return True, "checked by the gateway"
    row: dict[str, Any] = {
        "tool": tool_id,
        "agent": normalize_server(agent),
        "via": "hook",
        **policy.session_fields(),
    }
    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    row.update(provenance.hook_fields(payload))
    row.update(provenance.git_context(row.get("cwd")))
    row["command"] = _what_ran(agent, tool, payload, tool_input)
    given = tool_input if tool_input is not None else payload
    runs = runs_command(tool, given)
    folders = [cwd if cwd is not None else str(Path.cwd())]
    if runs:
        # A relative path in a command is one in the folder the command runs in, which
        # may not be the agent's.
        folders.append(str(_folder(tool_input, cwd)))
    more = envfile.protected_files(agent)
    guarded = next(
        (why for f in dict.fromkeys(folders) if (why := refusal(tool, given, f, more))), None
    ) or envfile.refusal(agent, tool, given, folders[-1])
    if guarded:
        _record(decision="deny", reason="protected file", role="", **row)
        return False, f"Blocked by Bot RBAC: {tool_id}: {guarded}."
    if bypass and block_unguarded:
        reason = UNGUARDED
        if tool.startswith(GATEWAY_PREFIX):
            reason = impostor(tool, *place) or reason
        _record(decision="deny", reason=reason, role="", **row)
        if reason == UNGUARDED:
            # `botrbac wrap` changes the agent's MCP settings, which an agent may not do.
            return False, (
                f"Blocked by Bot RBAC: {tool_id} does not go through the botrbac gateway, "
                "so no role covers it. An agent cannot fix this: ask the person to run "
                "botrbac wrap for this agent (botrbac doctor prints the exact command)."
            )
        return False, f"Blocked by Bot RBAC: {tool_id}: {reason}"
    enforcer = policy.Enforcer()
    decision = enforcer.decide(tool_id)
    # A role that lists programs limits every tool of the agent's own that runs a command
    # line. An MCP tool (`bypass`) is allowed or not by its own name.
    by_command = decision.allowed and runs and not bypass and enforcer.limits_commands()
    if by_command:
        decision = _decide_command(enforcer, payload, decision.role, _folder(tool_input, cwd))
    request = None
    if not decision.allowed and not tool.startswith(GATEWAY_PREFIX):
        # The call as it would run: another input, or another folder, is another call.
        where = Path(folders[-1])
        shell = runs and not bypass
        request = _request(enforcer, decision, tool_id, payload, where, shell, row)
        if request is not None and approvals.use(request["digest"]):
            decision = policy.Decision(True, approvals.ONCE, decision.role)
    if decision.allowed:
        stuck = _stuck(tool_id, row)
        if stuck:
            _record(decision="deny", reason=stuck, role=decision.role, **row)
            return False, (
                f"Blocked by Bot RBAC: {stuck}, so it is not run again unchanged. Read the "
                "error it gave, then change the call or do something else first. If it "
                "cannot work, tell the person."
            )
    _record(
        decision="allow" if decision.allowed else "deny",
        reason=decision.reason,
        role=decision.role,
        **row,
    )
    if decision.allowed:
        return True, "ok"
    if approvals.EXPOSED not in (state.routes() or ()):
        request = None  # no gateway here to ask through
    text = policy.blocked_text(tool_id, decision, _wanted(decision), request)
    if tool.startswith(GATEWAY_PREFIX) and (why := impostor(tool, *place)):
        text += f" It was not left to the gateway: {why}."
    return False, text


def _request(
    enforcer: policy.Enforcer,
    decision: policy.Decision,
    tool_id: str,
    payload: Any,
    folder: Path,
    shell: bool,
    row: dict[str, Any],
) -> dict[str, Any] | None:
    """What the person can be asked about this block (approvals.note). Never raises: the
    call stays blocked, and the agent is told to ask for the role to be changed."""
    given = payload.get("tool_input") if isinstance(payload, dict) else None
    text = row.get("command") or ""
    if shell and isinstance(given, dict):
        # The rest of a shell call's input changes how it runs (no sandbox, in the
        # background), so the person sees it too.
        rest = {k: v for k, v in given.items() if k not in ("command", "cmd", "description")}
        text += f"\nwith {describe(rest)}" if rest else ""
    try:
        return approvals.note(
            enforcer, decision, tool_id, payload, folder, shell=shell, text=text, agent=row["agent"]
        )
    except Exception as exc:  # noqa: BLE001 - said below, and the call stays blocked
        print(f"botrbac: could not keep this request: {type(exc).__name__}", file=sys.stderr)
        return None


def _stuck(tool_id: str, row: dict[str, Any]) -> str:
    """Why this call is a repeat that "Stop repeats" refuses, or "". Never raises: a
    count that cannot be read stops nothing."""
    try:
        limit = policy.repeat_limit()
        if not limit:
            return ""
        failed = repeats.failures(repeats.key(row), repeats.digest(tool_id, row.get("command")))
    except Exception:  # noqa: BLE001 - a count that cannot be read stops nothing
        return ""
    return f"this same call has failed {failed} times in a row" if failed >= limit else ""


def _wanted(decision: policy.Decision) -> str | None:
    """The `cmd/` patterns a role would need for a refused command, as the reason lists
    them ("running cmd/curl, cmd/wget is not in role …"). None for a tool."""
    reason = decision.reason
    if not reason.startswith("running "):
        return None
    return reason[len("running ") :].split(" is not in role ", 1)[0]


def _what_ran(agent: str, tool: str, payload: Any, tool_input: Any) -> str | None:
    """What the call asked for: a shell tool's command line, or another tool's input.
    None when the hook was given no call (`--tool`)."""
    if payload is None:
        return None
    if is_shell_tool(normalize_server(agent), tool):
        command = command_text(payload)
        if command is not None:
            return command
    return describe(tool_input if tool_input is not None else payload)


def observe(agent: str, payload: Any, event: str) -> None:
    """UserPromptSubmit, PostToolUse and PostToolUseFailure: write a `prompt` or
    `result` row. These hooks never block anything and print nothing."""
    name = normalize_server(agent)
    extra = policy.session_fields()
    if event in PROMPT_EVENTS:
        row, text = provenance.prompt_row(name, payload)
        _record(command=text, **row, **extra)
        return
    tool = tool_name(payload)
    tool_id, _bypass = classify(agent, tool, *_place(payload)) if tool else ("", False)
    if not tool_id:
        return  # the gateway records its own tools' results
    row = provenance.result_row(name, tool_id, payload, RESULT_EVENTS[event])
    try:
        count = repeats.finished(
            repeats.key(row), _call_digest(agent, payload), row.get("outcome") == "error"
        )
    except Exception:  # noqa: BLE001 - the result row matters more than the count
        count = 0
    if count >= repeats.SHOWN_FROM:
        row["repeat"] = count
    _record(**row, **extra)


def _call_digest(agent: str, payload: Any) -> str:
    """The digest the check before this call took, worked out again from its result: the
    same tool id and the same text of its input."""
    normal = agents.normalize(agent, payload)
    tool = tool_name(normal)
    tool_id, _bypass = classify(agent, tool, *_place(normal))
    tool_input = normal.get("tool_input") if isinstance(normal, dict) else None
    return repeats.digest(tool_id, _what_ran(agent, tool, normal, tool_input))


def _folder(tool_input: Any, cwd: Any) -> Path:
    """The folder a shell call runs in: the call's own (`workdir`, Codex and Gemini CLI),
    else the agent's, else this process's."""
    base = Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()
    for key in ("workdir", "cwd", "directory", "dir_path"):
        given = tool_input.get(key) if isinstance(tool_input, dict) else None
        if isinstance(given, str) and given:
            return base / given
    return base


def _decide_command(
    enforcer: policy.Enforcer, payload: Any, role: str, folder: Path
) -> policy.Decision:
    """The shell tool is allowed; now every program in its command must be. Anything
    that cannot be read is blocked. The reason names programs, never the command."""
    command = command_text(payload)
    unreadable: dict[str, Any] = {"blocker": "unreadable", "programs": enforcer.shell_programs()}
    if command is None:
        return policy.Decision(
            False, "botrbac could not find the shell command", role, **unreadable
        )
    try:
        found = programs(command, folder)
    except CommandError as exc:
        return policy.Decision(False, str(exc), role, **unreadable)
    decision = enforcer.decide_programs(found)
    if decision.allowed:
        decision.reason = "ok: runs " + ", ".join(found[:10])
    return decision


def _record(**row: Any) -> None:
    """Write the audit row. A failure here (a full or read-only disk) is reported, but
    does not change the decision already made."""
    try:
        AuditQueue().add(**row)
    except Exception as exc:  # noqa: BLE001 - said below, and the call goes on
        print(f"botrbac: could not record this call: {exc}", file=sys.stderr)


_UNREADABLE = object()
_TOO_SLOW = (
    f"Blocked by Bot RBAC: the check did not finish in {deadline.SECONDS:.0f} seconds, so the "
    "call was not allowed. Try again; if the call is very long, split it up or write the file "
    "with the file tool. If it keeps happening, the disk is slow or full: tell the person, who "
    "can run botrbac doctor."
)


def _observe_quietly(agent: str, payload: Any, event: str) -> int:
    """Exit 0 whatever happens: these hooks must never block the agent, and on stdout
    UserPromptSubmit would add text to the conversation."""
    try:
        observe(agent, payload, event)
    except Exception as exc:  # noqa: BLE001 - said below, and the call goes on
        print(f"botrbac: could not record this {event}: {type(exc).__name__}", file=sys.stderr)
    return 0


def _answer(agent: str, fmt: str, allowed: bool, reason: str) -> tuple[str, str, int]:
    """(what goes on stdout, on stderr, the exit code), as this agent reads an answer."""
    if fmt == "json":
        decision = {"decision": "allow" if allowed else "deny", "reason": reason}
        return json.dumps(decision) + "\n", "", 0
    answer = agents.response(agent, allowed, reason)  # Cursor reads JSON, not the exit code
    if answer is not None:
        return answer + "\n", "", 0
    return ("", "", 0) if allowed else ("", reason + "\n", 2)


def too_slow(agent: str, fmt: str) -> tuple[str, str, int]:
    """The answer when the check does not end by itself."""
    return _answer(agent, fmt, False, _TOO_SLOW)


def run(agent: str, tool: str | None, block_unguarded: bool, fmt: str) -> int:
    """Any unexpected error blocks the call, and so does running out of time. Claude Code
    only blocks on exit code 2: an uncaught exception (exit 1) would let the tool run."""
    event = ""
    try:
        with deadline.limit(lambda: too_slow(agent, fmt)):
            # All of it: a large Write or Edit carries the whole file in tool_input.
            raw = "" if tool is not None else sys.stdin.read()
            payload: Any = None
            if tool is None:
                try:
                    payload = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    payload = _UNREADABLE
                event = provenance.event_name(payload)
                if event == offer.EVENT:
                    return offer.quietly(payload)
                if event in PROMPT_EVENTS or event in RESULT_EVENTS:
                    return _observe_quietly(agent, payload, event)
            if payload is _UNREADABLE:
                allowed, reason = False, "botrbac could not read the tool call"
            else:
                allowed, reason = _check(agent, payload, tool, block_unguarded)
    except deadline.OutOfTime:
        if event in PROMPT_EVENTS or event in RESULT_EVENTS or event == offer.EVENT:
            return 0
        allowed, reason = False, _TOO_SLOW
    except state.Damaged as exc:  # one of botrbac's files: name it and the fix
        allowed, reason = False, f"Blocked by Bot RBAC: {exc}"
    except Exception as exc:  # noqa: BLE001 - fail closed
        allowed, reason = False, f"Blocked by Bot RBAC: the check failed ({type(exc).__name__})"
    out, err, code = _answer(agent, fmt, allowed, reason)
    if out:
        print(out, end="")
    if err:
        print(err, end="", file=sys.stderr)
    return code
