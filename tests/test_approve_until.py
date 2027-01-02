"""An approval can end by itself. The person picks that on the request's page; without it an
approval lasts until they remove the item, as before."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from botrbac_server.store import (
    ALL_ASSISTANTS,
    NEVER_ENDS,
    AllowEntry,
    Allowlist,
    KeptOutEntry,
    MemoryStore,
)
from tests.dash import BASE_URL, post
from tests.test_approve_one_assistant import SECRET, Two
from tests.test_multi_user import _app
from tests.test_onedrive import ESSAY, drive, ms_oauth  # noqa: F401
from tests.test_onedrive import app as onedrive_app  # noqa: F401
from tests.test_onedrive import connect as onedrive_connect


def at(**ahead: float) -> str:
    return (datetime.now(UTC) + timedelta(**ahead)).isoformat(timespec="seconds")


@pytest.fixture
def two(world, memstore, oauth) -> Two:
    return Two(_app(world, memstore, oauth))


@pytest.fixture
def later(monkeypatch):
    """Move the clock that ends are judged by, and drop what the server read before."""

    def move(**ahead: float) -> None:
        for where in ("store.records", "humanize"):
            monkeypatch.setattr(f"botrbac_server.{where}.utc_now", lambda: at(**ahead))

    return move


@pytest.fixture
def quick(monkeypatch):
    """No list is kept between two calls, so that a moved clock counts at once."""
    monkeypatch.setattr("botrbac_server.scope.ScopeGuard._kept_lists", lambda self: None)


@pytest.mark.parametrize(("chosen", "days"), [("1", 1), ("7", 7)])
def test_an_approval_ends_when_the_person_said(two, later, quick, chosen, days) -> None:
    two.approve(two.ask(two.ada), **{"for": chosen})
    assert two.read(two.ada) and not two.read(two.bob)
    page = two.page.get("/files?tab=allowed").text
    assert "Only Ada until " in page and "Allow for all" in page
    assert " until " in two.page.get("/activity").text
    later(days=days, minutes=-5)
    assert two.read(two.ada)
    later(days=days, minutes=5)
    assert not two.read(two.ada) and not two.read(two.bob)
    assert "Ended " in two.page.get("/files?tab=allowed").text
    # Files offers it again, like any item that is not allowed.
    assert "Only Ada" not in two.page.get("/files?folder=priv").text
    # The assistant asks again, and can be let in again.
    two.approve(two.ask(two.ada))
    assert two.read(two.ada) and not two.read(two.bob)
    assert two.entry().until == ()


def test_without_a_choice_it_lasts_until_removed(two, later, quick) -> None:
    two.approve(two.ask(two.ada), **{"for": ""})
    assert two.entry().until == ()
    later(days=3650)
    assert two.read(two.ada)


@pytest.mark.parametrize("chosen", ["0", "-1", "99", "1 day", "forever"])
def test_a_time_the_page_did_not_offer_approves_nothing(two, chosen) -> None:
    two.approve(two.ask(two.ada), **{"for": chosen})
    assert two.entry() is None and not two.read(two.ada)


def test_all_assistants_for_a_day(two, later, quick) -> None:
    two.approve(two.ask(two.ada), who="all", **{"for": "1"})
    assert two.read(two.ada) and two.read(two.bob)
    assert "All until " in two.page.get("/files?tab=allowed").text
    later(days=2)
    assert not two.read(two.ada) and not two.read(two.bob)


def test_a_day_for_one_takes_nothing_from_the_other(two, later, quick) -> None:
    two.approve(two.ask(two.bob))
    two.approve(two.ask(two.ada), **{"for": "1"})
    assert two.read(two.ada) and two.read(two.bob)
    page = two.page.get("/files?tab=allowed").text
    assert "Only Bob, Ada until " in page
    later(days=2)
    assert not two.read(two.ada) and two.read(two.bob)
    assert "Only Bob<" in two.page.get("/files?tab=allowed").text


def test_allow_for_all_ends_the_limit(two, later, quick) -> None:
    two.approve(two.ask(two.ada), **{"for": "1"})
    post(two.page, "/grant", file_id=SECRET)
    later(days=2)
    assert two.read(two.ada) and two.read(two.bob)


def test_a_folder_for_a_day_closes_with_what_is_in_it(two, later, quick) -> None:
    two.approve(two.ask(two.ada), target_id="priv", **{"for": "1"})
    assert two.read(two.ada) and two.read(two.ada, "priv-other")
    later(days=2)
    assert not two.read(two.ada) and not two.read(two.ada, "priv-other")


def test_an_item_kept_out_of_a_folder_is_kept_out_again_after(two, later, quick) -> None:
    post(two.page, "/grant", file_id="priv")
    post(two.page, "/revoke", file_id=SECRET, keep_out="1")
    two.approve(two.ask(two.ada), who="all", **{"for": "1"})
    assert two.read(two.ada) and two.read(two.bob)
    later(days=2)
    assert not two.read(two.ada) and not two.read(two.bob)
    assert two.read(two.ada, "priv-other")


def test_an_item_on_the_list_and_kept_out_opens_for_the_day_only(two, later, quick) -> None:
    two.approve(two.ask(two.ada), target_id=SECRET, who="all")
    allowlist = two.app.state.dashboard.allowlist
    allowlist.kept_out.add(KeptOutEntry(id=SECRET, name="Secret", mime_type="text/plain"))
    two.approve(two.ask(two.ada), **{"target_id": SECRET, "who": "all", "for": "1"})
    assert two.read(two.ada) and two.read(two.bob)
    later(days=1, minutes=1)
    assert not two.read(two.ada) and not two.read(two.bob)


def test_a_day_for_an_item_they_have_for_good_is_not_said(two) -> None:
    first, second = two.ask(two.ada), two.ask(two.bob)
    two.approve(first, target_id=SECRET, who="all")
    two.approve(second, **{"target_id": SECRET, "for": "1"})
    said = two.page.get(second.removeprefix(BASE_URL)).text
    assert "is on your Allowed list for" in said and "for 1 day" not in said


def test_the_page_offers_it_and_keeps_the_old_default(two) -> None:
    page = two.page.get(two.ask(two.ada).removeprefix(BASE_URL)).text
    part = page.split('id="approve-until"', 1)[1].split("</fieldset>", 1)[0]
    assert 'value="" checked' in part and part.count("checked") == 1
    assert "1 day" in part and "7 days" in part


# ---- the record ---------------------------------------------------------------------


def entry(**more) -> AllowEntry:
    return AllowEntry("f", "F", "text/plain", None, **more)


def test_a_limited_entry_reads_as_nobodys_to_older_code() -> None:
    limited = entry(only=()).opened_to(("ada",), at(days=1))
    raw = json.loads(limited.to_json())
    assert raw["only"] == [] and list(raw["until"]) == ["ada"]
    assert AllowEntry.from_json(limited.to_json()) == limited


@pytest.mark.parametrize(
    "bad", ["soon", 5, [], {"ada": "soon"}, {"ada": None}, {"ada": 99999999999}, {"ada": "~"}]
)
def test_an_end_that_cannot_be_read_lets_nobody_in(bad) -> None:
    raw = json.loads(entry(only=()).to_json()) | {"until": bad}
    got = AllowEntry.from_json(json.dumps(raw))
    assert not got.open_to("ada") and not got.open_to(None) and not got.in_use()


def test_more_time_is_given_and_never_less() -> None:
    week, day = at(days=7), at(days=1)
    one = entry(only=()).opened_to(("ada",), week)
    assert one.opened_to(("ada",), day) == one
    assert one.opened_to(None, day).end_for("ada") == week
    assert one.opened_to(None, day).end_for("bob") == day
    assert one.opened_to(("ada",)).end_for("ada") == NEVER_ENDS
    assert one.opened_to(None).until == ()
    assert entry().opened_to(("ada",), day) == entry()
    # An old end is not carried along.
    past = entry(only=(), until=(("bob", at(days=-1)),))
    assert dict(past.opened_to(("ada",), day).until) == {"ada": day}


def test_no_assistant_named_gets_only_what_is_open_to_all() -> None:
    assert not entry(only=()).opened_to(("ada",), at(days=1)).open_to(None)
    assert entry(only=(), until=((ALL_ASSISTANTS, at(days=1)),)).open_to(None)


def test_an_ended_item_is_not_on_the_list_a_guard_reads() -> None:
    listed = Allowlist(MemoryStore())
    listed.add(entry(only=(), until=(("ada", at(days=-1)),)))
    assert listed.lists() == ({}, frozenset())
    assert listed.lists_open_to("ada")[0] == {}
    # Still protected from being deleted or renamed by an assistant.
    assert "f" in listed.mime_map()


# ---- OneDrive -----------------------------------------------------------------------


def test_onedrive_goes_by_it_too(onedrive_app, later) -> None:  # noqa: F811
    two = Two(onedrive_app)
    onedrive_connect(two.page)
    two.approve(two.ask(two.ada, ESSAY, service="onedrive"), **{"for": "1"})
    assert two.read(two.ada, ESSAY, service="onedrive")
    assert not two.read(two.bob, ESSAY, service="onedrive")
    assert "Only Ada until " in two.page.get("/files?tab=allowed").text
    later(days=2)
    assert not two.read(two.ada, ESSAY, service="onedrive")


def test_allow_on_a_onedrive_item_that_all_have_for_a_day_is_for_good(onedrive_app, later) -> None:  # noqa: F811
    two = Two(onedrive_app)
    onedrive_connect(two.page)
    two.approve(two.ask(two.ada, ESSAY, service="onedrive"), who="all", **{"for": "1"})
    assert two.read(two.bob, ESSAY, service="onedrive")
    post(two.page, "/onedrive/batch", action="allow", file_id=ESSAY)
    later(days=4)
    assert two.read(two.bob, ESSAY, service="onedrive")
