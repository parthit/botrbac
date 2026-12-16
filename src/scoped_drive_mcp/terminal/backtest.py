"""Test a role against past activity before saving it.

The Activity log already holds every call each computer made, allowed or blocked. A
backtest replays those calls against the role's patterns as they are on the edit page
(saved or not) and says which calls would change: allowed then but blocked now, or the
other way round. Nothing is written; the role is not saved.

It works from what a row records, and says when that is not enough:

- A tool is matched by name (`github/create_issue`), so it is always known.
- A shell tool's programs (`cmd/git`) are known only when the row names them: an
  allowed call checked program by program says "ok: runs git, ls"; a block says
  "running cmd/curl is not in role …"; a recorded command (Record commands on) is
  opened and read. Otherwise the call is counted as one it cannot tell about.
- A call inside `botrbac run --role` was also limited by that session's role, which a
  row does not keep. A call such a session blocked might still be blocked, so a call
  the new role would allow there is one it cannot tell about.
- Blocks for reasons no role decides (protected files, unguarded servers, logged out,
  offline, commands botrbac could not read) are counted apart and never "change".
"""

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from botrbac_cli.patterns import allows, command_allowed, has_command_rules
from botrbac_cli.shellcmd import CommandError, is_shell_tool, programs

DAY = 86400
WINDOWS = (7, 30, 90)
DEFAULT_WINDOW = 30
# The most tools listed per group on the page; the counts cover all of them.
MAX_LISTED = 50

# The reason an allowed shell call gives when its programs were checked one by one.
# check.py lists at most ten, so ten may mean there were more.
_RUNS = re.compile(r"ok: runs (.+)")
_RUNS_CAP = 10
_REFUSED_PROGRAMS = re.compile(r"running (.+?) is not in role .+", re.DOTALL)
_SPLIT = re.compile(r"[,\s]+")

# Outcomes for one call.
SAME_ALLOWED = "still_allowed"
SAME_BLOCKED = "still_blocked"
NEWLY_BLOCKED = "newly_blocked"
NEWLY_ALLOWED = "newly_allowed"
UNKNOWN = "unknown"
OTHER = "other"


@dataclass
class ToolChange:
    """One tool (or shell program) whose calls would change, with how many and where."""

    tool: str
    program: str = ""
    calls: int = 0
    last_ts: float = 0.0
    computers: set[str] = field(default_factory=set)
    why: str = ""

    @property
    def label(self) -> str:
        return f"{self.tool} running {self.program}" if self.program else self.tool

    @property
    def pattern(self) -> str:
        """What to add to the role to allow it (for a newly blocked call)."""
        return f"cmd/{self.program}" if self.program else self.tool


@dataclass
class Backtest:
    days: int
    since: float
    until: float
    computers: list[str]
    calls: int = 0
    counts: dict[str, int] = field(
        default_factory=lambda: {
            k: 0 for k in (SAME_ALLOWED, SAME_BLOCKED, NEWLY_BLOCKED, NEWLY_ALLOWED, UNKNOWN, OTHER)
        }
    )
    newly_blocked: list[ToolChange] = field(default_factory=list)
    newly_allowed: list[ToolChange] = field(default_factory=list)
    unknown: list[ToolChange] = field(default_factory=list)
    oldest: float | None = None
    # The log keeps rows for a while and up to a number of rows (ingest retention):
    # set when it may not reach back the whole window.
    short: bool = False

    @property
    def changed(self) -> int:
        return self.counts[NEWLY_BLOCKED] + self.counts[NEWLY_ALLOWED]

    @property
    def covered_days(self) -> int:
        """Whole days between the oldest call tested and now (0: all of it today)."""
        if self.oldest is None:
            return 0
        return max(0, int((self.until - self.oldest) // DAY))

    def as_dict(self) -> dict[str, Any]:
        def group(items: list[ToolChange]) -> list[dict[str, Any]]:
            return [
                {
                    "tool": c.tool,
                    "program": c.program,
                    "label": c.label,
                    "pattern": c.pattern,
                    "calls": c.calls,
                    "last_ts": c.last_ts,
                    "computers": sorted(c.computers),
                    "why": c.why,
                }
                for c in items
            ]

        return {
            "days": self.days,
            "since": self.since,
            "until": self.until,
            "computers": self.computers,
            "calls": self.calls,
            "counts": dict(self.counts),
            "changed": self.changed,
            "covered_days": self.covered_days,
            "short": self.short,
            "newly_blocked": group(self.newly_blocked),
            "newly_allowed": group(self.newly_allowed),
            "unknown": group(self.unknown),
        }


def _listed_programs(text: str) -> list[str]:
    out: list[str] = []
    for word in _SPLIT.split(text):
        name = word.removeprefix("cmd/")
        if name and name not in out:
            out.append(name)
    return out


def _role_block(reason: str) -> bool:
    """A block the role decided: the tool, or a program, "is not in role …"."""
    return "not in role " in reason


@dataclass
class _Programs:
    """What a row says about the programs a shell call ran."""

    names: list[str]
    complete: bool  # every program the call ran, not just some of them
    unreadable: bool = False  # botrbac could not read the command (always blocked)


def _programs_of(row: Mapping[str, Any], command: str | None) -> _Programs | None:
    if command is not None:
        try:
            return _Programs(programs(command), True)
        except CommandError:
            return _Programs([], False, unreadable=True)
    reason = str(row.get("reason") or "")
    m = _RUNS.fullmatch(reason)
    if m:
        names = _listed_programs(m.group(1))
        return _Programs(names, len(names) < _RUNS_CAP)
    m = _REFUSED_PROGRAMS.fullmatch(reason)
    if m:
        # Only the refused ones are named (at most five); the rest went unsaid.
        return _Programs(_listed_programs(m.group(1)), False)
    return None


def judge(
    row: Mapping[str, Any], patterns: list[str], command: str | None = None
) -> tuple[str, str, str]:
    """(outcome, program, why) for one stored call under `patterns`. `program` names the
    shell program the outcome is about, when it is one; `why` says, for UNKNOWN, what
    was missing."""
    decision = row.get("decision")
    reason = str(row.get("reason") or "")
    tool = str(row.get("tool") or "")
    was_allowed = decision == "allow"
    if not was_allowed and not _role_block(reason):
        return OTHER, "", ""
    narrowed = bool(row.get("session_id"))
    server, _, name = tool.partition("/")
    # The programs a block refused, to say which ones a wider role would let run.
    refused_before = _REFUSED_PROGRAMS.fullmatch(reason) if not was_allowed else None
    before = ", ".join(_listed_programs(refused_before.group(1))) if refused_before else ""

    def verdict(now_allowed: bool, program: str = "", unsure: str = "") -> tuple[str, str, str]:
        if was_allowed:
            # Inside a narrowed session, its own role allowed this call too, and it is
            # unchanged: the new role alone decides.
            return (SAME_ALLOWED if now_allowed else NEWLY_BLOCKED), program, ""
        if not now_allowed:
            return SAME_BLOCKED, program, ""
        if unsure:
            return UNKNOWN, program, unsure
        if narrowed:
            return UNKNOWN, program, "the run's own --role may still block it"
        return NEWLY_ALLOWED, program, ""

    if not allows(patterns, tool):
        return verdict(False)
    if not (is_shell_tool(server, name) and has_command_rules(patterns)):
        # The tool is allowed and its shell (if any) is all or nothing.
        return verdict(True, before)
    found = _programs_of(row, command)
    if found is None:
        if was_allowed:
            return UNKNOWN, "", "the programs it ran were not recorded"
        # Blocked as a tool before; nothing about its programs was kept.
        return UNKNOWN, "", "the programs it would have run were not recorded"
    if found.unreadable:
        return verdict(False)
    refused = [p for p in found.names if not command_allowed(patterns, p)]
    if refused:
        return verdict(False, refused[0])
    if not found.complete:
        return UNKNOWN, before, "only some of the programs it ran were recorded"
    return verdict(True, before)


def run(
    rows: Iterable[Mapping[str, Any]],
    patterns: list[str],
    *,
    now: float,
    days: int = DEFAULT_WINDOW,
    terminals: set[str] | None = None,
    computer_names: list[str] | None = None,
    retention_days: int | None = None,
    command_of: Callable[[Mapping[str, Any]], str | None] | None = None,
    log_full: bool = False,
) -> Backtest:
    """Replay the calls of the last `days` days (on `terminals`, or every computer when
    None) against `patterns`.

    `command_of` opens a row's recorded command, when there is one and it can be read.
    `log_full`: the log holds as many rows as it may keep, so older ones were dropped."""
    since = now - days * DAY
    result = Backtest(days=days, since=since, until=now, computers=list(computer_names or []))
    groups: dict[str, dict[tuple[str, str], ToolChange]] = {
        NEWLY_BLOCKED: {},
        NEWLY_ALLOWED: {},
        UNKNOWN: {},
    }
    seen: set[str] = set()
    for row in rows:
        if row.get("decision") not in ("allow", "deny"):
            continue
        event_id = str(row.get("event_id") or "")
        if event_id:
            # `everything` lists blocked rows twice when they are also kept apart.
            if event_id in seen:
                continue
            seen.add(event_id)
        if terminals is not None and row.get("terminal_id") not in terminals:
            continue
        try:
            ts = float(row.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if ts < since or ts > now + DAY:
            continue
        command = command_of(row) if command_of is not None else None
        outcome, program, why = judge(row, patterns, command)
        result.calls += 1
        result.counts[outcome] += 1
        result.oldest = ts if result.oldest is None else min(result.oldest, ts)
        if outcome in groups:
            tool = str(row.get("tool") or "")
            key = (tool, program)
            change = groups[outcome].get(key)
            if change is None:
                change = groups[outcome][key] = ToolChange(tool=tool, program=program, why=why)
            change.calls += 1
            change.last_ts = max(change.last_ts, ts)
            change.computers.add(str(row.get("terminal") or row.get("terminal_id") or ""))
    for outcome, target in (
        (NEWLY_BLOCKED, result.newly_blocked),
        (NEWLY_ALLOWED, result.newly_allowed),
        (UNKNOWN, result.unknown),
    ):
        target.extend(sorted(groups[outcome].values(), key=lambda c: (-c.calls, c.label)))
    result.short = log_full or (retention_days is not None and retention_days < days)
    return result


__all__ = ["DEFAULT_WINDOW", "WINDOWS", "Backtest", "ToolChange", "judge", "run"]
