"""What time does to handoffs and to a shared task list on a server where nothing runs by
itself: EVENTS_ENABLED=0, so no tick and no poll. Whatever ended is refused on the next call,
and the next backup gets it as soon as either person or an assistant looks."""

from typing import Any

import pytest

from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import CAROL, NOTES, store  # noqa: F401
from tests.test_handoff_keeping import _left
from tests.test_handoff_shared import HERS2, Shared
from tests.test_handoffs import _with_backup
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)

ADA, HERS = "Ada Claude", "Eve Claude"
HOUR, DAY = 3600, 24 * 3600


@pytest.fixture
def w(store, world, oauth) -> Shared:  # noqa: F811
    made = Shared(world, store, oauth, events_enabled=False)
    assert made.app.state.events is None and made.book.emit is None
    return made


def _looks(w: Shared, who: str, handoff_id: str) -> None:
    if who == "sender":
        w.by(OWNER_EMAIL, "list_for")
    elif who == "sender's page":
        w.by(OWNER_EMAIL, "view", handoff_id)
    elif who == "sender's assistant":
        w.ada.call(ADA, "get_handoff", handoff_id=handoff_id)
    elif who == "receiver":
        assert w.by(EVE, "list_for") == []
    elif who == "receiver, too late":
        assert w.no(EVE, "accept", handoff_id, 1, w.eve.grants[HERS]) == "not_found"
    else:
        w.book.forget_old()  # the daily clean-up


@pytest.mark.parametrize(
    "who", ["sender", "sender's page", "receiver", "receiver, too late", "the day"]
)
def test_the_next_one_gets_it_when_somebody_looks(w: Shared, who: str) -> None:
    carol = w.third()
    carol.add("Carol Claude", "viewer")
    handoff_id, links = _with_backup(w)
    w.later(HOUR + 1)
    told = len(w.told)
    _looks(w, who, handoff_id)
    record = w.book.book.get(handoff_id)
    assert (record["to"]["email"], record["backups"]) == (CAROL, [])
    assert len(w.told) >= told
    assert w.no(EVE, "view", handoff_id) == "not_found"
    assert w.by(CAROL, "use_invite", links[CAROL]) == handoff_id
    w.by(CAROL, "accept", handoff_id, 1, carol.grants["Carol Claude"])
    assert w.state(handoff_id) == "accepted"


def test_the_backups_own_link_works_when_nobody_looked(w: Shared) -> None:
    w.third()
    _handoff_id, links = _with_backup(w)
    assert w.by(CAROL, "use_invite", links[CAROL]) is None
    w.later(HOUR + 1)
    assert w.by(CAROL, "use_invite", links[CAROL])


def test_an_offer_nobody_took_in_time_cannot_be_taken(w: Shared) -> None:
    handoff_id = w.draft()
    w.send(handoff_id)
    w.later(4 * DAY)
    assert w.no(EVE, "accept", handoff_id, 1, w.eve.grants[HERS]) == "invalid_state"
    assert w.book.book.get(handoff_id)["state"] == "expired"


def test_an_invite_is_over_by_itself(w: Shared) -> None:
    w.third()
    handoff_id = w.draft(to=CAROL)
    [link] = w.send(handoff_id)["invite_links"]
    w.later(4 * DAY)
    assert w.by(CAROL, "use_invite", link["url"].rpartition("/")[2]) is None


def test_after_the_end_every_call_is_refused(w: Shared) -> None:
    handoff_id = w.open()
    w.eve.call(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    before = w.drive.files[NOTES].content
    w.later(3 * DAY + 1)
    about = {"handoff_id": handoff_id}
    for tool, more in (
        ("edit_handoff_file", {"file_id": NOTES, "content": "late"}),
        ("read_handoff_file", {"file_id": NOTES}),
        ("message_handoff", {"kind": "status", "text": "late"}),
        ("return_handoff", {"summary": "late", "changed": []}),
    ):
        assert w.eve.refused(HERS, tool, **about, **more)["error"] == "invalid_state", tool
    assert w.drive.files[NOTES].content == before


def test_a_free_run_pauses_at_its_end(w: Shared) -> None:
    w.run_free()
    handoff_id = w.open()
    w.later(DAY + 1)
    said = w.call_or_error(w.eve, HERS, handoff_id, "message", "Still here")
    assert said["error"] == "handoff_paused"
    w.later(3 * DAY)
    said = w.call_or_error(w.eve, HERS, handoff_id, "message", "Still here")
    assert said["error"] == "invalid_state" and w.state(handoff_id) == "expired"


def test_one_that_ran_out_unseen_takes_no_place(w: Shared) -> None:
    handoff_id = w.open()
    assert w.book.is_live(handoff_id)
    w.later(3 * DAY + 1)
    assert not w.book.is_live(handoff_id)


def test_a_claim_ends_by_itself(w: Shared) -> None:
    w.start(eve={"grants": [w.eve.grants[HERS], w.eve.grants[HERS2]]})
    task_id, claim = w.working()
    w.read(task_id)
    w.later(31 * 60)
    assert w.no_read(task_id)["error"] == "lease_lost"
    late = w.eve.refused(HERS, "finish_task", task_id=task_id, claim=claim, result="late")
    assert late["error"] == "lease_lost"
    assert w.eve.call(HERS2, "claim_task", task_id=task_id)["claim"]


def test_a_shared_list_ends_by_itself_and_goes(w: Shared, store: Any) -> None:  # noqa: F811
    w.start()
    list_id = str(w.lists.get(w.link)["id"])
    task_id, _ = w.working()
    w.later(7 * DAY + 1)
    assert w.no_read(task_id)["error"] == "not_found"
    refused = w.ada.refused(ADA, "add_task", title="More", with_person=EVE)
    assert refused["error"] == "not_found"
    assert w.on(EVE)["state"] != "on"
    # One person alone does not start it again, though nothing had noted that it ended.
    assert w.half(OWNER_EMAIL)["state"] == "waiting"
    w.half(EVE)
    w.later(7 * DAY + 1)
    for _ in range(2):  # notes that it is over, and once it was there to read, clears it
        w.book.forget_old()
        w.later(31 * DAY)
    w.book.forget_old()
    assert w.on(EVE)["tasks"] == []
    kept = [k for k in _left(store, list_id, str(w.link) + ":") if ":handoff:tasks:" in k]
    assert kept == []
