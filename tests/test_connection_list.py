"""Whose connections are listed, and how much of the store that reads.

Each account has its own list of connection ids (`oauth:of:{email}`), used only to show a
person their connections. These hold that the pages do not read everyone's connections,
that a connection missing from the list comes back, and above all that a missing one can
still be ended: what revokes, erases or counts reads the grants themselves.
"""

from typing import Any

import pytest

from scoped_drive_mcp import mcp_oauth
from scoped_drive_mcp.mcp_oauth import GRANTS_KEY, McpOAuth
from scoped_drive_mcp.oauth_keys import _of_key
from tests.dash import client, login
from tests.test_mcp_oauth_refusals import (
    OTHER,
    OWNER,
    approved,
    code_form,
    code_of,
    connected,
    grant_id_of,
    pending,
    registered,
)
from tests.test_mcp_oauth_refusals import server as one_person_server
from tests.test_round_trips import TripCounter


def server(store: Any = None) -> McpOAuth:
    return one_person_server(store, signed_in=lambda email: True)


def connect_as(o: McpOAuth, email: str, name: str = "Grok Bot") -> dict:
    client_id = registered(o, name=name)
    code = code_of(o.approve(email, pending(o, client_id), "viewer"))
    return o.exchange(code_form(client_id, code))


def names(o: McpOAuth, email: str) -> set[str]:
    return {view.client_name for view in o.list_grants(email)}


def test_listing_one_persons_connections_reads_nobody_elses() -> None:
    store = TripCounter()
    o = server(store)
    for person in range(20):
        connect_as(o, f"person{person}@example.com")
    connect_as(o, OWNER)
    o.list_grants(OWNER)
    store.trips.clear()
    assert len(o.list_grants(OWNER)) == 1
    assert store.trips == [f"hgetall {_of_key(OWNER)}", "read_many"]


def test_connections_from_before_the_lists_are_shown() -> None:
    store = TripCounter()
    o = server(store)
    connect_as(o, OWNER, "Mine")
    connect_as(o, OWNER, "Mine too")
    connect_as(o, OTHER, "Theirs")
    for email in (OWNER, OTHER):
        store.delete(_of_key(email))
    assert names(o, OWNER) == {"Mine", "Mine too"} and names(o, OTHER) == {"Theirs"}
    store.trips.clear()
    # Everyone's connections are read once per account, not on every page.
    assert names(o, OWNER) == {"Mine", "Mine too"}
    assert f"hgetall {GRANTS_KEY}" not in store.trips


def test_a_list_only_partly_written_is_written_again() -> None:
    """An app connected before this account's first listing leaves a list with that app
    alone in it, which must not pass for the whole list."""
    o = server()
    connect_as(o, OWNER, "Older")
    o.store.delete(_of_key(OWNER))
    connect_as(o, OWNER, "Newer")
    assert names(o, OWNER) == {"Older", "Newer"}


def test_a_connection_missing_from_the_list_comes_back() -> None:
    o = server()
    _client, tokens = connected(o)
    grant_id = grant_id_of(o)
    assert len(o.list_grants(OWNER)) == 1
    o.store.hdel(_of_key(OWNER), grant_id)
    assert o.list_grants(OWNER) == []
    # As soon as the app is used.
    assert o.resolve_access(tokens["access_token"]) is not None
    assert [view.id for view in o.list_grants(OWNER)] == [grant_id]
    # And within a day for one that is not.
    o.store.hdel(_of_key(OWNER), grant_id)
    assert o.relist_grants() == 1 and o.relist_grants() == 0
    assert [view.id for view in o.list_grants(OWNER)] == [grant_id]


def test_a_connection_missing_from_the_list_is_still_ended() -> None:
    o = server()
    _client, tokens = connected(o)
    o.list_grants(OWNER)
    o.store.hdel(_of_key(OWNER), grant_id_of(o))
    assert o.revoke_all(OWNER) == (1, 0)
    assert o.store.hgetall(GRANTS_KEY) == {}
    assert o.resolve_access(tokens["access_token"]) is None


def test_a_connection_missing_from_the_list_still_counts(monkeypatch) -> None:
    monkeypatch.setattr(mcp_oauth, "MAX_GRANTS_PER_ACCOUNT", 2)
    o = server()
    for name in ("One", "Two"):
        connect_as(o, OWNER, name)
    o.list_grants(OWNER)
    for grant_id in o.store.hgetall(GRANTS_KEY):
        o.store.hdel(_of_key(OWNER), grant_id)
    connect_as(o, OWNER, "Three")
    assert len(o.store.hgetall(GRANTS_KEY)) == 2


def test_an_id_in_the_wrong_list_shows_nothing_of_someone_elses() -> None:
    o = server()
    connect_as(o, OTHER, "Theirs")
    o.list_grants(OWNER)
    o.store.hset(_of_key(OWNER), grant_id_of(o), "1")
    o.store.hset(_of_key(OWNER), "gone-long-ago", "1")
    assert o.list_grants(OWNER) == []


def test_an_ended_connection_leaves_the_list() -> None:
    o = server()
    connected(o)
    o.list_grants(OWNER)
    grant_id = grant_id_of(o)
    assert o.revoke(grant_id, OWNER)
    assert grant_id not in o.store.hgetall(_of_key(OWNER))


def test_everyones_connections_are_what_each_person_sees() -> None:
    store = TripCounter()
    o = server(store)
    people = [f"person{n}@example.com" for n in range(3)]
    for index, email in enumerate(people):
        for app in range(index):
            connect_as(o, email, f"App {app}")
    approved(o)  # not exchanged, so not a connection yet
    want = {email: o.list_grants(email) for email in people if o.list_grants(email)}
    store.trips.clear()
    assert o.grants_by_account() == want
    assert store.trips == [f"hgetall {GRANTS_KEY}", "read_many"]


def test_a_long_list_is_read_in_batches(monkeypatch) -> None:
    monkeypatch.setattr(mcp_oauth, "_LIST_BATCH", 2)
    o = server()
    for app in range(5):
        connect_as(o, OWNER, f"App {app}")
    assert names(o, OWNER) == {f"App {app}" for app in range(5)}
    assert {view.client_name for view in o.grants_by_account()[OWNER]} == names(o, OWNER)


@pytest.fixture
def memstore() -> TripCounter:
    return TripCounter()


def test_the_admin_page_does_not_read_the_connections_once_per_person(p2_app, memstore) -> None:
    c = client(p2_app)
    login(c)
    o = p2_app.state.dashboard.mcp_oauth
    o.signed_in = lambda email: True
    directory = p2_app.state.dashboard.directory

    def trips(people: range) -> list[str]:
        for person in people:
            email = f"person{person}@example.com"
            directory.remember_user(email)
            connect_as(o, email, f"App of {person}")
        memstore.trips.clear()
        page = c.get("/admin")
        assert page.status_code == 200 and f"App of {people[-1]}" in page.text
        assert f"person{people[-1]}@example.com" in page.text
        return [trip for trip in memstore.trips if GRANTS_KEY in trip]

    assert len(trips(range(3))) == len(trips(range(3, 12))) == 1
