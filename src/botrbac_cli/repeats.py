"""The same call, failing again and again: counted, shown, and stopped when asked.

An agent can get stuck sending one failing call over and over, each time paying for a
model turn to "re-reason" about an error it then ignores. AgentSight (Zheng et al.,
arXiv:2508.02736, case study 2) found such loops by handing a trace to a second model.
The hook already has what is needed to count them itself: every call's input, and how
each one ended.

A call's result (PostToolUse) counts how many times in a row that same call (same tool,
same input) has now failed, per agent session and helper agent. Any other call that
finishes, or the same one succeeding, starts the count again. The count goes on the
`result` row as `repeat` once it reaches 2, so Activity can say "failed 4 times in a
row". With "Stop repeats" on, on the website, the signed policy carries a limit, and the
check before a call (PreToolUse) blocks one that has already failed that many times in a
row, until the agent has done something else.

Kept in `repeats.json` in botrbac's folder: a digest of each session's last call, never
its text, and nothing of it leaves the computer but the count.
"""

import hashlib
import time
from typing import Any

from . import state

FILE = "repeats.json"
_LOCK = ".repeats.lock"
_KEEP = 200
_MAX_AGE = 24 * 3600.0
# Activity names a call "repeated" from the second failure in a row.
SHOWN_FROM = 2


def digest(tool_id: str, text: str | None) -> str:
    data = f"{tool_id}\0{text or ''}".encode("utf-8", errors="replace")
    return hashlib.sha256(data).hexdigest()[:32]


def key(row: dict[str, Any]) -> str:
    """Whose run of calls this is: the agent's session, and the helper agent within it,
    so helpers working at the same time do not reset each other."""
    return "|".join(str(row.get(name) or "") for name in ("agent", "agent_session_id", "agent_id"))


def _load() -> dict[str, Any]:
    data = state.read_json(FILE, {})
    return data if isinstance(data, dict) else {}


def failures(who: str, call: str) -> int:
    """How many times in a row this very call has failed for `who`, up to now."""
    entry = _load().get(who)
    if not isinstance(entry, dict) or entry.get("digest") != call:
        return 0
    count = entry.get("count")
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


def finished(who: str, call: str, failed: bool, now: float | None = None) -> int:
    """Record how a call ended; returns how many times in a row it has now failed."""
    now = time.time() if now is None else now
    with state.file_lock(_LOCK):
        data = _load()
        entry = data.get(who)
        same = isinstance(entry, dict) and entry.get("digest") == call
        before = entry.get("count") if same and isinstance(entry, dict) else 0
        before = before if isinstance(before, int) and not isinstance(before, bool) else 0
        count = before + 1 if failed else 0
        data[who] = {"digest": call, "count": count, "at": now}
        fresh = {
            k: v
            for k, v in data.items()
            if isinstance(v, dict) and now - float(v.get("at") or 0) < _MAX_AGE
        }
        if len(fresh) > _KEEP:
            newest = sorted(fresh.items(), key=lambda kv: float(kv[1].get("at") or 0))
            fresh = dict(newest[-_KEEP:])
        state.write_json(FILE, fresh, private=True)
    return count
