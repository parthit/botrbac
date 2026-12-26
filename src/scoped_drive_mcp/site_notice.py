"""One short message from the admin to everyone, for when something is wrong or planned.

Written on /admin, shown on every signed-in person's Overview and on the public /status
page. Plain text: the pages escape it, and nothing in it becomes a link or markup. The
record is signed like the allowlist (store/wrappers.py), so writing to the database is not
enough to put words on everyone's pages.
"""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from .store import KeyValueStore, utc_now

logger = logging.getLogger(__name__)

NOTICE_KEY = "site:notice"
NOTICE_MAX = 500
# How long one server copy goes on showing what it last read. The page that sets a notice
# forgets it at once; other copies follow within this many seconds.
_KEEP = 20.0


@dataclass(frozen=True)
class Notice:
    text: str
    at: str


def clean_notice(raw: object) -> str:
    """One paragraph, without control characters, cut to NOTICE_MAX."""
    text = " ".join(str(raw or "").split())
    text = "".join(ch for ch in text if ch.isprintable())
    return text[:NOTICE_MAX].rstrip()


class SiteNotice:
    """`store` is the whole server's store, not one person's."""

    def __init__(self, store: KeyValueStore, clock: Callable[[], float] = time.monotonic):
        self.store = store
        self.clock = clock
        self._seen: tuple[float, Notice | None] | None = None

    def current(self) -> Notice | None:
        """The notice, or None. A store that cannot be read shows none: this must not
        stop the page it is on."""
        now = self.clock()
        if self._seen is not None and now - self._seen[0] < _KEEP:
            return self._seen[1]
        try:
            raw = self.store.get(NOTICE_KEY)
            data = json.loads(raw) if raw else None
        except Exception as exc:  # noqa: BLE001 - any failure means no notice to show
            logger.warning("the site notice could not be read (%s)", type(exc).__name__)
            return self._seen[1] if self._seen is not None else None
        notice = None
        if isinstance(data, dict) and clean_notice(data.get("text")):
            notice = Notice(clean_notice(data["text"]), str(data.get("at") or ""))
        self._seen = (now, notice)
        return notice

    def post(self, text: str) -> Notice | None:
        """Put `text` up, or take the notice down when there is none in it."""
        cleaned = clean_notice(text)
        notice = Notice(cleaned, utc_now()) if cleaned else None
        if notice is None:
            self.store.delete(NOTICE_KEY)
        else:
            self.store.set(NOTICE_KEY, json.dumps({"text": notice.text, "at": notice.at}))
        self._seen = (self.clock(), notice)
        return notice
