"""Checkouts: one of a person's assistants holds a Drive file or folder for a while, and
the others cannot write to it (or to anything inside a held folder) until it is checked
in, runs out, or the person releases it on the dashboard.

A hold is per account, not per pairing: it stops every other connected app of the same
person. It changes nothing in Drive and adds no access; the scope, role and feature
checks run before it as they always did."""

import json
import secrets
import threading
from collections.abc import Callable
from typing import Any

from ..store.protocol import KeyValueStore
from .common import (
    HOLD_MAX,
    HOLD_MAX_TTL,
    HOLD_MIN_TTL,
    HOLD_TTL,
    HOLD_TURN_SECONDS,
    HOLD_TURN_TRIES,
    MAX_HOLD_NOTE,
    MailboxError,
    _email,
    _iso,
    _self_addr,
    current_assistant,
    one_line,
    quoted,
)

_MAX_NAME = 200


class HoldsMixin:
    """Mixed into Mailbox (uses its store, clock and lock)."""

    # Set by `Mailbox.__init__` (mailbox.py).
    store: KeyValueStore
    _lock: threading.Lock
    # The clock, from `Mailbox`.
    _now: Callable[[], float]
    _sleep: Callable[[float], None]

    def _hold_rows(self, you: str, prune: bool = False) -> dict[str, dict[str, Any]]:
        """The live holds of one account by file id. `prune` also removes expired and
        malformed rows: only for a caller that holds `_lock` and is about to write, so a
        read never deletes a hold that was renewed a moment ago."""
        key = f"bridge:holds:{you}"
        now = self._now()
        out: dict[str, dict[str, Any]] = {}
        for file_id, raw in self.store.hgetall(key).items():
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                row = None
            live = (
                isinstance(row, dict)
                and isinstance(row.get("holder"), str)
                and isinstance(row.get("expires"), int | float)
                and not isinstance(row.get("expires"), bool)
                and row["expires"] > now
                and isinstance(row.get("chain"), list)
            )
            if live:
                out[file_id] = row
            elif prune:
                self.store.hdel(key, file_id)
        return out

    def _hold_view(
        self, row: dict[str, Any], mine: str | None, owner: bool = False
    ) -> dict[str, Any]:
        """One hold as an assistant sees it, or (`owner`) as the dashboard shows it."""
        view: dict[str, Any] = {
            "file_id": row["file_id"],
            "name": one_line(str(row.get("name") or ""), _MAX_NAME),
            "is_folder": bool(row.get("folder")),
            "held_by": one_line(str(row.get("label") or "Assistant"), 80),
            "yours": mine is not None and row["holder"] == mine,
            "since": _iso(float(row.get("at") or 0)),
            "expires_at": _iso(float(row["expires"])),
        }
        if row.get("note"):
            plain = owner or view["yours"]
            view["note"] = (one_line if plain else quoted)(str(row["note"]), MAX_HOLD_NOTE)
        return view

    @staticmethod
    def _overlaps(row: dict[str, Any], file_id: str, chain: list[str]) -> bool:
        """Whether a hold is on this item, on a folder above it, or on something inside it."""
        return row["file_id"] == file_id or row["file_id"] in chain or file_id in row["chain"]

    def checkout(
        self,
        email: str,
        file_id: str,
        name: str,
        is_folder: bool,
        chain: list[str],
        ttl_seconds: int | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Hold one file or folder for the calling assistant. `chain` is the ids of the
        folders above it, nearest first (the caller already checked it may reach the
        item). Checking out again renews the hold."""
        you = _email(email)
        assistant = current_assistant.get()
        if assistant is None:
            raise MailboxError(
                "invalid_state", "Only a connected app can check out. Connect through sign-in."
            )
        ttl = HOLD_TTL if ttl_seconds is None else ttl_seconds
        if (
            not isinstance(ttl, int)
            or isinstance(ttl, bool)
            or not (HOLD_MIN_TTL <= ttl <= HOLD_MAX_TTL)
        ):
            raise MailboxError(
                "invalid_input", f"ttl_seconds must be from {HOLD_MIN_TTL} to {HOLD_MAX_TTL}."
            )
        if note is not None and ("\x00" in note or len(note.strip()) > MAX_HOLD_NOTE):
            raise MailboxError("invalid_input", f"note must be at most {MAX_HOLD_NOTE} characters.")
        mine = _self_addr(you, assistant.grant_id)
        # One checkout at a time per account, also across servers that share the store:
        # the overlap check and the write below must not interleave with another's.
        turn = f"bridge:holdturn:{you}"
        token = secrets.token_urlsafe(12)
        for _try in range(HOLD_TURN_TRIES):
            if self.store.set_if_absent(turn, token, ex=HOLD_TURN_SECONDS):
                break
            self._sleep(0.05)
        else:
            raise MailboxError(
                "busy",
                "Another checkout for this account is in progress. Try again in a few seconds.",
            )
        try:
            with self._lock:
                rows = self._hold_rows(you, prune=True)
                for row in rows.values():
                    if row["holder"] != mine and self._overlaps(row, file_id, chain):
                        raise MailboxError(
                            "checked_out",
                            "Another of this person's assistants holds that item, a folder above "
                            "it, or something inside it. Wait until it is checked in or runs "
                            "out, or ask that assistant; the person can release it on the "
                            "dashboard.",
                            checkout=self._hold_view(row, mine),
                        )
                held = [row for row in rows.values() if row["holder"] == mine]
                if file_id not in rows and len(held) >= HOLD_MAX:
                    raise MailboxError(
                        "too_many_checkouts",
                        f"One assistant holds at most {HOLD_MAX} items. Check one in first.",
                    )
                now = self._now()
                previous = rows.get(file_id) or {}
                row = {
                    "file_id": file_id,
                    "name": " ".join(str(name).split())[:_MAX_NAME],
                    "folder": bool(is_folder),
                    "holder": mine,
                    "label": assistant.label,
                    "note": " ".join(note.split())
                    if note is not None
                    else str(previous.get("note") or ""),
                    "at": previous.get("at") or int(now),
                    "expires": int(now) + ttl,
                    "chain": [str(item) for item in chain],
                }
                self.store.hset(f"bridge:holds:{you}", file_id, json.dumps(row))
        finally:
            # Give back this call's own turn only: if it ran past the expiry, the turn
            # now belongs to another checkout and must stay.
            if self.store.get(turn) == token:
                self.store.delete(turn)
        return {"renewed": bool(previous), **self._hold_view(row, mine)}

    def checkin(self, email: str, file_id: str) -> dict[str, Any]:
        """Release the calling assistant's hold. Only the holder can; the person releases
        any hold on the dashboard."""
        you = _email(email)
        assistant = current_assistant.get()
        mine = _self_addr(you, assistant.grant_id) if assistant is not None else None
        with self._lock:
            row = self._hold_rows(you).get(file_id)
            if row is None:
                return {"file_id": file_id, "released": False}
            if row["holder"] != mine:
                raise MailboxError(
                    "checked_out",
                    "Another assistant holds that item. Only it, or the person on the "
                    "dashboard, can release it.",
                    checkout=self._hold_view(row, mine),
                )
            self.store.hdel(f"bridge:holds:{you}", file_id)
        return {"file_id": file_id, "released": True}

    def list_checkouts(self, email: str) -> dict[str, Any]:
        """Every live hold among this person's assistants, the caller's first."""
        you = _email(email)
        assistant = current_assistant.get()
        mine = _self_addr(you, assistant.grant_id) if assistant is not None else None
        views = [self._hold_view(row, mine) for row in self._hold_rows(you).values()]
        views.sort(key=lambda view: (not view["yours"], view["since"], view["file_id"]))
        return {"checkouts": views, "count": len(views)}

    def has_holds(self, email: str) -> bool:
        """Whether this account has any live hold at all."""
        return bool(self._hold_rows(_email(email)))

    def others_hold(self, email: str, grant_id: str | None) -> bool:
        """Whether an assistant other than this one holds anything (one read; a write
        checks this before it looks up the folders above its target)."""
        you = _email(email)
        mine = _self_addr(you, grant_id) if grant_id else None
        return any(row["holder"] != mine for row in self._hold_rows(you).values())

    def blocking(
        self,
        email: str,
        grant_id: str | None,
        ids: list[str],
        inside: str | None = None,
    ) -> dict[str, Any] | None:
        """The hold of another assistant that stops a write to `ids` (the target, then the
        folders above it), or None. `inside` is a folder about to be trashed: a hold on
        anything in it stops that too."""
        you = _email(email)
        mine = _self_addr(you, grant_id) if grant_id else None
        wanted = set(ids)
        for row in self._hold_rows(you).values():
            if row["holder"] == mine:
                continue
            if row["file_id"] in wanted or (inside is not None and inside in row["chain"]):
                return self._hold_view(row, mine)
        return None

    def owner_holds(self, email: str) -> list[dict[str, Any]]:
        """Dashboard: every live hold of this person's assistants, oldest first."""
        rows = self._hold_rows(_email(email)).values()
        views = [self._hold_view(row, None, owner=True) for row in rows]
        return sorted(views, key=lambda view: (view["since"], view["file_id"]))

    def owner_release(self, email: str, file_id: str) -> bool:
        """Dashboard: the person releases a hold. No tool does this (it refuses any call
        made by an assistant)."""
        if current_assistant.get() is not None:
            raise MailboxError("forbidden", "Only the person can release another's checkout.")
        you = _email(email)
        with self._lock:
            if file_id not in self._hold_rows(you):
                return False
            self.store.hdel(f"bridge:holds:{you}", file_id)
        return True

    def _drop_holds(self, you: str, grant_id: str) -> None:
        """An assistant was disconnected: what it held is free again."""
        mine = _self_addr(you, grant_id)
        with self._lock:
            for file_id, row in self._hold_rows(you).items():
                if row["holder"] == mine:
                    self.store.hdel(f"bridge:holds:{you}", file_id)
