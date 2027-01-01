"""Asking the person when the computer's role blocks a call: "just this time" or "add to role".

The hook (check.py) blocks the call as before and leaves a request here. It tells the agent
the request's id, and the agent hands that id to the gateway's `ask_permission` tool
(gateway.py), which asks the person in the terminal and tells the website. The agent never
describes the call itself: the question is built from what the hook saw.

The answer is the website's. "Just this time" comes back as a grant: a signed note that one
exact call (a digest of the tool, its whole input and the folder) may run once on this
computer, for a few minutes. The hook checks the signature against the key pinned at login,
as it does the role's, and uses each grant once. "Add to role" is a change to the role on
the website, and arrives here like any other.

No request is made for a call that no answer should let through: a protected file, a shell
command botrbac cannot read, a computer on No tools, a `--role` the run was narrowed to.

Kept in `approvals.json` in botrbac's folder (mode 0600, protected like the rest): the
blocked call's text, so the question can show it, until it is answered or a day has passed.
"""

import hashlib
import json
import secrets
import time
from pathlib import Path
from typing import Any

from . import policy, state
from .patterns import (
    allows,
    command_allowed,
    has_command_rules,
)
from .shellcmd import CommandError, command_text, programs

FILE = "approvals.json"
_LOCK = ".approvals.lock"
REQUEST_TTL = 24 * 3600.0
KEEP = 50
TOOL = "ask_permission"
# As the gateway offers it, and as the hook looks for it in the gateway's list.
EXPOSED = f"botrbac__{TOOL}"
# The most of a call that is kept to be shown. The question says how much it leaves out.
MAX_TEXT = 4000
# The website's own roles that never ask: No tools pauses a computer.
PAUSED_ROLE = "none"
ONCE = "ok: approved once"


def digest(tool_id: str, tool_input: Any, folder: str) -> str:
    """One exact call. Everything in its input counts, but not `description`: the model's
    own summary of the call, which it words anew each time and which runs nothing."""
    if isinstance(tool_input, dict):
        tool_input = {k: v for k, v in tool_input.items() if k != "description"}
    text = json.dumps([tool_id, tool_input, folder], sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _load(now: float) -> dict[str, dict[str, Any]]:
    data = state.read_json(FILE, {})
    out: dict[str, dict[str, Any]] = {"requests": {}, "grants": {}, "used": {}}
    if not isinstance(data, dict):
        return out
    for part, kept in out.items():
        found = data.get(part)
        for key, value in found.items() if isinstance(found, dict) else ():
            until = value.get("until") if isinstance(value, dict) else None
            if isinstance(until, int | float) and until > now:
                kept[str(key)] = value
    return out


def _save(data: dict[str, dict[str, Any]]) -> None:
    newest = sorted(data["requests"].items(), key=lambda kv: float(kv[1]["until"]))
    data["requests"] = dict(newest[-KEEP:])
    state.write_json(FILE, data)


def _wanted_programs(payload: Any, folder: Path) -> list[str] | None:
    """Every program the command runs, or None when botrbac cannot read it."""
    command = command_text(payload)
    if command is None:
        return None
    try:
        return list(dict.fromkeys(programs(command, folder)))
    except CommandError:
        return None


def note(
    enforcer: policy.Enforcer,
    decision: policy.Decision,
    tool_id: str,
    payload: Any,
    folder: Path,
    *,
    shell: bool,
    text: str,
    agent: str,
) -> dict[str, Any] | None:
    """The request for a call the computer's role blocked, new or the one already made for
    this very call. None when no answer should let it through."""
    if decision.allowed or decision.blocker != "terminal":
        return None
    given = payload.get("tool_input") if isinstance(payload, dict) else None
    if not isinstance(given, dict):
        return None
    role = ((policy.load_cached() or {}).get("policy") or {}).get("role") or {}
    if role.get("id") == PAUSED_ROLE:
        return None
    runs: list[str] = []
    if shell:
        found = _wanted_programs(payload, folder)
        if found is None:
            return None
        runs = found
    # A `--role` this run was narrowed to blocks it too: only a new run changes that.
    layers, _name, _why = enforcer.layers()
    for _by, patterns in layers[1:]:
        if not allows(patterns, tool_id):
            return None
        if has_command_rules(patterns) and not all(command_allowed(patterns, p) for p in runs):
            return None
    call = digest(tool_id, given, str(folder))
    now = time.time()
    with state.file_lock(_LOCK):
        data = _load(now)
        for known in data["requests"].values():
            if known.get("digest") == call:
                return known
        request_id = "p_" + secrets.token_hex(12)
        request: dict[str, Any] = {
            "id": request_id,
            "until": now + REQUEST_TTL,
            "digest": call,
            "tool": tool_id,
            "agent": agent,
            "shell": shell,
            "programs": runs,
            "text": text[:MAX_TEXT],
            "size": len(text),
            "folder": str(folder),
        }
        data["requests"][request_id] = request
        _save(data)
    return request


def get(request_id: str) -> dict[str, Any] | None:
    return _load(time.time())["requests"].get(request_id)


def refuse(request_id: str) -> None:
    """The person said no: the same call is not asked about again while this is kept. Its
    text has no more use."""
    with state.file_lock(_LOCK):
        data = _load(time.time())
        if request_id in data["requests"]:
            data["requests"][request_id].update(refused=True, text="")
            _save(data)


def forget(request_id: str) -> None:
    with state.file_lock(_LOCK):
        data = _load(time.time())
        if data["requests"].pop(request_id, None) is not None:
            _save(data)


def _grant_problem(grant: Any, call: str, now: float) -> str:
    if not isinstance(grant, dict) or grant.get("kind") != "once":
        return "it is not a grant"
    creds = state.read_json("credentials.json")
    if not isinstance(creds, dict) or not policy.genuine(grant, creds):
        return "it was not signed by the website"
    if grant.get("terminal") != creds.get("terminal_id"):
        return "it is for another computer"
    if grant.get("digest") != call:
        return "it is for another call"
    try:
        until = float(grant.get("expires_at") or 0)
    except (TypeError, ValueError):
        return "it has no end"
    return "" if now < until else "it has expired"


def accept(request: dict[str, Any], grant: Any) -> str:
    """Keep the website's grant for `request` until the call is made. "" when kept, else
    why not. A grant that was used once is never kept again."""
    now = time.time()
    why = _grant_problem(grant, str(request.get("digest")), now)
    if why:
        return why
    with state.file_lock(_LOCK):
        data = _load(now)
        if request["id"] in data["used"]:
            return "it was already used"
        until = float(grant["expires_at"])
        data["grants"][request["id"]] = {"until": until, "grant": grant}
        _save(data)
    return ""


def use(call: str) -> bool:
    """Whether this very call was approved once. Uses the approval up."""
    now = time.time()
    if not (state.home() / FILE).exists():
        return False
    with state.file_lock(_LOCK):
        data = _load(now)
        for key, kept in data["grants"].items():
            if _grant_problem(kept.get("grant"), call, now):
                continue
            del data["grants"][key]
            data["requests"].pop(key, None)
            data["used"][key] = {"until": kept["until"]}
            _save(data)  # before the call runs: one that cannot be marked used is not made
            return True
    return False


# ---- what the person is shown ----------------------------------------------------------


def _visible(text: str) -> str:
    """Text an agent chose, safe to print in a question: control characters and the ones
    that reorder or hide text are written out, so what is read is what would run."""
    return "".join(
        ch if ch.isprintable() or ch == "\n" else ch.encode("unicode_escape").decode()
        for ch in text
    )


def shown(request: dict[str, Any], limit: int = 1500) -> str:
    """The blocked call for the question, start and end, saying what is left out."""
    text, size = str(request.get("text") or ""), int(request.get("size") or 0)
    if size <= limit:
        body = _visible(text)
    else:
        body = f"{_visible(text[:limit])}\n[… {size - limit} more characters not shown here]"
    return "\n".join("  " + line for line in body.split("\n"))
