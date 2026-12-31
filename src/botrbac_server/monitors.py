"""Watches: an assistant is told when a file changed, or when mail came in under a label or
in a folder. The event carries the watch's id and nothing else.

A watch reaches nothing its assistant does not. Every look goes through the service's own check of
what the person allowed, as that assistant, with the level, switches and hours it has at
that moment. When the item is no longer allowed the watch stops for good, and says so. What
comes back is only a mark that changes with the item (when it was last edited, which message is
newest); no text is fetched. There is no way to watch an address on the web.

As with alarms (clocks.py), a look happens when the assistant polls or the server ticks.
"""

import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, ClassVar

from .agent_roles import current_agent_role
from .audit import audit
from .auth import Principal, current_principal
from .bridge.common import _id, _iso
from .clocks import MAX_NOTE, OwnRecords, Record, refuse
from .external import acting_as
from .policy import PayloadToolError, may_call, may_call_now
from .scope import ForbiddenError, InvalidInputError
from .store.change import KeepsChangingError

logger = logging.getLogger(__name__)

MOST_WATCHES = 20
LOOK_EVERY = 5 * 60
MAX_ITEM = 1024
# The tool a watch needs its assistant to be allowed.
WATCH_TOOL = "watch_item"

FILE, MAIL = "file.changed", "message.arrived"
# What the services answer for an item that is not on the person's list (any more).
_NOT_ALLOWED = (
    "not_allowed",
    "onedrive_not_allowed",
    "gmail_not_allowed",
    "outlook_not_allowed",
)


@dataclass(frozen=True)
class Source:
    """One service that can be watched. `look` makes the service's own allowlist check and
    answers the item's mark, or raises the service's own refusal. `tool` is the reading tool
    whose level, switch and hours count."""

    event: str
    tool: str
    look: Callable[[str], str]


class Monitors(OwnRecords):
    """Everybody's watches (events.Due)."""

    key = "monitors"
    id_start = "wch"
    what = "watch"
    many = "watches"
    most = MOST_WATCHES
    list_tool = "list_watches"
    events = frozenset({FILE, MAIL})
    shape: ClassVar[dict[str, Any]] = {
        "service": str, "item": str, "seen": str, "next": float, "stopped": str | None,
    }  # fmt: skip

    def __init__(
        self,
        *args: Any,
        sources: Mapping[str, Source],
        principal_now: Callable[[str], Principal | None] = lambda _grant: None,
        **more: Any,
    ) -> None:
        super().__init__(*args, **more)
        self.sources = sources
        # Who a connected app is at this moment (McpOAuth.principal_now).
        self.principal_now = principal_now

    def watch(self, email: str, service: str, item: str, note: str | None = None) -> dict[str, Any]:
        """Watch one item the caller can open now. The service's own refusal goes out as it
        is, so an item that is not allowed is asked for in the ordinary way."""
        grant, name = self._caller(email)
        source = self.sources.get(service)
        if source is None:
            there = ", ".join(sorted(self.sources)) or "none on this server"
            raise refuse(f"service must be one of: {there}.")
        text = (note or "").strip()
        if len(text) > MAX_NOTE or "\x00" in text:
            raise refuse(f"note is at most {MAX_NOTE} characters.")
        wanted = (item or "").strip()
        if not wanted or len(wanted) > MAX_ITEM or "://" in wanted:
            raise refuse("item must be the id of an item you were allowed, not an address.")
        if not may_call_now(current_principal.get(), source.tool):
            raise refuse(
                f"You cannot use {service} now, so you cannot watch it. Your human sets that on "
                "your card on the Connections page.",
                "forbidden",
            )
        now = self.clock()
        record: Record = {
            "id": _id(self.id_start),
            "grant": grant,
            "name": name,
            "note": self._seal(text) if text else "",
            "service": service,
            "item": wanted,
            "seen": source.look(wanted),
            "next": now + LOOK_EVERY,
            "paused": False,
            "stopped": None,
            "last": None,
            "told": None,
            "created_at": now,
        }
        with acting_as(email):
            self._add(email, record)
        return self._view(record)

    def _view(self, record: Record) -> dict[str, Any]:
        view = {**super()._view(record), "service": record["service"], "item": record["item"]}
        if record["last"] is not None:
            view["last_change"] = _iso(record["last"])
        if record["stopped"]:
            view["stopped"] = record["stopped"]
        else:
            view["next_look"] = _iso(record["next"])
        return view

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        """Look at what is due (events.Due), each at most every LOOK_EVERY."""
        waits = False

        def take(record: Record) -> bool:
            # The right to this look goes to whoever moves the time on.
            if record["paused"] or record["stopped"] or record["next"] > now:
                return False
            record["next"] = now + LOOK_EVERY
            return True

        with acting_as(email):
            for one, record in self._all().items():
                if record["stopped"]:
                    continue
                waits = True
                if grant is not None and record["grant"] != grant:
                    continue
                if self.clock() >= deadline:
                    break
                try:
                    if record["next"] <= now and self._change(one, take) is not None:
                        record = self._look(record, now) or record
                except KeepsChangingError:
                    continue  # others are looking at it
                self._tell(email, self.sources[record["service"]].event, record)
        return waits

    def _look(self, record: Record, now: float) -> Record | None:
        """Look at one item as its assistant. Answers the record if that changed it."""
        source = self.sources[record["service"]]
        who = self.principal_now(record["grant"])
        if who is None or not may_call(who, WATCH_TOOL) or not may_call(who, source.tool):
            return self._stop(record, "This assistant may not use it any more.")
        if not may_call_now(who, WATCH_TOOL) or not may_call_now(who, source.tool):
            return None  # outside its hours: looked at again when they open
        try:
            with _as_app(who):
                mark = source.look(record["item"])
        except ForbiddenError:
            return self._stop(record, "The item is not allowed any more, or is gone.")
        except InvalidInputError:
            return self._stop(record, "The item cannot be watched.")
        except PayloadToolError as exc:
            if exc.payload.get("error") in _NOT_ALLOWED:
                return self._stop(record, "The item is not allowed any more, or is gone.")
            return None  # the service is not connected or did not answer: tried again later
        except Exception:
            logger.warning("a watched item could not be looked at", exc_info=True)
            return None

        def changed(stored: Record) -> bool:
            if stored["stopped"] or not _is_news(source.event, stored["seen"], mark):
                return False
            stored.update(seen=mark, last=now)
            return True

        return self._change(record["id"], changed)

    def _stop(self, record: Record, why: str) -> Record | None:
        def edit(stored: Record) -> bool:
            stored["stopped"] = why
            return True

        audit(
            tool=WATCH_TOOL,
            decision="deny",
            reason=f"watch stopped: {why}",
            token_name=record["name"],
            role=None,
            watch_id=record["id"],
        )
        return self._change(record["id"], edit)


def _is_news(event: str, seen: str, mark: str) -> bool:
    """Whether `mark` says something new happened. For mail (`<when> <id>`) only a message
    newer than the last one does: deleting the newest shows an older one."""
    if not mark or mark == seen:
        return False
    if event != MAIL:
        return True
    then, now = seen.partition(" ")[0], mark.partition(" ")[0]
    # Gmail's times are numbers and Outlook's are ISO text: both sort by length, then text.
    return (len(now), now) >= (len(then), then)


@contextmanager
def _as_app(who: Principal) -> Iterator[None]:
    """Do something as one connected app, outside a call of its own."""
    principal, role = current_principal.set(who), current_agent_role.set(None)
    try:
        yield
    finally:
        current_agent_role.reset(role)
        current_principal.reset(principal)
