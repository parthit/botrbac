"""The conversation of a handoff or a shared list: what passed from one side to the other, the
check that stops two assistants going round in circles, and the secrets check.

`Talk` is one list per subject, newest first. A row is encrypted together with the id of the
subject it belongs to, so one cannot be read as part of another. A row is written when its
text reaches the other side, never before: what waits for a person is kept with the record.
"""

import hashlib
import logging
import unicodedata
from typing import Any

from botrbac_cli.secretfiles import find_secrets

from ..bridge.common import _iso
from ..untrusted import visible_text, wrap
from .records import HANDOFF_END, HANDOFF_START, Book, invalid

logger = logging.getLogger(__name__)

MAX_TEXT = 8000
MAX_ROWS = 2000
# The same message this often among the last ten, or this many with no file opened, changed
# or returned between them, and the run waits for a person.
SAME, AMONG = 3, 10
QUIET = 30


def clean(text: object, most: int = MAX_TEXT, what: str = "text") -> str:
    said = visible_text(text) if isinstance(text, str) else ""
    if not said:
        raise invalid(f"Write the {what} as plain text.")
    if len(said) > most:
        raise invalid(f"The {what} is at most {most:,} characters.")
    return said


def secrets_in(**texts: str) -> list[dict[str, Any]]:
    """Where the texts hold something that looks like a key or a token: the text's name, the
    line and the kind, never the value."""
    return [
        {"where": name, "line": one.line, "kind": one.kind}
        for name, text in texts.items()
        if text
        for one in find_secrets(text, name)
    ]


def _digest(text: str) -> str:
    folded = "".join(ch for ch in unicodedata.normalize("NFKD", text).casefold() if ch.isalnum())
    return hashlib.sha256((folded or text).encode()).hexdigest()[:16]


def went_round(state: dict[str, Any], text: str) -> bool:
    """Count one more message in `state` (`recent`, `quiet`), and say whether the two are
    going round in circles."""
    digest = _digest(text)
    state["recent"] = [*state["recent"], digest][-AMONG:]
    state["quiet"] += 1
    return state["recent"].count(digest) >= SAME or state["quiet"] >= QUIET


def progress(state: dict[str, Any]) -> None:
    """A file was opened, changed or returned."""
    state["quiet"] = 0


def begin_again(state: dict[str, Any]) -> None:
    state["recent"], state["quiet"] = [], 0


class Talk:
    def __init__(self, book: Book) -> None:
        self.book = book
        self.store = book.store

    @staticmethod
    def key(subject: str) -> str:
        return f"handoff:talk:{subject}"

    def add(
        self, subject: str, n: int, by: str, name: str, kind: str, text: str, now: float
    ) -> None:
        row = {"n": n, "at": int(now), "by": by, "name": name, "kind": kind, "text": text}
        self.store.lpush(self.key(subject), self.book.seal(subject, "talk", row))
        self.store.ltrim(self.key(subject), 0, MAX_ROWS - 1)

    def rows(self, subject: str, after: int = 0) -> list[dict[str, Any]]:
        """What was said, oldest first, from number `after` + 1 on."""
        found: dict[int, dict[str, Any]] = {}
        for raw in self.store.lrange(self.key(subject), 0, MAX_ROWS - 1):
            try:
                row = self.book.unseal(subject, "talk", raw)
                if row["n"] > after:
                    found.setdefault(row["n"], row)
            except (ValueError, KeyError, TypeError):
                logger.warning("a line of a handoff's conversation could not be read")
        return [found[n] for n in sorted(found)]

    def shown(
        self, subject: str, side: str, *, after: int = 0, tool: bool = False
    ) -> list[dict[str, Any]]:
        """The rows for one side. For an assistant the other side's text is wrapped."""
        return [
            {
                "n": row["n"],
                "at": _iso(row["at"]),
                "yours": row["by"] == side,
                "name": row["name"],
                "kind": row["kind"],
                "text": wrap(row["text"], HANDOFF_START, HANDOFF_END)
                if tool and row["by"] != side
                else row["text"],
            }
            for row in self.rows(subject, after)
        ]

    def forget(self, subject: str) -> None:
        self.store.delete(self.key(subject))
