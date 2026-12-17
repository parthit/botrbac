"""Which tool call caused what (sandbox VM prototype): effects joined to the call that made them.

The hooks see what an agent asks for; the sandbox's filesystem and proxy see what happens.
AgentSight (Zheng et al., "AgentSight: System-Level Observability for AI Agents Using eBPF",
arXiv:2508.02736) joins those two streams with three signals: process lineage, a time window
and matching names in the request against what the system saw. Here the same join needs no
eBPF and no TLS interception, because both ends are already ours:

- **lineage**: every process in the sandbox descends from the agent;
- **the window**: the agent's own hooks say when a call starts and ends (`botrbac vm note`,
  set up in the image), and every file operation and connection in between is counted for it;
- **names**: a path or host the call's input does not mention is counted as *not named*. A
  refusal of something the command never named is what a path built at run time looks like.

The paper sends the joined trace to a second model to judge. This does not: it counts, and
shows the person the counts (docs/sandbox-vm.md says why).

One row per finished call goes to the filesystem's audit file (op `call`), instead of one per
file operation: the paper's merging of 521 events into 37, done at the source. `vm run` hands
those rows to the audit queue when the sandbox ends (`effects` rows on the website's Activity).

What it is and is not. The start and end of a call, and its text, come from the agent's own
hook, inside the sandbox: an agent that removes the hook gets effects no call claims, and one
that runs `botrbac vm note` itself can claim them for a call that never was. The effects are
the filesystem's and the proxy's own. The text of a call is held in memory while the call
runs and is never written anywhere. Calls that ran at the same time share what neither named
(`overlap`). Nothing here allows or refuses anything.
"""

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ENV = "BOTRBAC_CALLS"
DEFAULT_SOCKET = "/run/botrbac/calls.sock"
MAX_MESSAGE = 60_000
MAX_TEXT = 16_000
MAX_OPEN = 64
MAX_AGE = 6 * 3600.0
# How many paths or hosts of each kind a call row lists by name; the counts are exact.
LISTED = 20
_COUNTED = 5000
WORK = "/work"
# Everything a path in a command can be glued to.
_SPLIT = re.compile(r"""[\s"'`=;,|&<>(){}\[\]]+""")
_GLOB = re.compile(r"[*?]")
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_ID_FIELDS = (
    "agent_session_id",
    "prompt_id",
    "tool_use_id",
    "agent_id",
    "agent_type",
    "parent_agent_id",
)
# File operations that change something, as the filesystem's audit names them.
_CHANGES = frozenset(
    {"open-write", "create", "truncate", "unlink", "mkdir", "rmdir", "symlink", "rename", "chmod"}
)


class Names:
    """What a call's input names: paths, folders, globs and hosts, read from its text."""

    def __init__(self, text: str) -> None:
        self.text = text[:MAX_TEXT].lower()
        self.everything = False
        self.exact: set[str] = set()
        self.globs: list[str] = []
        for raw in _SPLIT.split(self.text)[:4000]:
            token = raw
            for prefix in (WORK + "/", "./"):
                if token.startswith(prefix):
                    token = token[len(prefix) :]
            token = token.rstrip("/")
            if raw in (".", "./", WORK, WORK + "/", "*", "**"):
                self.everything = True  # "grep -r x ." names the whole folder
            elif not token:
                continue
            elif _GLOB.search(token):
                if len(self.globs) < 50:
                    self.globs.append(token)
            else:
                self.exact.add(token)

    def path(self, rel: str) -> bool:
        """Is this path, its name, or a folder above it in the text?"""
        if self.everything:
            return True
        rel = rel.lower()
        parts = rel.split("/")
        if parts[-1] in self.exact:
            return True
        if any("/".join(parts[:end]) in self.exact for end in range(1, len(parts) + 1)):
            return True
        return any(
            fnmatch.fnmatchcase(rel, g) or fnmatch.fnmatchcase(parts[-1], g) for g in self.globs
        )

    def host(self, host: str) -> bool:
        return host.lower() in self.text


@dataclass
class Call:
    key: str
    tool: str
    agent: str
    ids: dict[str, str]
    names: Names
    digest: str
    start: float
    net_offset: int
    overlap: bool = False
    marked: bool = False
    reads: set[str] = field(default_factory=set)  # files opened for reading
    wrote: dict[str, bool] = field(default_factory=dict)  # path -> named in the call
    refused: dict[str, bool] = field(default_factory=dict)


def _listed(found: dict[str, bool]) -> list[str]:
    # Unnamed ones first: they are what the person looks for.
    return sorted(found, key=lambda p: (found[p], p))[:LISTED]


def _clean(text: str) -> str:
    return "".join(c if 0x20 <= ord(c) < 0x7F or ord(c) > 0xA0 else "?" for c in text)[:300]


class CallBook:
    """The calls in progress, and what the filesystem and the proxy saw during each.

    `emit` writes a finished call's row (policyfs.Audit.row). `net_audit` is the proxy's
    audit file, read from where it stood when the call began."""

    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        net_audit: str | Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._emit = emit
        self._net = Path(net_audit) if net_audit else None
        self._clock = clock
        self._lock = threading.Lock()
        self._open: dict[str, Call] = {}
        self._count = 0
        # Per agent session: (digest of the last finished call, how often it failed in a row).
        self._last: dict[str, tuple[str, int]] = {}
        self._sock: socket.socket | None = None

    # -- from the filesystem (policyfs.Audit.watch) ----------------------------------------

    def effect(self, op: str, path: str, decision: str) -> None:
        if not self._open:
            return
        with self._lock:
            calls = list(self._open.values())
            if not calls:
                return
            if op == "marked":
                for call in calls:
                    call.marked = True
                return
            if decision == "deny":
                kind = "refused"
            elif decision != "allow":
                return
            elif op == "read":
                kind = "read"
            elif op in _CHANGES:
                kind = "wrote"
            else:
                return
            target = path.rpartition(" -> ")[2] if op == "rename" else path
            named = [c for c in calls if c.names.path(target)]
            for call in named or calls:
                if kind == "read":
                    if len(call.reads) < _COUNTED:
                        call.reads.add(target)
                    continue
                found = call.wrote if kind == "wrote" else call.refused
                if target in found or len(found) < _COUNTED:
                    found[target] = found.get(target, False) or bool(named)

    # -- from the agent's hook (botrbac vm note) -------------------------------------------

    def note(self, message: Any) -> None:
        """One hook event. Anything malformed is dropped: the sender is the agent."""
        if not isinstance(message, dict):
            return
        event = message.get("e")
        tool = message.get("tool")
        agent = message.get("agent")
        if event not in ("pre", "post", "fail") or not isinstance(tool, str) or not tool:
            return
        raw_ids = message.get("ids")
        raw_ids = raw_ids if isinstance(raw_ids, dict) else {}
        ids = {
            k: v
            for k, v in raw_ids.items()
            if k in _ID_FIELDS and isinstance(v, str) and _ID.match(v)
        }
        text = message.get("text")
        text = text if isinstance(text, str) else ""
        tool = _clean(tool)[:200]
        agent = _clean(agent)[:40] if isinstance(agent, str) else ""
        row = None
        with self._lock:
            now = self._clock()
            for key in [k for k, c in self._open.items() if now - c.start > MAX_AGE]:
                del self._open[key]
            if event == "pre":
                self._begin(tool, agent, ids, text, now)
            else:
                call = self._find(tool, ids)
                if call is not None:
                    row = self._finish(call, message.get("result"), event == "fail", now)
        if row is not None:
            self._emit(row)

    def _begin(self, tool: str, agent: str, ids: dict[str, str], text: str, now: float) -> None:
        self._count += 1
        key = ids.get("tool_use_id") or f"n{self._count}"
        if len(self._open) >= MAX_OPEN:
            del self._open[next(iter(self._open))]
        call = Call(
            key=key,
            tool=tool,
            agent=agent,
            ids=ids,
            names=Names(text),
            digest=hashlib.sha256(f"{tool}\0{text}".encode("utf-8", "replace")).hexdigest()[:16],
            start=now,
            net_offset=self._net_size(),
        )
        if self._open:
            call.overlap = True
            for other in self._open.values():
                other.overlap = True
        self._open[key] = call

    def _find(self, tool: str, ids: dict[str, str]) -> Call | None:
        key = ids.get("tool_use_id")
        if key:
            return self._open.pop(key, None)
        session = ids.get("agent_session_id")
        for key, call in self._open.items():  # the oldest one this tool has open
            if call.tool == tool and call.ids.get("agent_session_id") == session:
                return self._open.pop(key)
        return None

    def _finish(self, call: Call, result: Any, failed: bool, now: float) -> dict[str, Any]:
        result = result if isinstance(result, dict) else {}
        outcome = "error" if failed or result.get("outcome") == "error" else "ok"
        reached, net_refused = self._net_since(call)
        unnamed = [p for p, named in call.refused.items() if not named]
        unnamed += [h for h, named in net_refused.items() if not named]
        row: dict[str, Any] = {
            "op": "call",
            "decision": "-",
            "path": call.tool,
            "agent": call.agent,
            "start": round(call.start, 3),
            **call.ids,
            "outcome": outcome,
            "reads": len(call.reads),
            "writes": len(call.wrote),
            "writes_unnamed": sum(1 for named in call.wrote.values() if not named),
            "refused": len(call.refused) + len(net_refused),
            "refused_unnamed": len(unnamed),
            "hosts": len(reached),
            "hosts_unnamed": sum(1 for named in reached.values() if not named),
        }
        for name in ("exit_code", "duration_ms"):
            value = result.get(name)
            if isinstance(value, int) and not isinstance(value, bool):
                row[name] = value
        if call.overlap:
            row["overlap"] = True
        if call.marked:
            row["marked"] = True
        repeat = self._repeat(call, outcome)
        if repeat > 1:
            row["repeat"] = repeat
        lists = {
            "wrote": _listed(call.wrote),
            "refused_paths": _listed(call.refused),
            "reached": _listed(reached),
            "refused_hosts": _listed(net_refused),
            "not_named": sorted(unnamed)[:LISTED],
        }
        row.update({k: [_clean(p) for p in v] for k, v in lists.items() if v})
        row["reason"] = summary(row)
        return row

    def _repeat(self, call: Call, outcome: str) -> int:
        """How many times in a row this same call has now failed (AgentSight's
        "try-fail-re-reason" loop: the same failing command, sent again unchanged)."""
        session = call.ids.get("agent_session_id") or call.agent
        if len(self._last) > 256:
            self._last.clear()
        last, count = self._last.get(session, ("", 0))
        if outcome != "error":
            self._last[session] = (call.digest, 0)
            return 0
        count = count + 1 if last == call.digest else 1
        self._last[session] = (call.digest, count)
        return count

    # -- the proxy's rows ------------------------------------------------------------------

    def _net_size(self) -> int:
        if self._net is None:
            return 0
        try:
            return self._net.stat().st_size
        except OSError:
            return 0

    def _net_since(self, call: Call) -> tuple[dict[str, bool], dict[str, bool]]:
        """(hosts reached, hosts refused) since the call began, each -> named in the call."""
        reached: dict[str, bool] = {}
        refused: dict[str, bool] = {}
        if self._net is None:
            return reached, refused
        try:
            with open(self._net, encoding="utf-8", errors="replace") as fh:
                fh.seek(call.net_offset)
                lines = fh.read(4_000_000).splitlines()
        except OSError:
            return reached, refused
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("op") != "net":
                continue
            target = str(row.get("path") or "")
            host = target.rpartition(":")[0].strip("[]") or target
            if host in ("", "-"):
                continue
            found = reached if row.get("decision") == "allow" else refused
            if len(found) < _COUNTED:
                found[host] = call.names.host(host)
        return reached, refused

    # -- the socket ------------------------------------------------------------------------

    def serve(self, path: str | Path, owner: tuple[int, int] | None = None) -> None:
        """Listen for the hook's datagrams. `owner` (UID, GID) is the agent's user, the only
        one that may write to the socket; without it, only this process's own user may."""
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        old = os.umask(0o077)  # never wider than its owner, not even before the chmod
        try:
            sock.bind(str(path))
        finally:
            os.umask(old)
        os.chmod(path, 0o600)
        if owner is not None:
            os.chown(path, *owner)  # the agent's hook runs as this user
        self._sock = sock

        def loop() -> None:
            while True:
                try:
                    data = sock.recv(MAX_MESSAGE + 1)
                except OSError:
                    return
                if len(data) > MAX_MESSAGE:
                    continue
                try:
                    self.note(json.loads(data))
                except Exception as exc:  # noqa: BLE001 - never ends the listener
                    print(f"botrbac fs: a call note was dropped: {type(exc).__name__}",
                          file=sys.stderr)  # fmt: skip

        threading.Thread(target=loop, name="botrbac-calls", daemon=True).start()

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def summary(row: dict[str, Any]) -> str:
    """One line for people: "wrote 3 files (2 not named), 1 refusal not named: .env"."""
    parts = []
    if row.get("writes"):
        text = "changed " + _plural(row["writes"], "file")
        if row.get("writes_unnamed"):
            text += f" ({row['writes_unnamed']} not named in the call)"
        parts.append(text)
    if row.get("reads"):
        parts.append("read " + _plural(row["reads"], "file"))
    if row.get("hosts"):
        hosts = ", ".join(row.get("reached") or [])
        text = "reached " + (
            hosts if row["hosts"] <= LISTED and hosts else _plural(row["hosts"], "host")
        )
        if row.get("hosts_unnamed"):
            text += f" ({row['hosts_unnamed']} not named)"
        parts.append(text)
    if row.get("refused"):
        text = _plural(row["refused"], "refusal")
        if row.get("refused_unnamed"):
            named = ", ".join(row.get("not_named") or [])
            text += f", {row['refused_unnamed']} not named in the call" + (
                f": {named}" if named else ""
            )
        parts.append(text)
    if row.get("marked"):
        parts.append("read a marked file")
    if row.get("repeat"):
        parts.append(f"the same call failed {row['repeat']} times in a row")
    if row.get("overlap"):
        parts.append("ran alongside other calls")
    return "; ".join(parts) or "no file or network effects"


# -- the hook side: `botrbac vm note` --------------------------------------------------------


def message(agent: str, payload: Any) -> dict[str, Any] | None:
    """What the tracker is told about one hook event, or None for an event it has no use for."""
    from .. import agents, check, provenance
    from ..patterns import normalize_server, safe_tool

    event = provenance.event_name(payload)
    if event in check.PROMPT_EVENTS or not isinstance(payload, dict):
        return None
    payload = agents.normalize(agent, payload)
    name = check.tool_name(payload)
    if not name:
        return None
    if name.startswith("mcp__"):
        _, server, rest = (name.split("__", 2) + ["", ""])[:3]
        tool = f"{normalize_server(server)}/{safe_tool(rest or 'tool')}"
    else:
        tool = f"{normalize_server(agent)}/{safe_tool(name)}"
    out: dict[str, Any] = {
        "agent": normalize_server(agent),
        "tool": tool,
        "ids": {k: v for k, v in provenance.hook_fields(payload).items() if k in _ID_FIELDS},
    }
    tool_input = payload.get("tool_input")
    text = check._what_ran(agent, name, payload, tool_input) or ""
    out["text"] = text[:MAX_TEXT]
    if event in check.RESULT_EVENTS:
        failed = check.RESULT_EVENTS[event]
        out["e"] = "fail" if failed else "post"
        out["result"] = provenance.result_fields(payload, failed)
    else:
        out["e"] = "pre"
    return out


def send(msg: dict[str, Any], path: str | None = None) -> bool:
    data = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")
    if len(data) > MAX_MESSAGE:
        msg = {**msg, "text": ""}  # the ids and the tool still make a call
        data = json.dumps(msg, separators=(",", ":")).encode("utf-8", "replace")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.5)
            sock.sendto(data, path or os.environ.get(ENV) or DEFAULT_SOCKET)
        return True
    except OSError:
        return False


def run_note(agent: str) -> int:
    """`botrbac vm note --agent NAME`, the agent's hook in the sandbox: hook JSON on stdin.
    Always exits 0 and prints nothing, so it can never block a call or add to a prompt."""
    with contextlib.suppress(Exception):
        payload = json.loads(sys.stdin.read() or "{}")
        msg = message(agent, payload)
        if msg is not None:
            send(msg)
    return 0


# -- on the person's computer: rows for the website ------------------------------------------

_INT_FIELDS = (
    "reads", "writes", "writes_unnamed", "refused", "refused_unnamed", "hosts", "hosts_unnamed",
    "repeat", "exit_code", "duration_ms",
)  # fmt: skip
_LIST_FIELDS = ("wrote", "refused_paths", "reached", "refused_hosts", "not_named")


def read_calls(audit_file: Path, offset: int = 0) -> list[dict[str, Any]]:
    """The `call` rows written to the audit file from `offset` on (this run's)."""
    try:
        with open(audit_file, encoding="utf-8", errors="replace") as fh:
            fh.seek(offset)
            lines = fh.read().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("op") == "call":
            out.append(row)
    return out


def effects_row(call: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """(an `effects` audit row, the lists of names to seal) for one finished call.

    Counts and flags go in the clear, like a result row's sizes. Which files and hosts is
    what the call touched, so it is kept only sealed, with "Record commands" on."""
    row: dict[str, Any] = {
        "decision": "effects",
        "tool": str(call.get("path") or ""),
        "agent": str(call.get("agent") or ""),
        "via": "hook",
        "reason": "",
        "outcome": "error" if call.get("outcome") == "error" else "ok",
    }
    for name in _ID_FIELDS:
        value = call.get(name)
        if isinstance(value, str) and _ID.match(value):
            row[name] = value
    for name in _INT_FIELDS:
        value = call.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            row[name] = value
    for name in ("overlap", "marked"):
        if call.get(name) is True:
            row[name] = True
    lists = {k: call[k] for k in _LIST_FIELDS if isinstance(call.get(k), list) and call[k]}
    return row, json.dumps(lists, ensure_ascii=False, sort_keys=True) if lists else None
