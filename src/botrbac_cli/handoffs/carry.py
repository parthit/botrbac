"""Moving a bundle between two computers through the website, and what this computer keeps.

The text of a bundle travels in pieces. Sealed, each piece is a box of its own (`seal.py`) that
only the other computer opens, once and in order (`known.open_next`). Not sealed, the website
can read it; both sides are told which of the two it is, in the same words everywhere.

What was sent and what came is kept in botrbac's own folder, `handoffs/<id>.json`: agents may
not write there, so what `apply` compares with is what really left.
"""

import dataclasses
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .. import state
from ..api import Api, ApiError
from . import keys, known
from .bundle import MAX_BYTES
from .report import clean
from .seal import PREFIX, Computer, Own, Place, SealError, seal

SEALED = "Sealed: only their computer can open it"
ENCRYPTED = "Encrypted: our server can open it"
PIECE = 360 * 1024
MAX_PARTS = (MAX_BYTES + PIECE - 1) // PIECE
SEEN_FILE = "handoffs/seen.json"
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


class Stopped(Exception):
    """Nothing more was done; the text says why, and what to do. Safe to print."""


@dataclass(frozen=True)
class Peer:
    """The computer at the other end of a sealed handoff."""

    own: Own
    them: Computer
    compared: bool

    def said(self) -> str:
        if self.compared:
            return "You compared the words with them."
        return (
            "You have not compared the words with them yet, so the website could be in "
            f"between. Compare: botrbac handoff keys show {self.them.id}"
        )


def peer(api: Api, own: Own, terminal_id: Any, email: Any) -> Peer:
    """The other computer of a new handoff: the one time that the website is asked for its key.
    KeyStopped when it is not the key, the owner or the computer met before. What this returns
    is kept with the handoff (`facts`), and from then on only that is used (`other_end`)."""
    if not isinstance(terminal_id, str) or not terminal_id:
        raise Stopped("The website does not say which computer is at the other end.")
    if not isinstance(email, str) or not email:
        raise Stopped("The website does not say whose computer is at the other end.")
    them = keys.offered(api, own.computer, terminal_id)
    if them is None:
        raise Stopped(f"The website has no key for the computer {terminal_id} any more.")
    if them.email != email.strip().lower():
        raise Stopped(f"The computer {terminal_id} belongs to {them.email}, not to {email}.")
    return Peer(own, them, known.check(own.computer, them))


def facts(them: Computer) -> dict[str, str]:
    return dataclasses.asdict(them)


def other_end(api: Api, kept: dict[str, Any], view: dict[str, Any]) -> Peer | None:
    """The other computer of a handoff that this computer sent or accepted, or None when it is
    not sealed. Whose it is, which one and its keys are what was kept then. The website is not
    asked again, and has to say the same: anything else stops."""
    if not kept["sealed"]:
        return None
    sent = kept["side"] == "sent"
    how = "You sealed it" if sent else "It came sealed"
    if view.get("protection") != SEALED:
        raise Stopped(f"{how}, and the website now says it is not. Nothing was sent or opened.")
    try:
        them = Computer(**kept["peer"])
    except (KeyError, TypeError):
        raise Stopped(
            f"{how}, but this computer did not keep to or from whom. The website is not asked "
            "instead: it could name someone else. Hand it over again"
        ) from None
    who = view.get("to" if sent else "from")
    who = who if isinstance(who, dict) else {}
    if (who.get("terminal"), str(who.get("email") or "").lower()) != (them.id, them.email):
        now = f"{who.get('email') or 'nobody'}, {who.get('terminal') or 'no computer'}"
        raise Stopped(
            f"This handoff is with {them.email}, computer {them.id}. The website now says: "
            f"{clean(now)}. Someone may be in between. Nothing was sent or opened."
        )
    own = keys.this_computer(api)
    return Peer(own, them, known.check(own.computer, them))


# ---- what is kept here -------------------------------------------------------------------


def checked_id(handoff_id: Any) -> str:
    if not isinstance(handoff_id, str) or not _ID.match(handoff_id):
        raise Stopped("That is not a handoff's id. See: botrbac handoff list")
    return handoff_id


def _file(handoff_id: Any) -> str:
    return f"handoffs/{checked_id(handoff_id)}.json"


def record(handoff_id: Any) -> dict[str, Any]:
    """What this computer keeps about a handoff, or {}."""
    name = _file(handoff_id)
    state.require_intact(name)
    return dict(state.read_json(name, {}))


def keep(handoff_id: Any, **fields: Any) -> None:
    name = _file(handoff_id)
    state.require_intact(name)
    state.update_json(name, lambda kept: kept.update(fields))


def change(handoff_id: Any, edit: Callable[[dict[str, Any]], None]) -> None:
    """Edit what is kept as one step, so two commands at once lose nothing of each other."""
    name = _file(handoff_id)
    state.require_intact(name)
    state.update_json(name, edit)


def records() -> dict[str, dict[str, Any]]:
    folder = state.home_path() / "handoffs"
    found = {p.stem: record(p.stem) for p in folder.glob("*.json") if p.name != "seen.json"}
    return {i: kept for i, kept in found.items() if kept.get("side")}


def note_seen(views: list[dict[str, Any]]) -> None:
    """Remember which handoffs an agent here may accept. The hook reads it (`agent_may_accept`);
    `accept` checks it again with the keys themselves."""
    let = {(c.email, c.id) for c in known.let_in()} if views else set()
    may = {str(v.get("id")): _sender_of(v) in let and by_itself(v) for v in views}
    state.update_json(SEEN_FILE, lambda kept: kept.update(may))


def _sender_of(view: dict[str, Any]) -> tuple[str, Any]:
    who = view.get("from")
    who = who if isinstance(who, dict) else {}
    return str(who.get("email") or "").lower(), who.get("terminal")


def by_itself(view: dict[str, Any], sealed: Peer | None = None) -> bool:
    """Is it one that may be accepted with no one asked, as far as the website says: sealed, and
    the person's own or taken by their "accept by itself"? That alone is never enough: its
    sender must be one a person let in on this computer (`known.let_in`)."""
    if view.get("protection") != SEALED:
        return False
    return own_work(view, sealed) or view.get("auto_accepted") is True


def agent_may_accept(handoff_id: str) -> bool:
    seen = state.read_json(SEEN_FILE, {})
    return isinstance(seen, dict) and seen.get(handoff_id) is True


def own_work(view: dict[str, Any], sealed: Peer | None = None) -> bool:
    """Between two computers or assistants of one person. Of a sealed one its keys say so."""
    if sealed is not None:
        return sealed.them.email == sealed.own.computer.email
    one, other = view.get("from"), view.get("to")
    if not isinstance(one, dict) or not isinstance(other, dict):
        return False
    return bool(one.get("email")) and one.get("email") == other.get("email")


# ---- there and back ----------------------------------------------------------------------


def pieces(text: str) -> list[str]:
    return [text[i : i + PIECE] for i in range(0, len(text), PIECE)]


def travels(text: str, sealed: bool) -> int:
    """How many characters are sent for `text`."""
    if not sealed:
        return len(text)
    # The one-time key, nonce, signature and tag around each piece, then base64 (seal.py).
    return sum(len(PREFIX) + 4 * ((32 + 12 + 64 + len(p) + 16 + 2) // 3) for p in pieces(text))


def send(
    api: Api,
    handoff_id: str,
    turn: int,
    direction: str,
    text: str,
    to: Peer | None,
    upload: str = "",
) -> dict[str, Any]:
    """The answer to the last piece: with all of it there, the website says if it went out.
    `upload` names this try to send a result back, so that it replaces one that broke off."""
    answer: dict[str, Any] = {}
    named = {"upload": upload} if upload else {}
    for seq, piece in enumerate(pieces(text), 1):
        data = piece
        if to is not None:
            known.check(to.own.computer, to.them)
            place = Place(handoff_id, turn, direction, seq)
            data = seal(piece.encode(), place, to.own, to.them)
        answer = api.handoff(
            "part", id=handoff_id, turn=turn, direction=direction, seq=seq, data=data, **named
        )
    return answer


def fetch(
    api: Api, handoff_id: str, turn: int, direction: str, parts: Any, sender: Peer | None
) -> str:
    """The text of a bundle. Pieces that were opened are kept, since a box opens once: asking
    again reads those here and goes on with the next."""
    if type(parts) is not int or not 1 <= parts <= MAX_PARTS:
        raise Stopped("The website does not have it, or says it is larger than a handoff can be.")
    if type(turn) is not int or turn < 1:
        raise Stopped("The website did not say which turn it is.")
    name = f"{direction}-{turn}{'-sealed' if sender else ''}"
    got = [p for p in (record(handoff_id).get("pieces") or {}).get(name, []) if isinstance(p, str)]
    for seq in range(len(got) + 1, parts + 1):
        answer = api.handoff("get_part", id=handoff_id, turn=turn, direction=direction, seq=seq)
        data = answer.get("data")
        if not isinstance(data, str):
            raise Stopped("A piece of it is missing on the website.")
        if sender is None:
            if data.startswith(PREFIX):
                raise Stopped("It is sealed, but the website says it is not. Nothing was used.")
            if len(data) > PIECE:
                raise Stopped("A piece of it is larger than it can be.")
            got.append(data)
            continue
        known.check(sender.own.computer, sender.them)
        place = Place(handoff_id, turn, direction, seq)

        def store(plain: bytes) -> None:
            got.append(_text(plain))
            keep(handoff_id, pieces={name: got})

        known.open_next(data, place, sender.own, sender.them, keep=store)
    return "".join(got[:parts])


def _text(plain: bytes) -> str:
    try:
        return plain.decode("ascii")
    except UnicodeDecodeError:
        raise SealError("what was in it is not a piece of a handoff") from None


def view(api: Api, handoff_id: str, run: str = "") -> dict[str, Any]:
    """The handoff as the website shows it to this side. `run`: the run in the sandbox it is
    asked for (isolated.py); its `mode` is then what holds for that one."""
    named = {"run": run} if run else {}
    try:
        found = api.handoff("show", id=checked_id(handoff_id), **named)
    except ApiError as exc:
        if exc.status == 404:
            raise Stopped(f"There is no handoff {handoff_id} for this login.") from None
        raise
    if found.get("id") != handoff_id:
        raise Stopped("The website answered for another handoff.")
    note_seen([found])
    return found
