"""The Inbox tells the person about work that went quiet and assistants that cannot be reached
(inbox.py `nudge_items`, `offline_items`)."""

import os

from botrbac_server.bridge import Mailbox, as_assistant
from botrbac_server.events.webhooks import RETRY_AFTER
from botrbac_server.inbox import (
    QUIET_AFTER,
    STUCK_AFTER,
    InboxItem,
    ReadMarks,
    nudge_items,
    offline_items,
)
from botrbac_server.store import MemoryStore
from botrbac_server.wake import WakeSettings
from tests.conftest import OWNER_EMAIL
from tests.dash import client, csrf, login
from tests.mail import READER, SENDER, self_pair
from tests.test_collab import Clock
from tests.test_events_webhooks import GRANT, World
from tests.test_external_sharing import _error
from tests.test_multi_user import _app, _grok, _mcp
from tests.test_plans import STEPS

GROK, CLAUDE = SENDER, READER
ME = OWNER_EMAIL
NAMES = {GROK.grant_id: "Grok", CLAUDE.grant_id: "Claude"}


def _box(**kwargs) -> tuple[Mailbox, Clock]:
    clock = Clock()
    return Mailbox(MemoryStore(clock=clock), clock=clock, **kwargs), clock


def _nudges(box: Mailbox) -> list[InboxItem]:
    plans = [plan for pair in box.pair_details(ME).values() for plan in pair["plans"]]
    return nudge_items(box.owner_tasks(ME).values(), plans, box.clock())


def _ask(box: Mailbox) -> dict:
    with as_assistant(GROK):
        return box.send_message(ME, None, "What does it say?", kind="request", subject="Q3 plan")


# ---- nudges -----------------------------------------------------------------------------------


def test_a_request_nobody_moved_for_three_days_is_a_nudge() -> None:
    box, clock = _box()
    link_id = self_pair(box)
    thread = _ask(box)["thread_id"]
    clock.now += QUIET_AFTER - 60
    assert _nudges(box) == []
    clock.now += 120
    [nudge] = _nudges(box)
    assert nudge.title == "Quiet for 3 days: what Grok asked Claude"
    assert nudge.status == "Not started" and nudge.quote == "Q3 plan"
    assert nudge.href == f"/activity?tab=mailbox#convo-{link_id}-{thread}"
    # It needs no decision, so it can be read away.
    assert nudge.fresh and not nudge.waiting


def test_a_reply_ends_the_nudge_and_a_finished_request_never_nudges() -> None:
    box, clock = _box()
    self_pair(box)
    thread = _ask(box)["thread_id"]
    clock.now += QUIET_AFTER + 60
    assert len(_nudges(box)) == 1
    with as_assistant(CLAUDE):
        box.reply(ME, "Which quarter?", thread_id=thread, status="needs_input")
    assert _nudges(box) == []
    clock.now += QUIET_AFTER + 60
    [nudge] = _nudges(box)
    assert nudge.status == "Waiting for an answer"
    assert nudge.summary.startswith("Claude asked Grok a question.")
    with as_assistant(GROK):
        box.reply(ME, "Q3.", thread_id=thread)
    with as_assistant(CLAUDE):
        box.reply(ME, "It says ship.", thread_id=thread, status="done")
    clock.now += 2 * QUIET_AFTER
    assert _nudges(box) == []


def test_a_nudge_that_was_read_comes_back_after_three_more_quiet_days() -> None:
    box, clock = _box()
    self_pair(box)
    _ask(box)
    clock.now += QUIET_AFTER + 60
    marks = ReadMarks(MemoryStore())
    items = _nudges(box)
    marks.apply(items, marks.load())
    assert items[0].unread
    marks.mark_read(items, items[0].key)
    clock.now += QUIET_AFTER - 3600
    again = _nudges(box)
    marks.apply(again, marks.load())
    assert not again[0].unread
    clock.now += 7200
    later = _nudges(box)
    marks.apply(later, marks.load())
    assert later[0].unread and later[0].title.startswith("Quiet for 6 days")


def test_a_stuck_plan_is_a_nudge_after_an_hour_and_a_quiet_one_after_three_days() -> None:
    box, clock = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        plan_id = box.start_plan(ME, "Q3 summary", STEPS)["plan_id"]
    clock.now += QUIET_AFTER - 3600
    assert _nudges(box) == []
    clock.now += 7200
    [quiet] = _nudges(box)
    assert quiet.kind_label == "Mailbox · quiet plan" and quiet.quote == "Q3 summary"
    with as_assistant(CLAUDE):
        box.update_step(ME, plan_id, 1, "blocked", result="I cannot open Folder B.")
    assert _nudges(box) == []
    clock.now += STUCK_AFTER + 60
    [stuck] = _nudges(box)
    assert stuck.title == "A plan is stuck" and stuck.status == "Stuck"
    assert stuck.href == f"/activity?tab=mailbox#link-{link_id}"
    assert stuck.key == quiet.key
    box.owner_cancel_plan(ME, link_id, plan_id)
    clock.now += 2 * QUIET_AFTER
    assert _nudges(box) == []


# ---- assistants that cannot be reached ----------------------------------------------------------


def _waking(answers: list) -> tuple[Mailbox, Clock]:
    def poster(_request: dict) -> int:
        answer = answers.pop(0) if answers else 200
        if isinstance(answer, Exception):
            raise answer
        return answer

    wake = WakeSettings(
        kek=os.urandom(32),
        allowlist=("api2.cursor.sh",),
        lookup=lambda _host: ["8.8.8.8"],
        poster=poster,
    )
    return _box(wake=wake)


def _failures(box: Mailbox) -> list[dict]:
    return box.wake_failures(ME, list(NAMES))


def test_a_wake_up_that_failed_is_in_the_inbox_until_one_gets_through() -> None:
    box, clock = _waking([OSError("down"), OSError("down"), 200])
    link_id = self_pair(box)
    with as_assistant(CLAUDE):
        box.set_webhook(ME, "https://api2.cursor.sh/wake/secret-path", sender_key="k" * 24)
    assert _failures(box) == []
    with as_assistant(GROK):
        assert box.send_message(ME, link_id, "one")["wake"]["status"] == "failed"
    [first] = _failures(box)
    assert first["app"] == CLAUDE.grant_id and first["host"] == "api2.cursor.sh"
    clock.now += 600
    with as_assistant(GROK):
        box.send_message(ME, link_id, "two")
    [second] = _failures(box)
    # One alert for the whole run of failures: it dates from the first.
    assert second["since"] == first["since"] and second["at"] != first["at"]
    [item] = offline_items(_failures(box), [], NAMES)
    assert item.title == "Claude could not be woken" and item.version == first["since"]
    assert item.href == f"/connections#app-{CLAUDE.grant_id}"
    assert "secret-path" not in repr(item)
    with as_assistant(GROK):
        assert box.send_message(ME, link_id, "three")["wake"]["status"] == "sent"
    assert _failures(box) == []


def test_a_paused_wake_up_and_a_server_without_wake_ups_alert_nobody() -> None:
    box, _clock = _waking([OSError("down")])
    link_id = self_pair(box)
    with as_assistant(CLAUDE):
        box.set_webhook(ME, "https://api2.cursor.sh/wake", sender_key="k" * 24)
    with as_assistant(GROK):
        box.send_message(ME, link_id, "one")
    assert len(_failures(box)) == 1
    with as_assistant(CLAUDE):
        box.set_webhook(ME, "https://api2.cursor.sh/wake", enabled=False)
    assert _failures(box) == []
    plain, _ = _box()
    assert plain.wake_failures(ME, list(NAMES)) == []


def test_events_that_stopped_after_every_retry_are_in_the_inbox() -> None:
    w = World()
    w.subscribe()
    w.receiver.status = 500
    w.mail("msg_1")
    [failing] = w.subs()
    assert not failing["suspended"] and failing["failing_since"]
    # While it is still being retried, nothing is said.
    assert offline_items([], w.subs(), {GRANT: "Grok"}) == []
    for wait in RETRY_AFTER:
        w.clock.advance(wait + 1)
        w.events.runner.tick()
    [sub] = w.subs()
    assert sub["suspended"] and sub["failing_since"] == failing["failing_since"]
    [item] = offline_items([], w.subs(), {GRANT: "Grok"})
    assert item.title == "Events for Grok stopped" and item.version == sub["failing_since"]
    assert ("Host", sub["host"]) in item.facts and item.fresh and not item.waiting


# ---- on the page --------------------------------------------------------------------------------


def test_the_inbox_page_shows_a_quiet_request_and_reading_it_puts_it_off(
    world, memstore, oauth
) -> None:
    app = _app(world, memstore, oauth)
    owner = client(app)
    assert login(owner).status_code == 303
    grok, claude = _grok(owner, "Grok Ada"), _grok(owner, "Claude Ada")
    created = _mcp(owner, grok, "request_link")["structuredContent"]
    _mcp(owner, claude, "request_link", invite_code=created["invite_code"])
    owner.post(
        f"/bridge/{created['link_id']}/approve",
        data={"csrf": csrf(owner, "/inbox"), "next": "/inbox"},
    )
    sent = _mcp(
        owner,
        grok,
        "send_message",
        link_id=created["link_id"],
        body="Please sum up <b>Q3</b>.",
        kind="request",
        subject="Sum up <b>Q3</b>",
    )
    assert sent["isError"] is False, _error(sent)
    assert "Quiet for" not in owner.get("/inbox").text

    box = app.state.mailbox
    started = box.clock
    box.clock = lambda: started() + QUIET_AFTER + 86400
    page = owner.get("/inbox").text
    assert "Quiet for 4 days: what Grok Ada asked Claude Ada" in page
    key = f"nudge:{created['link_id']}:{sent['structuredContent']['thread_id']}"
    opened = owner.get("/inbox", params={"item": key}).text
    assert "Subject, from Grok Ada (plain text)" in opened and "<b>Q3</b>" not in opened
    assert "Open in Mailbox" in opened and "Mark unread" in opened
    # Reading it took it out of Unread; it is still under All.
    assert "Quiet for" not in owner.get("/inbox").text
    assert "Quiet for 4 days" in owner.get("/inbox?show=all").text
