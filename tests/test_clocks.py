"""Alarms (clocks.py): when they ring, once or again and again, on every store."""

import threading
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from botrbac_server.bridge import MailboxError
from botrbac_server.clocks import DAY, KEEP_RUNG, MOST_ALARMS, AlarmError, Clocks, moment
from botrbac_server.events import Due
from tests.conftest import ENCRYPTION_KEY, EVE, OWNER_EMAIL, FakeClock
from tests.test_store_backends import Backend, b, pg_store, redis_store  # noqa: F401
from tests.worklists import CLAUDE, GROK, Heard, calling, own_connection, person_store

ME = OWNER_EMAIL
PARIS, NEW_YORK = "Europe/Paris", "America/New_York"


def at(zone: str, text: str, fold: int = 0) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(zone), fold=fold).timestamp()


class World:
    def __init__(self, backend: Backend, now: float) -> None:
        self.b = backend
        self.clock = FakeClock()
        self.clock.now = now
        self.heard = Heard()
        self.clocks = self.over()

    def over(self, inner: Any = None) -> Clocks:
        return Clocks(
            person_store(self.b, inner),
            clock=self.clock,
            encryption_key=ENCRYPTION_KEY,
            emit=self.heard,
        )

    def by(self, grant: str | None, what: str, *args: Any, email: str = ME, **more: Any) -> Any:
        with calling(grant, email):
            return getattr(self.clocks, what)(email, *args, **more)

    def refused(self, code: str, grant: str | None, what: str, *args: Any, **more: Any) -> None:
        with pytest.raises(MailboxError) as exc:
            self.by(grant, what, *args, **more)
        assert exc.value.code == code, exc.value.payload()

    def tick(self, grant: str | None = None) -> bool:
        now = self.clock()
        return self.clocks.run(ME, now, grant=grant, deadline=now + 50)

    def rung(self) -> list[float]:
        """When each event says its alarm rang."""
        return [float(once.partition(":")[2]) for *_, once in self.heard]


@pytest.fixture
def w(b: Backend) -> World:  # noqa: F811
    return World(b, at(PARIS, "2027-03-01T08:00"))


# ---- telling the time, across both changes of the clocks ------------------------------------


@pytest.mark.parametrize(
    ("zone", "skipped", "jump"),
    [
        (PARIS, "2027-03-28T02:30", "2027-03-28T03:00"),
        (NEW_YORK, "2027-03-14T02:30", "2027-03-14T03:00"),
    ],
)
def test_a_time_the_clocks_skip_is_the_moment_they_jump(zone: str, skipped: str, jump: str) -> None:
    wall = datetime.fromisoformat(skipped)
    assert moment(zone, wall.date(), wall.hour, wall.minute) == at(zone, jump)


@pytest.mark.parametrize(
    ("zone", "twice"), [(PARIS, "2027-10-31T02:30"), (NEW_YORK, "2027-11-07T01:30")]
)
def test_a_time_that_comes_twice_is_the_first(zone: str, twice: str) -> None:
    wall = datetime.fromisoformat(twice)
    first, second = at(zone, twice), at(zone, twice, fold=1)
    assert second - first == 3600
    assert moment(zone, wall.date(), wall.hour, wall.minute) == first


def test_a_whole_day_that_does_not_exist_is_the_start_of_the_next() -> None:
    # Samoa had no 30 December 2011.
    assert moment("Pacific/Apia", date(2011, 12, 30), 9, 0) == at(
        "Pacific/Apia", "2011-12-31T00:00"
    )


@pytest.mark.parametrize(
    ("start", "rings"),
    [
        # Clocks go forward: 08:00 stays 08:00, 23 hours after the last one.
        ("2027-03-27T07:00", ["2027-03-27T08:00", "2027-03-28T08:00", "2027-03-29T08:00"]),
        # And back: 25 hours.
        ("2027-10-30T07:00", ["2027-10-30T08:00", "2027-10-31T08:00", "2027-11-01T08:00"]),
    ],
)
def test_a_daily_alarm_keeps_the_local_time(w: World, start: str, rings: list[str]) -> None:
    w.clock.now = at(PARIS, start)
    w.by(GROK, "set", "Good morning", PARIS, at="08:00")
    for _ in range(72 * 4):  # a quarter of an hour at a time
        w.tick()
        w.clock.advance(900)
    assert w.rung() == [at(PARIS, one) for one in rings]


@pytest.mark.parametrize(
    ("start", "ring"),
    [
        ("2027-03-27T12:00", ("2027-03-28T03:00", 0)),
        ("2027-10-30T12:00", ("2027-10-31T02:30", 0)),
    ],
)
def test_the_night_of_the_change_rings_once(w: World, start: str, ring: tuple[str, int]) -> None:
    w.clock.now = at(PARIS, start)
    w.by(GROK, "set", "Backup", PARIS, at="02:30")
    for _ in range(24 * 4):
        w.tick()
        w.clock.advance(900)
    assert w.rung() == [at(PARIS, ring[0], ring[1])]


# ---- once, and again and again -------------------------------------------------------------


def test_one_time_alarm_rings_once_and_is_over(w: World) -> None:
    made = w.by(GROK, "set", "Call the bank", PARIS, when="2027-03-01T09:30")
    assert made["next_local"] == "2027-03-01T09:30+01:00"
    assert w.tick() and not w.heard
    w.clock.now = at(PARIS, "2027-03-01T09:29")
    w.tick()
    assert not w.heard
    w.clock.advance(60)
    w.tick()
    w.tick()
    assert [row[1:4] for row in w.heard] == [("clock.due", made["alarm_id"], GROK)]
    [alarm] = w.by(GROK, "mine")
    assert alarm["over"] and "Call the bank" in alarm["note"] and "next" not in alarm
    # It stays readable for a while, then goes by itself.
    w.clock.advance(KEEP_RUNG + 1)
    assert w.tick() is False
    assert w.by(GROK, "mine") == []


def test_every_so_many_minutes_and_chosen_weekdays(w: World) -> None:
    start = w.clock()
    w.by(GROK, "set", "Look", "UTC", every_minutes=15)
    for _ in range(4):
        w.clock.advance(900)
        w.tick()
    assert w.rung() == [start + 900 * n for n in (1, 2, 3, 4)]
    w.heard.clear()
    [one] = w.by(GROK, "mine")
    w.by(GROK, "delete", one["alarm_id"])
    # 1 March 2027 is a Monday: Tuesday and Friday.
    w.by(GROK, "set", "Report", PARIS, at="09:00", days=[4, 1, 1])
    for _ in range(7 * 24):
        w.clock.advance(3600)
        w.tick()
    assert w.rung() == [at(PARIS, "2027-03-02T09:00"), at(PARIS, "2027-03-05T09:00")]


@pytest.mark.parametrize(
    ("how", "newest", "missed"),
    [
        ({"every_minutes": 60}, "2027-03-04T08:00", 71),
        ({"at": "09:00"}, "2027-03-03T09:00", 2),
    ],
)
def test_missed_rounds_ring_once_for_the_newest(
    w: World, how: dict[str, Any], newest: str, missed: int
) -> None:
    w.by(GROK, "set", "Look", PARIS, **how)
    w.clock.advance(3 * DAY)
    w.tick()
    w.tick()
    assert w.rung() == [at(PARIS, newest)]
    [alarm] = w.by(GROK, "mine")
    assert alarm["missed"] == missed
    assert datetime.fromisoformat(alarm["next"].replace("Z", "+00:00")).timestamp() > w.clock()


def test_two_ticks_at_once_ring_once(w: World) -> None:
    w.by(GROK, "set", "Look", "UTC", every_minutes=15)
    w.clock.advance(900)
    count = 8
    gate, failed, told = threading.Barrier(count), [], []

    def tick() -> None:
        clocks = w.over(own_connection(w.b))
        clocks.emit = lambda *_a, to, once: told.append(once)
        gate.wait()
        try:
            clocks.run(ME, w.clock(), grant=None, deadline=w.clock() + 50)
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)

    threads = [threading.Thread(target=tick) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # Each names the same ring, which the log keeps once (`once`).
    assert not failed and len(set(told)) == 1
    [alarm] = w.by(GROK, "mine")
    assert alarm["last_rang"] and "missed" not in alarm


def test_a_run_that_stopped_before_telling_is_made_good(w: World) -> None:
    w.by(GROK, "set", "Look", "UTC", when="2027-03-01T08:00")
    w.clock.now = at("UTC", "2027-03-01T08:00")

    def stop(*_args: Any, **_more: Any) -> None:
        raise KeyboardInterrupt

    w.clocks.emit = stop
    with pytest.raises(KeyboardInterrupt):
        w.tick()
    w.clocks.emit = w.heard
    w.tick()
    w.tick()
    assert len(w.heard) == 1


def test_a_poll_rings_only_the_callers_and_the_list_says_so_without_events(w: World) -> None:
    w.by(GROK, "set", "Mine", "UTC", every_minutes=15)
    w.by(CLAUDE, "set", "Theirs", "UTC", every_minutes=15)
    w.clock.advance(900)
    assert w.tick(GROK)
    assert [to for _, to in w.heard.names()] == [GROK]
    [alarm] = w.by(CLAUDE, "mine")  # no run was made for it before
    assert "last_rang" in alarm
    due: Due = w.clocks
    assert due.events == {"clock.due"}


# ---- what is refused ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "how",
    [
        {"every_minutes": 14},
        {"every_minutes": 0},
        {"every_minutes": -60},
        {"every_minutes": True},
        {"every_minutes": 7 * 24 * 60 + 1},
        {"at": "25:00"},
        {"at": "9:00"},
        {"at": "09:00", "days": []},
        {"at": "09:00", "days": [7]},
        {"every_minutes": 60, "days": [1]},
        {"when": "2027-02-28T09:00"},  # past
        {"when": "2029-04-01T09:00"},  # more than two years on
        {"when": "2027-03-05T09:00+01:00"},
        {"when": "2027-02-30T09:00"},
        {"when": "tomorrow"},
        {"when": "2027-03-05T09:00", "at": "09:00"},
        {},
    ],
)
def test_a_time_that_is_not_allowed(w: World, how: dict[str, Any]) -> None:
    w.refused("invalid_input", GROK, "set", "Look", PARIS, **how)
    assert w.by(GROK, "mine") == []


def test_a_zone_that_does_not_exist_and_a_note_that_is_too_long(w: World) -> None:
    for zone in ("Mars/Olympus", "", "../etc/passwd", "Europe/Paris\x00"):
        w.refused("invalid_input", GROK, "set", "Look", zone, every_minutes=60)
    for note in ("", "  ", "x" * 501):
        w.refused("invalid_input", GROK, "set", note, "UTC", every_minutes=60)


def test_another_assistants_alarm_and_another_persons_look_like_none(w: World) -> None:
    one = w.by(GROK, "set", "Look", "UTC", every_minutes=60)["alarm_id"]
    w.refused("not_found", CLAUDE, "delete", one)
    w.refused("not_found", CLAUDE, "delete", "alm_nothing")
    w.refused("not_found", GROK, "delete", one, email=EVE)
    assert w.by(CLAUDE, "mine") == [] == w.by(GROK, "mine", email=EVE)
    assert w.by(GROK, "delete", one) == {"alarm_id": one, "deleted": True}
    w.refused("not_found", GROK, "delete", one)


def test_an_api_token_has_none(w: World) -> None:
    w.refused("forbidden", None, "set", "Look", "UTC", every_minutes=60)
    w.refused("forbidden", None, "mine")
    w.refused("forbidden", None, "delete", "alm_x")


def test_at_most_twenty_for_a_person(w: World) -> None:
    for n in range(MOST_ALARMS):
        w.by((GROK, CLAUDE)[n % 2], "set", "Look", "UTC", when=f"2027-03-02T09:{n:02}")
    w.refused("too_many_alarms", GROK, "set", "Look", "UTC", every_minutes=60)
    w.by(GROK, "set", "Look", "UTC", every_minutes=60, email=EVE)
    # One that is over does not count.
    w.clock.now = at("UTC", "2027-03-02T09:00")
    w.tick()
    w.by(GROK, "set", "Look", "UTC", every_minutes=60)
    w.refused("too_many_alarms", GROK, "set", "Look", "UTC", every_minutes=60)


def test_the_limit_holds_when_many_are_set_at_once(w: World) -> None:
    for _ in range(MOST_ALARMS - 3):
        w.by(GROK, "set", "Look", "UTC", every_minutes=60)
    gate = threading.Barrier(10)
    results: list[str] = []

    def add() -> None:
        clocks = w.over(own_connection(w.b))
        gate.wait()
        try:
            with calling(CLAUDE):
                clocks.set(ME, "Look", "UTC", every_minutes=60)
            results.append("ok")
        except AlarmError as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=add) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(results) <= {"ok", "too_many_alarms"} and len(results) == 10
    assert results.count("ok") <= 3
    assert len(w.clocks.overview(ME)) == MOST_ALARMS - 3 + results.count("ok")


# ---- the person -----------------------------------------------------------------------------


def test_the_person_sees_pauses_and_deletes(w: World) -> None:
    one = w.by(GROK, "set", "Look <b>", "UTC", every_minutes=60)["alarm_id"]
    [row] = w.clocks.overview(ME)
    assert (row["assistant"], row["grant"], row["note"]) == ("Grok", GROK, "Look <b>")
    assert w.clocks.set_paused(ME, one, True)
    w.clock.advance(3 * 3600)
    assert w.tick() and not w.heard
    # What passed while it was paused was not missed.
    assert w.clocks.set_paused(ME, one, False)
    w.tick()
    assert not w.heard
    w.clock.advance(3600)
    w.tick()
    assert len(w.heard) == 1
    assert not w.clocks.set_paused(ME, "alm_nothing", True)
    assert not w.clocks.person_delete(EVE, one)
    assert w.clocks.person_delete(ME, one) and not w.clocks.person_delete(ME, one)
    assert w.clocks.overview(ME) == []


def test_an_assistant_cannot_press_the_persons_buttons(w: World) -> None:
    one = w.by(GROK, "set", "Look", "UTC", every_minutes=60)["alarm_id"]
    for grant in (GROK, CLAUDE, None):
        w.refused("person_only", grant, "overview")
        w.refused("person_only", grant, "set_paused", one, True)
        w.refused("person_only", grant, "person_delete", one)


def test_a_disconnected_assistants_alarms_go(w: World) -> None:
    w.by(GROK, "set", "Mine", "UTC", every_minutes=60)
    w.by(CLAUDE, "set", "Theirs", "UTC", every_minutes=60)
    w.clocks.forget_assistant(ME, GROK)
    assert [row["grant"] for row in w.clocks.overview(ME)] == [CLAUDE]


def test_the_note_is_not_stored_in_the_open(w: World) -> None:
    w.by(GROK, "set", "Call the bank", "UTC", every_minutes=60)
    raw = str(w.b.store.hgetall(f"{w.b.ns}clocks") or w.b.store.hgetall(f"{w.b.ns}u:{ME}:clocks"))
    assert "alm_" in raw and "bank" not in raw
