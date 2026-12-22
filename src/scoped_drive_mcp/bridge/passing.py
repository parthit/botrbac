"""Files passed with a message: naming a file in `file_ids` lets the assistant that gets
the message open it.

It only matters for a reader limited to a file list (a named role): one on plain `/mcp`
already reaches everything on its owner's Allowed list. What is passed:

- a file, never a folder, that the sender could open itself in the call that sent it.
  Something it was only passed cannot be passed on;
- to read, at any access level. Nothing here lets the reader change it;
- for as long as the message is kept, the pairing is on, and the file is on its owner's
  Allowed list (checked again on each read: server.py).

The signed message says what it passed (`passed`). A small signed record per reader and
file points to that message, so a read finds it without going through the mail.
"""

import json
from collections.abc import Callable
from typing import Any

from ..store import KeyValueStore
from .common import Access, _self_addr


def _key(address: str, file_id: str) -> str:
    return f"bridge:passed:{address}:{file_id}"


class PassingMixin:
    # Set by `Mailbox.__init__` (mailbox.py).
    store: KeyValueStore
    access_of: Callable[[str], Access | None] | None
    # Whether the assistant making this call can open the file itself. Unset: nothing passes.
    can_open: Callable[[str], bool] | None
    # Told of each file passed (tools/mailbox.py writes the audit line): (file_id, reader).
    on_passed: Callable[[str, str], None] | None
    # From the other mixins.
    _now: Callable[[], float]
    _stamp: Callable[[str], float]
    _message: Callable[[str], dict[str, Any] | None]
    _link: Callable[[str], dict[str, Any] | None]
    _status: Callable[[dict[str, Any]], str]

    def _choose_passed(self, message: dict[str, Any]) -> None:
        """Before a message is saved: note on it which of its files the reader may open."""
        message.pop("passed", None)
        ids = message.get("file_ids")
        owner, sep, grant_id = str(message["to"]).partition("#")
        sender_owner, sender_sep, _grant = str(message["from"]).partition("#")
        if not ids or self.can_open is None or self.access_of is None:
            return
        if not sep or not sender_sep or owner != sender_owner:
            return
        access = self.access_of(grant_id)
        if access is None or access.agent_role is None:
            # Not limited to a file list: it reaches the whole Allowed list already.
            return
        passed = [file_id for file_id in ids if self.can_open(file_id)]
        if passed:
            message["passed"] = passed

    def _save_passed(self, message: dict[str, Any]) -> None:
        """After a message is saved, and before the reader is told of it."""
        remaining = max(int(self._stamp(message["expires_at"]) - self._now()), 1)
        record = json.dumps({"to": message["to"], "msg_id": message["msg_id"]})
        for file_id in message.get("passed") or []:
            self.store.set(_key(str(message["to"]), file_id), record, ex=remaining)
            if self.on_passed is not None:
                self.on_passed(file_id, str(message["to"]))

    def was_passed(self, email: str, grant_id: str, file_id: str) -> bool:
        """Whether a message that still stands passed this file to this assistant."""
        reader = _self_addr(email.strip().lower(), grant_id)
        raw = self.store.get(_key(reader, file_id))
        try:
            record = json.loads(raw) if raw else None
        except ValueError:
            return False
        if not isinstance(record, dict) or record.get("to") != reader:
            return False
        message = self._message(str(record.get("msg_id")))
        if (
            message is None
            or message["to"] != reader
            or file_id not in (message.get("passed") or [])
        ):
            return False
        link = self._link(str(message["link_id"]))
        return bool(link and link.get("same_account") and self._status(link) == "active")
