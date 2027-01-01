"""Roles for terminals: a name and a list of tool patterns (botrbac_cli.patterns).

Each person has their own roles (`owner` is `person:<email>`, which leaves room for a
workspace owner later). Three built-in roles are always there and cannot be changed.
"""

import json
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from botrbac_cli.patterns import EVENT_SERVER, PatternError, is_event_id, is_tool_id, validate_all

from ..jsontext import json_object

ROLES_KEY = "term:roles:{email}"
TOOLS_KEY = "term:tools:{email}"
MAX_ROLES = 50
MAX_NAME = 60
MAX_SEEN_TOOLS = 500
DEFAULT_OFFLINE_DAYS = 7
MAX_OFFLINE_DAYS = 30


class RoleError(ValueError):
    """A role that cannot be saved; the message is shown to the person, next to `field`
    (name, patterns or offline_days) when it is about one."""

    def __init__(self, message: str, field: str = ""):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class Role:
    id: str
    name: str
    patterns: list[str]
    offline_days: int = DEFAULT_OFFLINE_DAYS
    builtin: bool = False
    owner: str = ""
    updated_at: float = 0.0
    description: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "patterns": list(self.patterns),
            "offline_days": self.offline_days,
            "builtin": self.builtin,
        }


READ_ONLY = "read-only"
FULL = "full"
NO_TOOLS = "none"
BUILTIN: dict[str, Role] = {
    READ_ONLY: Role(
        READ_ONLY,
        "Look only",
        [
            "*/read*",
            "*/get*",
            "*/list*",
            "*/search*",
            "claude-code/Read",
            "claude-code/Grep",
            "claude-code/Glob",
            "claude-code/LS",
            # Cursor's file read arrives as `Read` and Gemini CLI's file listing as `glob`:
            # patterns match case as written, so `*/read*` alone leaves both out.
            "cursor/Read",
            "gemini/glob",
            # Loads the definitions of MCP tools Claude Code holds back until needed; it
            # runs nothing, and without it no MCP tool can be used.
            "claude-code/ToolSearch",
        ],
        builtin=True,
        description=(
            "Can look, can't change files or run commands. Allows tools whose names start with "
            "read, get, list or search, and Claude Code's "
            "Read, Grep, Glob, LS and ToolSearch (which only loads MCP tool definitions), "
            "Cursor's Read and Gemini CLI's glob. "
            "It goes by the name only: check what each server's "
            "tools really do."
        ),
    ),
    FULL: Role(
        FULL,
        "No limits",
        ["*"],
        builtin=True,
        description="Every tool on every server, and all of an agent's own tools.",
    ),
    NO_TOOLS: Role(
        NO_TOOLS,
        "No tools",
        [],
        builtin=True,
        description="Blocks every tool. Use it to pause a terminal.",
    ),
}
# ---- templates on the role page: a name, a line about it, its patterns -------------------

_LOOK = [
    "claude-code/Read", "claude-code/Grep", "claude-code/Glob", "claude-code/LS",
    "claude-code/ToolSearch", "claude-code/AskUserQuestion", "claude-code/ExitPlanMode",
    "cursor/Read", "gemini/glob",
]  # fmt: skip
_CODE = [
    *_LOOK,
    "claude-code/Edit", "claude-code/MultiEdit", "claude-code/Write", "claude-code/TodoWrite",
    "claude-code/Task", "claude-code/Agent", "claude-code/Bash", "claude-code/BashOutput",
    "claude-code/KillShell",
]  # fmt: skip
_LOOKING = [
    "cmd/git", "cmd/gh", "cmd/ls", "cmd/cat", "cmd/grep", "cmd/cd", "cmd/pwd", "cmd/echo",
    "cmd/head", "cmd/tail", "cmd/wc", "cmd/true", "cmd/test",
]  # fmt: skip
_BUILDING = ["cmd/npm", "cmd/node", "cmd/python3", "cmd/uv"]
_READS = ["*/read*", "*/get*", "*/list*", "*/search*"]
# Croncierge 0.2.0's tools that change nothing, by name: a tool added later is not in.
_CRONCIERGE_READS = [
    "claude-code/ToolSearch",
    *(
        f"croncierge/{name}"
        for name in (
            "get_agent_monitor", "get_clock", "get_decision_monitor", "list_agent_monitors",
            "list_clocks", "list_decision_monitors", "list_events", "list_tasks", "read_board",
            "read_channel", "read_thread", "show_activity", "show_board", "show_tasks",
        )
    ),
]  # fmt: skip
TEMPLATES: tuple[tuple[str, str, list[str]], ...] = (
    ("Reviewer", "Reads code. No edits, no shell.", [*_LOOK, *_READS]),
    ("Coding", "Reads, edits and runs any command.", [*_CODE, *_READS]),
    (
        "Coding, limited shell",
        "Runs only listed programs. Some of them, such as npm, can run any code.",
        [*_CODE, *_LOOKING, *_BUILDING, *_READS],
    ),
    (
        "Coding, strict shell",
        "Runs git, gh and programs that only look. No tests or builds.",
        [*_CODE, *_LOOKING, *_READS],
    ),
    ("Croncierge viewer", "Reads tasks and messages. Changes nothing.", _CRONCIERGE_READS),
    (
        "Croncierge worker",
        "Also takes and finishes tasks, and gets its own events.",
        [
            *_CRONCIERGE_READS,
            "croncierge/claim_task",
            "croncierge/update_task",
            "croncierge/finish_task",
            "event/croncierge/messages",
            "event/croncierge/tasks",
        ],
    ),
)

# What the built-in roles were called before 2026-12-22, for Activity rows that say so.
FORMER_NAMES = {"Read-only": READ_ONLY, "Full access": FULL}
# What a new terminal gets. A terminal whose role was deleted gets No tools instead.
DEFAULT_ROLE = READ_ONLY


@dataclass
class TerminalRoles:
    store: Any
    clock: Callable[[], float] = field(default=time.time)

    def _key(self, email: str) -> str:
        return ROLES_KEY.format(email=email)

    def all(self, email: str) -> list[Role]:
        custom: list[Role] = []
        for raw in self.store.hgetall(self._key(email)).values():
            role = _load(raw)
            if role is not None:
                custom.append(role)
        custom.sort(key=lambda r: r.name.lower())
        return [*BUILTIN.values(), *custom]

    def get(self, email: str, role_id: str | None) -> Role | None:
        if not role_id:
            return None
        if role_id in BUILTIN:
            return BUILTIN[role_id]
        raw = self.store.hget(self._key(email), role_id)
        return _load(raw) if raw else None

    def effective(self, email: str, role_id: str | None) -> Role:
        """The role a terminal runs with. No role set means the default (Look only). A
        role that is set but cannot be found (deleted, or a record that fails its
        signature check) means No tools: never a different set than the person chose."""
        if not role_id:
            return BUILTIN[DEFAULT_ROLE]
        return self.get(email, role_id) or BUILTIN[NO_TOOLS]

    def save(
        self,
        email: str,
        role_id: str | None,
        name: str,
        patterns: list[str],
        offline_days: int = DEFAULT_OFFLINE_DAYS,
    ) -> Role:
        name = " ".join(name.split())
        if not name or len(name) > MAX_NAME:
            raise RoleError(f"Give the role a name of 1 to {MAX_NAME} characters.", "name")
        if role_id in BUILTIN:
            raise RoleError("Built-in roles cannot be changed. Make a new role instead.")
        try:
            checked = validate_all(patterns)
        except PatternError as exc:
            raise RoleError(str(exc), "patterns") from None
        if not 1 <= offline_days <= MAX_OFFLINE_DAYS:
            raise RoleError(f"Offline grace must be 1 to {MAX_OFFLINE_DAYS} days.", "offline_days")
        existing = self.all(email)
        if any(r.name.lower() == name.lower() and r.id != role_id for r in existing):
            raise RoleError(f"You already have a role called {name!r}.", "name")
        if role_id:
            if self.get(email, role_id) is None:
                raise RoleError("That role no longer exists.")
        else:
            if len(existing) - len(BUILTIN) >= MAX_ROLES:
                raise RoleError(f"You can have at most {MAX_ROLES} roles.")
            role_id = "r_" + secrets.token_hex(6)
        role = Role(
            id=role_id,
            name=name,
            patterns=checked,
            offline_days=offline_days,
            owner=f"person:{email}",
            updated_at=self.clock(),
        )
        self.store.hset(self._key(email), role_id, json.dumps(asdict(role)))
        return role

    def delete(self, email: str, role_id: str) -> bool:
        if role_id in BUILTIN or self.get(email, role_id) is None:
            return False
        self.store.hdel(self._key(email), role_id)
        return True

    # ---- tools the person's terminals have seen (feeds the tool picker) ----------

    def note_tools(self, email: str, tools: list[str]) -> None:
        key = TOOLS_KEY.format(email=email)
        known = self.store.hgetall(key)
        now = str(int(self.clock()))
        for tool in tools:
            if not isinstance(tool, str) or not is_tool_id(tool):
                continue
            if tool not in known and len(known) >= MAX_SEEN_TOOLS:
                continue
            if tool not in known:
                self.store.hset(key, tool, now)
                known[tool] = now

    def seen_tools(self, email: str) -> dict[str, list[str]]:
        """server -> sorted tool names. A server's events are under `event/server`."""
        grouped: dict[str, list[str]] = {}
        for tool in self.store.hgetall(TOOLS_KEY.format(email=email)):
            server, _, name = tool.partition("/")
            if is_event_id(tool):
                server, name = tool.rsplit("/", 1)
            elif server == EVENT_SERVER:
                # Noted when an MCP server could still be called "event".
                continue
            grouped.setdefault(server, []).append(name)
        return {server: sorted(names) for server, names in sorted(grouped.items())}


def _load(raw: str) -> Role | None:
    try:
        data = json_object(raw)
        return Role(
            id=str(data["id"]),
            name=str(data["name"]),
            patterns=[str(p) for p in data.get("patterns") or []],
            offline_days=int(data.get("offline_days") or DEFAULT_OFFLINE_DAYS),
            owner=str(data.get("owner") or ""),
            updated_at=float(data.get("updated_at") or 0),
        )
    except (ValueError, KeyError, TypeError):
        return None
