"""The `Mailbox` class: the constructor, the clock, and the five parts put together.

Pairing, mail, working together (collab.py), plans and wake-up webhooks each live in their own
module as a mixin. They are one object on purpose: they share one store, one lock and
one clock, and they call each other's methods through `self` (each mixin lists what it
borrows).
"""

import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..events import Emit
from ..store import KeyValueStore, purpose_fernet
from ..wake import WakeSettings
from .attachments import AttachmentMixin, AttachmentRights
from .collab import CollabMixin
from .common import Access, _iso
from .holds import HoldsMixin
from .mail import MailMixin
from .pairing import PairingMixin
from .passing import PassingMixin
from .plans import PlansMixin
from .webhooks import WebhookMixin


class Mailbox(
    PairingMixin,
    MailMixin,
    CollabMixin,
    PlansMixin,
    HoldsMixin,
    WebhookMixin,
    AttachmentMixin,
    PassingMixin,
):
    def __init__(
        self,
        store: KeyValueStore,
        base_url: str = "",
        clock: Any = None,
        encryption_key: str | None = None,
        wake: WakeSettings | None = None,
        strict: bool = False,
    ) -> None:
        self.store = store
        # REQUIRE_SIGNED_RECORDS is on: an approval has to name the person who joined.
        self.strict = strict
        self.base_url = base_url.rstrip("/")
        self.clock = clock or time.time
        self._lock = threading.Lock()
        # A request's state changes under its own lock (collab.py `_apply_task`).
        self._task_lock = threading.Lock()
        # check_messages(wait_seconds=…) sleeps between looks; tests replace this.
        self._sleep: Callable[[float], None] = time.sleep
        # Mail has its own key, derived from ENCRYPTION_KEY. The Drive sign-in vault uses
        # ENCRYPTION_KEY itself, so with one shared key a message body swapped in the
        # store for a vault record would be decrypted and shown, and a message could be
        # written that the vault accepts.
        self._fernet = purpose_fernet(encryption_key, "mailbox") if encryption_key else None
        # Attachments have their own key too (attachments.py).
        self._att_fernet = (
            purpose_fernet(encryption_key, "mailbox-attachments") if encryption_key else None
        )
        # Told of every attachment sent, read or refused (tools/mailbox.py writes the audit
        # line): (action, decision, reason, fields).
        self.on_attachment_event: Callable[[str, str, str, dict[str, str | None]], None] | None = (
            None
        )
        # What a connected app may do now (level, named role, parts switched on), from its
        # grant, or None once it is gone. server.py always sets it when apps can connect.
        # Without it there are no grants, and nothing to compare (collab.py `_covered`).
        self.access_of: Callable[[str], Access | None] | None = None
        # The rights a download link's reader has now (attachments.py `open_download`).
        self.reader_rights: Callable[[str, str | None], AttachmentRights | None] | None = None
        # Files passed with a message (passing.py). server.py sets the first, tools/mailbox.py
        # the second.
        self.can_open: Callable[[str], bool] | None = None
        self.on_passed: Callable[[str, str], None] | None = None
        self.wake = wake or WakeSettings()
        # Reports new mail and plan turns as events, and says who hears of them that way.
        # server.py sets them, unless events are off. `choose` picks the one event that tells
        # of a message when a plan's event says the same.
        self.emit: Emit | None = None
        self.told: Callable[[str, str, str, str], str | None] | None = None
        self.choose: Callable[[str, str, tuple[str, ...]], str] | None = None
        # Called with (a, b) when two people stop being paired, so each person's Sharing
        # list stops naming the other: re-pairing later must not bring that access back.
        self.on_unpaired: Callable[[str, str], None] | None = None
        # Called with (link_id, the two people) whenever a pairing of two people ends: its
        # questions (asks.py) go with it.
        self.on_link_ended: Callable[[str, tuple[str, str]], None] | None = None
        # How long the leases of a person's assistants last, in minutes (tasks.py). None:
        # leases.LEASE_MINUTES.
        self.lease_minutes: Callable[[str], int] | None = None
        # Told that something of this person's will come due (a step's lease).
        self.on_waiting: Callable[[str], None] | None = None

    def _now(self) -> float:
        return float(self.clock())

    def _iso(self, at: float | None = None) -> str:
        return _iso(self._now() if at is None else at)

    def _stamp(self, value: Any) -> float:
        """`value` as seconds. A stamp that cannot be read is one long past, so a damaged
        record has run out: it never lasts for ever, and it takes no page down."""
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, TypeError, OverflowError):
            return 0.0
