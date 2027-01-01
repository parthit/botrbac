"""Two servers over one store: what the person decides on one holds at once on the other."""

import json

import anyio
import pytest

from botrbac_server.request_memo import RequestMemoMiddleware
from botrbac_server.scope import OutOfScopeError, ScopeGuard
from botrbac_server.server import build_app
from tests.conftest import FOLDER_MIME, OWNER_EMAIL, FakeClock, make_settings
from tests.dash import client, login, post
from tests.test_events import APPROVED, Person, ask, ok
from tests.test_mcp_oauth import call_tool
from tests.test_round_trips import TripCounter, _trips

LIST = "hgetall sdm:allowlist"


@pytest.fixture
def memstore() -> TripCounter:
    return TripCounter()


@pytest.fixture
def p2_settings():
    # As deployed: each server keeps the list for two seconds.
    return make_settings(root_folder_id=None)


@pytest.fixture
def me(p2_app) -> Person:
    return Person(p2_app)


@pytest.fixture
def second(p2_app, p2_settings, world, memstore, oauth):
    """Another server on the same store."""
    drive = world.as_user(OWNER_EMAIL)
    c = client(
        build_app(
            p2_settings,
            drive,
            store=memstore,
            owner_drive_factory=lambda _token: world.as_user(OWNER_EMAIL),
            oauth=oauth,
        )
    )
    assert login(c).status_code == 303
    return c


def _read(c, token: str, file_id: str = "proj-notes") -> dict:
    return call_tool(c, token, "read_file", file_id=file_id)


def _said(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])


@pytest.mark.parametrize("target", ["proj-notes", "proj"])
def test_approved_on_one_server_and_read_on_the_other_at_once(me, second, target) -> None:
    start = ok(ask(second, "events/poll", me.token, name=APPROVED))
    request = _said(_read(second, me.token))["request_id"]
    assert post(me.browser, f"/requests/{request}/approve", target=target).status_code == 303
    heard = ok(ask(second, "events/poll", me.token, name=APPROVED, cursor=start["cursor"]))
    assert [event["data"]["id"] for event in heard["events"]] == [request]
    assert not _read(second, me.token).get("isError")


def test_what_is_still_refused_costs_one_read_of_the_list(me, second, memstore) -> None:
    post(me.browser, "/grant", file_id="proj")
    assert not _read(second, me.token).get("isError")  # the second server has the list now
    allowed = _trips(memstore, lambda: _read(second, me.token))
    assert LIST not in allowed, allowed
    for _ in range(3):
        refused = _trips(memstore, lambda: _read(second, me.token, "loose-doc"))
        assert _said(_read(second, me.token, "loose-doc"))["error"] == "access_required"
        assert refused.count(LIST) == 1, refused


# ---- the guard itself ----


class Lists:
    def __init__(self, *allowed: str) -> None:
        self.allowed, self.kept, self.reads = set(allowed), set(), 0

    def __call__(self):
        self.reads += 1
        return dict.fromkeys(self.allowed, FOLDER_MIME), frozenset(self.kept)


def _guard(world, lists: Lists) -> tuple[ScopeGuard, FakeClock]:
    clock = FakeClock()
    drive = world.as_user(OWNER_EMAIL)
    return ScopeGuard(drive, None, lists=lists, allowlist_ttl=2, clock=clock), clock


def _refused(guard: ScopeGuard, file_id: str) -> bool:
    try:
        guard.assert_in_scope(file_id)
    except OutOfScopeError:
        return True
    return False


def test_only_a_refusal_from_a_kept_list_reads_it_again(world) -> None:
    lists = Lists("proj")
    guard, clock = _guard(world, lists)
    assert not _refused(guard, "proj-notes") and lists.reads == 1
    assert not _refused(guard, "proj-notes") and lists.reads == 1
    assert _refused(guard, "loose-doc") and lists.reads == 2
    clock.advance(3)
    # Read for this very check: no reason to read it a second time.
    assert _refused(guard, "loose-doc") and lists.reads == 3


def test_many_refusals_in_one_request_read_the_list_again_once(world) -> None:
    lists = Lists("proj")
    guard, _ = _guard(world, lists)
    assert not _refused(guard, "proj-notes")

    async def one_request(_scope, _receive, _send) -> None:
        for file_id in ("loose-doc", "loose-two", "priv-secret") * 5:
            assert _refused(guard, file_id)

    for count in (2, 3):
        anyio.run(RequestMemoMiddleware(one_request), {"type": "http"}, None, None)
        assert lists.reads == count


def test_a_folder_that_became_visible_with_the_yes_counts_at_once(world) -> None:
    """The folder between the file and the allowed one was looked up before, and not seen."""
    lists = Lists()
    guard, _ = _guard(world, lists)
    hidden = world.files.pop("proj-sub")
    assert _refused(guard, "proj-deep-doc")
    world.files["proj-sub"] = hidden
    lists.allowed.add("proj")
    assert not _refused(guard, "proj-deep-doc")


def test_looking_again_never_makes_a_removal_slower(world) -> None:
    lists = Lists("proj", "loose-doc")
    guard, clock = _guard(world, lists)
    assert not _refused(guard, "loose-doc")
    clock.advance(1.9)
    lists.allowed.discard("loose-doc")
    lists.kept.add("proj-notes")
    # Another item is refused, which reads the list again: the removals hold from then on.
    assert _refused(guard, "priv-secret")
    assert _refused(guard, "loose-doc") and _refused(guard, "proj-notes")


def test_a_kept_out_item_let_in_again_is_read_at_once(world) -> None:
    lists = Lists("proj")
    lists.kept.add("proj-notes")
    guard, _ = _guard(world, lists)
    assert _refused(guard, "proj-notes")
    lists.kept.clear()
    assert not _refused(guard, "proj-notes")


def test_a_filter_does_not_read_the_list_again(world) -> None:
    lists = Lists("proj")
    guard, _ = _guard(world, lists)
    assert guard.is_in_scope("proj-notes")
    assert not guard.is_in_scope("loose-doc") and lists.reads == 1
    lists.allowed.add("loose-doc")
    assert guard.is_in_scope("loose-doc", fresh=True)
