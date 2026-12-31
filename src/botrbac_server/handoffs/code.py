"""Handoffs of code, between two computers: what a computer may ask for, and the pieces that
its work travels in.

The caller is always a computer that signed its request (terminal/handoffs.py). A person at its
keyboard and an agent that runs a command there look the same from here, so a computer is
treated as an assistant: it can write a handoff, take one that was offered to it, work, and end
one. Whatever leaves for another person waits for a tap on the dashboard, unless that person's
own setting says otherwise (free.py): nothing in a request can say so.

A handoff begins as a draft whose pieces arrive one by one. When the last is there the whole is
read, held against what was said about it, and looked through for secrets; only then can it be
sent. A sealed one cannot be read, so there the person sees its size, the computer and the
check code, and says yes to those.

    turn 1  `out`   what was handed over. Later turns work on the same.
    turn n  `back`  the result of turn n
"""

import json
import re
from typing import TYPE_CHECKING, Any

from botrbac_cli.handoffs import bundle, paths
from botrbac_cli.handoffs.report import Report
from botrbac_cli.handoffs.seal import PREFIX

from ..bridge.common import _iso
from . import talk
from .records import (
    AGENT,
    CANCELLED,
    CLOSED,
    DECLINED,
    DRAFT,
    FINAL,
    ISOLATED,
    MAX_TITLE,
    NOT_ISOLATED,
    OFFERED,
    OPEN,
    RECEIVER,
    RETURNED,
    SENDER,
    SENDING_AGENT,
    SERVER,
    STILL_ISOLATED,
    HandoffError,
    Record,
    invalid,
    move,
    not_found,
    own,
    place,
    stands,
    upload_of,
    view,
)

if TYPE_CHECKING:
    from .service import Agent, Handoffs

PIECE = 360 * 1024
MAX_PARTS = (bundle.MAX_BYTES + PIECE - 1) // PIECE
# A box holds a one-time key, a nonce, a signature and a tag beside the piece (seal.py).
BOX = len(PREFIX) + 4 * ((32 + 12 + 64 + PIECE + 16 + 2) // 3)
MAX_BOX_TEXT = 20_000
MAX_FOUND = 100
# What has to hold on the other computer before anyone reads "isolated".
CHECKS = ("sandbox", "role", "network_limited")

# All that a request about a sealed handoff may say, for each action (terminal/handoffs.py).
# Everything else is inside the boxes: said outside as well, it would not be sealed. An action
# that is not here takes nothing.
SEALED_FIELDS: dict[str, frozenset[str]] = {
    "create": frozenset(
        {"to", "kind", "sealed", "to_terminal", "parts", "size", "limits", "ends_at", "check"}
    ),
    "part": frozenset({"id", "turn", "direction", "seq", "data", "upload"}),
    "get_part": frozenset({"id", "turn", "direction", "seq"}),
    "list": frozenset(),
    "show": frozenset({"id", "run"}),
    "accept": frozenset({"id", "turn"}),
    "decline": frozenset({"id"}),
    "stop": frozenset({"id"}),
    "message": frozenset({"id", "kind", "box", "run"}),
    "messages": frozenset({"id", "after"}),
    "return": frozenset({"id", "turn", "parts", "size", "run", "upload"}),
    "again": frozenset({"id", "turn", "box"}),
    "close": frozenset({"id", "proof"}),  # and of the proof only its answer
    "where": frozenset({"id", "isolated", "checks", "run", "over"}),
}
_BOX = re.compile(re.escape(PREFIX) + r"[A-Za-z0-9+/]+={0,2}\Z")
_CHECK = re.compile(r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}\Z")
_RUN = re.compile(r"[0-9a-f]{32}\Z")
MAX_RUNS = 100
# How often one result can be started over (put).
MAX_TRIES = 100
_HASH = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_SAID = ("status", "question", "answer", "message")
# What bundle.find calls the parts that are not files. No name lets those through.
_TEXTS = frozenset(
    {"the title", "the brief", "the note", "the test command", "the test output"}
    | {"the claimed files"}
)
_WHATS = ("added", "changed", "removed")


def _whole_number(value: object, most: int, name: str) -> int:
    if type(value) is not int or not 1 <= value <= most:
        raise invalid(f"{name} must be a whole number from 1 to {most:,}.", field=name)
    return value


def _hash(value: object, name: str) -> str:
    if not isinstance(value, str) or not _HASH.match(value):
        raise invalid(f"{name} is not a hash.", field=name)
    return value


def _files(given: object) -> list[dict[str, str]]:
    if not isinstance(given, list) or not 1 <= len(given) <= bundle.MAX_FILES:
        raise invalid("files must list what was changed.", field="files")
    out = []
    for one in given:
        path = one.get("path") if isinstance(one, dict) else None
        what = one.get("change") if isinstance(one, dict) else None
        if paths.never(path) or what not in _WHATS or set(one) != {"path", "change"}:
            raise invalid("A file in it has a name or a change that cannot be.", field="files")
        out.append({"path": str(path), "change": str(what)})
    return out


def sealed_text(given: object) -> str:
    """What was said in a sealed handoff, as the box it has to come in."""
    if not isinstance(given, str) or len(given) > MAX_BOX_TEXT or not _BOX.match(given):
        raise invalid("This handoff is sealed, so what is said in it is too: send box.")
    return given


def _run_of(said: dict[str, Any]) -> str:
    """The run that a request is for: a random name its launcher gave it. "" for none."""
    run = said.get("run", "")
    if run != "" and (not isinstance(run, str) or not _RUN.match(run)):
        raise invalid("run is not the name of a run.", field="run")
    return str(run)


def _upload_in(said: dict[str, Any]) -> str:
    """The try to send a result back that a piece belongs to: a random name. "" for none."""
    upload = said.get("upload", "")
    if upload != "" and (not isinstance(upload, str) or not _RUN.match(upload)):
        raise invalid("upload is not a name for one.", field="upload")
    if upload and said.get("direction", "back") != "back":
        raise invalid("Only what goes back has a name.", field="upload")
    return str(upload)


def _other_try() -> HandoffError:
    return HandoffError(
        "invalid_state", "Another try to send it back took its place. Send it again from the start."
    )


def _start_over(record: Record, there: str, upload: str) -> set[str]:
    """A new try to send the result back, from its first piece on: it takes the place of the
    one before, all of it. The places that are free now."""
    old = {p for p in record["pieces"] if p.startswith(f"{there}.")}
    tries = record.setdefault("uploads", {})
    before = tries.get(there) or {"name": "", "over": []}
    over = [*before["over"], before["name"]] if old or before["name"] else []
    tries[there] = {"name": upload, "over": over}
    record["pieces"] = {p: size for p, size in record["pieces"].items() if p not in old}
    return old


def _note_run(
    found: Record, run: str, inside: bool, over: bool, signed_at: int, now: float
) -> bool:
    """Write down what a run said of itself, and which one is called isolated now. False: it
    came late, after something newer, and changes nothing."""
    runs: dict[str, dict[str, Any]] = found.setdefault("where_runs", {})
    mine = runs.get(run) or {"signed": 0, "outside": 0, "over": False}
    if mine["over"]:
        if over:
            return False
        raise HandoffError("invalid_state", "Another run of this handoff took its place.")
    newest = max((one["signed"] for one in runs.values()), default=0)
    if not over and signed_at < (newest if inside else mine["signed"]):
        return False
    others = [one for name, one in runs.items() if name != run]
    if run not in runs and len(runs) >= MAX_RUNS:
        inside, others = False, list(runs.values())  # too many to tell apart: none is isolated
        mine["outside"] = 0
    else:
        runs[run] = mine
    first = not mine["outside"]
    mine |= {"signed": signed_at, "outside": 0 if inside else int(now), "over": over}
    if over:
        if found.get("where_run", "") == run:
            found["where"] = NOT_ISOLATED
        return True
    beside = any(
        not one["over"] and one["outside"] and 0 <= now - one["outside"] < STILL_ISOLATED
        for one in others
    )
    if inside and not beside:
        found.update(where=ISOLATED, where_run=run, where_at=int(now))
    else:
        found["where"] = NOT_ISOLATED
    if inside and not beside or not inside and first:
        for one in others:  # it takes their place
            if inside or not one["outside"]:
                one["over"] = True
    return True


class Code:
    def __init__(self, service: "Handoffs") -> None:
        self._service = service
        self.book = service.book

    def sealed_only(self, computer: "Agent", action: str, said: dict[str, Any]) -> dict[str, Any]:
        """What the request says, once nothing in it tells what is in a sealed handoff. Every
        request comes through here before its action sees it."""
        if action == "create":
            sealed = said.get("sealed") is True
        else:
            sealed = "id" in said and self._find(computer, said["id"])[0]["sealed"]
        if not sealed:
            return said
        if set(said) - SEALED_FIELDS.get(action, frozenset()):
            raise invalid("It is sealed, so what is in it is only said inside.")
        if isinstance(said.get("proof"), dict):
            # The whole report names files. A command line from before sends it all the same.
            return said | {"proof": {"answer": Report.answer_in(said["proof"])}}
        return said

    # ---- finding it ----------------------------------------------------------------------

    def _find(self, computer: "Agent", handoff_id: object) -> tuple[Record, str]:
        """The handoff of code that this computer is a side of, as it is now. Anything else
        is not there, and the answer is always the same."""
        record, side = self._service._find(computer, handoff_id)
        if record["kind"] != "code":
            raise not_found()
        return record, side

    def shown(self, record: Record, side: str, run: str = "") -> dict[str, Any]:
        """The handoff for the computer on one side, in plain text. What waits for a person
        is only named, with where they find it. `mode` is of the run that asks."""
        service = self._service
        seen, used = service.seen(record, side, run), service._used(record)
        out = view(record, side, mode=seen["mode"], now=service._now(), used_text=used)
        out["free"] = seen["free"]
        out["ends_at"] = record["ends_at"]  # as a time in seconds, the way it is sent
        result, held = record["result"], [h for h in record["held"] if h["by"] == side]
        # A question of this side to send, or one of the other side to answer.
        asks = [q for q in record["questions"]
                if q["state"] == ("held" if q["by"] == side else "asked")]  # fmt: skip
        waits = held or asks or side == "to" and result is not None and not result["sent"]
        if waits or side == "from" and record["state"] == DRAFT and record["bundle"].get("ready"):
            out["approve_url"] = service.link_to(record)
        if side == "from" and (until := service.apply_until(record)):
            out["apply_until"] = _iso(until)
        return out

    def show(self, computer: "Agent", said: dict[str, Any]) -> dict[str, Any]:
        return self.shown(*self._find(computer, said.get("id")), _run_of(said))

    def all(self, computer: "Agent") -> dict[str, Any]:
        """Every handoff of code this computer is a side of, or may take, newest first."""
        out = []
        for found in self.book.of(computer.email):
            if found["kind"] != "code" or self._service._agent_side(found, computer) is None:
                continue
            record = self._service._settled(found)
            side = self._service._agent_side(record, computer)
            if side is not None:
                out.append(self.shown(record, side))
        return {"handoffs": out, "auto": self._service.free.by_itself(computer.email)}

    def knows(self, computer: "Agent", other: "Agent") -> bool:
        """Whether two computers are the two ends of a handoff that is not over. The sending
        one names the other when it writes the draft, and needs its key to seal to it; the
        receiving one has no say, and sees nothing, until it was sent."""
        for found in self.book.of(computer.email):
            side = self._service._agent_side(found, computer)
            if found["kind"] != "code" or side is None or found["state"] in FINAL:
                continue
            there = found["to" if side == "from" else "from"]
            if there.get("terminal") != other.id or there.get("email") != other.email:
                continue
            if self._service._settled(found)["state"] not in FINAL:
                return True
        return False

    # ---- writing one ---------------------------------------------------------------------

    def _own_computer(self, email: str, given: str) -> "Agent":
        """One of this person's computers, by its id or by a name only one of them has."""
        mine = [a for one in self._service.computers(email) if (a := self._agent(one.id))]
        named = [one for one in mine if one.name.casefold() == given.casefold()]
        found = [one for one in mine if one.id == given] or named
        if len(found) != 1:
            raise invalid(
                "Two of your computers have that name: use the id."
                if found
                else "You have no connected computer with that id or name.",
                field="to",
            )
        return found[0]

    def _agent(self, terminal_id: object) -> "Agent | None":
        found = self._service.agent(terminal_id)
        return found if found is not None and found.is_computer else None

    def _receiver(
        self, computer: "Agent", to: object, to_terminal: object, sealed: bool
    ) -> dict[str, Any]:
        if not isinstance(to, str) or not to.strip():
            raise invalid("Say who it is for.", field="to")
        if to_terminal is not None and not isinstance(to_terminal, str):
            raise invalid("to_terminal is a computer's id.", field="to_terminal")
        wanted = to.strip()
        if "@" in wanted:
            address = self._service.address(wanted)
            if address != computer.email:
                if to_terminal is None:
                    if sealed:
                        raise invalid("A sealed handoff needs the computer it is for.")
                    return {"email": address, "name": ""}
                # One answer whatever is wrong, so that ids and pairings cannot be tried out.
                other = self._agent(to_terminal)
                if (
                    other is None
                    or other.email != address
                    or self._service._between(computer.email, address) is None
                ):
                    raise invalid(
                        "That is not a connected computer of someone you are paired with.",
                        field="to_terminal",
                    )
                return other.party()
            if to_terminal is None:
                raise invalid("Name the computer of yours it is for.", field="to")
            wanted = to_terminal
        mine = self._own_computer(computer.email, wanted)
        if to_terminal is not None and mine.id != to_terminal:
            raise invalid("to and to_terminal name two computers.", field="to_terminal")
        if mine.id == computer.id:
            raise invalid("That is this computer. Name another one.", field="to")
        return mine.party()

    def create(self, computer: "Agent", said: dict[str, Any]) -> dict[str, Any]:
        """Write the draft. Its pieces follow, and the last one sends it if it may go."""
        service = self._service
        if said.get("kind") != "code" or type(said.get("sealed")) is not bool:
            raise invalid("kind must be code, and sealed true or false.")
        sealed = said["sealed"]
        receiver = self._receiver(computer, said.get("to"), said.get("to_terminal"), sealed)
        record = service._blank(computer.party(), receiver, "code")
        record["drafted_by"] = computer.id
        record["sealed"] = sealed
        most = MAX_PARTS * BOX if sealed else bundle.MAX_BYTES
        check = said.get("check")
        if not isinstance(check, str) or not _CHECK.match(check):
            raise invalid("check must be the check code.", field="check")
        record["bundle"] = {
            "parts": _whole_number(said.get("parts"), MAX_PARTS, "parts"),
            "size": _whole_number(said.get("size"), most, "size"),
            "check": check,
            "ready": False,
        }
        if not sealed:
            brief = said.get("brief") or ""
            record["title"] = " ".join(talk.clean(said.get("title"), MAX_TITLE, "title").split())
            record["brief"] = talk.clean(brief, bundle.MAX_TEXT, "brief") if brief else ""
            record["bundle"] |= {
                "files": _files(said.get("files")),
                "base": _hash(said.get("base"), "base"),
                "patch_sha256": _hash(said.get("patch_sha256"), "patch_sha256"),
            }
        record["limits"] = service.amounts(said.get("limits"))
        record["lasts"], record["ends_at"] = service.time(None, said.get("ends_at"))
        service._count_written(computer.email)
        self.book.add(record)
        service._list_for(computer.email, record["id"])
        service._row(record, "handoff_drafted", only="from")
        service._wait(record)
        out = {"id": record["id"], "turn": record["turn"], "state": record["state"]}
        if not self._goes_by_itself(record):
            out["approve_url"] = service.link_to(record)
        return out

    def _goes_by_itself(self, record: Record) -> bool:
        """Between a person's own computers, or where they turned on Send without asking for
        this receiver. Never when something was found in it. In a sealed one only the sending
        computer can look, which the page says where the setting is turned on. Run freely is
        not enough: new work brings new files, and those are a person's to send."""
        if own(record):
            return True
        if record["found"]:
            return False
        sender = record["from"]["email"]
        link = self._service.free.between(sender, record["to"]["email"])
        return self._service.free.rules(link, sender).get("send") is True

    # ---- the pieces ----------------------------------------------------------------------

    @staticmethod
    def _came(record: Record, turn: int, direction: str) -> dict[int, int]:
        """The pieces that are here: how long each one is, by its number."""
        start = f"{turn}.{direction}."
        kept = record["pieces"].items()
        return {int(p.removeprefix(start)): size for p, size in kept if p.startswith(start)}

    def _fits(
        self,
        record: Record,
        side: str,
        turn: int,
        direction: str,
        seq: int,
        data: str,
        upload: str,
    ) -> bool:
        """Whether this piece may still come. False: it is here already. The first piece of
        another try to send the result back starts over; a later one of a try that is not the
        last is refused, so no two are ever mixed."""
        came = self._came(record, turn, direction)
        if direction == "out" and side == "from":
            most, last = record["bundle"]["size"], record["bundle"]["parts"]
            if turn != 1 or record["state"] != DRAFT or record["bundle"]["ready"]:
                raise HandoffError("invalid_state", "This was already sent.")
        elif direction == "back" and side == "to":
            self._service._must_run(record)
            most = MAX_PARTS * BOX if record["sealed"] else bundle.MAX_BYTES
            last = MAX_PARTS
            if turn != record["turn"] or record["result"] is not None:
                raise HandoffError(
                    "invalid_state",
                    "Nothing can be sent back for that turn now. Look again: `turn` says which.",
                )
            there = f"{turn}.back"
            if upload != upload_of(record, there):
                over = ((record.get("uploads") or {}).get(there) or {}).get("over", [])
                if seq != 1 or upload in over:
                    raise _other_try()
                if len(over) >= MAX_TRIES:
                    raise HandoffError("rate_limited", "It was started over too many times.")
                came = {}
        else:
            raise not_found()
        if seq in came:
            return False
        if seq > last or sum(came.values()) + len(data) > most:
            raise invalid("That is more than a handoff holds, or than was said.")
        return True

    def put(self, computer: "Agent", said: dict[str, Any]) -> dict[str, Any]:
        turn = _whole_number(said.get("turn"), 10_000, "turn")
        seq = _whole_number(said.get("seq"), MAX_PARTS, "seq")
        direction, data = said.get("direction"), said.get("data")
        if direction not in ("out", "back"):
            raise invalid("direction is out or back.")
        record, side = self._find(computer, said.get("id"))
        if record["state"] != DRAFT:
            record = self._service._stands(record)
        most = BOX if record["sealed"] else PIECE
        if not isinstance(data, str) or not 0 < len(data) <= most or not data.isascii():
            raise invalid(f"A piece is ASCII text of at most {most:,} characters.", field="data")
        if data.startswith(PREFIX) is not record["sealed"] or (
            record["sealed"] and not _BOX.match(data)
        ):
            raise invalid("Pieces are sealed when the handoff is, and only then.", field="data")
        upload = _upload_in(said)
        new = self._fits(record, side, turn, direction, seq, data, upload)
        self._service.put_part(record, turn, direction, seq, data, upload)
        place, there = f"{turn}.{direction}.{seq}", f"{turn}.{direction}"
        old: set[str] = set()
        was = ""

        def edit(found: Record) -> bool:
            nonlocal old, was
            old, was = set(), upload_of(found, there)
            if not self._fits(found, side, turn, direction, seq, data, upload):
                return False
            if upload != was:
                old = _start_over(found, there, upload)
            found["pieces"][place] = len(data)
            return True

        if new:
            try:
                record = self.book.change(record["id"], edit)
            except HandoffError as exc:
                if exc.code != "retry":  # it was ended meanwhile: nothing would delete this
                    self._service.drop_part(record["id"], place, upload)
                raise
            for one in old:
                self._service.drop_part(record["id"], one, was)
        if direction == "out" and len(self._came(record, 1, "out")) == record["bundle"]["parts"]:
            record = self._whole(record)
            waits = record["state"] == DRAFT
            return {"ok": True, "state": record["state"]} | (
                {"approve_url": self._service.link_to(record)} if waits else {}
            )
        return {"ok": True}

    def _text(self, record: Record, turn: int, direction: str, parts: int, size: int) -> str:
        """All of it, once every piece is here and the sum is what was said."""
        came = self._came(record, turn, direction)
        if set(came) != set(range(1, parts + 1)) or sum(came.values()) != size:
            raise invalid("Not all of it is here, or it is not as long as was said.")
        upload = upload_of(record, f"{turn}.{direction}")
        return "".join(
            self._service.get_part(record["id"], turn, direction, seq, upload)
            for seq in range(1, parts + 1)
        )

    @staticmethod
    def _open(text: str, back: bool) -> tuple[bundle.Bundle, list[dict[str, Any]]]:
        """The bundle, and what is in it that a person should look at. A file that needs a
        person's word (a secret by its name, one that runs by itself) is let through here
        and listed: whether it was their word cannot be told from a request."""
        try:
            names = _names(text)
            opened = bundle.load(text, back=back, allowed=names, secret=names)
            listed = [change.path for change in opened.changes()]
            found = [
                {"where": path, "line": 0, "kind": why, "file": True}
                for path in listed
                if (why := paths.refused(path))
            ] + [
                {
                    "where": one.file,
                    "line": one.line,
                    "kind": one.kind,
                    # A file that is called like one of the texts counts as the text.
                    "file": one.file in listed and one.file not in _TEXTS,
                }
                for one in bundle.find(opened)
            ]
        except bundle.BadBundle as exc:
            raise invalid(f"It cannot be used: {str(exc)[:300]}") from None
        return opened, found[:MAX_FOUND]

    def _whole(self, record: Record) -> Record:
        """The last piece came: check that it is what the page will say it is, and send it
        when it may go without a tap."""
        service, kept = self._service, record["bundle"]
        text = self._text(record, 1, "out", kept["parts"], kept["size"])
        found: list[dict[str, Any]] = []
        if not record["sealed"]:
            opened, found = self._open(text, back=False)
            listed = [{"path": c.path, "change": c.what} for c in opened.changes()]
            brief = talk.clean(opened.brief, bundle.MAX_TEXT, "brief") if opened.brief else ""
            same = (
                " ".join(talk.clean(opened.title, MAX_TITLE, "title").split()) == record["title"]
                and brief == record["brief"]
                and listed == kept["files"]
                and opened.base == kept["base"]
                and opened.patch_sha256 == kept["patch_sha256"]
                and bundle.check_code(text) == kept["check"]
            )
            if not same:
                raise invalid("What is in it is not what was said about it.")
        record["found"] = [] if own(record) else found
        came = sent = False
        now, goes = service._now(), self._goes_by_itself(record)

        def edit(one: Record) -> bool:
            nonlocal came, sent
            came = sent = False
            if one["state"] != DRAFT or one["bundle"]["ready"]:
                return False
            # Asked again of what is stored: the person may have changed who it is for, or the
            # rule, since this call began. Then it waits for them.
            one["found"], one["bundle"]["ready"] = [] if own(one) else found, True
            came, sent = True, goes and self._goes_by_itself(one)
            if sent:
                # The person's own rule, made beforehand on the dashboard.
                move(one, OFFERED, SERVER, now)
                if not own(one):
                    one["link_id"] = service._between(one["from"]["email"], one["to"]["email"])
                    if one["link_id"] is None:
                        raise HandoffError("invalid_state", "You are not paired any more.")
                service._fix_times(one, now)
            return True

        record = self.book.change(record["id"], edit)
        if not came:
            return record  # the same piece sent twice: the other call goes on from here
        if sent:
            service.begin_limits(record)
            service._row(record, "handoff_sent", only="from", state="rule")
            service._offered(record)
        else:
            service._wait(record)
            service._tell_person(record["from"]["email"], record)
        return record

    def fetch(self, computer: "Agent", said: dict[str, Any]) -> dict[str, Any]:
        """One piece, for the side it was sent to. It can be read before it is accepted: that
        is how a person sees what they are asked to take."""
        turn = _whole_number(said.get("turn"), 10_000, "turn")
        seq = _whole_number(said.get("seq"), MAX_PARTS, "seq")
        record, side = self._find(computer, said.get("id"))
        record = self._service._stands(record)
        direction = said.get("direction")
        if turn != record["turn"]:
            raise HandoffError(
                "invalid_state",
                "That is not the turn it is at. Look again: `turn` says which one it is.",
            )
        if (side, direction) == ("to", "out"):
            if record["state"] != OFFERED:
                self._service._must_run(record)
            place = 1
        elif (side, direction) == ("from", "back") and (
            record["state"] == RETURNED or self._service.apply_until(record)
        ):
            place = turn
        else:
            raise HandoffError("not_found", "There is no such piece.")
        upload = upload_of(record, f"{place}.{direction}")
        return {"data": self._service.get_part(record["id"], place, str(direction), seq, upload)}

    # ---- working on it -------------------------------------------------------------------

    def accept(self, computer: "Agent", handoff_id: object, turn: object) -> dict[str, Any]:
        record, side = self._find(computer, handoff_id)
        if side != "to":
            raise not_found()
        record = self._service._stands(record)
        who = AGENT if own(record) else RECEIVER
        return self.shown(self._service._accept(record, turn, computer, who), "to")

    def _end(self, computer: "Agent", handoff_id: object, state: str) -> dict[str, Any]:
        record, side = self._find(computer, handoff_id)
        if state == DECLINED and side != "to":
            raise not_found()
        who, now = SENDER if side == "from" else RECEIVER, self._service._now()
        known = record["state"] != DRAFT and not record["unopened"] and not own(record)
        record = self.book.change(record["id"], lambda r: move(r, state, who, now))
        self._service._ended(record)
        if known:
            other = record["to" if side == "from" else "from"]["email"]
            self._service._tell_person(other, record)
        return self.shown(record, side)

    def decline(self, computer: "Agent", handoff_id: object) -> dict[str, Any]:
        return self._end(computer, handoff_id, DECLINED)

    def stop(self, computer: "Agent", handoff_id: object) -> dict[str, Any]:
        return self._end(computer, handoff_id, CANCELLED)

    def where(self, computer: "Agent", said: dict[str, Any], signed_at: int = 0) -> dict[str, Any]:
        """Where the other side's agent runs, as `botrbac` on that computer says after it
        started it. "isolated" only when it says so and every check held. It counts for two
        minutes, so the computer says it again while the run lasts.

        Each run has a name, and one run at a time is called isolated. An agent that is started
        beside it, in another window, ends that: the older run's reports are refused from then
        on. While a run that is not isolated goes on, none is called isolated."""
        record, side = self._find(computer, said.get("id"))
        checks, run, over = said.get("checks"), _run_of(said), said.get("over", False)
        if type(said.get("isolated")) is not bool or not isinstance(checks, dict):
            raise invalid("isolated is true or false, and checks an object.")
        if type(over) is not bool:
            raise invalid("over is true or false.", field="over")
        if side != "to":
            raise not_found()
        held = {name: checks.get(name) is True for name in CHECKS}
        inside = said["isolated"] and all(held.values()) and not over
        now, news = self._service._now(), False

        def edit(found: Record) -> bool:
            nonlocal news
            self._goes_on(found, run)
            before = (place(found, now), found["where_checks"])
            if not _note_run(found, run, inside, over, signed_at, now):
                return False
            found["where_checks"] = held
            news = before != (place(found, now), held)
            return True

        record = self.book.change(record["id"], edit)
        if news:
            self._service._row(record, "handoff_where", state=place(record, now))
        return self.shown(record, side, run)

    def _goes_on(self, found: Record, run: str) -> None:
        """A run that has a name goes on while its work is with the other side, or paused: it
        is not called isolated then (records.place), and is again once there is work."""
        if not run:
            return self._service._must_run(found)
        if found["state"] not in (*OPEN, RETURNED) or self._service._now() >= found["ends_at"]:
            raise stands(found, "to")

    # ---- talking -------------------------------------------------------------------------

    def message(self, computer: "Agent", said: dict[str, Any]) -> dict[str, Any]:
        """The handoff, with `said`: "sent", or "waiting_for_human" when a person sends it."""
        record, side = self._find(computer, said.get("id"))
        kind, run = said.get("kind"), _run_of(said)
        if not isinstance(kind, str) or kind not in _SAID:
            raise invalid("kind must be status, question, answer or message.")
        if not record["sealed"]:
            if "box" in said:
                raise invalid("This handoff is not sealed: send text.")
            text = str(said.get("text") or "")
            done = self._service.message(computer, record["id"], kind, text, run)
            return self.show(computer, {"id": record["id"], "run": run}) | {"said": done["status"]}
        box = sealed_text(said.get("box"))
        record = self._service._stands(record)
        self._service._must_run(record)
        if not self._service._direct(record, side, run):
            raise HandoffError(
                "permission_denied",
                "It is sealed, so nobody here can read a message before it goes. Messages work "
                "once both people let it run freely.",
            )
        record = self._service._say(record, side, computer.name, kind, box, run=run)
        return self.shown(record, side, run) | {"said": "sent"}

    def messages(self, computer: "Agent", handoff_id: object, after: object) -> dict[str, Any]:
        if after is None:
            after = 0
        if type(after) is not int or after < 0:
            raise invalid("after is the number of the last message you have.")
        record, side = self._find(computer, handoff_id)
        if record["state"] in FINAL - {CLOSED}:  # Stop ends reading as well as writing
            raise HandoffError(
                "invalid_state",
                f"This handoff is {record['state']}. Nothing more can be read or said in it.",
                state=record["state"],
            )
        rows = self._service.talks.shown(record["id"], side, after=after)
        for row in rows:
            if record["sealed"]:
                row["box"] = row.pop("text")
        return {"messages": rows, "state": record["state"]}

    # ---- the result ----------------------------------------------------------------------

    def give_back(self, computer: "Agent", said: dict[str, Any]) -> dict[str, Any]:
        """The result of this turn: its pieces are here, and this says that it is done."""
        service = self._service
        record, side = self._find(computer, said.get("id"))
        if side != "to":
            raise not_found()
        service._must_run(record)
        record = service._stands(record)
        turn, sealed, run = said.get("turn"), record["sealed"], _run_of(said)
        if type(turn) is not int or turn != record["turn"]:
            raise HandoffError(
                "invalid_state",
                "That is not the turn it is at. Look again: `turn` says which one it is.",
            )
        most = MAX_PARTS * BOX if sealed else bundle.MAX_BYTES
        parts = _whole_number(said.get("parts"), MAX_PARTS, "parts")
        size = _whole_number(said.get("size"), most, "size")
        upload = _upload_in(said)
        if upload != upload_of(record, f"{turn}.back"):
            raise _other_try()
        text = self._text(record, turn, "back", parts, size)
        result: dict[str, Any] = {
            "summary": "",
            "changed": None,
            "tests": "",
            "files": [],
            "at": int(service._now()),
            "sent": False,
            "found": [],
            "parts": parts,
            "size": size,
        }
        if not sealed:
            result |= self._told(text, said)
            if own(record):
                result["found"] = []
        return self.shown(service._returned(record, result, run=run, upload=upload), "to", run)

    def _told(self, text: str, said: dict[str, Any]) -> dict[str, Any]:
        """What the result says of itself. The words come from the bundle: what was said
        beside it has to be the same."""
        opened, found = self._open(text, back=True)
        notes = talk.clean(opened.notes, bundle.MAX_TEXT, "summary") if opened.notes else ""
        summary = said.get("summary") or ""
        claimed = said.get("claimed")  # none: they did not say; an empty list: nothing
        if (
            not isinstance(summary, str)
            or (talk.clean(summary, bundle.MAX_TEXT, "summary") if summary else "") != notes
            or claimed != (None if opened.claimed is None else list(opened.claimed))
            or said.get("patch_sha256") != opened.patch_sha256
        ):
            raise invalid("What is in it is not what was said about it.")
        ran = str((opened.tests or {}).get("command", ""))
        return {
            "summary": notes,
            "changed": list(opened.claimed) if opened.claimed is not None else None,
            "tests": talk.clean(ran, bundle.MAX_COMMAND, "tests") if ran.strip() else "",
            "patch_sha256": opened.patch_sha256,
            "code": [{"path": c.path, "change": c.what} for c in opened.changes()],
            "found": found,
        }

    def again(self, computer: "Agent", said: dict[str, Any]) -> dict[str, Any]:
        """Back to the other side with a note. To another person it waits for a tap, unless
        the two run it freely: the note leaves this side."""
        service = self._service
        record, side = self._find(computer, said.get("id"))
        if side != "from":
            raise not_found()
        text, sealed = said.get("note"), record["sealed"]
        if sealed:
            text = sealed_text(said.get("box"))
        elif "box" in said or not isinstance(text, str):
            raise invalid("Write the note as plain text.")
        turn: Any = said.get("turn")
        service._about_this(record, turn)
        if service._direct(record, "from"):
            service.message(computer, record["id"], "again", text, turn=turn)
            return self.show(computer, {"id": record["id"]})
        record = service._stands(record)
        text = text if sealed else talk.clean(text, what="note")
        if record["state"] != RETURNED:
            raise stands(record, "from")
        if record["again"]:
            raise HandoffError("invalid_state", "It was already sent back once.")
        if not any(one["kind"] == "again" and one.get("turn") == turn for one in record["held"]):
            found = [] if sealed else talk.secrets_in(text=text)
            service._hold(record, "from", computer.name, "again", text, found, turn)
        return self.show(computer, {"id": record["id"]})

    def close(self, computer: "Agent", handoff_id: object, proof: object) -> dict[str, Any]:
        """The result was taken, with what the check on this computer found."""
        record, side = self._find(computer, handoff_id)
        if side != "from":
            raise not_found()
        if proof is not None and not isinstance(proof, dict):
            raise invalid("proof is not a report.")
        # What cannot be read is kept as "couldn't check", never as a match.
        checked = None
        if proof and record["sealed"]:
            checked = {"answer": Report.answer_in(proof)}
        elif proof:
            checked = Report.from_dict(proof).as_dict()
        who = SENDING_AGENT if self._service._direct(record, "from") else SENDER
        return self.shown(self._service._close(record["id"], who, checked), "from")


def _names(text: str) -> frozenset[str]:
    """The files a bundle names, before it is checked: only used to let each of them through
    to the check, which lists them."""
    try:
        data: Any = json.loads(text)
        patch = data["patch"].encode("utf-8", "surrogateescape")
        named = [change.path for change in bundle.read_patch(patch)]
        return frozenset([*named, *(str(one["path"]) for one in data["untracked"])])
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return frozenset()
