"""Blocked calls a person is asked about: "just this time", "add to role" or no.

The computer's hook makes a request when the role blocks a call, and its gateway sends it
here when the agent asks (botrbac_cli.approvals). The person answers in the terminal or on
the request's page (approval_pages.py). What each answer may do:

- **Just this time**, from either place: a grant signed with the policy key, for one exact
  call (by its digest) on that one computer. It is signed when the computer collects it and
  is good for GRANT_MINUTES from then. The computer uses it once.
- **Add to role**, on the website only. In the terminal it is a wish (`wants_role`): a
  program on the computer could answer the question there itself, and a role change lasts
  and can reach other computers, so it takes a click by the signed-in person.
- **No**, from either place.

A built-in role is never changed: the computer moves to a new role copied from it. A custom
role is changed in place, for every computer that uses it.

Each request has one answer (`term:answered:`, written once), whoever is first.
"""

import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from botrbac_cli.patterns import (
    RESERVED_SERVERS,
    PatternError,
    allows,
    command_allowed,
    has_command_rules,
    is_tool_id,
    validate,
)
from botrbac_cli.runs import runs_anything
from botrbac_cli.sealing import MAX_SEALED
from botrbac_cli.shellcmd import SHELL_TOOLS, is_shell_tool

from ..store.change import change_field
from .device import Terminal, Terminals
from .roles import MAX_NAME, NO_TOOLS, Role, TerminalRoles

REQUESTS_KEY = "term:requests:{email}"
ANSWERED_KEY = "term:answered:{email}:{request_id}"
# How long a request can be answered, and an approval collected.
TTL = 24 * 3600
# How long it is listed afterwards.
KEEP = 7 * 24 * 3600
MAX_WAITING = 20
MAX_KEPT = 100
GRANT_MINUTES = 10
MAX_PROGRAMS = 50
ANSWERS = ("once", "role", "no")
_ID = re.compile(r"p_[0-9a-f]{24}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_AGENT = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


# What an answer sets in a request's record (`_answer`).
_SAID = ("answer", "answered_at", "answered_in")


class RequestError(ValueError):
    """`code` for the computer; the message for the person."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class CommandRequest:
    id: str
    terminal_id: str
    terminal: str  # the computer's name when it asked
    tool: str
    digest: str
    created_at: float
    agent: str = ""
    shell: bool = False
    programs: list[str] = field(default_factory=list)
    # The call's text, sealed (botrbac_cli.sealing); only with Record commands on.
    command: str = ""
    # "Add to role" was chosen in the terminal and waits for the click here.
    wants_role: bool = False
    # The answer, once there is one: once, role or no.
    answer: str = ""
    answered_at: float = 0.0
    answered_in: str = ""  # "terminal" or "site"
    # What "add to role" did: the role, whose it is, and the patterns it gained.
    role_id: str = ""
    role_name: str = ""
    role_owner: str = ""
    added: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Plan:
    """What "add to role" would do now, for this computer's role as it is now."""

    role: Role
    add: list[str]
    # Already allowed (someone changed the role meanwhile).
    allowed: bool = False
    # Why it cannot be added, in words, or "".
    refused: str = ""
    # The other computers a change to a custom role reaches.
    others: list[str] = field(default_factory=list)
    # Added programs that run anything they are given: (name, why).
    open_ended: list[tuple[str, str]] = field(default_factory=list)
    # Shells of other agents the role allows without a list, which it would now limit.
    narrows: list[str] = field(default_factory=list)

    @property
    def copies(self) -> bool:
        return self.role.builtin

    @property
    def paused(self) -> bool:
        return self.role.id == NO_TOOLS

    @property
    def mark(self) -> str:
        """What the person was shown, so a click never does something else."""
        return "|".join([self.role.id, *self.add])


def missing(role: Role, request: CommandRequest) -> Plan:
    """The patterns `role` needs before it allows the call. A shell is never added without
    the programs the command runs: a role with a shell and no `cmd/` pattern lets it run
    every program."""
    patterns = role.patterns
    tool_ok = allows(patterns, request.tool)
    limited = has_command_rules(patterns)
    lacking = [
        f"cmd/{p}"
        for p in request.programs
        if request.shell and not command_allowed(patterns, p) and (limited or not tool_ok)
    ]
    add = ([] if tool_ok else [request.tool]) + lacking
    if not add:
        return Plan(role, [], allowed=True)
    if request.shell and not limited and not lacking:
        return Plan(
            role, [], refused="It names no program, so adding it would allow every command."
        )
    try:
        add = [validate(p) for p in add]
    except PatternError:
        return Plan(role, [], refused="One of its programs has a name a role cannot hold.")
    if any("*" in p for p in add):
        return Plan(role, [], refused="One of its programs has a name a role cannot hold.")
    narrows = (
        [
            f"{agent}/{tool}"
            for agent, tools in SHELL_TOOLS.items()
            for tool in sorted(tools)
            if f"{agent}/{tool}" != request.tool and allows(patterns, f"{agent}/{tool}")
        ]
        if lacking and not limited
        else []
    )
    names = [p.removeprefix("cmd/") for p in lacking]
    return Plan(
        role,
        add,
        open_ended=[(n, why) for n in names if (why := runs_anything(n))],
        narrows=narrows,
    )


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable()


@dataclass
class CommandRequests:
    store: Any
    roles: TerminalRoles
    terminals: Terminals
    clock: Callable[[], float] = field(default=time.time)

    # ---- records ---------------------------------------------------------------

    def _load(self, email: str, raw: Any) -> CommandRequest | None:
        try:
            data = json.loads(raw)
            return CommandRequest(**data) if isinstance(data, dict) else None
        except (TypeError, ValueError):
            return None

    def _save(self, email: str, request: CommandRequest, *changed: str) -> None:
        """Keep a new request, or the fields of it named in `changed`. Only those are put
        into the record as it is now, so what another request saved at the same moment (an
        answer, "add to role" said in the terminal) stays."""

        def edit(old: str | None) -> str | None:
            kept = self._load(email, old) if old else None
            if kept is None:
                return json.dumps(asdict(request))
            if not changed:
                return None  # it is there already: sent twice at once
            return json.dumps(asdict(replace(kept, **{f: getattr(request, f) for f in changed})))

        change_field(self.store, REQUESTS_KEY.format(email=email), request.id, edit)

    def _settled(self, email: str, request: CommandRequest) -> CommandRequest:
        """With its answer, which is a record of its own: the first one stands."""
        if request.answer:
            return request
        raw = self.store.get(ANSWERED_KEY.format(email=email, request_id=request.id))
        try:
            answered = json.loads(raw) if raw else {}
        except ValueError:
            answered = {}
        if not isinstance(answered, dict) or not answered:
            return request
        return replace(request, **answered)

    def get(self, email: str, request_id: str) -> CommandRequest | None:
        if not _ID.fullmatch(request_id):
            return None
        raw = self.store.hget(REQUESTS_KEY.format(email=email), request_id)
        found = self._load(email, raw) if raw else None
        return self._settled(email, found) if found else None

    def all(self, email: str) -> list[CommandRequest]:
        """Newest first."""
        rows = self.store.hgetall(REQUESTS_KEY.format(email=email)).values()
        found = [r for raw in rows if (r := self._load(email, raw)) is not None]
        found.sort(key=lambda r: r.created_at, reverse=True)
        return [r if r.answer or self.expired(r) else self._settled(email, r) for r in found]

    def expired(self, request: CommandRequest) -> bool:
        return self.clock() - request.created_at >= TTL

    def waiting(self, email: str) -> list[CommandRequest]:
        """Those a person can still answer, for computers still connected."""
        open_ = [r for r in self.all(email) if not r.answer and not self.expired(r)]
        if not open_:
            return []
        live = {t.id for t in self.terminals.for_person(email)}
        return [r for r in open_ if r.terminal_id in live]

    def waiting_count(self, email: str) -> int:
        return len(self.waiting(email))

    # ---- from the computer -----------------------------------------------------

    def ask(self, terminal: Terminal, data: dict[str, Any]) -> tuple[CommandRequest, bool]:
        """The computer's request, and whether it is new. Sent again, it is the same one."""
        request_id, digest = str(data.get("id") or ""), str(data.get("digest") or "")
        tool, agent = str(data.get("tool") or ""), str(data.get("agent") or "")
        programs = data.get("programs")
        if (
            not _ID.fullmatch(request_id)
            or not _DIGEST.fullmatch(digest)
            or not is_tool_id(tool)
            or tool.partition("/")[0] in RESERVED_SERVERS
            or not _AGENT.fullmatch(agent)
            or not isinstance(programs, list)
            or len(programs) > MAX_PROGRAMS
            or not all(
                isinstance(p, str) and 0 < len(p) <= 128 and p.isprintable() for p in programs
            )
        ):
            raise RequestError("invalid_request")
        found = self.get(terminal.email, request_id)
        if found is not None:
            if found.terminal_id != terminal.id or found.digest != digest:
                raise RequestError("invalid_request")
            return found, False
        if self.roles.effective(terminal.email, terminal.role_id).id == NO_TOOLS:
            raise RequestError("paused")
        kept = self.all(terminal.email)
        if sum(1 for r in kept if not r.answer and not self.expired(r)) >= MAX_WAITING:
            raise RequestError("too_many_requests")
        now = self.clock()
        for place, old in enumerate(kept):
            if now - old.created_at > KEEP or place >= MAX_KEPT:
                self.store.hdel(REQUESTS_KEY.format(email=terminal.email), old.id)
        server, _, name = tool.partition("/")
        command = data.get("command")
        request = CommandRequest(
            id=request_id,
            terminal_id=terminal.id,
            terminal=terminal.name,
            tool=tool,
            digest=digest,
            created_at=now,
            agent=agent,
            shell=data.get("shell") is True or is_shell_tool(server, name),
            programs=list(dict.fromkeys(programs)),
            command=command if isinstance(command, str) and len(command) <= MAX_SEALED else "",
        )
        self._save(terminal.email, request)
        return request, True

    def plan(self, email: str, request: CommandRequest) -> Plan | None:
        """None when the computer is no longer connected."""
        terminal = self.terminals.owned(email, request.terminal_id)
        if terminal is None:
            return None
        role = self.roles.effective(email, terminal.role_id)
        plan = missing(role, request)
        if role.builtin:
            return plan
        others = [
            t.name
            for t in self.terminals.for_person(email)
            if t.id != terminal.id and t.role_id == role.id
        ]
        return replace(plan, others=others)

    def collect(self, email: str, request: CommandRequest) -> float | None:
        """When an approval for "just this time" ends: GRANT_MINUTES after the computer
        first collects it, the same however often it asks. None once it is over."""
        now = self.clock()
        if request.answer != "once" or now - request.answered_at >= TTL:
            return None
        key = ANSWERED_KEY.format(email=email, request_id=request.id) + ":collected"
        until = now + GRANT_MINUTES * 60
        if not self.store.set_if_absent(key, str(until), ex=KEEP):
            try:
                until = float(self.store.get(key) or 0)
            except ValueError:
                return None
        return until if now < until else None

    # ---- the person's answer ---------------------------------------------------

    def _open(self, email: str, request_id: str) -> tuple[CommandRequest, Plan]:
        request = self.get(email, request_id)
        if request is None:
            raise RequestError("not_found", "That request is no longer here.")
        if request.answer:
            raise RequestError("answered", "That request was already answered.")
        if self.expired(request):
            raise RequestError("expired", "That request has expired. The agent can ask again.")
        plan = self.plan(email, request)
        if plan is None:
            raise RequestError("gone", "That computer is no longer connected.")
        return request, plan

    def _answer(
        self, email: str, request: CommandRequest, answer: str, where: str
    ) -> CommandRequest:
        """Claim the request's one answer."""
        said = {"answer": answer, "answered_at": self.clock(), "answered_in": where}
        key = ANSWERED_KEY.format(email=email, request_id=request.id)
        if not self.store.set_if_absent(key, json.dumps(said), ex=KEEP):
            raise RequestError("answered", "That request was already answered.")
        return replace(request, **said)  # type: ignore[arg-type]

    def answer(self, email: str, request_id: str, answer: str, where: str) -> CommandRequest:
        """`once` or `no`, from the terminal or the website."""
        request, plan = self._open(email, request_id)
        if answer == "once" and plan.paused:
            raise RequestError("paused", "That computer is paused: its role is No tools.")
        done = self._answer(email, request, answer, where)
        self._save(email, done, *_SAID)
        return done

    def wish(self, email: str, request_id: str) -> CommandRequest:
        """ "Add to role", said in the terminal: kept for the page to confirm."""
        request, plan = self._open(email, request_id)
        if plan.paused or plan.refused:
            raise RequestError("cannot_add", plan.refused)
        asked = replace(request, wants_role=True)
        self._save(email, asked, "wants_role")
        return asked

    def add_to_role(self, email: str, request_id: str, mark: str) -> CommandRequest:
        """The signed-in person's click. `mark` is the plan their page showed: when the role
        has changed since, nothing is done and they look again."""
        request, plan = self._open(email, request_id)
        if plan.paused:
            raise RequestError("paused", "That computer is paused: its role is No tools.")
        if plan.refused:
            raise RequestError("cannot_add", plan.refused)
        if mark != plan.mark:
            raise RequestError("changed", "The role changed since you opened this. Check it again.")
        done = self._answer(email, request, "role", "site")
        try:
            role = plan.role if plan.allowed else self._grow(email, request, plan)
        except Exception:
            # Nothing was changed: the request can still be answered.
            self.store.delete(ANSWERED_KEY.format(email=email, request_id=request.id))
            raise
        done = replace(
            done, role_id=role.id, role_name=role.name, role_owner=role.owner, added=plan.add
        )
        self._save(email, done, *_SAID, "role_id", "role_name", "role_owner", "added")
        return done

    def _grow(self, email: str, request: CommandRequest, plan: Plan) -> Role:
        role = plan.role
        patterns = [*role.patterns, *plan.add]
        if not role.builtin:
            return self.roles.save(email, role.id, role.name, patterns, role.offline_days)
        terminal = self.terminals.owned(email, request.terminal_id)
        name = self._copy_name(email, role, terminal.name if terminal else request.terminal)
        copy = self.roles.save(email, None, name, patterns, role.offline_days)
        if self.terminals.update(email, request.terminal_id, role_id=copy.id) is None:
            self.roles.delete(email, copy.id)
            raise RequestError("gone", "That computer is no longer connected.")
        return copy

    def _copy_name(self, email: str, role: Role, computer: str) -> str:
        """ "Look only (MacBook)", or "Look only (MacBook 2)" when there is one already."""
        taken = {r.name.lower() for r in self.roles.all(email)}
        computer = " ".join(computer.split()) or "custom"
        n = 1
        while True:
            end = f" {n})" if n > 1 else ")"
            room = MAX_NAME - len(role.name) - 2 - len(end)
            name = f"{role.name} ({computer[:room].rstrip()}{end}"
            if name.lower() not in taken:
                return name
            n += 1
