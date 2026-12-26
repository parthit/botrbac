"""A refresh against a store that fails half-way, and against itself.

A refresh token works once, and one that comes back after it was used ends the connection.
A store that times out during a refresh must not look like that: nothing is spent until the
one step that replaces the token."""

import contextlib
import threading
import time
from collections.abc import Iterator
from itertools import count
from typing import Any

import httpx
import pytest

from scoped_drive_mcp.mcp_oauth import GRANTS_KEY, McpOAuth, TokenError
from scoped_drive_mcp.store import MemoryStore
from scoped_drive_mcp.store.wrappers import SignedStore
from tests.test_mcp_oauth_refusals import (
    MCP,
    OWNER,
    connected,
    edit_grant,
    grant_id_of,
    refresh_form,
    server,
    token_error,
    works,
)


class TimesOut:
    """A store whose nth call from now times out: before anything happened, or after the
    store did the work (`done`), which the caller cannot tell apart."""

    kind = "memory"

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.at: int | None = None
        self.done = False
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._inner, name)
        if name.startswith("_") or not callable(real):
            return real

        def call(*args: Any, **kwargs: Any) -> Any:
            n = len(self.calls)
            self.calls.append(name)
            if n == self.at and not self.done:
                raise httpx.ReadTimeout("The read operation timed out")
            answer = real(*args, **kwargs)
            if n == self.at:
                raise httpx.ReadTimeout("The read operation timed out")
            return answer

        return call


def _signed() -> SignedStore:
    return SignedStore(MemoryStore(), b"k" * 32)


def _live(o: McpOAuth, *issued: dict[str, Any]) -> list[bool]:
    return [works(o, tokens) for tokens in issued]


def _runs(make: Any, done: bool) -> Iterator[tuple[int, McpOAuth, TimesOut, str, dict[str, Any]]]:
    """A fresh connection for each store call of a refresh, with that call set to fail."""
    for at in count():
        store = TimesOut(make())
        o = server(store)
        client_id, first = connected(o)
        store.at, store.done, store.calls = at, done, []
        yield at, o, store, client_id, first
        if len(store.calls) <= at:
            return  # the refresh ended before the failing call: every one was tried


@pytest.mark.parametrize("make", [MemoryStore, _signed])
@pytest.mark.parametrize("done", [False, True])
def test_a_timeout_during_a_refresh_does_not_cost_the_app_its_connection(
    make: Any, done: bool
) -> None:
    tried = 0
    for at, o, store, client_id, first in _runs(make, done):
        try:
            second = o.exchange(refresh_form(client_id, first["refresh_token"]))
        except httpx.ReadTimeout:
            store.at = None
            # The app got a 500 and sends the same token again.
            second = o.exchange(refresh_form(client_id, first["refresh_token"]))
        store.at = None
        assert works(o, second), f"call {at} ({store.calls})"
        assert works(o, o.exchange(refresh_form(client_id, second["refresh_token"])))
        # The first token was used all the same: seen once more, it ends everything.
        assert token_error(o, refresh_form(client_id, first["refresh_token"])) == (
            "invalid_grant",
            400,
        )
        assert o.list_grants(OWNER) == [] and _live(o, first, second) == [False, False]
        tried += 1
    assert tried > 6


@pytest.mark.parametrize("done", [False, True])
def test_a_used_token_still_ends_the_connection_after_clean_up_failed(done: bool) -> None:
    """Whatever the refresh could not delete afterwards does not hide the reuse."""
    for _, o, store, client_id, first in _runs(MemoryStore, done):
        try:
            second = o.exchange(refresh_form(client_id, first["refresh_token"]))
        except httpx.ReadTimeout:
            continue  # not refreshed: covered above
        store.at = None
        assert token_error(o, refresh_form(client_id, first["refresh_token"])) == (
            "invalid_grant",
            400,
        )
        assert _live(o, first, second) == [False, False] and o.list_grants(OWNER) == []


def test_a_wrong_request_is_still_refused_when_the_store_timed_out_before() -> None:
    for wrong in ({"client_id": "another-client"}, {"resource": MCP + "/role/research"}):
        for _, o, store, client_id, first in _runs(MemoryStore, False):
            with pytest.raises((httpx.ReadTimeout, TokenError)):
                o.exchange(refresh_form(client_id, first["refresh_token"], **wrong))
            store.at = None
            assert token_error(o, refresh_form(client_id, first["refresh_token"], **wrong)) == (
                "invalid_grant",
                400,
            )
            assert works(o, o.exchange(refresh_form(client_id, first["refresh_token"])))


def test_an_ended_connection_is_not_refreshed_after_a_timeout() -> None:
    for _, o, store, client_id, first in _runs(MemoryStore, False):
        _expire(o, store)
        with pytest.raises((httpx.ReadTimeout, TokenError)):
            o.exchange(refresh_form(client_id, first["refresh_token"]))
        store.at = None
        assert token_error(o, refresh_form(client_id, first["refresh_token"])) == (
            "invalid_grant",
            400,
        )
        assert not works(o, first)


def _expire(o: McpOAuth, store: TimesOut) -> None:
    at, store.at = store.at, None
    edit_grant(o, grant_id_of(o), refresh_until=int(time.time()) - 1)
    store.at, store.calls = at, []


class Interrupted(MemoryStore):
    """Runs `act` once, just before the nth call of `name`."""

    name = ""
    act: Any = None

    def __getattribute__(self, name: str) -> Any:
        if name == object.__getattribute__(self, "name"):
            act, self.act = object.__getattribute__(self, "act"), None
            if act is not None:
                act()
        return object.__getattribute__(self, name)


@pytest.mark.parametrize("name", ["get", "hget", "set", "hswap"])
def test_two_uses_of_one_token_at_the_same_moment_leave_nobody_connected(name: str) -> None:
    """The second use runs whole, inside the first, at each kind of step."""
    store = Interrupted()
    o = server(store)
    client_id, first = connected(o)
    form = refresh_form(client_id, first["refresh_token"])
    other: list[dict[str, Any]] = []
    store.name, store.act = name, lambda: other.append(o.exchange(form))
    assert token_error(o, form) == ("invalid_grant", 400)
    assert len(other) == 1
    assert _live(o, first, *other) == [False, False] and o.list_grants(OWNER) == []


def test_many_uses_of_one_token_side_by_side_leave_at_most_one_pair() -> None:
    for _ in range(20):
        o = server()
        client_id, first = connected(o)
        form = refresh_form(client_id, first["refresh_token"])
        ready = threading.Barrier(6)
        issued: list[dict[str, Any]] = []

        def use(
            o: McpOAuth = o,
            form: Any = form,
            ready: threading.Barrier = ready,
            issued: list[dict[str, Any]] = issued,
        ) -> None:
            ready.wait()
            with contextlib.suppress(TokenError):
                issued.append(o.exchange(form))

        threads = [threading.Thread(target=use) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(issued) <= 1
        assert not any(_live(o, first, *issued)) and o.list_grants(OWNER) == []


def test_a_role_chosen_during_a_refresh_is_kept_and_the_refresh_goes_through() -> None:
    store = Interrupted()
    o = server(store)
    client_id, first = connected(o)
    grant_id = grant_id_of(o)
    store.name = "hswap"
    store.act = lambda: edit_grant(o, grant_id, features_saved=True, client_name="Renamed")
    second = o.exchange(refresh_form(client_id, first["refresh_token"]))
    assert works(o, second)
    assert '"client_name":"Renamed"' in str(store.hget(GRANTS_KEY, grant_id)).replace(": ", ":")


def test_a_connection_removed_during_a_refresh_stays_removed() -> None:
    for name in ("get", "hget", "set", "hswap", "delete"):
        store = Interrupted()
        o = server(store)
        client_id, first = connected(o)
        grant_id = grant_id_of(o)
        store.name, store.act = name, lambda o=o, g=grant_id: o.revoke(g, OWNER)
        assert token_error(o, refresh_form(client_id, first["refresh_token"])) == (
            "invalid_grant",
            400,
        ), name
        assert store.hgetall(GRANTS_KEY) == {} and not works(o, first)


def test_a_grant_that_never_stops_changing_costs_nothing() -> None:
    class Busy(MemoryStore):
        def hswap(self, key: str, field: str, old: str, new: str) -> bool:
            return False

    o = server(Busy())
    client_id, first = connected(o)
    form = refresh_form(client_id, first["refresh_token"])
    assert token_error(o, form) == ("temporarily_unavailable", 503)
    o.store.hswap = lambda *a: MemoryStore.hswap(o.store, *a)  # type: ignore[method-assign]
    assert works(o, o.exchange(form))


def test_the_list_of_connections_failing_does_not_stop_an_app() -> None:
    """The account's list only decides what the page shows."""

    class NoList(MemoryStore):
        def hset(self, key: str, field: str, value: str) -> None:
            if key.startswith("oauth:of:"):
                raise httpx.ReadTimeout("The read operation timed out")
            super().hset(key, field, value)

    o = server(NoList())
    client_id, first = connected(o)
    assert works(o, first)
    assert works(o, o.exchange(refresh_form(client_id, first["refresh_token"])))
