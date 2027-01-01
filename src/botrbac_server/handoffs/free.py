"""Run freely: two assistants work a handoff through without a person approving each step.

Each side turns it on for itself, on the dashboard: for one pairing (kept in the signed
record of the pairing, as Ask is) or for one handoff. A choice is a random id, new each time.
A handoff notes both ids when it starts to run freely, and `mode` compares them again on
every call: turned off by either, it asks people again from the next call on, and turning it
on later is another id, so nothing that was over comes back.

Each also says where its own side runs. "isolated", also when nothing was said: that side's
approvals are lifted only while its assistant is a run that `botrbac` started and checked, as
its computer said a moment ago (`place` in records.py); else it asks as before. "any": its
person read the warning and ticked it.

It takes away approvals and nothing else. What may be opened, the level, the limits, the end,
the secrets check and the rows on Activity are decided where they always are.

A side may also let the server accept new handoffs of the pairing for it (`accept`), by one
named assistant and up to numbers its person set, and may let its own computer send without
asking (`send`), or by itself when an agent ran out (`auto`). Records:

    bridge:link:<id>   `free: {a, b}`        the ids, or false
                       `free_rules: {a, b}`  what each side's person set
                       `free_open: {a, b}`   the handoffs that were accepted by a rule
"""

import json
import secrets
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..audit import audit_owner
from ..bridge.common import _id, person_only
from ..external import acting_as
from ..jsontext import json_object
from ..store.change import KeepsChangingError, change_key
from .records import (
    DAY,
    ISOLATED,
    OPEN,
    RETURNED,
    HandoffError,
    Record,
    invalid,
    is_computer_id,
    own,
    place,
)

if TYPE_CHECKING:
    from .service import Handoffs

MESSAGES = 200
LASTS = DAY

# What an assistant that was started some other way can do with what it is given.
NOT_ISOLATED = (
    "This assistant may have other things connected, like email. Bot RBAC can’t stop it "
    "sharing those."
)

ANY = "any"
# Why a side is asked although both turned it on.
WAITS = "Waits for you: it does not run isolated."
WILL_WAIT = "Waits for you unless it runs isolated."

# Beside Send without asking.
SEALED_ONES = (
    "Sealed handoffs are checked for keys and passwords only on your computer. "
    "We can’t look inside them."
)

_MOST = {"reads": 10_000, "changes": 10_000, "hours": 30 * 24, "open": 20}


def chosen_place(where: object, warned: object) -> str:
    """Where a person lets their own side run, as their form says it."""
    if where not in (ISOLATED, ANY):
        raise invalid("where is isolated or any.", field="where")
    if where == ANY and warned is not True:
        raise invalid("Read the note about that assistant and tick it.", field="warned")
    return str(where)


def _sides(link: dict[str, Any], name: str) -> dict[str, Any]:
    kept = link.get(name)
    return dict(kept) if isinstance(kept, dict) else {}


class Free:
    def __init__(self, service: "Handoffs") -> None:
        self._service = service
        self.box = service.mailbox

    # ---- the pairing ---------------------------------------------------------------------

    def link(self, link_id: str | None, one: str, other: str) -> dict[str, Any] | None:
        """The active pairing of exactly these two people, or None."""
        found = self.box._link(link_id) if link_id else None
        if found is None or found.get("same_account") or self.box._status(found) != "active":
            return None
        both = {found["email_a"], self.box._peer(found["link_id"])}
        return found if both == {one, other} else None

    def between(self, one: str, other: str) -> dict[str, Any] | None:
        for link_id in self.box._user_link_ids(one):
            found = self.link(link_id, one, other)
            if found is not None:
                return found
        return None

    def mine(self, email: str, link_id: str) -> tuple[dict[str, Any], str, str]:
        """The pairing, which side of it this person is, and who the other person is."""
        link = self.box._link(link_id) if isinstance(link_id, str) else None
        if link is None or link.get("same_account") or self.box._status(link) != "active":
            raise HandoffError("not_found", "That pairing is not here any more.")
        peer = str(self.box._peer(link["link_id"]) or "")
        if email == link["email_a"]:
            return link, "a", peer
        if email == peer:
            return link, "b", str(link["email_a"])
        raise HandoffError("not_found", "That pairing is not here any more.")

    def _change(self, link_id: str, edit: Callable[[dict[str, Any]], bool | None]) -> None:
        def again(raw: str | None) -> str | None:
            if raw is None:
                raise HandoffError("not_found", "That pairing is not here any more.")
            stored = json_object(raw)
            return None if edit(stored) is False else json.dumps(stored)

        try:
            change_key(self.box.store, f"bridge:link:{link_id}", again)
        except KeepsChangingError:
            raise HandoffError("retry", "That pairing was just changed. Try again.") from None

    @staticmethod
    def side(link: dict[str, Any], email: str) -> str:
        return "a" if link["email_a"] == email else "b"

    def id_for(self, link: dict[str, Any] | None, email: Any) -> str | None:
        """This person's id for running freely with the other one, while it is on."""
        value = _sides(link, "free").get(self.side(link, email)) if link else None
        return value if isinstance(value, str) and value else None

    def rules(self, link: dict[str, Any] | None, email: str) -> dict[str, Any]:
        kept = _sides(link, "free_rules").get(self.side(link, email)) if link else None
        return dict(kept) if isinstance(kept, dict) else {}

    # ---- what a person sets --------------------------------------------------------------

    def pairing(self, email: str, link_id: str) -> dict[str, Any]:
        """Both people's setting for this pairing, as this one may see it."""
        person_only()
        link, _side, them = self.mine(email, link_id)
        rules = self.rules(link, email)
        yours, theirs = self.id_for(link, email), self.id_for(link, them)
        return {
            "link_id": link_id,
            "person": them,
            "you": yours is not None,
            "them": theirs is not None,
            "on": yours is not None and theirs is not None,
            "where": ANY if rules.get("where") == ANY else ISOLATED,
            "accept": rules.get("accept"),
            "send_without_asking": rules.get("send") is True,
            "send_when_out": rules.get("auto") is True,
            "warning": NOT_ISOLATED,
            "sealed_note": SEALED_ONES,
        }

    def set_pairing(
        self,
        email: str,
        link_id: str,
        on: bool,
        accept_with: str | None = None,
        limits: dict[str, Any] | None = None,
        send_without_asking: bool = False,
        send_when_out: bool = False,
        where: str = ISOLATED,
        warned: bool = False,
    ) -> dict[str, Any]:
        """This person's half. `accept_with`: the assistant (or computer) that new handoffs
        from the other person go to, up to `limits` {reads, changes, hours, open}. `where`:
        "isolated" or "any", which takes a tick beside NOT_ISOLATED (`warned`)."""
        person_only()
        runs = chosen_place(where, warned) if on else ISOLATED
        _link, side, them = self.mine(email, link_id)
        rule: dict[str, Any] | None = None
        picked: list[Any] = []
        if on and accept_with:
            agent = self._service.agent_for(email, accept_with)
            picked = [agent]
            if not agent.is_computer and runs != ANY:
                raise invalid(
                    f"{agent.name} does not run isolated. Choose any assistant, or a computer.",
                    field="accept",
                )
            rule = {"to": agent.id, "name": agent.name}
            for name, most in _MOST.items():
                value = (limits or {}).get(name)
                if type(value) is not int or not 0 < value <= most:
                    raise invalid(f"Choose a number from 1 to {most:,} for {name}.", field=name)
                rule[name] = value
        if send_when_out and not send_without_asking:
            raise invalid("Sending by itself needs Send without asking.")
        rules = {
            "accept": rule,
            "send": bool(send_without_asking),
            "auto": bool(send_when_out),
            "where": runs,
        }

        def edit(stored: dict[str, Any]) -> bool:
            ids, all_rules = _sides(stored, "free"), _sides(stored, "free_rules")
            before = (ids.get(side), all_rules.get(side))
            if bool(ids.get(side)) != on:
                ids[side] = _id("free") if on else False
            all_rules[side] = rules
            stored["free"], stored["free_rules"] = ids, all_rules
            return before != (ids.get(side), rules)

        with self._service.turned_on(email, picked):
            self._change(link_id, edit)
        if send_when_out:
            self._only_one(email, link_id)
        with acting_as(email):
            audit_owner("handoff_free_pairing", person=them, state="on" if on else "off")
        return self.pairing(email, link_id)

    def _only_one(self, email: str, link_id: str) -> None:
        """An agent that ran out sends to one receiver: the last one chosen."""
        for other in self.box._user_link_ids(email):
            link = self.box._link(other) if other != link_id else None
            if link is None or link.get("same_account"):
                continue
            side = self.side(link, email)

            def edit(stored: dict[str, Any], side: str = side) -> bool:
                rules = _sides(stored, "free_rules")
                mine = rules.get(side)
                if not isinstance(mine, dict) or not mine.get("auto"):
                    return False
                stored["free_rules"] = {**rules, side: {**mine, "auto": False}}
                return True

            self._change(other, edit)

    def by_itself(self, email: str) -> dict[str, str] | None:
        """The one person this one's computer may send to by itself when an agent ran out of
        tokens, or None. Two at once (both just set) are none."""
        found = []
        for link_id in self.box._user_link_ids(email):
            link = self.box._link(link_id)
            if link is None or link.get("same_account") or self.box._status(link) != "active":
                continue
            rules = self.rules(link, email)
            if rules.get("auto") is True and rules.get("send") is True:
                found.append(self.mine(email, link_id)[2])
        return {"to": found[0], "name": found[0]} if len(found) == 1 else None

    def forget_agent(self, email: str, agent_id: str) -> None:
        """An assistant that was disconnected accepts nothing by itself any more."""
        for link_id in self.box._user_link_ids(email):
            link = self.box._link(link_id)
            if link is None or link.get("same_account"):
                continue
            side = self.side(link, email)

            def edit(stored: dict[str, Any], side: str = side) -> bool:
                rules = _sides(stored, "free_rules")
                mine = rules.get(side)
                accept = mine.get("accept") if isinstance(mine, dict) else None
                if not isinstance(accept, dict) or accept.get("to") != agent_id:
                    return False
                stored["free_rules"] = {**rules, side: {**dict(mine or {}), "accept": None}}
                return True

            self._change(link_id, edit)

    # ---- one handoff ---------------------------------------------------------------------

    def start(self, record: Record, link: dict[str, Any] | None, now: float) -> None:
        """Note the ids it runs under, when both sides have one. Called where it is accepted
        and where a person turns it on, inside the change of the record. The shorter end wins:
        the one that was chosen, or a day from now."""
        for name in ("from", "to"):
            record["free"][name] = self._noted(record, name, link)
        begun = record["state"] in (*OPEN, RETURNED)
        if begun and record["mode"] != "free" and self._both(record, link):
            record["mode"] = "free"
            record["ends_at"] = min(record["ends_at"], int(now) + LASTS)

    def _noted(
        self, record: Record, name: str, link: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """One side's choice as it would start now. What was chosen for this handoff stays,
        off too; only where nobody chose does the setting of the pairing count."""
        noted: dict[str, Any] | None = record["free"][name]
        if noted is None or noted["by"] == "pairing" and not self._stands(record, name, link):
            found = self.id_for(link, record[name].get("email"))
            return {"by": "pairing", "id": found} if found else None
        return noted

    def will_run(self, record: Record, link: dict[str, Any] | None) -> bool:
        """Whether it would run freely if it were accepted now."""
        if own(record):
            return False
        return all((self._noted(record, name, link) or {}).get("id") for name in ("from", "to"))

    @staticmethod
    def chosen(on: bool, where: str = ISOLATED, warned: bool = False) -> dict[str, Any]:
        """One person's choice for one handoff. Off has no id, and nothing but another choice
        of the same person replaces it."""
        runs = chosen_place(where, warned) if on else ISOLATED
        return {"by": "handoff", "id": secrets.token_urlsafe(9) if on else None, "where": runs}

    def _stands(self, record: Record, name: str, link: dict[str, Any] | None) -> bool:
        noted = record["free"][name]
        if not isinstance(noted, dict) or not noted.get("id"):
            return False
        if noted["by"] == "pairing":
            return bool(self.id_for(link, record[name]["email"]) == noted["id"])
        return True

    def _both(self, record: Record, link: dict[str, Any] | None) -> bool:
        return self._stands(record, "from", link) and self._stands(record, "to", link)

    def mode(self, record: Record, link: dict[str, Any] | None) -> str:
        """ "free" only while both sides' choices from when it started still stand."""
        if own(record) or record["mode"] != "free":
            return "ask"
        return "free" if self._both(record, link) else "ask"

    def where(self, record: Record, name: str, link: dict[str, Any] | None) -> str:
        """Where this side's person lets it run, as chosen now."""
        noted = self._noted(record, name, link)
        kept = noted
        if noted is None or noted["by"] == "pairing":
            kept = self.rules(link, str(record[name].get("email")))
        return ANY if kept is not None and kept.get("where") == ANY else ISOLATED

    def lifted(
        self,
        record: Record,
        name: str,
        link: dict[str, Any] | None,
        now: float,
        run: str | None = "",
    ) -> bool:
        """Whether what this side's assistant does goes on without this side's person. Both
        have to have turned it on, and this side has to run where its person said. `run`: the
        run that asks, as its launcher names it. Only the one that is called isolated goes on:
        another agent on that computer is not in its sandbox. None: is there one at all?"""
        if self.mode(record, link) != "free":
            return False
        if self.where(record, name, link) == ANY:
            return True
        # Only the receiving side's computer starts a run for a handoff and says so.
        if name != "to" or place(record, now) != ISOLATED:
            return False
        return run is None or run == record.get("where_run", "")

    # ---- accept by itself ----------------------------------------------------------------

    def accepts(self, record: Record, link: dict[str, Any] | None, now: float) -> str | None:
        """The assistant this offer goes to without a tap, by a rule its person made, or
        None: it waits for the person. Whatever the offer leaves open is over any number."""
        email = record["to"]["email"]
        sender = self.id_for(link, record["from"]["email"])
        if link is None or sender is None or self.id_for(link, email) is None:
            return None
        rule = self.rules(link, email).get("accept")
        if not isinstance(rule, dict):
            return None
        wanted, to = record["to"].get("terminal"), str(rule.get("to"))
        if wanted and wanted != to or not self._fits(record, rule, now, 1):
            return None
        agent = self._service.can_receive(email, to, record["kind"])
        # An assistant that is connected by signing in never runs isolated.
        fits = is_computer_id(to) or self.where(record, "to", link) == ANY
        return to if agent and fits else None

    @staticmethod
    def _fits(record: Record, rule: dict[str, Any], since: float, times: int) -> bool:
        """Whether all of it stays within the numbers of the receiving person. `since`: when it
        was accepted. `times`: how often its limits were given."""
        try:
            asked = record["limits"]
            # Code brings its files along: nothing is read or changed in the sender's Drive.
            fits = record["kind"] == "code" or (
                (asked.get("reads") or 10**9) * times <= rule["reads"]
                and (asked.get("changes") or (10**9 if _edits(record) else 0)) * times
                <= rule["changes"]
            )
            return bool(fits and record["ends_at"] - since <= rule["hours"] * 3600)
        except (KeyError, TypeError):
            return False

    def within(self, record: Record, link: dict[str, Any] | None, more: int = 0) -> bool:
        """Whether a handoff that was accepted by a rule, as it would be after a change, is
        still something that rule accepts. One a person accepted is theirs to have taken."""
        if not record["by_rule"]:
            return True
        rule = self.rules(link, record["to"]["email"]).get("accept")
        times = record["given"] + more
        return isinstance(rule, dict) and self._fits(record, rule, record["accepted_at"], times)

    def take_place(self, record: Record, link_id: str) -> bool:
        """Count this handoff against how many the rule lets be open, in one step, so that
        two that arrive at once cannot both take the last place. It counts from here on,
        before it is accepted, and until it is over."""
        email, taken = record["to"]["email"], False

        def edit(stored: dict[str, Any]) -> bool:
            nonlocal taken
            taken = False
            side = self.side(stored, email)
            rule = self.rules(stored, email).get("accept")
            open_now = _sides(stored, "free_open")
            ids = [i for i in open_now.get(side) or [] if self._service.is_live(i)]
            if not isinstance(rule, dict) or len(ids) >= rule.get("open", 0):
                return False
            taken = True
            stored["free_open"] = {**open_now, side: [*ids, record["id"]]}
            return True

        self._change(link_id, edit)
        return taken

    def leave_place(self, record: Record, link_id: str) -> None:
        """It was not accepted after all."""

        def edit(stored: dict[str, Any]) -> bool:
            side, open_now = self.side(stored, record["to"]["email"]), _sides(stored, "free_open")
            ids = open_now.get(side) or []
            if record["id"] not in ids:
                return False
            stored["free_open"] = {**open_now, side: [i for i in ids if i != record["id"]]}
            return True

        self._change(link_id, edit)


def _edits(record: Record) -> bool:
    return any(item["may"] == "edit" for item in record["items"])
