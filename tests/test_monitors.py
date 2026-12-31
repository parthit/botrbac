"""Watches (monitors.py): the rules with a made-up service, on every store. Each real service's
own check is tried through the server in test_tasks_and_time_tools.py."""

import json
import threading
from collections.abc import Callable
from typing import Any

import pytest

from botrbac_server import audit as audit_module
from botrbac_server.auth import Principal, Role, current_principal
from botrbac_server.bridge import MailboxError
from botrbac_server.events import Due
from botrbac_server.monitors import FILE, LOOK_EVERY, MAIL, MOST_WATCHES, Monitors, Source
from botrbac_server.policy import FEATURE_DEFAULTS, PayloadToolError, tools_off
from botrbac_server.scope import OutOfScopeError, TrashedError
from tests.conftest import ENCRYPTION_KEY, EVE, OWNER_EMAIL, FakeClock
from tests.test_store_backends import Backend, b, pg_store, redis_store  # noqa: F401
from tests.worklists import CLAUDE, GROK, NAMES, Heard, calling, own_connection, person_store

ME = OWNER_EMAIL
ON = {**FEATURE_DEFAULTS, "alarms": True, "gmail": True}


class World:
    def __init__(self, backend: Backend) -> None:
        self.b = backend
        self.clock = FakeClock()
        self.heard = Heard()
        self.marks: dict[str, str | Exception] = {"doc": "v1", "LABEL": "100 m1"}
        self.looked: list[tuple[str, str | None]] = []
        # The switches of each connected app; one that is not here was disconnected.
        self.apps = {GROK: ON, CLAUDE: ON}
        self.level = Role.VIEWER
        self.monitors = self.over()

    def look(self, item: str) -> str:
        who = current_principal.get()
        self.looked.append((item, who.grant_id if who else None))
        mark = self.marks.get(item, OutOfScopeError(item))
        if isinstance(mark, Exception):
            raise mark
        return mark

    def principal(self, grant: str) -> Principal | None:
        if grant not in self.apps:
            return None
        off = tools_off(self.apps[grant])
        return Principal(NAMES[grant], self.level, ME, grant, NAMES[grant], tools_off=off)

    def over(self, inner: Any = None) -> Monitors:
        return Monitors(
            person_store(self.b, inner),
            clock=self.clock,
            encryption_key=ENCRYPTION_KEY,
            emit=self.heard,
            sources={
                "drive": Source(FILE, "get_metadata", self.look),
                "gmail": Source(MAIL, "gmail_search", self.look),
            },
            principal_now=self.principal,
        )

    def by(self, grant: str | None, what: str, *args: Any, email: str = ME, **more: Any) -> Any:
        with calling(grant, email):
            return getattr(self.monitors, what)(email, *args, **more)

    def refused(self, code: str, grant: str | None, what: str, *args: Any, **more: Any) -> None:
        with pytest.raises(MailboxError) as exc:
            self.by(grant, what, *args, **more)
        assert exc.value.code == code, exc.value.payload()

    def tick(self, grant: str | None = None, after: float = LOOK_EVERY) -> bool:
        self.clock.advance(after)
        now = self.clock()
        return self.monitors.run(ME, now, grant=grant, deadline=now + 50)

    def why(self) -> str | None:
        [row] = self.monitors.overview(ME)
        return row.get("stopped")


@pytest.fixture
def w(b: Backend) -> World:  # noqa: F811
    return World(b)


def test_a_change_is_told_once_to_the_one_that_watches(w: World) -> None:
    made = w.by(GROK, "watch", "drive", "doc", "Read it again")
    assert w.looked == [("doc", GROK)]
    assert w.tick() and not w.heard
    w.marks["doc"] = "v2"
    w.tick()
    w.tick()
    assert [row[1:4] for row in w.heard] == [(FILE, made["watch_id"], GROK)]
    w.marks["doc"] = "v1"  # an older version put back is a change too
    w.tick()
    assert len(w.heard) == 2
    # Every look was made as the assistant, and the person's identity is not left behind.
    assert {who for _, who in w.looked} == {GROK} and current_principal.get() is None
    due: Due = w.monitors
    assert due.events == {FILE, MAIL}


def test_only_newer_mail_counts(w: World) -> None:
    w.by(GROK, "watch", "gmail", "LABEL")
    w.marks["LABEL"] = "90 m0"  # the newest was deleted, an older one shows
    w.tick()
    w.marks["LABEL"] = ""
    w.tick()
    w.marks["LABEL"] = "100 m1"
    w.tick()
    assert not w.heard
    w.marks["LABEL"] = "101 m2"
    w.tick()
    assert w.heard.names() == [(MAIL, GROK)]


def test_an_item_is_looked_at_every_five_minutes_at_most(w: World) -> None:
    w.by(GROK, "watch", "drive", "doc")
    for _ in range(4):
        w.tick(after=60)
    assert len(w.looked) == 1
    w.tick(after=60)
    w.tick(after=0)
    assert len(w.looked) == 2


def test_two_ticks_at_once_look_once(w: World) -> None:
    w.by(GROK, "watch", "drive", "doc")
    w.marks["doc"] = "v2"
    w.looked.clear()
    w.clock.advance(LOOK_EVERY)
    count = 8
    gate, failed = threading.Barrier(count), []

    def tick() -> None:
        monitors = w.over(own_connection(w.b))
        gate.wait()
        try:
            monitors.run(ME, w.clock(), grant=None, deadline=w.clock() + 50)
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)

    threads = [threading.Thread(target=tick) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failed and len(w.looked) == 1 and len(w.heard) == 1


# ---- it stops ------------------------------------------------------------------------------


def _removed(w: World) -> None:
    del w.marks["doc"]


def _trashed(w: World) -> None:
    w.marks["doc"] = TrashedError("doc")


def _refused_by_the_service(w: World) -> None:
    w.marks["doc"] = PayloadToolError({"error": "onedrive_not_allowed", "message": "no"})


def _switched_off(w: World) -> None:
    w.apps[GROK] = {**ON, "alarms": False}


def _disconnected(w: World) -> None:
    del w.apps[GROK]


@pytest.mark.parametrize(
    "gone", [_removed, _trashed, _refused_by_the_service, _switched_off, _disconnected]
)
def test_what_is_not_allowed_any_more_stops_the_watch_for_good(
    w: World, gone: Callable[[World], None]
) -> None:
    rows: list[dict[str, Any]] = []
    w.by(GROK, "watch", "drive", "doc")
    gone(w)
    audit_module.set_sinks([rows.append])
    try:
        w.tick()
    finally:
        audit_module.set_sinks([])
    assert not w.heard and w.why()
    [row] = [row for row in rows if row.get("watch_id")]
    assert row["decision"] == "deny" and "doc" not in json.dumps(row)
    # Allowing it again does not start it again, and nobody looks.
    w.marks["doc"], w.apps[GROK] = "v9", ON
    w.looked.clear()
    assert w.tick() is False
    assert not w.looked and not w.heard


def test_a_service_whose_own_switch_went_off_stops_only_its_watches(w: World) -> None:
    w.by(GROK, "watch", "gmail", "LABEL")
    w.apps[GROK] = {**ON, "gmail": False}
    w.looked.clear()
    w.tick()
    assert w.why() and not w.looked


@pytest.mark.parametrize(
    "error",
    [
        PayloadToolError({"error": "upstream_error", "message": "x", "retryable": True}),
        PayloadToolError({"error": "gmail_reconnect", "message": "x"}),
        RuntimeError("boom"),
    ],
)
def test_a_service_that_does_not_answer_is_asked_again(w: World, error: Exception) -> None:
    w.by(GROK, "watch", "drive", "doc")
    w.marks["doc"] = error
    assert w.tick() and w.why() is None
    w.marks["doc"] = "v2"
    w.tick()
    assert len(w.heard) == 1


# ---- what is refused ------------------------------------------------------------------------


def test_an_item_that_is_not_allowed_cannot_be_watched(w: World) -> None:
    with pytest.raises(OutOfScopeError):
        w.by(GROK, "watch", "drive", "other")
    assert w.by(GROK, "mine") == []


def test_addresses_unknown_services_and_no_switch(w: World) -> None:
    for item in ("https://example.com/x", "http://169.254.169.254/", "", "x" * 1025):
        w.refused("invalid_input", GROK, "watch", "drive", item)
    for service in ("web", "url", "Drive", ""):
        w.refused("invalid_input", GROK, "watch", service, "doc")
    w.refused("invalid_input", GROK, "watch", "drive", "doc", "x" * 501)
    off = Principal("Grok", Role.VIEWER, ME, GROK, "Grok", tools_off=frozenset({"gmail_search"}))
    token = current_principal.set(off)
    try:
        with pytest.raises(MailboxError) as exc:
            w.monitors.watch(ME, "gmail", "LABEL")
    finally:
        current_principal.reset(token)
    assert exc.value.code == "forbidden"
    assert w.looked == []


def test_another_assistants_watch_and_an_api_token(w: World) -> None:
    one = w.by(GROK, "watch", "drive", "doc")["watch_id"]
    w.refused("not_found", CLAUDE, "delete", one)
    w.refused("not_found", GROK, "delete", one, email=EVE)
    assert w.by(CLAUDE, "mine") == []
    w.refused("forbidden", None, "watch", "drive", "doc")
    w.refused("forbidden", None, "mine")
    assert w.by(GROK, "delete", one)["deleted"]


def test_at_most_twenty_for_a_person(w: World) -> None:
    for n in range(MOST_WATCHES):
        w.by((GROK, CLAUDE)[n % 2], "watch", "drive", "doc")
    w.refused("too_many_watches", GROK, "watch", "drive", "doc")
    w.by(GROK, "watch", "drive", "doc", email=EVE)


# ---- the person -----------------------------------------------------------------------------


def test_the_person_pauses_and_deletes_and_an_assistant_cannot(w: World) -> None:
    one = w.by(GROK, "watch", "drive", "doc", "Look")["watch_id"]
    for what, args in (("overview", ()), ("set_paused", (one, True)), ("person_delete", (one,))):
        w.refused("person_only", GROK, what, *args)
    assert w.monitors.set_paused(ME, one, True)
    w.marks["doc"] = "v2"
    w.looked.clear()
    w.tick()
    assert not w.looked and not w.heard
    assert w.monitors.set_paused(ME, one, False)
    w.tick()
    assert len(w.heard) == 1
    w.by(CLAUDE, "watch", "drive", "doc")
    w.monitors.forget_assistant(ME, GROK)
    [left] = w.monitors.overview(ME)
    assert left["assistant"] == "Claude"
    assert w.monitors.person_delete(ME, left["watch_id"]) and w.monitors.overview(ME) == []
