"""`botrbac handoff keys`: this computer's words with others, and accepting a changed key."""

import argparse
import sys
from typing import Any

from .. import identity, policy, state
from ..api import NOT_LOGGED_IN, Api, ApiError, NotLoggedIn
from . import known
from .seal import Computer, Own, SealError
from .words import show, words


def add_parser(sub: Any) -> None:
    p = sub.add_parser("handoff", help="the keys sealed handoffs to other computers use")
    parts = p.add_subparsers(dest="handoff_cmd", required=True)
    k = parts.add_parser(
        "keys",
        help="list the computers you can seal to, show the words to compare, accept a key",
        epilog="Compare the words in person or on a call: all twelve must be the same on both "
        "screens. Only a person at the keyboard can accept.",
    )
    k.add_argument("action", nargs="?", choices=["list", "show", "accept"], default="list")
    k.add_argument("who", nargs="?", help="show, accept: a computer's id, name or address")
    k.set_defaults(fn=cmd_keys)


def this_computer(api: Api) -> Own:
    """This computer with its private keys, its public one registered with the website."""
    creds = state.read_json("credentials.json", {}) or {}
    if not creds.get("terminal_id"):
        raise NotLoggedIn(NOT_LOGGED_IN)
    cached = policy.load_cached()
    if cached is None:
        policy.refresh(api)
        cached = policy.load_cached()
    email = ((cached or {}).get("policy") or {}).get("email")
    if not email:
        raise SealError("no role is saved on this computer yet: run botrbac sync")
    seal_private, sign_private = identity.sealing_key(), identity.signing_key()
    api.share_sealing_key()
    return Own(
        Computer(
            str(email),
            str(creds["terminal_id"]),
            identity.public_text(seal_private),
            identity.public_text(sign_private),
        ),
        seal_private,
        sign_private,
    )


def computer_from(row: dict[str, Any]) -> Computer:
    """A computer as the website describes it. SealError for a key that is not safe."""
    return Computer(row.get("email"), row.get("id"), row.get("seal_key"), row.get("sign_key"))  # type: ignore[arg-type]


def offered(api: Api, own: Computer, terminal_id: str) -> Computer | None:
    """The keys the website offers now for one computer, or None when it offers none."""
    try:
        rows = api.sealing_keys(terminal_id)
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise
    try:
        found = [computer_from(row) for row in rows]
    except SealError as exc:
        raise SealError(f"the key the website offers for {terminal_id} is no good: {exc}") from None
    if len(found) != 1 or found[0].id != terminal_id:
        raise SealError("the website answered for another computer")
    if found[0].id == own.id and found[0] != own:
        raise SealError(OWN_CHANGED)
    return found[0]


OWN_CHANGED = (
    "the website holds another key for this computer than the one it has, so what others seal "
    "to it cannot be opened here and may be read by someone else. Run botrbac login again"
)


def _clean(text: Any) -> str:
    return "".join(ch if ch.isprintable() else " " for ch in str(text or ""))[:80]


def cmd_keys(args: argparse.Namespace) -> int:
    from .. import main  # it imports this module for the command line

    if args.action != "list" and not args.who:
        print(f"Say which computer: botrbac handoff keys {args.action} ID", file=sys.stderr)
        return 1
    if args.action == "accept" and not main._interactive():
        print(
            "Accepting a key needs a person who compared the words: run it yourself in a\n"
            "terminal, not through an agent.",
            file=sys.stderr,
        )
        return 1
    api = main._api(args)
    try:
        own = this_computer(api).computer
        # The person's own computers, and every one met before: the website is asked about each.
        names = {str(row.get("id")): _clean(row.get("name")) for row in api.sealing_keys()}
        met = dict(known.remembered())
        now: dict[str, Computer | None] = {}
        for terminal_id in [*names, *(c.id for c in met)]:
            if terminal_id not in now:
                now[terminal_id] = offered(api, own, terminal_id)
        if args.action == "list":
            return _list(own, names, met, now)
        them = _find(api, own, args.who, names, met, now)
        if them is None:
            return 1
        return _accept(own, them, met) if args.action == "accept" else _show(own, them, met)
    except SealError as exc:
        print(f"Stopped: {exc}.", file=sys.stderr)
        return 1


def _standing(them: Computer, met: dict[Computer, bool]) -> str:
    if them in met:
        return "compared" if met[them] else "not compared yet"
    if any(c.id == them.id and c.email == them.email for c in met):
        return "KEY CHANGED: nothing is sent to it"
    if any(c.email == them.email for c in met):
        return "new computer: nothing is sent to it until you accept it"
    return "not compared yet"


def _list(
    own: Computer,
    names: dict[str, str],
    met: dict[Computer, bool],
    now: dict[str, Computer | None],
) -> int:
    print(f"This computer: {own.id} ({own.email})")
    others = [(tid, them) for tid, them in now.items() if tid != own.id]
    if not others:
        print("No other computers yet.")
        return 0
    for terminal_id, them in others:
        if them is None:
            gone = next(c for c in met if c.id == terminal_id)
            print(f"{terminal_id}  {gone.email}  no longer connected, or not shared with you")
            continue
        name = f"  {names[terminal_id]}" if names.get(terminal_id) else ""
        print(f"{terminal_id}  {them.email}{name}  {_standing(them, met)}")
    print("Words to compare: botrbac handoff keys show ID")
    return 0


def _find(
    api: Api,
    own: Computer,
    who: str,
    names: dict[str, str],
    met: dict[Computer, bool],
    now: dict[str, Computer | None],
) -> Computer | None:
    wanted = who.strip().lower()
    emails = {c.id: c.email for c in (*met, *(c for c in now.values() if c))}
    ids = {
        tid
        for tid in now
        if tid != own.id and wanted in (tid, names.get(tid, "").lower(), emails.get(tid))
    }
    if not ids and wanted.startswith("t_") and wanted != own.id:
        ids = {wanted}
        now = {**now, wanted: offered(api, own, wanted)}
    if len(ids) > 1:
        print(f"{_clean(who)} is more than one computer: {', '.join(sorted(ids))}", file=sys.stderr)
        return None
    found = now.get(ids.pop()) if ids else None
    if found is None:
        print(f"No key for {_clean(who)}. See: botrbac handoff keys", file=sys.stderr)
    return found


def _show(own: Computer, them: Computer, met: dict[Computer, bool]) -> int:
    print(f"{them.email}, computer {them.id}: {_standing(them, met)}")
    stopped = them not in met and any(c.email == them.email for c in met)
    before = next((c for c in met if c.email == them.email and c.id == them.id), None)
    if stopped and before:
        print(f"Words before:\n{show(words(own, before))}\nWords now:")
    print(show(words(own, them)))
    print(
        f"On that computer, run: botrbac handoff keys show {own.id}\n"
        "Compare all twelve, in person or on a call. If they are the same on both, run:\n"
        f"botrbac handoff keys accept {them.id}"
        if not met.get(them)
        else "You compared these."
    )
    return 1 if stopped else 0


def _accept(own: Computer, them: Computer, met: dict[Computer, bool]) -> int:
    _show(own, them, met)
    if met.get(them):
        return 0
    try:
        answer = input("Are all twelve the same on the other screen? Type 'same' to accept: ")
    except EOFError:
        answer = ""
    if answer.strip().lower() != "same":
        print("Not accepted. Nothing changed.")
        return 1
    known.accept(own, them)
    print(f"Accepted. {them.email}, computer {them.id}, is remembered as compared.")
    return 0
