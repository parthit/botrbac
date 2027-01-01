"""Limits: "20 reads, then ask me." How much someone may still do, set by the person.

A limit belongs to a `Subject`: one assistant (`app`), one person paired with (`peer`), a
handoff (`handoff`) or a shared list (`list`). It can count reads, changes, messages and
bytes, and it can end at a time. A number that is not set is no limit. A limit only ever
takes away: everything else that decides a call still decides it first.

How it counts. `charge` runs before the action. It adds to a counter in one atomic step
and allows the call only when the new total is within the limit; if not, or if the action
then fails, the same amount is given back. So the calls allowed can never pass the limit,
however many arrive at once. The counter's key holds the limit's `period`: "Allow 20 more"
starts a new period, whose counter starts at zero, with the same allowance.

At the limit. The first call refused marks the record with a compare-and-swap. Whoever
wins it writes the one Activity row, and with "then ask me" the mark is the one item in
the person's Inbox. Only a person can allow more, stop, change or remove a limit.

Nothing here falls open. A record that cannot be read (missing where something signed says
there is one, damaged, unsigned) or a counter that does not answer refuses the call.

Records (in the store of the person who set the limit):
    limits              hash "<kind>:<id>" -> the record, signed
    limits:any          "1" once there was one, for the pages
    limits:n:<digest>   one counter: the digest is of the subject, the period and what it
                        counts. It lives on after the limit's end.
"""

import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import Any

from .audit import app_tag, audit_owner
from .auth import current_actor, current_principal
from .jsontext import json_object
from .store import read_many, tenant_prefix
from .store.change import KeepsChangingError, change_field

logger = logging.getLogger(__name__)

LIMITS_KEY = "limits"
COUNTER_PREFIX = "limits:n:"
# There once this person set a limit, so that the pages of everyone else do not look for any.
# Only a hint for showing them: no call goes by it.
ANY_KEY = "limits:any"

# What can be counted, in the order a sentence names them. TIME is what runs out when a
# limit ends; nothing is counted for it.
READS = "reads"
CHANGES = "changes"
MESSAGES = "messages"
BYTES = "bytes"
TIME = "time"
COUNTED: tuple[str, ...] = (READS, CHANGES, MESSAGES, BYTES)

ASK = "ask"
STOP = "stop"

MB = 1024 * 1024
MOST = {READS: 1_000_000, CHANGES: 1_000_000, MESSAGES: 1_000_000, BYTES: 1_000_000 * MB}
SHORTEST = 60
LONGEST = 366 * 24 * 3600

SUBJECT_KINDS = ("app", "peer", "handoff", "list")

# A counter that expired before its limit would start again at zero, so one whose limit has
# no end is kept for as long as any record here could matter.
_KEEP_AFTER_END = 30 * 24 * 3600
_KEEP_WITHOUT_END = 10 * 366 * 24 * 3600
# What the counters of a period that is over are set to, for a call that still holds the old
# record: it finds them full, reads the record again, and counts in the new period.
_FULL = 10**17
_KEEP_FULL = 24 * 3600
# How often one call counts again because the person changed the limit under it.
_TRIES = 3

_ONE = {READS: "read", CHANGES: "change", MESSAGES: "message"}


class LimitError(Exception):
    """A call, or a change to a limit, was refused. The message is safe to show."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def payload(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.details}


def _unavailable() -> LimitError:
    return LimitError(
        "limit_unavailable",
        "A limit is set for this, and it could not be checked. Nothing was done. Try again "
        "in a moment; if it stays like this, tell your human to look at the limit in Bot RBAC.",
    )


@dataclass(frozen=True)
class Subject:
    """Who or what a limit is on. `email` is the person who set it: the record is theirs.
    `marked`: something signed that the caller already read (the connection, the pairing,
    the handoff) says that a limit was set, so a missing record is not "no limit"."""

    email: str
    kind: str
    id: str
    marked: bool = field(default=False, compare=False)

    def __post_init__(self) -> None:
        if self.kind not in SUBJECT_KINDS or not self.id:
            raise ValueError("not something a limit can be on")

    @property
    def name(self) -> str:
        return f"{self.kind}:{self.id}"

    @classmethod
    def named(cls, email: str, name: str) -> "Subject":
        """The subject a record's field, or a form, names. ValueError for anything else."""
        kind, _, one = name.partition(":")
        return cls(email, kind, one)


@dataclass(frozen=True)
class Limit:
    """One record. `lasts` is how long a period runs, `ends_at` when this one is over."""

    reads: int | None = None
    changes: int | None = None
    messages: int | None = None
    bytes: int | None = None
    lasts: int | None = None
    ends_at: int | None = None
    at_limit: str = ASK
    period: str = ""
    started_at: int = 0
    # What ran out in this period (COUNTED or TIME), in the order it did.
    out: tuple[str, ...] = ()
    # When that was first the case, and whether the person still has to answer.
    out_at: int = 0
    waiting: bool = False
    # The person chose "Stop here".
    stopped: bool = False

    def allowance(self, kind: str) -> int | None:
        value: int | None = getattr(self, kind) if kind in COUNTED else None
        return value

    @property
    def allowances(self) -> tuple[Any, ...]:
        """What the person chose, without how the period stands."""
        return (*(self.allowance(k) for k in COUNTED), self.lasts, self.at_limit)

    @property
    def nothing(self) -> bool:
        """No limit: what is left when a person removed theirs."""
        return self.ends_at is None and all(self.allowance(k) is None for k in COUNTED)

    def over(self, now: float) -> bool:
        return self.ends_at is not None and now >= self.ends_at

    def to_json(self) -> str:
        data = {f.name: getattr(self, f.name) for f in fields(self)}
        data["out"] = list(self.out)
        return json.dumps(data, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "Limit":
        """ValueError when the record does not say exactly what a limit says."""
        data = json_object(raw)
        if set(data) != {f.name for f in fields(cls)}:
            raise ValueError("limit record is corrupt")
        out = data.pop("out")
        numbers = [data[k] for k in (*COUNTED, "lasts", "ends_at") if data[k] is not None]
        if (
            not all(type(n) is int and n > 0 for n in numbers)
            or not all(type(data[k]) is int for k in ("started_at", "out_at"))
            or not all(type(data[k]) is bool for k in ("waiting", "stopped"))
            or data["at_limit"] not in (ASK, STOP)
            or not (isinstance(data["period"], str) and data["period"])
            or not isinstance(out, list)
            or not all(k in (*COUNTED, TIME) for k in out)
        ):
            raise ValueError("limit record is corrupt")
        return cls(**data, out=tuple(out))


@dataclass(frozen=True)
class Held:
    """A subject with what was just read of its limit. `limit` None: there is one, and it
    could not be read, so every call is refused."""

    book: "Limits" = field(repr=False, compare=False)
    subject: Subject
    limit: Limit | None


# ---- in words ------------------------------------------------------------------------


def _amount(kind: str, n: int, more: str = "") -> str:
    """ "20 reads", "1 change", "10 MB"; with `more`, "20 more reads" and "10 MB more"."""
    if kind == BYTES:
        size = f"{n / MB:,.1f}".removesuffix(".0") + " MB" if n >= MB else f"{n:,} bytes"
        return size + more
    return f"{n:,}{more} {_ONE[kind]}{'' if n == 1 else 's'}"


def _length(seconds: int, more: str = "") -> str:
    for unit, size in (("day", 24 * 3600), ("hour", 3600), ("minute", 60)):
        # "24 hours" and not "1 day": it runs from now and not until midnight.
        if seconds % size == 0 and (unit != "day" or seconds > size):
            n = seconds // size
            return f"{n:,}{more} {unit}{'' if n == 1 else 's'}"
    return f"{seconds:,}{more} seconds"


def text(limit: Limit) -> str:
    """The limit as its person says it: "20 reads, 24 hours, then ask me." It is the
    only place that writes it: the pages, the Inbox and the refusals all use it."""
    parts = [_amount(k, n) for k in COUNTED if (n := limit.allowance(k)) is not None]
    if limit.lasts is not None:
        parts.append(_length(limit.lasts))
    if not parts:
        return "No limit."
    return f"{', '.join(parts)}, then {'ask me' if limit.at_limit == ASK else 'stop'}."


def used_text(limit: Limit, used: Mapping[str, int]) -> str:
    """How far it is: "14 of 20 reads, 2 of 10 MB"."""
    parts = []
    for kind in COUNTED:
        if (n := limit.allowance(kind)) is None:
            continue
        so_far = used.get(kind, 0)
        some = f"{so_far / MB:,.1f}".removesuffix(".0") if kind == BYTES else f"{so_far:,}"
        parts.append(f"{some} of {_amount(kind, n)}")
    return ", ".join(parts)


def ran_out(limit: Limit) -> str:
    """What is used up: "20 reads", "20 reads and 10 MB", "the 24 hours"."""
    parts = []
    for kind in limit.out:
        if kind == TIME:
            parts.append(f"the {_length(limit.lasts or 0)}")
        elif (n := limit.allowance(kind)) is not None:
            parts.append(_amount(kind, n))
    return " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)


def more_text(limit: Limit) -> str:
    """The button that starts a new period: "Allow 20 more"."""
    if len(limit.out) != 1:
        return "Allow as much again"
    kind = limit.out[0]
    if kind == TIME:
        return f"Allow {_length(limit.lasts or 0, ' more')}"
    n = limit.allowance(kind) or 0
    return f"Allow {_amount(BYTES, n, ' more') if kind == BYTES else f'{n:,} more'}"


def _reached(subject: Subject, limit: Limit, kind: str, by: int) -> LimitError:
    """The refusal. It says what ran out and that a person decides, never "try again"."""
    who = f"{subject.email}" if subject.kind == "peer" else "Your human"
    if kind == TIME:
        said = f"{who} allowed this for {_length(limit.lasts or 0)}, and that time is over."
    else:
        allowed = limit.allowance(kind) or 0
        said = f"{who} allowed {_amount(kind, allowed)} here, "
        if kind == BYTES:
            said += "and this would go over that."
            if by > allowed:
                said += f" It needs {_amount(BYTES, by)} by itself."
        else:
            said += f"and {'it is' if allowed == 1 else 'they are'} used up."
    if limit.waiting:
        said += (
            " They were asked in Bot RBAC whether to allow more. Do not call this again until "
            "you hear that they did."
        )
    else:
        said += (
            " They chose to stop here. Do not call this again; tell your human if you need more."
        )
    return LimitError(
        "limit_reached",
        said,
        ran_out=kind,
        asked=limit.waiting,
        limit=text(limit),
        retryable=False,
    )


# ---- counting ------------------------------------------------------------------------


@dataclass
class Charge:
    """What one `charge` counted. `refund` gives it back, once."""

    book: "Limits"
    kind: str
    # (the counter, how long it is kept, how much)
    counted: list[tuple[str, int, int]] = field(default_factory=list)


class Limits:
    """Everyone's limits, over the shared store (not one person's part of it)."""

    def __init__(
        self,
        store: Any,
        admin_email: str | None,
        *,
        clock: Callable[[], float] = time.time,
        on_asked: Callable[[str, str], object] | None = None,
    ) -> None:
        self.store = store
        self.admin_email = admin_email
        self.clock = clock
        # Told (person, period) when a limit starts to wait for them: a push notification.
        self.on_asked = on_asked
        # Per kind of subject: says on its own signed record that a limit was set, before
        # the first one is saved. False: no such subject of that person's.
        self.marks: dict[str, Callable[[Subject], bool]] = {}

    # ---- reading ---------------------------------------------------------------------

    def key(self, email: str, name: str = LIMITS_KEY) -> str:
        """Where this person's limits (or one of their counters) are in the shared store.
        A caller that reads records of its own anyway reads the limit together with them."""
        if email == self.admin_email:
            return name
        try:
            return tenant_prefix(email) + name
        except ValueError:
            return f"u::{name}"  # nobody's: no account can have this address

    def held(self, subject: Subject, raw: str | None) -> Held | None:
        """What a call goes by, from a record it already read (`raw`, None for none).
        None: no limit. This makes no store call."""
        if raw is None:
            return Held(self, subject, None) if subject.marked else None
        try:
            limit = Limit.from_json(raw)
        except (ValueError, TypeError, KeyError):
            return Held(self, subject, None)
        return None if limit.nothing else Held(self, subject, limit)

    def look(self, subject: Subject) -> Held | None:
        """`held`, reading the record. LimitError when the store does not answer."""
        try:
            raw = self.store.hget(self.key(subject.email), subject.name)
        except Exception as exc:  # noqa: BLE001 - any failure to read refuses
            logger.warning("a limit could not be read (%s)", type(exc).__name__)
            raise _unavailable() from None
        return self.held(subject, raw)

    def read(self, subject: Subject) -> Limit | None:
        """The limit, or None for none. LimitError when there is one that cannot be read."""
        held = self.look(subject)
        if held is None:
            return None
        if held.limit is None:
            raise _unavailable()
        return held.limit

    def read_all(self, email: str) -> dict[str, Limit | None]:
        """Every limit this person set, by subject name. None: a record that is damaged."""
        out: dict[str, Limit | None] = {}
        for name, raw in self.store.hgetall(self.key(email)).items():
            try:
                held = self.held(Subject.named(email, name), raw)
            except ValueError:
                continue
            if held is not None:
                out[name] = held.limit
        return out

    def used(self, email: str, limits: Mapping[str, Limit | None]) -> dict[str, dict[str, int]]:
        """How much of each limit is used, by subject name and kind. For showing it."""
        asked = [
            (name, limit, kind)
            for name, limit in limits.items()
            if limit is not None
            for kind in COUNTED
            if limit.allowance(kind) is not None
        ]
        if not asked:
            return {}
        rows = read_many(
            self.store,
            [(self._counter(Subject.named(email, n), limit, k), None) for n, limit, k in asked],
        )
        out: dict[str, dict[str, int]] = {}
        for (name, limit, kind), raw in zip(asked, rows, strict=True):
            n = int(raw) if isinstance(raw, str | int) and str(raw).isdigit() else 0
            out.setdefault(name, {})[kind] = min(n, limit.allowance(kind) or 0)
        return out

    # ---- charging --------------------------------------------------------------------

    def charge(self, subjects: Iterable[Subject | Held | None], kind: str, by: int = 1) -> Charge:
        """Count `by` for every subject, or refuse with LimitError and count nothing.
        Call it after the access checks and before the action. `kind` TIME counts nothing
        and only checks that no limit is over; every other kind checks that too."""
        if kind not in (*COUNTED, TIME) or by < 0:
            raise ValueError("not something a limit counts")
        done = Charge(self, kind)
        try:
            for one in subjects:
                held = self.look(one) if isinstance(one, Subject) else one
                if held is not None:
                    self._charge_one(done, held, kind, by)
        except BaseException:
            self.refund(done)
            raise
        return done

    def _charge_one(self, done: Charge, held: Held, kind: str, by: int) -> None:
        subject, limit = held.subject, held.limit
        for _ in range(_TRIES):
            if limit is None:
                raise _unavailable()
            if limit.nothing:
                return
            spent = kind
            if limit.over(self.clock()):
                spent = TIME
            elif (allowed := limit.allowance(kind)) is None or not by:
                return
            elif not limit.stopped or kind not in limit.out:
                key, keep = self._counter(subject, limit, kind), self._keep(limit)
                try:
                    within = self.store.incr(key, keep, by) <= allowed
                    if not within:
                        self.store.incr(key, keep, -by)
                except Exception as exc:  # noqa: BLE001 - not counted means not allowed
                    logger.warning("a limit was not counted (%s)", type(exc).__name__)
                    raise _unavailable() from None
                if within:
                    done.counted.append((key, keep, by))
                    return
            now = self._hit(subject, limit, spent)
            if now.period == limit.period:
                raise _reached(subject, now, spent, by)
            limit = now  # the person changed it since this call read it: count again
        raise _unavailable()

    def _hit(self, subject: Subject, limit: Limit, kind: str) -> Limit:
        """`kind` ran out: note it, once however many calls find it. Returns the record as
        it now is, which is another period's if the person just allowed more."""
        seen: Limit | None = None
        first = False

        def note(raw: str | None) -> str | None:
            nonlocal seen, first
            first = False
            held = self.held(replace(subject, marked=True), raw)
            seen = held.limit if held is not None else Limit()  # None: they removed it
            if seen is None or seen.period != limit.period or kind in seen.out:
                return None
            asks = seen.at_limit == ASK and not seen.stopped
            seen = replace(
                seen,
                out=(*seen.out, kind),
                out_at=seen.out_at or int(self.clock()),
                waiting=seen.waiting or asks,
            )
            first = True
            return seen.to_json()

        try:
            change_field(self.store, self.key(subject.email), subject.name, note)
        except KeepsChangingError:
            raise _unavailable() from None
        except Exception as exc:  # noqa: BLE001 - refused either way
            logger.warning("a limit reached could not be noted (%s)", type(exc).__name__)
            raise _unavailable() from None
        if seen is None:
            raise _unavailable()
        if first:
            self._row(subject, "limit_reached", seen, "deny", ran_out=_only(seen, kind))
            if seen.waiting and self.on_asked is not None:
                self.on_asked(subject.email, seen.period)
        return seen

    def refund(self, charge: Charge) -> None:
        """Give back what `charge` counted, because the action did not happen. Giving back
        twice gives back once. It never raises: what cannot be given back stays used."""
        counted, charge.counted = charge.counted, []
        for key, keep, by in counted:
            try:
                self.store.incr(key, keep, -by)
            except Exception as exc:  # noqa: BLE001
                logger.warning("a limit was not given back (%s)", type(exc).__name__)

    @contextmanager
    def spend(
        self, subjects: Iterable[Subject | Held | None], kind: str, by: int = 1
    ) -> Iterator[Charge]:
        """`charge` around an action: given back when the action raises, unless the error
        says that it may have happened after all."""
        charge = self.charge(subjects, kind, by)
        try:
            yield charge
        except Exception as exc:
            if not may_have_happened(exc):
                self.refund(charge)
            raise

    def _keep(self, limit: Limit) -> int:
        if limit.ends_at is None:
            return _KEEP_WITHOUT_END
        return max(0, limit.ends_at - int(self.clock())) + _KEEP_AFTER_END

    # ---- what only the person does ---------------------------------------------------

    def set(
        self,
        subject: Subject,
        *,
        reads: int | None = None,
        changes: int | None = None,
        messages: int | None = None,
        bytes: int | None = None,
        lasts: int | None = None,
        at_limit: str = ASK,
    ) -> Limit:
        """Set the limit. A different one starts a new period; the same one again changes
        nothing, unless it had run out. With nothing given it is `clear`."""
        _person_only(subject)
        amounts = {READS: reads, CHANGES: changes, MESSAGES: messages, BYTES: bytes}
        for kind, n in amounts.items():
            if n is not None and (type(n) is not int or not 1 <= n <= MOST[kind]):
                raise LimitError("invalid_input", "Use a whole number of 1 or more.", field=kind)
        if lasts is not None and (type(lasts) is not int or not SHORTEST <= lasts <= LONGEST):
            raise LimitError("invalid_input", "Choose how long it lasts.", field="lasts")
        if at_limit not in (ASK, STOP):
            raise LimitError("invalid_input", "Choose Ask me or Stop.", field="at_limit")
        wanted = Limit(reads, changes, messages, bytes, lasts, at_limit=at_limit)
        if lasts is None and wanted.nothing:
            return self.clear(subject)
        # First, so that from the moment a record exists its going missing is noticed.
        mark = self.marks.get(subject.kind)
        if mark is not None and not mark(subject):
            raise LimitError("retry", "The limit was not saved. Try again.")
        self.store.set(self.key(subject.email, ANY_KEY), "1")
        old: Limit | None = None

        def edit(raw: str | None) -> str | None:
            nonlocal old
            old = self._parsed(raw)
            same = old is not None and old.allowances == wanted.allowances
            if old is not None and same and not old.out and not old.over(self.clock()):
                return None
            return self._begun(wanted).to_json()

        saved = self._change(subject, edit)
        if saved is None:
            return old or wanted
        self._close(subject, old)
        self._row(subject, "limit_set", saved)
        return saved

    def begin(self, subject: Subject, limit: Limit) -> Limit:
        """The server starts the limit of a handoff or a shared list with the record that has
        it, which may be a call by an assistant. Only the first one: what is there already is
        never changed here, so this raises no limit."""
        if subject.kind not in ("handoff", "list"):
            raise ValueError("this limit is set by a person")
        self.store.set(self.key(subject.email, ANY_KEY), "1")
        began = self._begun(limit).to_json()
        self._change(subject, lambda raw: began if raw is None else None)
        found = self.read(replace(subject, marked=True))
        if found is None:
            raise _unavailable()
        return found

    def clear(self, subject: Subject) -> Limit:
        """Remove the limit. What is kept is a record that says there is none, so that one
        that goes missing is never taken for it."""
        _person_only(subject)
        old: Limit | None = None

        def edit(raw: str | None) -> str | None:
            nonlocal old
            old = self._parsed(raw)
            if raw is None and not subject.marked or old is not None and old.nothing:
                return None
            return self._begun(Limit()).to_json()

        saved = self._change(subject, edit)
        if saved is not None:
            self._close(subject, old)
            self._row(subject, "limit_cleared", saved)
        return saved or Limit()

    def allow_more(self, subject: Subject, period: str) -> Limit | None:
        """ "Allow 20 more": a new period with the same allowance. `period` is the one the
        person was shown; None when that one is over already, so a form sent twice, or an
        old one, allows nothing."""
        _person_only(subject)
        old: Limit | None = None

        def edit(raw: str | None) -> str | None:
            nonlocal old
            old = self._parsed(raw)
            if old is None or old.period != period or not old.out:
                return None
            begun = self._begun(old)
            if TIME not in old.out and not old.over(self.clock()):
                begun = replace(begun, ends_at=old.ends_at)
            return begun.to_json()

        saved = self._change(subject, edit)
        if saved is not None:
            self._close(subject, old)
            self._row(subject, "limit_more", saved)
        return saved

    def stop(self, subject: Subject, period: str) -> Limit | None:
        """ "Stop here": what ran out stays refused, and nobody is asked again."""
        _person_only(subject)

        def edit(raw: str | None) -> str | None:
            now = self._parsed(raw)
            if now is None or now.period != period or not now.out or now.stopped:
                return None
            return replace(now, waiting=False, stopped=True).to_json()

        saved = self._change(subject, edit)
        if saved is not None:
            self._row(subject, "limit_stopped", saved)
        return saved

    def forget(self, subject: Subject) -> None:
        """Delete the record with its subject: a connection or a pairing that ended. The
        server calls this; it is not a way to remove a limit from something still there."""
        old = self._parsed(self.store.hget(self.key(subject.email), subject.name))
        self.store.hdel(self.key(subject.email), subject.name)
        self._close(subject, old)  # its counters go within a day, instead of staying on

    def forget_gone(self, kind: str, gone: Callable[[str], bool]) -> None:
        """Once a day, for everyone: delete the limits of this kind whose subject is gone."""
        keys = [(self.admin_email, LIMITS_KEY)] if self.admin_email else []
        for key in self.store.scan_keys("u:", "hash"):
            email = key.removeprefix("u:").removesuffix(f":{LIMITS_KEY}")
            if key == f"u:{email}:{LIMITS_KEY}" and email:
                keys.append((email, key))
        for email, key in keys:
            for name in self.store.hgetall(key):
                found, _, subject_id = name.partition(":")
                if found == kind and gone(subject_id):
                    self.forget(Subject(email, kind, subject_id))

    # ---- inside ----------------------------------------------------------------------

    def _counter(self, subject: Subject, limit: Limit, kind: str) -> str:
        return self.key(
            subject.email, f"{COUNTER_PREFIX}{_digest(subject.name, limit.period, kind)}"
        )

    @staticmethod
    def _parsed(raw: str | None) -> Limit | None:
        try:
            return Limit.from_json(raw) if raw else None
        except (ValueError, TypeError, KeyError):
            return None  # the person is replacing it

    def _begun(self, limit: Limit) -> Limit:
        """`limit` at the start of a new period."""
        now = int(self.clock())
        return replace(
            limit,
            period=secrets.token_urlsafe(9),
            started_at=now,
            ends_at=now + limit.lasts if limit.lasts is not None else None,
            out=(),
            out_at=0,
            waiting=False,
            stopped=False,
        )

    def _change(self, subject: Subject, edit: Callable[[str | None], str | None]) -> Limit | None:
        try:
            raw = change_field(self.store, self.key(subject.email), subject.name, edit)
        except KeepsChangingError:
            raise LimitError("retry", "The limit was just changed. Try again.") from None
        return Limit.from_json(raw) if raw is not None else None

    def _close(self, subject: Subject, old: Limit | None) -> None:
        """Fill the counters of a period that is over (see _FULL)."""
        if old is None:
            return
        for kind in COUNTED:
            if old.allowance(kind) is not None:
                try:
                    self.store.set(
                        self._counter(subject, old, kind),
                        str(_FULL),
                        ex=_KEEP_FULL,
                    )
                except Exception as exc:  # noqa: BLE001 - the new period stands either way
                    logger.warning("an old limit was not closed (%s)", type(exc).__name__)

    @staticmethod
    def _row(
        subject: Subject,
        action: str,
        limit: Limit,
        decision: Any = "allow",
        **more: str,
    ) -> None:
        """One Activity row, on the log of the person whose limit it is. The period is in
        its reason, so that two in one hour are two rows."""
        who = {"app": app_tag(subject.id)} if subject.kind == "app" else {}
        if subject.kind == "peer":
            who = {"person": subject.id}
        token = current_actor.set(subject.email)
        try:
            audit_owner(
                action,
                decision,
                reason=f"{action}:{limit.period}:{len(limit.out)}",
                subject=subject.kind,
                limit=text(limit),
                **who,
                **more,
            )
        except Exception as exc:  # noqa: BLE001 - the record says it already
            logger.warning("a limit's Activity row was not written (%s)", type(exc).__name__)
        finally:
            current_actor.reset(token)


def _only(limit: Limit, kind: str) -> str:
    return ran_out(replace(limit, out=(kind,)))


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:40]


def _person_only(subject: Subject) -> None:
    """Only the person themselves, on the dashboard: never a call by an assistant or a
    token, and never on somebody else's limit."""
    from .bridge.common import by_tool

    if (
        current_principal.get() is not None
        or by_tool()
        or current_actor.get() not in (None, subject.email)
    ):
        raise LimitError("permission_denied", "Only the person who set a limit can change it.")


def may_have_happened(exc: BaseException) -> bool:
    """Whether an action that failed may have been done all the same (Google took the
    file and its answer got lost). It then stays counted."""
    seen: set[int] = set()
    at: BaseException | None = exc
    while at is not None and id(at) not in seen:
        if getattr(at, "maybe_done", False) is True:
            return True
        seen.add(id(at))
        at = at.__cause__ or at.__context__
    return False


# ---- one call ------------------------------------------------------------------------


class Meter:
    """What one call has counted so far, for the subjects it counts against."""

    def __init__(self, held: Held) -> None:
        self.held = held
        self.charges: list[Charge] = []
        # Bytes counted from the call's arguments and not yet written.
        self.prepaid = 0

    def charge(self, kind: str, by: int = 1) -> None:
        self.charges.append(self.held.book.charge([self.held], kind, by))

    def start(self, kind: str, inline: int = 0) -> None:
        """Before the action: the call itself, and the bytes it brought."""
        self.charge(kind)
        if inline:
            self.charge(BYTES, inline)
            self.prepaid = inline

    def writing(self, size: int) -> None:
        """`size` bytes are about to be written: count what was not counted yet."""
        already = min(size, self.prepaid)
        self.prepaid -= already
        if size > already:
            self.charge(BYTES, size - already)

    def give_back(self) -> None:
        charges, self.charges = self.charges, []
        for charge in charges:
            self.held.book.refund(charge)

    @property
    def counts_bytes(self) -> bool:
        return self.held.limit is not None and self.held.limit.bytes is not None


_meters: ContextVar[tuple[Meter, ...]] = ContextVar("limit_meters", default=())


@contextmanager
def metering(meter: Meter) -> Iterator[None]:
    """While the action runs: `about_to_write` counts on this meter too."""
    token = _meters.set((*_meters.get(), meter))
    try:
        yield
    finally:
        _meters.reset(token)


def about_to_write(size: int) -> None:
    """Called by whatever writes contents, once it knows how many bytes and before it
    writes them. LimitError when a limit does not allow them. Costs nothing without one."""
    for meter in _meters.get():
        meter.writing(size)


def size_of(value: Any) -> int:
    """How many bytes of contents a value hands over: every text in it, base64 decoded."""
    if isinstance(value, str):
        return len(value.encode("utf-8", "surrogatepass"))
    if isinstance(value, bytes | bytearray):
        return len(value)
    if isinstance(value, Mapping):
        return sum(
            len(v) * 3 // 4 if str(k).endswith("base64") and isinstance(v, str) else size_of(v)
            for k, v in value.items()
        )
    if isinstance(value, list | tuple | set | frozenset):
        return sum(size_of(v) for v in value)
    if is_dataclass(value) and not isinstance(value, type):
        return sum(size_of(getattr(value, f.name)) for f in fields(value))
    if hasattr(value, "model_dump"):
        return size_of(value.model_dump())
    return 0
