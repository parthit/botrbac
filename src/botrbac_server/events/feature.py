"""The parts of `events/`, put together. `server.py` makes one `Events` and gives the rest of
the server its `emit` and `runner`."""

import time
from collections.abc import Callable, Iterable
from typing import Any

from ..audit import app_tag, token_tag
from ..auth import Principal
from ..store import KeyValueStore
from ..wake import WakeSettings
from .due import HeldWakes, Runner
from .log import ASKED, EVENTS, EventLog, may_receive
from .webhooks import Webhooks

# How long after its last question an app still counts as listening, on its person's page.
POLLED_FOR = 3600


class Events:
    def __init__(
        self,
        root: KeyValueStore,
        store_for: Callable[[str], KeyValueStore],
        *,
        known: Callable[[str], bool],
        key: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.log = EventLog(store_for, key, clock)
        self.runner = Runner(root, known, clock)
        # None on a server without connected apps or without ENCRYPTION_KEY.
        self.webhooks: Webhooks | None = None
        # Whether this server has a tool. Set once the tools are there.
        self.offered: Callable[[str], bool] = lambda _tool: False

        # Whether any app of this person ever asked for webhooks: their pages look only then.
        self.uses_webhooks: Callable[[str], bool] = lambda _email: True

    @property
    def emit(self) -> Callable[..., None]:
        """`Emit` in events/__init__.py."""
        return self.log.emit

    def use_webhooks(
        self,
        encryption_key: str,
        wake: WakeSettings,
        principal_of: Callable[[str], Principal | None],
        base_url: str,
    ) -> Webhooks:
        self.webhooks = Webhooks(
            self.log,
            encryption_key,
            wake,
            principal_of=principal_of,
            offered=lambda tool: self.offered(tool),
            watch=self.runner.watch,
            base_url=base_url,
        )
        self.log.on_event = self.webhooks.on_event
        self.runner.register(self.webhooks)
        return self.webhooks

    def share_wakes(self, mailbox: Any) -> None:
        """Let the mailbox's wake-ups and mail events wake an assistant once between them."""
        held = HeldWakes(self.log, mailbox.wake_mark, mailbox.wake_late, self.runner.watch)
        mailbox.told = held.told
        mailbox.choose = held.choose
        self.runner.register(held)
        if self.webhooks is not None:
            held.heard_by = self.webhooks.heard_by
            held.may_hear = self.webhooks.may_hear
            self.webhooks.claim_mark = mailbox.claim_wake
            self.webhooks.end_mark = mailbox.end_wake

    def names_for(self, principal: Principal) -> list[str]:
        """The events this caller may hear of here."""
        return [
            name
            for name, kind in EVENTS.items()
            if self.offered(kind.tool) and may_receive(principal, name)
        ]

    # --- access requests -------------------------------------------------------------------

    def asked(self, email: str, request: Any) -> None:
        """An assistant's request waits for the person."""
        self._about(email, ASKED, request, "asked")

    def answered(self, email: str, request: Any) -> None:
        """The person approved or denied a request."""
        self._about(email, f"access.{request.status}", request, str(request.status))

    def _about(self, email: str, name: str, request: Any, what: str) -> None:
        # A request keeps its app's tag, or the name of the API token that asked.
        tag = request.app or token_tag(str(request.token_name))
        self.log.add(email, name, request.id, tag=tag, once=f"{request.id}:{what}")

    # --- a person's page -------------------------------------------------------------------

    def _shown(self, email: str) -> Webhooks | None:
        return self.webhooks if self.webhooks and self.uses_webhooks(email) else None

    def subscriptions(self, email: str) -> list[dict[str, Any]]:
        return (
            self.webhooks.subscriptions(email)
            if self.webhooks and self.uses_webhooks(email)
            else []
        )

    def polls(self, email: str, grants: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
        """Dashboard: the events each connected app asked for in the last hour, by its grant.
        A poll leaves nothing to end: it stops with the app's switch or its connection."""
        of = {app_tag(grant): grant for grant in grants}
        found: dict[str, list[dict[str, Any]]] = {}
        now = self.log.clock()
        for tag, name, at in sorted(self.log.heard_from(email)):
            if tag in of and name in EVENTS and at > now - POLLED_FOR:
                row = {"event": name, "title": EVENTS[name].title, "at": at}
                found.setdefault(of[tag], []).append(row)
        return found

    def end(self, email: str, sub_id: str) -> bool:
        return self.webhooks.end(email, sub_id) if self.webhooks else False

    def host_asks(self, email: str) -> list[dict[str, Any]]:
        shown = self._shown(email)
        return shown.host_asks(email) if shown else []

    def host_notes(self, email: str) -> list[dict[str, Any]]:
        return (
            self.webhooks.host_notes(email) if self.webhooks and self.uses_webhooks(email) else []
        )

    def decide_host(self, email: str, grant: str, ask_id: str, approve: bool) -> bool:
        return bool(self.webhooks and self.webhooks.decide_host(email, grant, ask_id, approve))

    def forget_app(self, email: str, grant: str) -> None:
        """An app was disconnected."""
        self.log.forget_listener(email, app_tag(grant))
        if self.webhooks is not None:
            self.webhooks.forget_app(email, grant)
