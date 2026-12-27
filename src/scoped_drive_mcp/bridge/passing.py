"""Files passed with a message: naming a file in `file_ids` lets the assistant that gets
the message open it.

It only matters for a reader limited to a file list (a named role): one on plain `/mcp`
already reaches everything on its owner's Allowed list. What is passed:

- a file, never a folder, that the sender could open itself in the call that sent it.
  Something it was only passed cannot be passed on;
- to read, at any access level. Nothing here lets the reader change it;
- for as long as the message is kept, the pairing and its passing are on, and the file is
  on its owner's Allowed list (checked again on each read: server.py).

The person can turn passing off for a pairing, and on again, on the dashboard only
(`set_passing`). It is on until they do. The choice is in the signed link record, with an id
that is new each time it is turned on. A message notes the id it was sent under, so turning
passing off ends what was passed, and turning it on again brings none of that back.

The signed message says what it passed (`passed`). A small signed record per reader and
file points to that message, so a read finds it without going through the mail.
"""

import json
import threading
from collections.abc import Callable
from typing import Any

from ..jsontext import json_object
from ..store import KeyValueStore
from .common import (
    Access,
    MailboxError,
    _email,
    _id,
    _self_addr,
    current_assistant,
    no_such_pairing,
    split_address,
)


def _key(address: str, file_id: str) -> str:
    return f"bridge:passed:{address}:{file_id}"


def passing_period(link: dict[str, Any]) -> str | None:
    """The id of the time passing has been on for this pairing: "" when it was never turned
    off, None when it is off. A value that is not one of ours is off."""
    if "passing" not in link:
        return ""
    value = link["passing"]
    return value if isinstance(value, str) and value else None


class PassingMixin:
    # Set by `Mailbox.__init__` (mailbox.py).
    store: KeyValueStore
    _lock: threading.Lock
    access_of: Callable[[str], Access | None] | None
    # Whether the assistant making this call can open the file itself. Unset: nothing passes.
    can_open: Callable[[str], bool] | None
    # Told of each file passed (tools/mailbox.py writes the audit line): (file_id, reader).
    on_passed: Callable[[str, str], None] | None
    # From the other mixins.
    _now: Callable[[], float]
    _stamp: Callable[[Any], float]
    _message: Callable[[str], dict[str, Any] | None]
    _link: Callable[[str], dict[str, Any] | None]
    _status: Callable[[dict[str, Any]], str]
    _require_party: Callable[[str, str], dict[str, Any]]

    def set_passing(self, email: str, link_id: str, on: bool) -> dict[str, Any]:
        """Dashboard only: whether the two assistants of this pairing may pass each other
        files. Off ends what was already passed on it, for good."""
        you = _email(email)
        if current_assistant.get() is not None:
            raise MailboxError(
                "permission_denied", "Only the human can change this, on the dashboard."
            )
        replace = getattr(self.store, "replace", None) or self.store.swap
        with self._lock:
            for _attempt in range(4):
                raw = self.store.get(f"bridge:link:{link_id}")
                link = self._require_party(you, link_id)
                if not link.get("same_account") or you != link["email_a"]:
                    raise MailboxError("not_found", no_such_pairing())
                if self._status(link) != "active":
                    raise MailboxError(
                        "invalid_state", "Approve the pairing first.", link_id=link_id
                    )
                if (passing_period(link) is not None) == on:
                    return {"link_id": link_id, "passing": on}
                # From the same read as the swap, so no other change to the record is lost.
                changed = {**json_object(raw or "{}"), "passing": _id("pass") if on else False}
                if raw and replace(f"bridge:link:{link_id}", raw, json.dumps(changed)):
                    return {"link_id": link_id, "passing": on}
        raise MailboxError("retry", "That pairing was just changed. Try again.")

    def _choose_passed(self, message: dict[str, Any]) -> None:
        """Before a message is saved: note on it which of its files the reader may open."""
        for name in ("passed", "passed_in", "passing_off"):
            message.pop(name, None)
        ids = message.get("file_ids")
        owner, grant_id = split_address(str(message["to"]))
        sender_owner, sender_grant = split_address(str(message["from"]))
        if not ids or self.can_open is None or self.access_of is None:
            return
        if not grant_id or not sender_grant or owner != sender_owner:
            return
        access = self.access_of(grant_id)
        if access is None or access.agent_role is None:
            # Not limited to a file list: it reaches the whole Allowed list already.
            return
        link = self._link(str(message["link_id"]))
        period = passing_period(link) if link is not None else None
        if period is None:
            message["passing_off"] = True
            return
        passed = [file_id for file_id in ids if self.can_open(file_id)]
        if passed:
            message["passed"] = passed
            message["passed_in"] = period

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
        if link is None or not link.get("same_account") or self._status(link) != "active":
            return False
        period = passing_period(link)
        return period is not None and period == message.get("passed_in")
