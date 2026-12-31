"""The shared task list of two people: their assistants hand each other work without a tap,
inside one folder on each side.

Each person sets up their own side on the dashboard: a folder, read or edit, which of their
assistants, limits, an end. It runs while both sides are on, neither end has come and the
pairing is active. All of that is read again on every call.

The tasks are `TaskList` (tasks.py) in a space of the two (`ListSpace`). Holding a task is the
grant: the holder opens the files the task names, while its claim runs, through the same
`HandedFiles` as a handoff, and each time the file has to be under the folder now and named by
the side it belongs to. Any other file puts the task on hold until its person decides. Limits
count for the whole list and on both sides, so many small tasks get no further than one big one.

What looks like a secret waits for its own person; the other side is told nothing. Records:

    handoff:list:<link id>        both sides' set-up, and how the list stands
    handoff:tasks:<list id>:...   the tasks, for each what was opened and changed, and which
                                  files each side named
    handoff:talk:<list id>        what was written, in order

A list id is `<link id>:<random>`, new each time a list starts, so nothing of an old one comes
back.
"""

import hashlib
import json
import logging
import secrets
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from ..audit import audit_owner
from ..bridge.common import MailboxError, _id, _iso, one_line, person_only
from ..drive_client import FOLDER_MIME, DriveNotFoundError
from ..events import EVERYONE
from ..external import GUEST_WRITES_PER_HOUR, SharedAccessError, acting_as, normalize_email
from ..jsontext import json_object
from ..limits import (
    ASK,
    BYTES,
    CHANGES,
    COUNTED,
    MESSAGES,
    READS,
    STOP,
    LimitError,
    Limits,
    Meter,
    Subject,
    may_have_happened,
    metering,
    more_text,
    size_of,
)
from ..limits import used_text as limit_used_text
from ..scope import ForbiddenError, InvalidInputError, validate_drive_id
from ..store import read_many
from ..store.change import TRIES, KeepsChangingError, change_key
from ..tasks import WORKED, Member, Task, TaskError, TaskList, Tasks, What, is_task_id, quote
from ..untrusted import quoted, wrap
from . import proof, talk
from .guard import Opening
from .records import (
    DAY,
    HANDOFF_END,
    HANDOFF_START,
    KEEP,
    HandoffError,
    _limit,
    gone,
    invalid,
    not_found,
)

if TYPE_CHECKING:
    from .service import Agent, Handoffs

logger = logging.getLogger(__name__)

WARNING = (
    "Your assistants decide what to share from this folder. Only put things in it that "
    "you’re fine with them seeing."
)
LASTS = 7 * DAY
READABLE = 30 * DAY
TASKS_OPEN, TASKS_A_DAY = 20, 50
MOST_OPEN, MOST_A_DAY = 200, 1000
MAX_HELD = 20
MAX_ASSISTANTS = 20
# What an assistant needs on to work on a list. Choosing it for one turns them on.
PARTS = ("handoffs", "tasks")
MAX_EDITS = 200
MAX_NAMED = 2000
# How often a task is claimed with no file opened, before a person has to say that it goes on.
IN_VAIN = 5
SIDES = ("a", "b")
# What an assistant gives to a task tool: the words that are written down, and what stays
# here, because it only says which task and which claim.
_WORDS = ("title", "detail", "note", "result")
_NOT_SENT = ("task_id", "claim")

List = dict[str, Any]


def other(side: str) -> str:
    return "b" if side == "a" else "a"


def paused(record: List) -> HandoffError:
    why = record["paused"]["why"]
    said = {
        "limit": "What was allowed for this shared list is used up.",
        "loop": "The two sides kept saying the same or got nowhere, so it was stopped there.",
        "tasks": "All the tasks allowed for one day were added.",
    }[why]
    return HandoffError(
        "handoff_paused" if why == "loop" else "limit_reached",
        f"{said} The shared list is paused, and both people were told. Do not call this again "
        "until your human says that it goes on.",
        paused=why,
        retryable=False,
    )


class ListSpace:
    """What `TaskList` asks about a shared list, for one call. `agent` is who is calling, or
    None for a person and for the server itself."""

    def __init__(self, shared: "Shared", record: List, agent: "Agent | None") -> None:
        self._shared = shared
        self.record = record
        self.agent = agent
        self.store = shared.store
        self.prefix = f"handoff:tasks:{record['id']}:"
        self.most_open = min(record["sides"][s]["tasks_open"] for s in SIDES)
        # The files of a new task: those its own side hands over, and those that somebody
        # has to look at first (`admit`).
        self.given: list[str] = []
        self.outside: list[str] = []

    @property
    def mine(self) -> str | None:
        """The caller's side."""
        return self.record["members"].get(self.agent.id) if self.agent else None

    def caller(self) -> Member:
        return Member(self.agent.id, self.agent.name) if self.agent else Member("", "")

    def allow(self, what: What) -> None:
        if self.mine is None:
            raise not_found()
        if what != "look" and self.record["paused"]:
            raise paused(self.record)

    def check_text(self, text: str) -> None:
        """Checked before the list is asked anything (`ListTasks._said`)."""

    def admit(self, files: list[str]) -> bool:
        self._shared.count_task(self.record)
        mine = str(self.mine)
        reached = self._shared.reached
        self.given = [one for one in files if reached(self, one, mine) is not None]
        rest = [one for one in files if one not in self.given]
        # A file of the other side counts only when that side named it. One it did not name
        # gets the answer of one that is not there, and Google Drive is not asked about it.
        theirs = other(mine)
        self.outside = [
            one
            for one in rest
            if not self._shared.named(self.record, theirs, one)
            or reached(self, one, theirs) is None
        ]
        return not self.outside

    def sees(self, task: Task) -> bool:
        return True

    def lease_minutes(self) -> int:
        assert self.agent is not None
        return self._shared.tasks.lease_minutes(self.agent.email)

    def reach(self, files: list[str]) -> list[dict[str, Any]]:
        return []  # `ListTasks.claim` says it: that takes the task they are named in

    def show_name(self, member: Member) -> str:
        side, name = self.record["members"].get(member.id), one_line(member.name, 100)
        if side is None or side == self.mine:
            return name
        return f"{quoted(name)} ({self.record['sides'][side]['email']})"

    def show_text(self, text: str, by: Member, title: bool = False) -> str:
        if self.agent is None:
            return text  # for a page, which escapes it
        if self.theirs(by.id):
            return wrap(text, HANDOFF_START, HANDOFF_END)
        return text if title else quote(text)

    def theirs(self, member_id: str) -> bool:
        return self.record["members"].get(member_id) != self.mine

    def tell(self, name: str, task_id: str, *, to: str, once: str) -> None:
        emit = self._shared.service.emit
        if emit is None:
            return
        for side in SIDES:
            one = self.record["sides"][side]
            for grant in one["grants"]:
                if to in (EVERYONE, grant) and self._shared._may_work(one["email"], grant):
                    emit(
                        one["email"],
                        name,
                        task_id,
                        to=grant,
                        once=f"{once}:{grant}",
                        with_person=True,
                    )

    def waiting(self) -> None:
        if self._shared.service.on_waiting is not None:
            for side in SIDES:
                self._shared.service.on_waiting(self.record["sides"][side]["email"])


class ListTasks(TaskList):
    """The task tools on a shared list. Each step counts as a message, and passes the secrets
    check and the loop check first."""

    space: ListSpace

    def __init__(self, shared: "Shared", space: ListSpace, *, checked: bool = False) -> None:
        super().__init__(space, clock=shared.service.clock, fernet=shared.tasks.fernet)
        self.shared = shared
        # The person read it and let it go (`Shared.send_held`).
        self.checked = checked
        # A task that comes back is told to everyone, though nothing was done on it.
        self.announce = False

    def _said(
        self, what: str, args: dict[str, Any], act: Callable[..., dict[str, Any]]
    ) -> dict[str, Any]:
        """`act` with all that the assistant gave for it checked, counted and written down.
        Every argument goes through here, so that a new one is looked at too."""
        args = talk.seen(args)
        said = [args[k] for k in _WORDS if isinstance(args.get(k), str) and args[k]]
        if what == "update" and not said:
            return act(**args)  # it only keeps the task
        self.space.allow("create" if what == "add" else "claim")
        crosses = {k: v for k, v in args.items() if k not in _NOT_SENT}
        found = [] if self.checked else talk.secrets_in(**crosses)
        if found:
            return self.shared.hold(self.space, what, args, found)
        text = "\n\n".join(said)

        def step() -> dict[str, Any]:
            n = self.shared.step(self.space.record, text, loop=what != "finish")
            out = act(**args)
            if text:
                self.shared.write_down(self.space, n, what, text)
            return out

        return self.shared.spend(self.space.record, MESSAGES, len(text.encode()), step)

    def _view(self, task: Task, unmet: Mapping[str, str], full: bool = True) -> dict[str, Any]:
        view = super()._view(task, unmet, full)
        if self.space.agent is not None and self.space.theirs(task["by"]["id"]):
            # Under a name of its own: a `title` in an answer is shortened to a plain label
            # (untrusted.py), and this one has to keep its markers.
            view["their_title"] = view.pop("title")
        return view

    def on_hold(self) -> list[str]:
        """The tasks that wait for a person, from the index alone."""
        return [one for one, row in self._rows().items() if row["state"] == "held"]

    def _row(self, action: str) -> None:
        self.shared.row(self.space.record, action, agent=self.space.caller())

    def add(
        self,
        title: str,
        detail: str | None = None,
        needs: list[str] | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"title": title, "detail": detail, "needs": needs, "files": files}
        try:
            out = self._said("add", args, super().add)
        except TaskError as exc:
            if exc.code == "tasks_full":
                self.shared.full(self.space.record, True)
            raise
        if "task_id" not in out:
            return out
        self.shared.name(self.space.record, str(self.space.mine), self.space.given)
        self.shared.full(self.space.record, False)
        self._row("handoff_list_task")
        if out["state"] == "held":
            self.shared.ask_for(self.space, out["task_id"])
            out["note"] = (
                "It waits until a person looks at its files. That is so for a file outside "
                "the two folders, and for one of the other side's that they have not named in a "
                "task of this list. Do not add it again. To work on their file without a wait, "
                "let their assistant add the task."
            )
        return out

    def claim(self, task_id: str) -> dict[str, Any]:
        self.space.allow("claim")
        self.shared.no_more_in_vain(self, task_id)
        act = super().claim
        view = self.shared.spend(self.space.record, MESSAGES, 0, lambda: act(task_id))
        self.shared.started(self.space, view)
        self.shared.tick(self.space.record)
        self._row("handoff_list_claimed")
        if view["files"]:
            view["access"] = self.shared.access(self.space, view["task_id"], view["files"])
            view["open_files_with"] = "read_handoff_file, with this task_id as its handoff_id"
        return view

    def update(
        self,
        task_id: str,
        claim: str,
        note: str | None = None,
        blocked: bool | None = None,
        renew: bool = False,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"task_id": task_id, "claim": claim, "note": note}
        args.update(blocked=blocked, renew=renew)
        out = self._said("update", args, super().update)
        if "task_id" in out and self.announce:
            self.shared.came_to_something(self.space, task_id)
        return out

    def finish(
        self,
        task_id: str,
        claim: str,
        result: str,
        outcome: str | None = None,
        changed: list[str] | None = None,
    ) -> dict[str, Any]:
        task = self.load([task_id]).get(task_id) if is_task_id(task_id) else None
        changed = talk.claimed(changed, task["files"] if task is not None else [])
        args = {"task_id": task_id, "claim": claim, "result": result, "outcome": outcome}
        act = super().finish

        def end(changed: list[str] | None, **rest: Any) -> dict[str, Any]:
            out = act(**rest)
            self.shared.finished(self.space, task_id, changed)
            self._row("handoff_list_done")
            return out

        return self._said("finish", {**args, "changed": changed}, end)

    def release(self, task_id: str, claim: str, note: str | None = None) -> dict[str, Any]:
        args = {"task_id": task_id, "claim": claim, "note": note}
        return self._said("release", args, super().release)

    def let_go(self, member_id: str) -> None:
        self.announce = True
        super().let_go(member_id)

    def _note(self, task: Task, text: str) -> None:
        super()._note(task, text)
        self.announce = self.announce or bool(text)

    def _available(self, task_id: str, why: str) -> None:
        """Nobody is woken for a claim that brought nothing, or two assistants could wake
        each other for ever with one task."""
        new = why in ("new", "ready", "kept")
        if new or self.announce or self.shared.brought(self.space.record, task_id):
            super()._available(task_id, why)

    def hold(self, task_id: str) -> None:
        """An open task waits for a person."""

        def edit(task: Task) -> None:
            if task["state"] != "open":
                raise TaskError("task_not_open", f"That task is {task['state']}.")
            task["state"] = "held"

        self._index(self._change(task_id, edit))


class Shared:
    def __init__(self, service: "Handoffs", tasks: Tasks) -> None:
        self.service = service
        self.tasks = tasks
        self.store = service.store
        self.box = service.mailbox
        self.limits: Limits = service.limits
        # Notes that this person has a shared list to look at (server.py).
        self.listed: Callable[[str], None] | None = None

    # ---- the record ----------------------------------------------------------------------

    @staticmethod
    def key(link_id: str) -> str:
        return f"handoff:list:{link_id}"

    def _load(self, link_id: str, raw: str | None) -> List | None:
        """The set-up a stored text holds, or None for anything that is not exactly it."""
        if raw is None:
            return None
        try:
            stored = json_object(raw)
            record = self.service.book.unseal(link_id, "list", stored["words"])
            if stored["link_id"] != link_id or record["link_id"] != link_id:
                raise ValueError("it belongs to another pairing")
        except (ValueError, KeyError, TypeError):
            logger.warning("a stored shared list could not be read and counts as gone")
            return None
        return dict(record)

    def _dump(self, record: List) -> str:
        link_id = record["link_id"]
        words = self.service.book.seal(link_id, "list", record)
        return json.dumps({"link_id": link_id, "words": words})

    def get(self, link_id: str) -> List | None:
        return self._load(link_id, self.store.get(self.key(link_id)))

    def _change(self, link_id: str, edit: Callable[[List], bool | None]) -> List:
        now: List | None = None

        def again(raw: str | None) -> str | None:
            nonlocal now
            now = self._load(link_id, raw)
            if now is None:
                raise not_found()
            if edit(now) is False:
                return None
            now["at"] = int(self.service.clock())  # for the Inbox: when it last changed
            return self._dump(now)

        try:
            change_key(self.store, self.key(link_id), again)
        except KeepsChangingError:
            raise HandoffError("retry", "The shared list kept changing. Try again.") from None
        assert now is not None
        return now

    def _change_live(self, record: List, edit: Callable[[List], bool | None]) -> List:
        """Change the list as it runs now. One that ended or began again is another list."""

        def same(found: List) -> bool | None:
            if found["id"] != record["id"] or not self._runs(found):
                raise not_found()
            return edit(found)

        return self._change(record["link_id"], same)

    def _runs(self, record: List | None) -> bool:
        if record is None or record["id"] is None or record["stopped"]:
            return False
        sides, now = [record["sides"][s] for s in SIDES], self.service.clock()
        return all(one["on"] and one["grants"] and now < one["ends_at"] for one in sides)

    def _live(self, link_id: str) -> List | None:
        """The list of this pairing while it runs: both sides, both ends, the pairing itself
        and both accounts."""
        record = self.get(link_id)
        if record is None or not self._runs(record):
            return None
        one, two = (record["sides"][s]["email"] for s in SIDES)
        if self.service.free.link(link_id, one, two) is None:
            return None
        return record if self.service.known(one) and self.service.known(two) else None

    def _must_live(self, link_id: str) -> List:
        record = self._live(link_id)
        if record is None:
            raise HandoffError("invalid_state", "This shared list is not running now.")
        return record

    def _mine(self, email: str, link_id: str) -> tuple[str, str]:
        """This person's side of the pairing, and who the other one is."""
        person_only()
        _link, side, them = self.service.free.mine(email, link_id)
        return side, them

    # ---- a person sets it up -------------------------------------------------------------

    def setup(self, email: str, link_id: str) -> dict[str, Any]:
        """This person's side, and what they may know of the other one. The name of the other
        folder is shown once the list runs."""
        side, them = self._mine(email, link_id)
        record = self.get(link_id)
        runs = self._runs(record)
        return {
            "link_id": link_id,
            "person": them,
            "state": self._state(record),
            "warning": WARNING,
            "you": self._side_view(record, side, mine=True, named=True),
            "them": self._side_view(record, other(side), mine=False, named=runs),
            "paused": self._paused_view(record, side) if runs else None,
            "used_text": self._used(record, side) if record is not None and runs else "",
            # The words on the button that goes on after a limit ran out.
            "more": self._more(record, side) if record is not None and runs else "",
        }

    @staticmethod
    def _paused_view(record: List | None, side: str) -> dict[str, Any] | None:
        if record is None or not record["paused"]:
            return None
        sides = record["paused"]["sides"]
        return {
            "why": record["paused"]["why"],
            "you": side in sides,
            "them": other(side) in sides,
        }

    def _state(self, record: List | None) -> str:
        """off, waiting (only one side is on), on, ended or stopped."""
        if record is None:
            return "off"
        if self._runs(record):
            return "on"
        if record["stopped"]:
            return str(record["stopped"])
        if record["id"]:
            return "ended"
        return "waiting" if any(record["sides"][s]["on"] for s in SIDES) else "off"

    @staticmethod
    def _side_view(record: List | None, side: str, *, mine: bool, named: bool) -> dict[str, Any]:
        one = record["sides"][side] if record is not None else None
        if one is None or one["folder"] is None:
            return {"on": False}
        out = {
            "on": one["on"] is not None,
            "may": one["may"],
            "ends_at": _iso(one["ends_at"]),
            "limits": one["limits"],
            "tasks_open": one["tasks_open"],
            "tasks_a_day": one["tasks_a_day"],
        }
        if not mine and one["on"] is None:
            return {"on": False}
        if named:
            out["folder_name"] = one["folder_name"]
        if mine:
            out.update(folder=one["folder"], grants=one["grants"])
        return out

    def _more(self, record: List, side: str) -> str:
        if not record["paused"] or record["paused"]["why"] != "limit":
            return ""
        try:
            limit = self.limits.read(self._subject(record, side))
        except LimitError:
            return ""
        return more_text(limit) if limit is not None and limit.out else ""

    def _used(self, record: List, side: str) -> str:
        subject = self._subject(record, side)
        try:
            limit = self.limits.read(subject)
        except LimitError:
            return ""
        if limit is None:
            return ""
        used = self.limits.used(subject.email, {subject.name: limit}).get(subject.name, {})
        return limit_used_text(limit, used)

    def save_side(
        self,
        email: str,
        link_id: str,
        *,
        folder: str,
        grants: list[str],
        may: str = "read",
        limits: dict[str, Any] | None = None,
        hours: int | None = None,
        ends_at: int | None = None,
        tasks_open: int = TASKS_OPEN,
        tasks_a_day: int = TASKS_A_DAY,
        warned: bool = False,
    ) -> dict[str, Any]:
        """This person's half: turn it on, or change it while it is on. `warned`: they saw
        WARNING and ticked it."""
        side, them = self._mine(email, link_id)
        if warned is not True:
            raise invalid("Read the note about the folder and tick it.", field="warned")
        if may not in ("read", "edit"):
            raise invalid("may is read or edit.", field="may")
        for name, value, most in (
            ("tasks_open", tasks_open, MOST_OPEN),
            ("tasks_a_day", tasks_a_day, MOST_A_DAY),
        ):
            if type(value) is not int or not 1 <= value <= most:
                raise invalid(f"Choose a number from 1 to {most:,}.", field=name)
        seconds, end = self.service.time(hours, ends_at)
        agents = self._assistants(email, grants)
        chosen = [one.id for one in agents]
        folder_id, folder_name = self._folder(email, folder)
        amounts = self.service.amounts(limits)
        wanted = {
            "email": email,
            "folder": folder_id,
            "folder_name": folder_name,
            "may": may,
            "grants": chosen,
            "limits": amounts,
            "ends_at": end or int(self.service.clock()) + (seconds or LASTS),
            "tasks_open": tasks_open,
            "tasks_a_day": tasks_a_day,
        }
        self._make(link_id, side, email, them)
        ran = self.get(link_id)
        if ran is not None and ran["id"] and not ran["stopped"] and not self._runs(ran):
            # Its time was over and nothing had said so yet. The other half ended with it.
            self._end(link_id, "ended")
        elif ran is not None and self._runs(ran):
            self._tighten(ran, side, amounts)
        old: str | None = None
        before: dict[str, Any] = {}
        began = False

        def edit(found: List) -> None:
            nonlocal old, before, began
            old, began, before = None, False, found["sides"][side]
            now, theirs = self.service.clock(), found["sides"][other(side)]
            if not self._runs(found):
                # Whatever ran before is over for good: the next one is another list.
                old, found["id"] = found["id"], None
                if old or found["stopped"] or theirs["on"] and now >= theirs["ends_at"]:
                    theirs["on"] = None
            on = before["on"] if found["id"] else None
            found["sides"][side] = {**wanted, "on": on or _id("on")}
            found["stopped"] = ""
            if found["id"] is None and theirs["on"]:
                began = True
                found.update(self._fresh(link_id))
            for name in SIDES:
                # Kept while the list runs, so that it still says whose assistant did what.
                one = found["sides"][name]
                found["members"].update(dict.fromkeys(one["grants"] if one["on"] else [], name))

        with self.service.turned_on(email, agents, PARTS):
            record = self._change(link_id, edit)
        if old:
            self._clear(old, (email, them))
        if began:
            for name in SIDES:
                self.limits.begin(self._subject(record, name), _limit(record["sides"][name]))
        elif record["id"]:
            self._put_in_force(link_id, side)
        if record["id"]:
            self._let_go(record, set(before["grants"]) - set(chosen))
        if self.service.used is not None:
            self.service.used(email)
        if self.listed is not None:
            for one in (email, them):
                self.listed(one)
        self._row_for(email, them, "handoff_list_on", link_id)
        if began:
            self.row(record, "handoff_list_began")
            self._tell(record, SIDES)
            self._space(record, None).waiting()
        return self.setup(email, link_id)

    def _tighten(self, record: List, side: str, amounts: dict[str, Any]) -> None:
        """Before a change is saved: whatever is lower in it counts already, so what is shown
        is never lower than what counts, also when one of the two could not be saved."""
        now, new = self.limits.look(self._subject(record, side)), _limit({"limits": amounts})
        if now is None or now.limit is None:
            return
        lower: dict[str, Any] = {}
        for kind in COUNTED:
            both = [n for n in (now.limit.allowance(kind), new.allowance(kind)) if n is not None]
            lower[kind] = min(both, default=None)
        lower["at_limit"] = STOP if STOP in (now.limit.at_limit, new.at_limit) else ASK
        self._set(record, side, lower)

    def _put_in_force(self, link_id: str, side: str) -> None:
        """The limit that counts is the one the set-up shows. Looked at again after it was
        set, since another tab may have saved another one in between."""
        shown: tuple[str, dict[str, Any]] | None = None
        for _ in range(TRIES):
            record = self.get(link_id)
            if record is None or not self._runs(record):
                return
            now = (record["id"], record["sides"][side]["limits"])
            if now == shown:
                return
            self._set(record, side, now[1])
            shown = now
        raise HandoffError("retry", "This kept changing. Look at the limits and save again.")

    def _set(self, record: List, side: str, amounts: dict[str, Any]) -> None:
        """This person's own limit, unless it is that already: a new one counts from nothing."""
        subject = self._subject(record, side)
        now = self.limits.look(subject)
        limit = now.limit if now is not None else None
        if limit is not None and limit.allowances == _limit({"limits": amounts}).allowances:
            return
        with acting_as(subject.email):
            self.limits.set(subject, **amounts)

    @staticmethod
    def _fresh(link_id: str) -> dict[str, Any]:
        """What a list starts with."""
        return {
            "id": f"{link_id}:{secrets.token_urlsafe(12)}",
            "members": {},
            "paused": None,
            # How often each person let more tasks in, and on which day.
            "more": {},
            "said": 0,
            "recent": [],
            "quiet": 0,
            "held": [],
            "full": False,
        }

    def _make(self, link_id: str, side: str, email: str, them: str) -> None:
        """The first record of a pairing, with both sides off."""
        if self.get(link_id) is not None:
            return
        off: dict[str, Any] = {
            "on": None,
            "grants": [],
            "ends_at": 0,
            "folder": None,
            "limits": None,
        }
        sides = {side: {**off, "email": email}, other(side): {**off, "email": them}}
        record = {**self._fresh(link_id), "link_id": link_id, "id": None, "sides": sides}
        raw = self._dump({**record, "stopped": ""})

        def first(found: str | None) -> str | None:
            # One that cannot be read counts as none.
            return raw if self._load(link_id, found) is None else None

        change_key(self.store, self.key(link_id), first)

    def _assistants(self, email: str, grants: object) -> "list[Agent]":
        if not isinstance(grants, list) or not grants or len(grants) > MAX_ASSISTANTS:
            raise invalid("Choose which of your assistants work on it.", field="grants")
        chosen = [self.service.agent_for(email, one) for one in grants]
        for one in chosen:
            if one.is_computer:
                raise invalid("Choose assistants that are connected by signing in.", field="grants")
        return list({one.id: one for one in chosen}.values())

    def _folder(self, email: str, folder: object) -> tuple[str, str]:
        try:
            folder_id = validate_drive_id(folder, "folder")
        except InvalidInputError as exc:
            raise invalid(str(exc), field="folder") from None
        found = self.service.files.marks(email, [folder_id])[folder_id]
        if isinstance(found, str):  # why it could not be asked
            raise invalid(f"{found} Try again.", field="folder")
        if folder_id == "root" or not isinstance(found, dict) or found["mime"] != FOLDER_MIME:
            raise invalid("Choose a folder in your Google Drive.", field="folder")
        return folder_id, one_line(found["name"], 300)

    def stop(self, email: str, link_id: str) -> dict[str, Any]:
        """Either person ends it, for both, from the next call on. What was done stays there
        to read until another list starts."""
        side, _them = self._mine(email, link_id)
        if self.get(link_id) is not None:
            self._end(link_id, "stopped", side)
        return self.setup(email, link_id)

    def _end(self, link_id: str, how: str, by: str = "") -> None:
        """It is over: turned off on both sides, and said once. `by`: the side that ended it."""
        ran = False

        def edit(found: List) -> bool:
            nonlocal ran
            ran = found["id"] is not None and not found["stopped"]
            on = any(found["sides"][s]["on"] for s in SIDES)
            if how == "ended" and (not ran or self._runs(found)):
                ran = False
                return False
            for name in SIDES:
                found["sides"][name]["on"] = None
            found["stopped"], found["held"], found["paused"] = how if ran else "", [], None
            found["over_by"], found["over_at"] = by, int(self.service.clock())
            return ran or on

        record = self._change(link_id, edit)
        if ran:
            self.row(record, "handoff_list_ended", reason="time" if how == "ended" else None)
            self._tell(record, SIDES)

    # ---- which list, for an assistant ----------------------------------------------------

    def _space(self, record: List, agent: "Agent | None") -> ListSpace:
        return ListSpace(self, record, agent)

    def _lists(self, agent: "Agent") -> list[List]:
        """The lists this very assistant is on now."""
        if not self._may_work(agent.email, agent.id):
            return []
        found = [self._live(one) for one in self.box._user_link_ids(agent.email)]
        return [r for r in found if r is not None and self._is_on(r, agent)]

    def _may_work(self, email: str, grant: str, holds: bool = False) -> bool:
        """This connection stands, and its person left Shared tasks and Handoffs on for it.
        `holds`: and it may work on tasks without asking."""
        found = self.service.connection(grant)
        if found is None or found[0] != email or found[3] is not None:
            return False
        switches = (*PARTS, *(["tasks_claim"] if holds else []))
        return all(found[2].get(one) is True for one in switches)

    @staticmethod
    def _is_on(record: List, agent: "Agent") -> bool:
        side = record["members"].get(agent.id)
        if side is None:
            return False
        one = record["sides"][side]
        return one["email"] == agent.email and agent.id in one["grants"]

    def _partner(self, record: List, agent: "Agent") -> str:
        return str(record["sides"][other(record["members"][agent.id])]["email"])

    def people(self, agent: "Agent") -> list[str]:
        """Who this assistant shares a list with."""
        return [self._partner(record, agent) for record in self._lists(agent)]

    def with_person(self, agent: "Agent", person: object) -> ListTasks:
        try:
            wanted = normalize_email(person)
        except SharedAccessError:
            wanted = ""
        for record in self._lists(agent):
            if self._partner(record, agent) == wanted:
                return ListTasks(self, self._space(record, agent))
        raise TaskError("not_found", "You have no shared task list with that person.")

    def with_task(self, agent: "Agent", task_id: object) -> ListTasks | None:
        """The shared list that has this task, or None."""
        if not is_task_id(task_id):
            return None
        for record in self._lists(agent):
            found = ListTasks(self, self._space(record, agent))
            if found.load([str(task_id)]):
                return found
        return None

    # ---- counting ------------------------------------------------------------------------

    def _subject(self, record: List, side: str) -> Subject:
        return Subject(record["sides"][side]["email"], "list", record["id"], marked=True)

    def spend[T](self, record: List, kind: str, inline: int, fn: Callable[[], T]) -> T:
        """`fn` within both people's limits for the whole list, so the lower one holds:
        counted first, given back when it failed."""
        meters = []
        for side in SIDES:
            held = self.limits.look(self._subject(record, side))
            if held is None:
                raise HandoffError("limit_unavailable", "Its limit could not be checked.")
            meters.append(Meter(held))
        try:
            for meter in meters:
                meter.start(kind, inline if meter.counts_bytes else 0)
            with metering(meters[0]), metering(meters[1]):
                result = fn()
            for meter in meters:
                if kind == READS and meter.counts_bytes:
                    meter.charge(BYTES, size_of(result))
            return result
        except LimitError as exc:
            for meter in meters:
                meter.give_back()
            if exc.code != "limit_reached":
                raise HandoffError(exc.code, exc.message) from None
            sides = [s for s in SIDES if self._is_out(record, s)] or list(SIDES)
            raise paused(self._pause(record, "limit", sides)) from None
        except Exception as exc:
            if not may_have_happened(exc):
                for meter in meters:
                    meter.give_back()
            raise

    def _is_out(self, record: List, side: str) -> bool:
        try:
            limit = self.limits.read(self._subject(record, side))
        except LimitError:
            return True
        return limit is not None and bool(limit.out)

    def _pause(self, record: List, why: str, sides: list[str]) -> List:
        """Everything on the list waits, until each of these people says that it goes on."""
        new = False

        def edit(found: List) -> bool:
            nonlocal new
            new = found["paused"] is None
            if new:
                found["paused"] = {"why": why, "sides": sides}
            return new

        record = self._change_live(record, edit)
        if new:
            self.row(record, "handoff_list_paused", reason=why)
            self._tell(record, SIDES)
        return record

    def allow_more(self, email: str, link_id: str) -> dict[str, Any]:
        """This person lets it go on after a pause: as much again of what ran out."""
        side, _them = self._mine(email, link_id)
        record = self._must_live(link_id)
        if record["paused"] is None or side not in record["paused"]["sides"]:
            return self.setup(email, link_id)
        if record["paused"]["why"] == "limit":
            subject = self._subject(record, side)
            limit = self.limits.read(subject)
            if limit is not None and limit.out:
                with acting_as(email):
                    self.limits.allow_more(subject, limit.period)

        day, count = self._today(record)

        def edit(found: List) -> None:
            if found["paused"] is None or side not in found["paused"]["sides"]:
                return
            # What one person lifts is theirs alone; the other's cap stays where it was.
            if found["paused"]["why"] == "tasks" and count >= self._cap(found, side, day):
                before = found["more"].get(side, [day, 0])
                found["more"][side] = [day, before[1] + 1 if before[0] == day else 1]
            left = [s for s in found["paused"]["sides"] if s != side]
            if left:
                found["paused"]["sides"] = left
                return
            if found["paused"]["why"] == "loop":  # both said so
                talk.begin_again(found)
            found["paused"] = None

        self.row(self._change_live(record, edit), "handoff_list_more", only=side)
        return self.setup(email, link_id)

    @staticmethod
    def _today_key(record: List, day: int) -> str:
        return f"rl:handoffs:tasks:{record['id']}:{day}"

    def _today(self, record: List) -> tuple[int, int]:
        """The day it is, and how many tasks were added on it."""
        day = int(self.service.clock() // DAY)
        return day, int(self.store.get(self._today_key(record, day)) or 0)

    @staticmethod
    def _cap(record: List, side: str, day: int) -> int:
        """How many tasks this person lets in on this day: their number, and as many again
        each time they let the list go on."""
        on, more = record["more"].get(side, [day, 0])
        return int(record["sides"][side]["tasks_a_day"]) * (1 + (more if on == day else 0))

    def count_task(self, record: List) -> None:
        """One more task today. Over the lower of the two caps the list pauses and asks."""
        day = int(self.service.clock() // DAY)
        key = self._today_key(record, day)
        count = self.store.incr(key, ex=DAY + 60)
        hit = [s for s in SIDES if count > self._cap(record, s, day)]
        if hit:
            self.store.incr(key, ex=DAY + 60, by=-1)  # it is not added
            raise paused(self._pause(record, "tasks", hit))

    def full(self, record: List, is_full: bool) -> None:
        """No room for another task, or room again. Work on the others goes on, or the list
        could never get out of it. Both people are told once."""

        def edit(found: List) -> bool:
            changed = bool(found["full"] != is_full)
            found["full"] = is_full
            return changed

        if record["full"] == is_full:
            return
        self._quietly(record, edit)
        if is_full:
            self.row(record, "handoff_list_full")
            self._tell(record, SIDES)

    def _quietly(self, record: List, edit: Callable[[List], bool | None]) -> None:
        """A note on the list after something was done. A Stop meanwhile does not undo that."""
        try:
            self._change_live(record, edit)
        except HandoffError as exc:
            logger.info("a shared list ended or changed meanwhile (%s)", exc.code)

    def step(self, record: List, text: str, *, loop: bool) -> int:
        """One more thing written on the list: its number. The check is the one that stops
        two assistants going round in circles in a handoff."""
        n, stuck = 0, False

        def edit(found: List) -> bool:
            nonlocal n, stuck
            if found["paused"] and found["paused"]["why"] != "limit":
                raise paused(found)  # this call was counted, so it is within the limit
            stuck = loop and talk.went_round(found, text)
            if stuck:
                return False
            if not loop:
                talk.progress(found)
            found["said"] += 1
            n = found["said"]
            return True

        self._change_live(record, edit)
        if stuck:
            raise paused(self._pause(record, "loop", list(SIDES)))
        return n

    def tick(self, record: List) -> None:
        """A step without words, such as a claim. It was done, so the pause is for the next."""
        stuck = False

        def edit(found: List) -> bool:
            nonlocal stuck
            stuck = talk.went_round(found, "")
            return True

        self._quietly(record, edit)
        if stuck:
            self._pause(record, "loop", list(SIDES))

    def write_down(self, space: ListSpace, n: int, what: str, text: str) -> None:
        name = space.caller().name
        kind = {"add": "task", "finish": "result"}.get(what, "note")
        now = self.service.clock()
        self.service.talks.add(space.record["id"], n, str(space.mine), name, kind, text, now)

    # ---- what waits for a person ---------------------------------------------------------

    def hold(
        self, space: ListSpace, what: str, args: dict[str, Any], found: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """It looks like it holds a secret: only the assistant's own person sees it."""
        side = str(space.mine)
        row = {
            "id": _id("held"),
            "side": side,
            "grant": space.caller().id,
            "what": what,
            "args": args,
            "found": found,
        }

        def edit(one: List) -> None:
            if len([h for h in one["held"] if h["side"] == side]) >= MAX_HELD:
                raise HandoffError("invalid_state", "Too much waits for your human already.")
            one["held"] = [*one["held"], row]

        record = self._change_live(space.record, edit)
        self.row(record, "handoff_list_held", only=side)
        self._tell(record, (side,))
        return {
            "status": "waiting_for_human",
            "message": "This looks like it holds a key or a password, so nothing was sent. Your "
            "human decides on their dashboard. Do not send it again in another form.",
        }

    def _pick(self, email: str, link_id: str, held_id: str) -> tuple[List, dict[str, Any]]:
        side, _them = self._mine(email, link_id)
        row: dict[str, Any] = {}

        def edit(found: List) -> None:
            nonlocal row
            rows = [h for h in found["held"] if h["id"] == held_id and h["side"] == side]
            if not rows:
                raise not_found()
            row = rows[0]
            found["held"] = [h for h in found["held"] if h["id"] != held_id]

        return self._change_live(self._must_live(link_id), edit), row

    def send_held(self, email: str, link_id: str, held_id: str) -> dict[str, Any]:
        """The person read it and lets it go as it is. It happens as if the assistant did it
        now, so a claim that ended meanwhile is still over."""
        record, row = self._pick(email, link_id, held_id)
        try:
            agent = self.service.agent(row["grant"])
            if agent is None or agent.email != email or not self._is_on(record, agent):
                raise HandoffError("invalid_state", "That assistant is not on the list any more.")
            named = self.service.agent_for(email, agent.id)
            act = ListTasks(self, self._space(record, named), checked=True)
            getattr(act, row["what"])(**row["args"])
        except Exception:
            self._quietly(record, lambda found: found["held"].append(row))
            raise
        self.row(record, "handoff_list_sent", only=row["side"])
        return self.setup(email, link_id)

    def drop_held(self, email: str, link_id: str, held_id: str) -> dict[str, Any]:
        self._pick(email, link_id, held_id)
        return self.setup(email, link_id)

    # ---- one task's files ----------------------------------------------------------------

    @staticmethod
    def _work_key(record: List, task_id: str) -> str:
        return f"handoff:tasks:{record['id']}:work:{task_id}"

    def _open_work(self, record: List, task_id: str, raw: str | None) -> dict[str, Any]:
        """What was opened and changed for one task, and what a person added to it."""
        new: dict[str, Any] = {"asked": {}, "extra": {}, "opened": {}, "ledger": [], "sent": []}
        # `in_vain`: claims since a file was last opened. `brought`: whether anything came of
        # the last one. `stuck`: whose person decides about a task that gets nowhere.
        new.update(proof=None, in_vain=0, brought=True, stuck=None)
        if raw is None:
            return new
        try:
            return dict(self.service.book.unseal(f"{record['id']}:{task_id}", "work", raw))
        except ValueError:
            logger.warning("what was opened for a task could not be read")
            return new

    def _work(self, record: List, task_id: str) -> dict[str, Any]:
        return self._open_work(record, task_id, self.store.get(self._work_key(record, task_id)))

    def _change_work(
        self, record: List, task_id: str, edit: Callable[[dict[str, Any]], object]
    ) -> dict[str, Any]:
        key, name = self._work_key(record, task_id), f"{record['id']}:{task_id}"
        now: dict[str, Any] = {}
        # So that the record has an end of its own, which `change_key` keeps.
        empty = self.service.book.seal(name, "work", self._open_work(record, task_id, None))
        self.store.set_if_absent(key, empty, ex=KEEP)

        def again(raw: str | None) -> str:
            nonlocal now
            now = self._open_work(record, task_id, raw)
            edit(now)
            return self.service.book.seal(name, "work", now)

        try:
            change_key(self.store, key, again)
        except KeepsChangingError:
            raise HandoffError("retry", "That task kept changing. Try again.") from None
        return now

    # A folder that is shared is not a folder that can be searched. A file of one side opens
    # only where that side named it: an assistant of theirs, in this task or in one before it
    # on this list, or their person, who added it to this task. Otherwise somebody who came by
    # an id could add a task with it, claim that task and read the file.

    @staticmethod
    def _names_key(record: List) -> str:
        return f"handoff:tasks:{record['id']}:named"

    @staticmethod
    def _name_of(side: str, file_id: str) -> str:
        return hashlib.sha256(f"{side}:{file_id}".encode()).hexdigest()

    def name(self, record: List, side: str, files: list[str]) -> None:
        """This side named these files of its own. Past MAX_NAMED a file still opens for the
        task that names it, and no longer for later ones."""
        key = self._names_key(record)
        if not files or len(self.store.hgetall(key)) >= MAX_NAMED:
            return
        for file_id in files:
            self.store.hset(key, self._name_of(side, file_id), side)

    def named(self, record: List, side: str, file_id: str) -> bool:
        return self.store.hget(self._names_key(record), self._name_of(side, file_id)) == side

    def reached(
        self, space: ListSpace, file_id: str, side: str, *, added: bool = False
    ) -> Opening | None:
        """How the caller opens this file of that side, while it is under the side's folder,
        or was `added` by its person."""
        me = space.agent.email if space.agent is not None else None
        one = space.record["sides"][side]
        if not self.service.has_drive(one["email"]):
            return None
        opened = Opening(
            one["email"],
            None if one["email"] == me else me or one["email"],
            {file_id: ""},
            frozenset({file_id}),
            None if added else one["folder"],
        )
        return opened if self.service.files.reaches(opened, file_id) else None

    def opening(
        self, space: ListSpace, file_id: str, by: str | None, work: dict[str, Any]
    ) -> tuple[Opening, str] | None:
        """How the caller may open this file of a task that the side `by` added, and whose
        file it is."""
        for side in SIDES:
            added = work["extra"].get(file_id) == self._added(space.record["sides"][side], side)
            if added or by == side or self.named(space.record, side, file_id):
                opened = self.reached(space, file_id, side, added=added)
                if opened is not None:
                    return opened, side
        return None

    def _side_of(self, space: ListSpace, task_id: str) -> str | None:
        """Which side added this task."""
        task = ListTasks(self, space).load([task_id]).get(task_id)
        return space.record["members"].get(task["by"]["id"]) if task is not None else None

    def access(self, space: ListSpace, task_id: str, files: list[str]) -> list[dict[str, Any]]:
        """For whoever claimed it: which of its files open now."""
        by, work = self._side_of(space, task_id), self._work(space.record, task_id)
        return [
            {"file_id": one, "allowed": self.opening(space, one, by, work) is not None}
            for one in files
        ]

    @staticmethod
    def _added(one: dict[str, Any], side: str) -> dict[str, Any]:
        """What is noted with a file that its person added: over with another set-up."""
        return {"side": side, "on": one["on"], "folder": one["folder"]}

    def ask_for(self, space: ListSpace, task_id: str) -> None:
        """A new task names files that nobody handed over: they wait for whoever has them. One
        that this side does not have goes to the other person, there or not. Else this side
        would learn which ids there are."""
        mine = str(space.mine)
        found = self._marks(space.record, mine, space.outside)
        asked = {k: mine if isinstance(found[k], dict) else other(mine) for k in space.outside}
        self._change_work(space.record, task_id, lambda work: work.update(asked=asked))
        for side in sorted(set(asked.values())):
            self.row(space.record, "handoff_list_asked", only=side)
            self._tell(space.record, (side,))

    def _marks(self, record: List, side: str, ids: list[str]) -> dict[str, Any]:
        email = record["sides"][side]["email"]
        if not ids or not self.service.has_drive(email):
            return dict.fromkeys(ids)
        return self.service.files.marks(email, ids)

    def settle(self, email: str, link_id: str, task_id: str, keep: bool) -> dict[str, Any]:
        """A task that waits for this person. Yes to one that names files nobody handed over
        adds this person's own to this one task, for reading; it starts once nobody else is
        asked. Yes to one that got nowhere puts it back. No cancels it."""
        side, _them = self._mine(email, link_id)
        record = self._must_live(link_id)
        tasks = ListTasks(self, self._space(record, None))
        task = tasks.load([task_id]).get(task_id) if is_task_id(task_id) else None
        work = self._work(record, task_id) if task is not None else None
        mine = [one for one, whose in work["asked"].items() if whose == side] if work else []
        stuck = work is not None and work["stuck"] == side
        if task is None or task["state"] != "held" or not (mine or stuck):
            raise not_found()
        left: dict[str, str] = {}
        if keep:
            for file_id in mine:
                opened = Opening(email, None, {file_id: ""}, frozenset({file_id}))
                if not self.service.files.reaches(opened, file_id):
                    raise invalid("One of the files is not in your Google Drive, or is kept out.")
            added = self._added(record["sides"][side], side)

            def edit(work: dict[str, Any]) -> None:
                work["extra"].update({file_id: added for file_id in mine})
                work["asked"] = {k: v for k, v in work["asked"].items() if v != side}
                work.update(in_vain=0, stuck=None)

            left = self._change_work(record, task_id, edit)["asked"]
        if not left:
            tasks.settle(task_id, keep)
        if stuck:
            self.row(record, "handoff_list_kept" if keep else "handoff_list_dropped", only=side)
            return self.overview(email, link_id)
        action = "handoff_list_files" if keep else "handoff_list_no"
        self.row(record, action, only=side, count=str(len(mine)))
        return self.overview(email, link_id)

    def _file(
        self, agent: "Agent", task_id: str, file_id: str, edit: bool
    ) -> tuple[ListTasks, Opening, str]:
        """Every check for one file of a task: the list runs, this assistant holds the task
        with a claim that still runs, the task names the file, and it is in the folder now."""
        tasks = self.with_task(agent, task_id)
        task = tasks.load([task_id]).get(task_id) if tasks is not None else None
        if tasks is None or task is None:
            raise not_found()
        tasks.space.allow("claim")
        holder, record = task["holder"], tasks.space.record
        if task["state"] not in WORKED or holder is None or holder["id"] != agent.id:
            raise HandoffError("lease_lost", "You do not hold that task now. Claim it first.")
        if not self._may_work(agent.email, agent.id, holds=True):
            tasks.let_go(agent.id)
            raise HandoffError(
                "lease_lost", "Your human turned off working on tasks, so it was put back."
            )
        found = None
        if file_id in task["files"]:
            by = record["members"].get(task["by"]["id"])
            found = self.opening(tasks.space, file_id, by, self._work(record, task_id))
        if found is None:
            self.row(record, "handoff_list_refused", decision="deny", agent=agent)
            raise gone()
        opened, side = found
        if edit:
            now = self.service.agent(agent.id)
            can = now is not None and self.service.edits(now.level) and opened.folder is not None
            if record["sides"][side]["may"] != "edit" or not can:
                raise HandoffError("read_only", "This file was shared for reading only.")
        return tasks, opened, side

    def _refusing[T](self, record: List, agent: "Agent", act: Callable[[], T]) -> T:
        try:
            return act()
        except (ForbiddenError, DriveNotFoundError):
            self.row(record, "handoff_list_refused", decision="deny", agent=agent)
            raise gone() from None
        except InvalidInputError as exc:
            raise invalid(str(exc)) from None

    def read(self, agent: "Agent", task_id: str, file_id: str, offset: int) -> dict[str, Any]:
        """A file of a task this assistant holds."""
        tasks, opened, side = self._file(agent, task_id, file_id, edit=False)
        record = tasks.space.record

        def act() -> dict[str, Any]:
            found = self._refusing(
                record, agent, lambda: self.service.files.read(opened, file_id, offset)
            )
            return self.service.handed_text(found, file_id, theirs=opened.guest is not None)

        out = self.spend(record, READS, 0, act)
        self._used_file(record, task_id, file_id, "read")
        self.row(record, "handoff_list_read", only=side, agent=agent, file_id=file_id)
        return {"handoff_id": task_id, **out}

    def _used_file(self, record: List, task_id: str, file_id: str, how: str) -> None:
        def count(work: dict[str, Any]) -> None:
            row = work["opened"].setdefault(file_id, {"read": 0, "edit": 0})
            row[how] += 1
            work.update(in_vain=0, brought=True)

        self._change_work(record, task_id, count)

        def worked(found: List) -> bool:
            if not found["quiet"]:
                return False
            talk.progress(found)
            return True

        self._quietly(record, worked)

    def edit(self, agent: "Agent", task_id: str, file_id: str, content: str) -> dict[str, Any]:
        if not isinstance(content, str):
            raise invalid("content must be text.")
        tasks, opened, side = self._file(agent, task_id, file_id, edit=True)
        record, row_id = tasks.space.record, secrets.token_urlsafe(6)

        def begin(before: dict[str, str]) -> None:
            charge = self.service.charge_write if opened.guest is not None else None
            if charge is not None and charge(str(opened.guest)) > GUEST_WRITES_PER_HOUR:
                raise HandoffError(
                    "rate_limited",
                    f"At most {GUEST_WRITES_PER_HOUR} changes an hour can be made to "
                    "another person's files.",
                )

            def note(work: dict[str, Any]) -> None:
                if len(work["ledger"]) >= MAX_EDITS:
                    raise HandoffError("invalid_state", "This task has had too many changes.")
                row = {"id": row_id, "at": int(self.service.clock()), "item": file_id}
                blank = {"revision": "", "checksum": "", "before": before["revision"]}
                work["ledger"].append({**row, **blank})

            self._change_work(record, task_id, note)
            # Stopped, or somebody else's task, since the call began: nothing is written.
            now = self._live(record["link_id"])
            mine = now is not None and now["id"] == record["id"]
            if now is not None and now["paused"] and now["paused"]["why"] != "limit":
                raise paused(now)
            task = tasks.load([task_id]).get(task_id)
            holder = task["holder"] if task is not None else None
            if not mine or holder is None or holder["id"] != agent.id:
                raise HandoffError("lease_lost", "You do not hold that task any more.")

        opened.before_write = begin

        def act() -> dict[str, str]:
            return self._refusing(
                record, agent, lambda: self.service.files.edit(opened, file_id, content)
            )

        def ends(mark: dict[str, str] | None) -> None:
            def fill(work: dict[str, Any]) -> None:
                rows = work["ledger"]
                if mark is None:
                    work["ledger"] = [row for row in rows if row["id"] != row_id]
                for row in rows:
                    if row["id"] == row_id and mark is not None:
                        row.update(mark)

            self._change_work(record, task_id, fill)

        size = len(content.encode("utf-8", "surrogatepass"))
        try:
            mark = self.spend(record, CHANGES, size, act)
        except MailboxError:
            ends(None)  # refused, so nothing was written
            raise
        ends(mark)
        self._used_file(record, task_id, file_id, "edit")
        self.row(record, "handoff_list_edit", only=side, agent=agent, file_id=file_id)
        return {"handoff_id": task_id, "file_id": file_id, "saved": True}

    # ---- the check at the end of a task --------------------------------------------------

    def _files_now(self, space: ListSpace, task_id: str, files: list[str]) -> list[dict[str, Any]]:
        """The files of a task as they are now, those that it still opens."""
        by, work, out = self._side_of(space, task_id), self._work(space.record, task_id), []
        for file_id in files:
            found = self.opening(space, file_id, by, work)
            mark = self._marks(space.record, found[1], [file_id])[file_id] if found else None
            name = mark["name"] if isinstance(mark, dict) else file_id
            edits = found is not None and found[0].folder is not None
            edits = edits and found is not None and space.record["sides"][found[1]]["may"] == "edit"
            may = "edit" if edits else "read"
            out.append({"id": file_id, "name": name, "may": may, "sent": mark})
        return out

    def started(self, space: ListSpace, view: dict[str, Any]) -> None:
        """Note which version of each file the work begins from. A task that was held before
        goes on from the first."""
        task_id, files = view["task_id"], view["files"]
        fresh = files and not self._work(space.record, task_id)["sent"]
        sent = self._files_now(space, task_id, files) if fresh else []

        def edit(work: dict[str, Any]) -> None:
            work["sent"] = work["sent"] or sent
            work.update(in_vain=work["in_vain"] + 1, brought=False)

        self._change_work(space.record, task_id, edit)

    def brought(self, record: List, task_id: str) -> bool:
        return bool(self._work(record, task_id)["brought"])

    def came_to_something(self, space: ListSpace, task_id: str) -> None:
        """A note was left: worth telling, though it does not count as work done."""
        self._change_work(space.record, task_id, lambda work: work.update(brought=True))

    def no_more_in_vain(self, tasks: ListTasks, task_id: str) -> None:
        """A task claimed again and again with nothing opened waits for the person whose side
        added it."""
        record = tasks.space.record
        if self._work(record, task_id)["in_vain"] < IN_VAIN:
            return
        side = self._side_of(tasks.space, task_id) or str(tasks.space.mine)
        tasks.hold(task_id)
        self._change_work(record, task_id, lambda work: work.update(stuck=side))
        self.row(record, "handoff_list_stuck", only=side)
        self._tell(record, (side,))
        raise TaskError(
            "task_not_open",
            "That task was claimed several times and nothing came of it, so it waits for a "
            "person now. Call find_tasks with state open for another one.",
            state="held",
        )

    def finished(self, space: ListSpace, task_id: str, changed: list[str] | None) -> None:
        work = self._work(space.record, task_id)
        if not work["sent"]:
            return
        files = [one["id"] for one in work["sent"]]
        now = {one["id"]: one["sent"] for one in self._files_now(space, task_id, files)}
        sent = [
            {**one, "sent": one["sent"] if isinstance(one["sent"], dict) else None}
            for one in work["sent"]
        ]
        report = proof.at_return(sent, work["ledger"], changed, now).as_dict()
        self._change_work(space.record, task_id, lambda found: found.update(proof=report))

    # ---- what both people see ------------------------------------------------------------

    def overview(self, email: str, link_id: str) -> dict[str, Any]:
        """The set-up, and every task: who wrote and did it, what it opened and changed."""
        side, _them = self._mine(email, link_id)
        out, record = self.setup(email, link_id), self.get(link_id)
        if record is None or not record["id"]:
            return {**out, "tasks": [], "held": [], "talk": []}
        tasks = ListTasks(self, self._space(record, None)).overview()
        for task in tasks:
            work = self._work(record, task["task_id"])
            waits = task["state"] == "held"
            mine = [one for one, whose in work["asked"].items() if whose == side and waits]
            marks = self._marks(record, side, mine)
            task["stuck"] = waits and work["stuck"] == side
            task["opened"], task["proof"] = work["opened"], work["proof"]
            task["file_names"] = {one["id"]: one["name"] for one in work["sent"]}
            # Only what this person is asked for, by the name it has in their own Drive. An
            # empty name: there is no such file.
            task["asked_files"] = [
                {"id": one, "name": mark["name"] if isinstance(mark, dict) else ""}
                for one, mark in marks.items()
            ]
        return {
            **out,
            "tasks": tasks,
            "held": [self._held_view(record, r) for r in record["held"] if r["side"] == side],
            "talk": self.service.talks.shown(record["id"], side),
        }

    def _held_view(self, record: List, row: dict[str, Any]) -> dict[str, Any]:
        """All that goes when the person sends it. `files`, `changed` and `needs` are there if
        the assistant named any; a file has the name it has in this person's own Drive."""
        args = row["args"]
        rest = {
            k: v
            for k, v in args.items()
            if k not in (*_WORDS, *_NOT_SENT) and v is not None and v != [] and v is not False
        }
        ids = [one for k in ("files", "changed") for one in rest.get(k, [])]
        marks = self._marks(record, row["side"], ids) if ids else {}
        for k in ("files", "changed"):
            if k in rest:
                rest[k] = [
                    {"id": one, "name": m["name"] if isinstance(m := marks[one], dict) else ""}
                    for one in rest[k]
                ]
        return {
            **rest,
            "id": row["id"],
            "kind": {"add": "task", "finish": "result"}.get(row["what"], "note"),
            "task_id": args.get("task_id"),
            "found": row["found"],
            "text": "\n\n".join(args[k] for k in _WORDS if args.get(k)),
        }

    def glance(self, email: str) -> list[dict[str, Any]]:
        """What of each shared list waits for this person, from as few reads as every page
        may cost: `paused` (why, or ""), `held` and `asked` (how many), `invited`: the other
        one turned their half on and this person did not, and `stopped_at`: when the other one
        stopped it, or ""."""
        person_only()
        links = list(self.box._user_link_ids(email))
        raws = read_many(self.store, [(self.key(one), None) for one in links])
        out = []
        for link_id, raw in zip(links, raws, strict=True):
            record = self._load(link_id, raw)
            sides = record["sides"] if record is not None else {}
            side = next((s for s in sides if sides[s]["email"] == email), None)
            if record is None or side is None:
                continue
            runs, them = self._runs(record), sides[other(side)]
            stopped = record["paused"] if runs else None
            over_at = record.get("over_at", 0)
            by_them = record["stopped"] == "stopped" and record.get("over_by") == other(side)
            recent = self.service.clock() < over_at + READABLE
            out.append(
                {
                    "link_id": link_id,
                    "person": them["email"],
                    "at": _iso(record.get("at", 0)),
                    "on": runs,
                    "paused": stopped["why"] if stopped and side in stopped["sides"] else "",
                    "held": len([h for h in record["held"] if h["side"] == side]) if runs else 0,
                    "asked": self._asked_of(record, side) if runs else 0,
                    "invited": bool(
                        them["on"]
                        and not sides[side]["on"]
                        and self.service.clock() < them["ends_at"]
                    ),
                    "stopped_at": _iso(over_at) if by_them and recent else "",
                }
            )
        return out

    def _asked_of(self, record: List, side: str) -> int:
        """How many tasks wait for this side: about a file, or because one got nowhere."""
        held = ListTasks(self, self._space(record, None)).on_hold()
        raws = read_many(self.store, [(self._work_key(record, one), None) for one in held])
        works = [self._open_work(record, one, raw) for one, raw in zip(held, raws, strict=True)]
        return len([w for w in works if side in w["asked"].values() or w["stuck"] == side])

    def lists_for(self, email: str) -> list[dict[str, Any]]:
        """Each pairing that has a set-up, for the pages, the Inbox and a copy of the data."""
        person_only()
        out = []
        for link_id in self.box._user_link_ids(email):
            if self.get(link_id) is not None:
                try:
                    out.append(self.overview(email, link_id))
                except HandoffError:
                    continue  # the pairing is not active
        return out

    def cancel_task(self, email: str, link_id: str, task_id: str) -> str:
        """Either person takes a task off the list. Returns its title."""
        self._mine(email, link_id)
        record = self._must_live(link_id)
        return ListTasks(self, self._space(record, None)).cancel_any(task_id)

    # ---- telling -------------------------------------------------------------------------

    def _tell(self, record: List, sides: tuple[str, ...]) -> None:
        if self.service.notify is not None:
            for side in sides:
                self.service.notify(record["sides"][side]["email"], f"list:{record['link_id']}")

    def row(
        self,
        record: List,
        action: str,
        *,
        only: str | None = None,
        agent: "Agent | Member | None" = None,
        decision: Any = "allow",
        **more: str | None,
    ) -> None:
        """A row on each person's Activity: ids and names, never words. `agent`: the
        assistant that did it. The other person's row says that it is not theirs."""
        name, by = None, None
        if agent is not None:
            name, by = agent.name, record["members"].get(agent.id)
        for side in [only] if only else SIDES:
            email, them = (record["sides"][s]["email"] for s in (side, other(side)))
            whose = "them" if by not in (None, side) else None
            who = {"assistant": name, "whose": whose}
            self._row_for(email, them, action, record["link_id"], decision, **who, **more)

    @staticmethod
    def _row_for(
        email: str,
        them: str,
        action: str,
        link_id: str,
        decision: Any = "allow",
        **more: str | None,
    ) -> None:
        with acting_as(email):
            audit_owner(action, decision, link_id=link_id, person=them, **more)

    # ---- the end -------------------------------------------------------------------------

    def _clear(self, list_id: str, people: tuple[str, ...]) -> None:
        """Delete the tasks and the talk of a list that is over."""
        index = f"handoff:tasks:{list_id}:index"
        for task_id in self.store.hgetall(index):
            self.store.delete(f"handoff:tasks:{list_id}:item:{task_id}")
            self.store.delete(f"handoff:tasks:{list_id}:work:{task_id}")
        self.store.delete(index)
        self.store.delete(f"handoff:tasks:{list_id}:named")
        self.service.talks.forget(list_id)
        for email in people:
            self.limits.forget(Subject(email, "list", list_id))

    def _tidied(self, record: List) -> bool:
        """Delete what a list that is over held, once people had time to read it. The two
        set-ups stay, turned off, as long as the pairing."""
        if self.service.clock() < record.get("over_at", 0) + READABLE:
            return False

        def edit(found: List) -> bool:
            if found["id"] != record["id"] or not found["stopped"]:
                return False
            found["id"], found["members"] = None, {}
            return True

        self._change(record["link_id"], edit)
        self._clear(record["id"], tuple(record["sides"][s]["email"] for s in SIDES))
        return True

    def forget_old(self) -> None:
        """Once a day: a list whose time is over, and what is left of one that its pairing no
        longer names."""
        for key in self.store.scan_keys("handoff:list:"):
            found = self.get(key.removeprefix("handoff:list:"))
            if found is None or found["id"] is None or self._runs(found):
                continue
            if not found["stopped"]:
                self._end(found["link_id"], "ended")
            else:
                self._tidied(found)
        ids = {
            ":".join(key.split(":")[2:4])
            for prefix in ("handoff:tasks:", "handoff:talk:")
            for key in self.store.scan_keys(prefix)
            if key.count(":") >= 3
        }
        for list_id in ids:
            link_id = list_id.partition(":")[0]
            record = self.get(link_id)
            gone = record is None and self.store.get(self.key(link_id)) is None
            if gone or record is not None and record["id"] != list_id:
                sides = record["sides"].values() if record is not None else ()
                self._clear(list_id, tuple(one["email"] for one in sides))

    def _let_go(self, record: List, grants: set[str]) -> None:
        for grant in grants:
            ListTasks(self, self._space(record, None)).let_go(grant)

    def forget_link(self, link_id: str) -> None:
        """The pairing ended, or one of the two accounts goes: the list goes with it."""
        record = self.get(link_id)
        self.store.delete(self.key(link_id))
        if record is not None and record["id"]:
            self._clear(record["id"], tuple(record["sides"][s]["email"] for s in SIDES))

    def forget_person(self, email: str) -> None:
        for link_id in self.box._user_link_ids(email):
            self.forget_link(link_id)

    def forget_assistant(self, email: str, grant: str) -> None:
        """A disconnected assistant is off every list, and what it held is open again."""
        for link_id in self.box._user_link_ids(email):
            record = self.get(link_id)
            if record is None or not any(grant in record["sides"][s]["grants"] for s in SIDES):
                continue

            def edit(found: List) -> None:
                for side in SIDES:
                    one = found["sides"][side]
                    one["grants"] = [g for g in one["grants"] if g != grant]
                found["held"] = [h for h in found["held"] if h["grant"] != grant]

            record = self._change(link_id, edit)
            if not record["id"]:
                continue
            self._let_go(record, {grant})
            if not all(record["sides"][s]["grants"] for s in SIDES):
                # Nobody is left to work on this side.
                whose = next((s for s in SIDES if record["sides"][s]["email"] == email), "")
                self._end(link_id, "stopped", whose)

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        """What time does: claims that end, and a list whose end came."""
        waiting = False
        for link_id in self.box._user_link_ids(email):
            if self.service.clock() >= deadline:
                return True
            record = self.get(link_id)
            if record is None or record["id"] is None:
                continue
            if record["stopped"]:
                waiting = not self._tidied(record) or waiting
                continue
            if not self._runs(record):
                self._end(link_id, "ended")
                continue
            ListTasks(self, self._space(record, None)).due(now, grant, deadline)
            waiting = True
        return waiting
