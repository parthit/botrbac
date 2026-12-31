"""How long a handoff and a shared task list are kept, what a copy of a person's data has of
them, and that deleting the account takes it all."""

import json
from typing import Any

import pytest

from botrbac_server.account_erase import erase_account
from botrbac_server.auth import current_actor
from botrbac_server.handoffs.records import DAY, KEEP, LONGEST
from botrbac_server.handoffs.service import DRAFT_LASTS
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import CAROL, NOTES, World, store  # noqa: F401
from tests.test_handoff_shared import Shared
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)

ADA, HERS = "Ada Claude", "Eve Claude"


@pytest.fixture
def w(store, world, oauth) -> Shared:  # noqa: F811
    return Shared(world, store, oauth)


def _pass(w: Any, store: Any, seconds: int) -> None:  # noqa: F811
    """Let time pass in the store too, and do what the first tick of a day does."""
    inner = getattr(store, "inner", store)
    space = getattr(store, "prefix", "")
    if inner is store:
        clock = store._clock
        store._clock = lambda: clock() + seconds
    elif hasattr(inner, "_redis"):
        for key in inner.scan_keys(space):
            left = int(inner._redis.ttl(key))
            if 0 <= left <= seconds:
                inner.delete(key)
            elif left > 0:
                inner._redis.expire(key, left - seconds)
    else:
        inner._run(
            lambda conn: conn.execute(
                "UPDATE sdm_kv SET expires_at = expires_at - %s * interval '1 second' "
                "WHERE starts_with(key, %s)",
                (seconds, space),
            )
        )
    w.later(seconds)
    runner = w.app.state.events.runner
    runner.clock = w.book.clock
    runner.tick()


def _left(store: Any, *names: str) -> list[str]:  # noqa: F811
    """Every key that is about one of them: by its name, or by what it holds."""
    found = [key for key in store.scan_keys("") if any(name in key for name in names)]
    for key in store.scan_keys("", "list"):
        rows = store.lrange(key, 0, -1)
        # What each person's Activity and event log say has a lifetime of its own.
        if not key.endswith(("audit", "events:log", ":activity", "activity:changes")) and any(
            n in r for r in rows for n in names
        ):
            found.append(key)
    for key in store.scan_keys("", "hash"):
        if any(name in field for field in store.hgetall(key) for name in names):
            found.append(key)
    return sorted(set(found))


def _worked_on(w: World) -> str:
    w.run_free()
    handoff_id = w.draft(limits={"messages": 9})
    w.by(OWNER_EMAIL, "change_draft", handoff_id, {"backups": [CAROL], "accept_hours": 5})
    w.send(handoff_id)
    w.accept(handoff_id)
    w.eve.call(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    w.ada.call(
        ADA, "message_handoff", handoff_id=handoff_id, kind="message", text="Mind the heron."
    )
    return handoff_id


def _shared_work(w: Shared) -> str:
    w.start()
    task_id, claim = w.working()
    w.read(task_id)
    w.eve.call(HERS, "finish_task", task_id=task_id, claim=claim, result="The heron is in.")
    return str(w.lists.get(w.link)["id"])


@pytest.mark.parametrize("over", [True, False], ids=["stopped", "left alone"])
def test_nothing_of_a_handoff_is_left_after_its_time(w: Shared, store: Any, over: bool) -> None:  # noqa: F811
    handoff_id = _worked_on(w)
    kept = _left(store, handoff_id)
    assert {k.split("handoff:")[-1].split(":")[0] for k in kept} >= {"rec", "talk", "of"}
    if over:
        w.by(OWNER_EMAIL, "stop", handoff_id)
    _pass(w, store, KEEP - DAY)
    [said] = w.by(EVE, "talk", handoff_id)
    assert said["text"] == "Mind the heron."
    _pass(w, store, DAY + 60)
    assert _left(store, handoff_id) == []
    assert [k for k in store.scan_keys("") if "handoff:invite:" in k] == []


def test_a_longer_end_never_outlasts_what_is_kept(w: Shared, store: Any) -> None:  # noqa: F811
    handoff_id = w.draft()
    w.by(OWNER_EMAIL, "change_draft", handoff_id, {"hours": LONGEST // 3600})
    _pass(w, store, DRAFT_LASTS - DAY)
    begun = w.book._current(handoff_id)["created_at"]
    shown, _ = w.by(OWNER_EMAIL, "preview", handoff_id)
    w.send(handoff_id)
    end = w.book._current(handoff_id)["ends_at"]
    assert end == begun + LONGEST and shown["will"]["ends_at"] and shown["will"]["lasts"] is None
    w.accept(handoff_id)
    _pass(w, store, end - int(w.book.clock()) - DAY)
    assert w.no(OWNER_EMAIL, "extend", handoff_id, 48) == "invalid_input"
    # It stands to its last hour, and is there for 30 days more.
    assert w.by(EVE, "view", handoff_id)["state"] == "accepted"
    _pass(w, store, 2 * DAY)
    assert w.by(EVE, "view", handoff_id)["state"] == "expired"
    _pass(w, store, KEEP - LONGEST - 2 * DAY)
    assert w.by(EVE, "view", handoff_id)["state"] == "expired"


def test_a_free_run_that_waits_ends_with_the_30_days(w: Shared) -> None:
    w.run_free()
    handoff_id = w.open()
    begun = w.book._current(handoff_id)["created_at"]
    w.by(OWNER_EMAIL, "extend", handoff_id, LONGEST // 3600 - 1)
    w.later(LONGEST - 600)
    assert w.by(OWNER_EMAIL, "view", handoff_id)["paused"] == "time"
    w.later(begun + LONGEST - w.book.clock() + 1)
    assert w.by(OWNER_EMAIL, "view", handoff_id)["state"] == "expired"


def test_nothing_of_a_shared_list_is_left_after_its_time(w: Shared, store: Any) -> None:  # noqa: F811
    list_id = _shared_work(w)
    kept = _left(store, list_id)
    assert any("handoff:tasks:" in k for k in kept) and any("limits" in k for k in kept)
    _pass(w, store, 7 * DAY + 60)
    assert w.on(EVE)["state"] != "on" and w.on(EVE)["tasks"]
    _pass(w, store, 20 * DAY)
    assert w.on(EVE)["tasks"]
    _pass(w, store, 11 * DAY)
    # What each of them chose stays with the pairing.
    assert _left(store, list_id) == [] and w.on(EVE)["tasks"] == []


def test_what_a_crash_left_of_a_shared_list_goes_too(w: Shared, store: Any) -> None:  # noqa: F811
    list_id = _shared_work(w)
    store.delete(next(k for k in store.scan_keys("") if k.endswith(f"handoff:list:{w.link}")))
    _pass(w, store, DAY + 60)
    assert [k for k in _left(store, list_id) if ":handoff:" in k] == []


def test_a_copy_of_the_data_has_both_and_deletion_takes_both(w: Shared, store: Any) -> None:  # noqa: F811
    list_id = _shared_work(w)
    handoff_id = _worked_on(w)
    for email in (OWNER_EMAIL, EVE):
        token = current_actor.set(email)
        try:
            copy = json.dumps(w.book.export(email))
        finally:
            current_actor.reset(token)
        for text in ("Make the notes say beta.", "Mind the heron.", "The heron is in."):
            assert text in copy
    erase_account(w.app.state.dashboard, EVE)
    assert _left(store, handoff_id, list_id) == []
