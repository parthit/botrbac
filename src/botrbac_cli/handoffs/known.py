"""The other computers' keys this one has met, and what stops when one changes.

The website says which keys a person's computer has. It is believed once, and only as far as
the person is told: until the words (words.py) were compared, `check` answers False and the
command says so. From then on this computer remembers the key itself:

- the same person and computer with another key: `KeyStopped`, with the old and new words;
- a computer already met, now said to be another person's: `KeyStopped`, whatever its key;
- another computer of a person already met: `KeyStopped` too. Otherwise a website that wants
  in the middle would not swap the key, it would invent a second laptop.

`accept`, by a person who compared the words, is the only way on (`botrbac handoff keys
accept`). A check that stops writes nothing.

With nobody at the keyboard, work is taken from (or sent to) a computer only when its words were
compared and a person here also said so for that computer (`let`, `botrbac handoff keys allow`).
What the website says is never enough for that. A changed key takes both away.

`open_next` opens a box and remembers that it did: each box of a handoff opens once, in order,
so one that comes twice, late, or after a missing one is refused. The talk of a handoff (`talk`)
is counted apart from its work. One may be missing before a message, which the caller says; twice
or late is refused there too.

Both files are in botrbac's own folder, which agents may not write to (protect.py). A damaged
one stops everything here: read as empty, it would forget what was compared.
"""

import time
from collections.abc import Callable
from typing import Any

from .. import state
from .seal import Computer, Own, Place, SealError, open_sealed
from .words import show, words

KEYS_FILE = "handoff_keys.json"
OPENED_FILE = "handoff_opened.json"


class KeyStopped(Exception):
    """Sending and opening stop here until a person accepts `them`."""

    def __init__(self, own: Computer, them: Computer, before: Computer):
        self.them = them
        self.before = before
        self.changed = before.id == them.id
        moved = self.changed and before.email != them.email
        self.old_words = words(own, before)
        self.new_words = words(own, them)
        if moved:
            what = (
                f"The computer {them.id} was {before.email}'s, and the website now says it is "
                f"{them.email}'s. A computer keeps its owner, so someone may be in between."
            )
        elif self.changed:
            what = (
                f"The key of {them.email}'s computer {them.id} has changed. A computer keeps its "
                "key, so someone may be in between."
            )
        else:
            what = (
                f"This is another computer of {them.email} ({them.id}), with a key of its own. "
                "They may have a new one, or someone may be in between."
            )
        super().__init__(
            f"Stopped: {what}\nNothing was sent or opened.\n"
            f"Words before:\n{show(self.old_words)}\nWords now:\n{show(self.new_words)}\n"
            f"Ask {them.email}, in person or on a call, for the words on their screen "
            f"(botrbac handoff keys show {own.id}). Only if all twelve are the words now, run: "
            f"botrbac handoff keys accept {them.id}"
        )


class Replayed(SealError):
    """A box that was opened before, or is not the next one."""


def _name(them: Computer) -> str:
    return f"{them.email} {them.id}"


def _computer(name: str, row: Any) -> Computer:
    try:
        email, _, computer = name.partition(" ")
        if not isinstance(row["compared"], bool):
            raise ValueError
        return Computer(email, computer, row["seal_key"], row["sign_key"])
    except (KeyError, TypeError, ValueError):
        raise state.Damaged(KEYS_FILE, "one of its computers is not as botrbac wrote it") from None


def remembered() -> list[tuple[Computer, bool]]:
    """(computer, compared) for every key kept here."""
    state.require_intact(KEYS_FILE)
    rows = state.read_json(KEYS_FILE, {})
    return [(_computer(name, row), row["compared"]) for name, row in rows.items()]


def _save(them: Computer, compared: bool) -> None:
    row = {
        "seal_key": them.seal_key,
        "sign_key": them.sign_key,
        "compared": compared,
        "at": int(time.time()),
    }
    state.update_json(KEYS_FILE, lambda rows: rows.update({_name(them): row}))


def check(own: Computer, them: Computer) -> bool:
    """Call this before every `seal` to `them` and every opening from them.

    True: the words were compared. False: they were not yet, so say so; the key is remembered
    from now on. Raises KeyStopped when it is not the key, or the computer, met before."""
    if own.id == them.id:
        raise SealError("this is this computer's own key")
    answer: list[bool] = []

    def look(rows: dict[str, Any]) -> None:
        met = [(_computer(name, row), row["compared"]) for name, row in rows.items()]
        # The same person, or the same computer: either way it has to be exactly one met before.
        theirs = {c: yes for c, yes in met if c.email == them.email or c.id == them.id}
        if theirs and them not in theirs:
            same = [c for c in theirs if c.id == them.id]
            raise KeyStopped(own, them, (same or list(theirs))[0])
        if not theirs:
            _save(them, compared=False)  # part of this same update
        answer.append(theirs.get(them, False))

    state.require_intact(KEYS_FILE)
    state.update_json(KEYS_FILE, look)
    if not answer:  # damaged a moment ago: never read as "nobody met yet"
        raise state.Damaged(KEYS_FILE, "it changed while it was read")
    return answer[0]


def accept(own: Computer, them: Computer) -> None:
    """Remember `them` as compared. Only after a person said that the words
    `words(own, them)` are the ones on the other screen: pass the very computer they were
    shown for, never one asked for again."""
    if own.id == them.id:
        raise SealError("this is this computer's own key")
    state.require_intact(KEYS_FILE)

    def forget(rows: dict[str, Any]) -> None:
        """What was said of this computer before, under whichever address."""
        for name in [n for n in rows if n.endswith(f" {them.id}")]:
            del rows[name]
        _save(them, compared=True)  # part of this same update

    state.update_json(KEYS_FILE, forget)


def let(them: Computer, yes: bool) -> None:
    """Whether agents here may take handoffs from `them` with nobody at the keyboard. Only after
    a person said so there. `them` must be a computer whose words were compared."""
    state.require_intact(KEYS_FILE)
    done: list[bool] = []

    def change(rows: dict[str, Any]) -> None:
        row = rows.get(_name(them))
        if row and _computer(_name(them), row) == them and row["compared"] is True:
            row["let"] = yes
            done.append(True)

    state.update_json(KEYS_FILE, change)
    if not done:
        raise SealError("the words were not compared with this computer yet")


def let_in() -> list[Computer]:
    """The computers `let` said yes to, with the keys that were compared."""
    state.require_intact(KEYS_FILE)
    rows = state.read_json(KEYS_FILE, {})
    return [
        _computer(name, row)
        for name, row in rows.items()
        if row["compared"] is True and row.get("let") is True
    ]


def open_next(
    box: str,
    place: Place,
    own: Own,
    sender: Computer,
    keep: Callable[[bytes], None] | None = None,
    talk: bool = False,
) -> bytes:
    """`open_sealed`, once: `place` must be the next box of its handoff, turn and direction,
    and a turn that is over does not come back. `keep` stores what was in it; only when that
    worked does the box count as opened, so a crash in between loses nothing.

    `place` is what this computer expects, never what the box or the website says it is."""
    out: list[bytes] = []

    def once(rows: dict[str, Any]) -> None:
        row = rows.setdefault(place.handoff_id, {})
        count = f"talk-{place.direction}" if talk else place.direction
        last = row.get(count, [0, 0]) if isinstance(row, dict) else None
        if not isinstance(last, list) or [type(n) for n in last] != [int, int]:
            raise state.Damaged(OPENED_FILE, "it is not as botrbac wrote it")
        turn, seq = last
        expected = seq + 1 if place.turn == turn else 1
        late = place.seq < expected if talk else place.seq != expected
        if place.turn < turn or late:
            raise Replayed(
                "this part of the handoff was opened before, or one before it is missing"
            )
        out.append(open_sealed(box, place, own, sender))
        if keep is not None:
            keep(out[0])
        row[count] = [place.turn, place.seq]

    state.require_intact(OPENED_FILE)
    state.update_json(OPENED_FILE, once)
    if not out:
        raise state.Damaged(OPENED_FILE, "it changed while it was read")
    return out[0]
