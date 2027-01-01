"""Each connected computer's public sealing key: what a handoff to it is sealed to.

The computer makes the pair and keeps the private half (`botrbac_cli.identity`). It registers
the public half once, in a request signed with its own key, so a copied access token cannot
put another key there. Like the signing key it is never replaced: a new login is a new
computer. Disconnecting the computer deletes it.

Whoever can write to this store together with ENCRYPTION_KEY can still swap a key. That is why
two people compare words on their own screens (`botrbac_cli/handoffs/words.py`).

`read` and `of_person` do not ask who wants to know: the caller checks. `read_for` does ask,
through `may_read`: the person's own computers unless something widens it (a handoff between
the two).
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from botrbac_cli.handoffs.seal import SealError, sealing_public

from ..jsontext import json_object
from ..store.protocol import read_many
from .device import KEY_TTL, SEALING_KEY, Terminal, Terminals


class KeyRefused(Exception):
    """A key that is not registered: the code and status to answer."""

    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.code = code
        self.status = status


def same_person(caller: Terminal, other: Terminal) -> bool:
    return caller.email == other.email


@dataclass
class SealingKeys:
    store: Any
    terminals: Terminals
    # May `caller` have `other`'s public keys? Asked on every read by the route.
    may_read: Callable[[Terminal, Terminal], bool] = field(default=same_person)

    def register(self, terminal: Terminal, key: Any) -> bool:
        """True when the key was added, False when this very key was there already. The
        request must have been signed by the terminal (the route checks that)."""
        try:
            sealing_public(key)
        except SealError:
            raise KeyRefused("invalid_key", 400) from None
        name = SEALING_KEY.format(terminal_id=terminal.id)
        record = {
            "email": terminal.email,
            "terminal_id": terminal.id,
            "key": key,
            "at": int(self.terminals.clock()),
        }
        added = self.store.set_if_absent(name, json.dumps(record), ex=KEY_TTL)
        # Disconnected while this ran: revoke() may have looked for the key too early.
        if self.terminals.connected(terminal.id) is None:
            self.store.delete(name)
            raise KeyRefused("invalid_token", 401)
        if added:
            return True
        if self._key(terminal, self.store.get(name)) != key:
            raise KeyRefused("sealing_key_taken", 409)
        return False

    @staticmethod
    def _key(terminal: Terminal, raw: str | None) -> str | None:
        """The key in a stored record, if the record is this computer's."""
        try:
            record = json_object(raw or "{}")
        except ValueError:
            return None
        mine = record.get("terminal_id") == terminal.id and record.get("email") == terminal.email
        key = record.get("key")
        return key if mine and isinstance(key, str) else None

    def _public(self, terminal: Terminal) -> dict[str, Any] | None:
        raw, sign_key = read_many(
            self.store,
            [
                (SEALING_KEY.format(terminal_id=terminal.id), None),
                (self.terminals.signing_key_name(terminal.id), None),
            ],
        )
        key = self._key(terminal, raw)
        if key is None or not sign_key:
            return None
        return {
            "email": terminal.email,
            "id": terminal.id,
            "name": terminal.name,
            "seal_key": key,
            "sign_key": sign_key,
        }

    def read(self, terminal_id: str) -> dict[str, Any] | None:
        """{email, id, name, seal_key, sign_key} of a connected computer, or None. No check of
        who asks: use `read_for` for a request."""
        terminal = self.terminals.connected(terminal_id)
        return self._public(terminal) if terminal is not None else None

    def of_person(self, email: str) -> list[dict[str, Any]]:
        """The same for each of one person's computers that has a sealing key."""
        return [row for t in self.terminals.for_person(email) if (row := self._public(t))]

    def read_for(self, caller: Terminal, terminal_id: str) -> dict[str, Any] | None:
        """`read` for a request from `caller`. The answer is the same None for a computer that
        is not there, has no key, or is not theirs to know about."""
        other = self.terminals.connected(terminal_id)
        if other is None or not self.may_read(caller, other):
            return None
        return self._public(other)
