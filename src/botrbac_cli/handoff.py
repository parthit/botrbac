"""The agent's ids for a gateway tool call, passed from the hook to `botrbac gateway`.

An MCP call through the gateway is seen twice: by the agent's PreToolUse hook (which
has the agent's JSON: its session, prompt, call and subagent ids) and then by the
gateway (which decides and writes the audit row, but only gets the tool's name and
arguments). The hook leaves the ids here; the gateway takes them for its row.

This is provenance only. Nothing here changes a decision: a missing, stale or wrong
entry only means the gateway's row has fewer ids. Entries hold the ids (validated as
in provenance.hook_fields), the exposed tool name and a sha256 of the arguments, never
the arguments. They live in `handoff.db` (mode 0600, like audit.db) for TTL seconds
and are deleted when the gateway takes them.
"""

import contextlib
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import provenance, state

TTL = 120.0  # long enough for a permission prompt, short enough not to pair stale calls
KEEP = 500  # rows at most, whatever the clock says


def _digest(arguments: Any) -> str:
    try:
        text = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _open(path: Path | None = None) -> sqlite3.Connection:
    path = path or state.home() / "handoff.db"
    with contextlib.suppress(OSError):
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(path, timeout=5, isolation_level=None)
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(OSError):
            os.chmod(f"{path}{suffix}", 0o600)
    db.execute(
        "CREATE TABLE IF NOT EXISTS calls ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, tool TEXT NOT NULL,"
        " args TEXT NOT NULL, tool_use_id TEXT, ids TEXT NOT NULL)"
    )
    return db


def ids_of(payload: Any) -> dict[str, str]:
    """The agent's ids from a hook payload (provenance.ID_KEYS names only)."""
    fields = provenance.hook_fields(payload)
    return {k: v for k, v in fields.items() if k in provenance.ID_KEYS}


def leave(exposed: str, arguments: Any, payload: Any, path: Path | None = None) -> None:
    """Called by the hook for a call the gateway will check. Never raises."""
    ids = ids_of(payload)
    if not ids or not exposed:
        return
    try:
        db = _open(path)
        try:
            now = time.time()
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM calls WHERE ts < ?", (now - TTL,))
            db.execute(
                "INSERT INTO calls (ts, tool, args, tool_use_id, ids) VALUES (?, ?, ?, ?, ?)",
                (now, exposed[:128], _digest(arguments), ids.get("tool_use_id"), json.dumps(ids)),
            )
            db.execute(
                "DELETE FROM calls WHERE id NOT IN (SELECT id FROM calls ORDER BY id DESC LIMIT ?)",
                (KEEP,),
            )
            db.execute("COMMIT")
        finally:
            db.close()
    except Exception:  # noqa: BLE001, S110 - provenance must never cost the call
        pass


def take(
    exposed: str, arguments: Any, tool_use_id: str | None = None, path: Path | None = None
) -> dict[str, str]:
    """Called by the gateway: the ids the hook left for this call, or {}. The match is
    the call's own id when the agent sent one to the gateway too, otherwise the oldest
    fresh entry for the same tool and the same arguments (one with a different call id
    is never taken; one the hook left without an id can be, as nothing tells them
    apart). Nothing looser: a row with no ids is better than a row with another
    agent's. The entry is deleted, so one hook's ids go on one row. Never raises."""
    try:
        db = _open(path)
    except Exception:  # noqa: BLE001 - a row with no ids is better than no call
        return {}
    try:
        now = time.time()
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("DELETE FROM calls WHERE ts < ?", (now - TTL,))
            found = None
            tool_use_id = provenance.clean_id(tool_use_id)
            if tool_use_id:
                found = db.execute(
                    "SELECT id, ids FROM calls WHERE tool = ? AND tool_use_id = ? "
                    "ORDER BY id LIMIT 1",
                    (exposed, tool_use_id),
                ).fetchone()
            if found is None:
                # When both sides have a call id and they differ, it is another call
                # (maybe another agent's with the same arguments): never take it.
                found = db.execute(
                    "SELECT id, ids FROM calls WHERE tool = ? AND args = ? "
                    "AND (tool_use_id IS NULL OR ? IS NULL) ORDER BY id LIMIT 1",
                    (exposed, _digest(arguments), tool_use_id),
                ).fetchone()
            if found is not None:
                db.execute("DELETE FROM calls WHERE id = ?", (found[0],))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    except Exception:  # noqa: BLE001 - a row with no ids is better than no call
        return {}
    finally:
        db.close()
    if found is None:
        return {}
    try:
        ids = json.loads(found[1])
    except ValueError:
        return {}
    if not isinstance(ids, dict):
        return {}
    # Checked again: the file is private, but the row is what the website gets.
    out: dict[str, str] = {}
    for k, v in ids.items():
        value = provenance.clean_id(v)
        if k in provenance.ID_KEYS and value:
            out[k] = value
    return out
