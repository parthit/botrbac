"""A connection to a service outlives what goes wrong around it, and when it does end, the
person is told to connect again and nobody else hears about it.

- The service renews a sign-in and leaves something out of its answer: nothing is thrown away.
- The service ends the sign-in: every page and tool that needs it says to connect again. That
  is expected, so it is not in the log as a fault of ours.
- The database goes away just after a service did what it was asked: the answer still says
  that it was done. An error there makes an assistant do it twice.
"""

import copy
import dataclasses
import logging
import re
from collections.abc import Iterator
from typing import Any

import pytest
from google.auth.exceptions import RefreshError

from botrbac_server import errors
from botrbac_server.gmail.client import GmailOAuthError
from botrbac_server.notion.client import NotionOAuthError
from botrbac_server.onedrive.client import OneDriveOAuthError
from botrbac_server.twitter.client import TwitterOAuthError
from tests import test_onedrive
from tests.conftest import OWNER_EMAIL, OffLoopStore
from tests.everything import World, build, pages
from tests.test_multi_user import as_actor

ENDED: dict[str, Exception] = {
    "notion": NotionOAuthError("invalid_grant"),
    "onedrive": OneDriveOAuthError("invalid_grant"),
    "twitter": TwitterOAuthError("invalid_grant"),
    "gmail": GmailOAuthError("invalid_grant"),
    "google_calendar": GmailOAuthError("invalid_grant"),
    "outlook": OneDriveOAuthError("invalid_grant"),
}
READS: dict[str, tuple[str, dict[str, Any]]] = {
    "drive": ("list_folder", {"folder_id": "proj"}),
    "notion": ("notion_search", {"query": "a"}),
    "onedrive": ("read_file", {"service": "onedrive", "file_id": test_onedrive.ESSAY}),
    "twitter": ("twitter_read_timeline", {"source": "@bob"}),
    "gmail": ("gmail_search", {"query": "a"}),
    "google_calendar": ("google_calendar_list_events", {}),
    "outlook": ("outlook_search", {"query": "a"}),
}


class BreakableStore(OffLoopStore):
    """A database that can go away."""

    away = False

    @property
    def _lock(self) -> Any:  # every call takes it
        if self.away:
            raise ConnectionError("the database is away")
        return self._real_lock

    @_lock.setter
    def _lock(self, lock: Any) -> None:
        self._real_lock = lock


@pytest.fixture(scope="module")
def whole() -> tuple[World, dict[str, Any]]:
    world = build(BreakableStore())
    return world, copy.deepcopy(world.store._values)


@pytest.fixture
def world(whole: tuple[World, dict[str, Any]]) -> Iterator[World]:
    world, before = whole
    tokens = {name: set(world.fakes[name].tokens) for name in ENDED}
    world.store._values = copy.deepcopy(before)
    yield world
    world.store.away = False
    world.faults.clear()
    for name, good in tokens.items():
        world.fakes[name].tokens = good


def lists(world: World) -> dict[str, Any]:
    """What the person allowed and connected, whole."""
    return {
        key: value
        for key, (_until, value) in world.store._values.items()
        if re.search(r"allow|(?<!epoch)_items|sources|labels", key)
    }


def renewals() -> Iterator[tuple[str, str]]:
    world = build(OffLoopStore())
    for name, oauth in world.signs_in.items():
        for field in dataclasses.fields(oauth.refresh("x")):
            if field.name not in ("access_token", "expires_at"):
                yield name, field.name


@pytest.mark.parametrize("service, field", list(renewals()))
def test_a_renewal_that_leaves_something_out_costs_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, service: str, field: str
) -> None:
    oauth, real = world.signs_in[service], world.signs_in[service].refresh

    def refresh(*args: Any, **kwargs: Any) -> Any:
        whole = real(*args, **kwargs)
        kind = type(getattr(whole, field))
        return dataclasses.replace(whole, **{field: None if field == "refresh_token" else kind()})

    monkeypatch.setattr(oauth, "refresh", refresh)
    before = lists(world)
    world.fakes[service].tokens.clear()  # the token in use has run out
    tool, arguments = READS[service]
    answer = world.call(tool, **arguments)
    assert not answer["isError"], answer["content"][0]["text"][:300]
    assert lists(world) == before
    assert not world.call(tool, **arguments)["isError"], "the next call"


@pytest.mark.parametrize("service", ["drive", *ENDED])
def test_a_sign_in_that_ended_says_to_connect_again(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    service: str,
) -> None:
    unexpected: list[str] = []
    monkeypatch.setattr(errors, "sink", lambda exc, where: unexpected.append(f"{where}: {exc!r}"))
    if service == "drive":
        world.fail("drive", RefreshError("invalid_grant: Token has been expired or revoked."))
    else:

        def refused(*_a: Any, **_k: Any) -> Any:
            raise ENDED[service]

        monkeypatch.setattr(world.signs_in[service], "refresh", refused)
        world.fakes[service].tokens.clear()
    before = lists(world)
    with caplog.at_level(logging.WARNING, logger="botrbac_server"):
        tool, arguments = READS[service]
        said = world.call(tool, **arguments)
        for path in pages(world.app, world.ids):
            assert world.page(path).status_code < 500, path
        for other, (tool, arguments) in READS.items():
            if other != service:
                assert not world.call(tool, **arguments)["isError"], f"{other} fails with it"
    text = said["content"][0]["text"]
    assert said["isError"] and re.search(r"connect", text, re.IGNORECASE), text[:300]
    assert lists(world) == before, "what was allowed went with it"
    assert unexpected == []
    traces = [r.getMessage() for r in caplog.records if r.exc_info and r.levelno >= logging.ERROR]
    assert traces == [], "expected, and in the log as a fault"


# What a service's client calls the things that change something there.
CHANGES = re.compile(
    r"^(create|update|rename|trash|upload|put|copy|insert|post|send|reply|like|follow|repost|add"
    r"|append|delete|draft|write|un[a-z])"
)


@pytest.mark.parametrize("gone", ["the database", "the service"])
def test_what_was_done_is_said_to_be_done(gone: str) -> None:
    world = build(BreakableStore())
    before = copy.deepcopy(world.store._values)
    wrong, tried, done = [], [], []

    def after(call: str) -> None:
        if CHANGES.search(call) and not done:
            done.append(call)
            if gone == "the database":
                world.store.away = True
            else:
                world.faults.update({name: TimeoutError("timed out") for name in READS})

    world.after.append(after)
    for tool in world.tools():
        name = tool["name"]
        world.store._values = copy.deepcopy(before)
        done.clear()
        arguments = world.arguments(tool)
        if name in ("rename_file", "trash_file"):
            arguments["file_id"] = "proj-notes"  # not the file the person allowed by itself
        answer = world.call(name, **arguments)
        world.store.away = False
        world.faults.clear()
        if done:
            tried.append(name)
            if answer.get("isError"):
                wrong.append(f"{name}: {answer['content'][0]['text'][:200]}")
    assert {"rename_file", "trash_file", "update_file_content"} < set(tried)
    assert not wrong, "done, and said to have failed:\n" + "\n".join(wrong)


@pytest.mark.parametrize("service", list(ENDED))
def test_a_service_that_is_not_connected_says_where_to_connect_it(
    world: World, service: str
) -> None:
    with as_actor(OWNER_EMAIL):
        getattr(world.app.state.dashboard.vault, f"clear_{service}")()
    tool, arguments = READS[service]
    said = world.call(tool, **arguments)["content"][0]["text"]
    assert "not connected" in said and "/connect" in said, said[:400]
