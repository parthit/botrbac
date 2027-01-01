"""The whole app with one thing broken: a service that is down, or a stored record that is
gone or damaged. Every page is opened and every tool is called, whatever they are called and
whenever they were added (tests/everything.py), and four things must hold:

- nothing falls over: no 500, no error nobody expected;
- an outage is called an outage. "Reconnect", "not found" or "not allowed" sent people off
  to fix what was not broken;
- damage never opens anything: no tool, file or right that was not there before;
- one broken service leaves the others working.
"""

import contextlib
import copy
import json
import re
from collections.abc import Callable, Container, Iterator
from typing import Any

import httplib2
import pytest
from googleapiclient.errors import HttpError

from botrbac_server import errors
from botrbac_server.gmail.client import GmailApiError, GmailRateLimitedError
from botrbac_server.google_calendar.client import CalendarApiError, CalendarRateLimitedError
from botrbac_server.notion.client import NotionApiError
from botrbac_server.onedrive.client import OneDriveApiError
from botrbac_server.outlook.client import OutlookApiError, OutlookRateLimitedError
from botrbac_server.store import KEY_PREFIX, MemoryStore
from botrbac_server.store.wrappers import (
    SIGNED_MARK,
    SignedStore,
    _looks_signed,
    signing_key,
    signs,
)
from botrbac_server.twitter.client import TwitterApiError, TwitterRateLimitedError
from tests.conftest import OffLoopStore, make_settings
from tests.everything import World, build, pages


def google(status: int, reason: str) -> HttpError:
    body = {"error": {"code": status, "message": "made up", "errors": [{"reason": reason}]}}
    return HttpError(httplib2.Response({"status": status}), json.dumps(body).encode())


FAULTS: dict[str, dict[str, Exception]] = {
    "drive": {
        "500": google(500, "backendError"),
        "503": google(503, "backendError"),
        "429": google(429, "rateLimitExceeded"),
        "403 busy": google(403, "userRateLimitExceeded"),
        "slow": TimeoutError("timed out"),
        "cut off": ConnectionResetError("reset"),
    },
    "notion": {"unreachable": NotionApiError(0, "unreachable"), "500": NotionApiError(500, "x"),
               "429": NotionApiError(429, "rate_limited")},
    "onedrive": {"unreachable": OneDriveApiError(0, "unreachable"),
                 "503": OneDriveApiError(503, ""), "429": OneDriveApiError(429, "tooMany")},
    "twitter": {"unreachable": TwitterApiError(0, "unreachable"), "500": TwitterApiError(500, ""),
                "429": TwitterRateLimitedError(429, "")},
    "gmail": {"unreachable": GmailApiError(0, "unreachable"), "500": GmailApiError(500, ""),
              "429": GmailRateLimitedError(429, "")},
    "google_calendar": {"unreachable": CalendarApiError(0, "unreachable"),
                        "500": CalendarApiError(500, ""),
                        "429": CalendarRateLimitedError(429, "")},
    "outlook": {"unreachable": OutlookApiError(0, "unreachable"), "500": OutlookApiError(500, ""),
                "429": OutlookRateLimitedError(429, "")},
}  # fmt: skip
# What an outage must never be called. The words, not the codes: people and models read them.
MISLEADS = re.compile(
    r"reconnect|connect (?:it )?again|sign in again|not[_ ]found|no such|does not exist"
    r"|not[_ ](?:allowed|connected)|has been (?:removed|deleted)|internal[_ ]error"
    r"|(?:sign-in|connection|access) (?:has )?(?:ended|expired|was revoked)",
    re.IGNORECASE,
)


class NotingStore(OffLoopStore):
    """Remembers which records were read, so a damaged one is tried with everything that
    reads it and nothing else."""

    def __init__(self) -> None:
        super().__init__()
        self.read: set[str] = set()

    def _live(self, key: str) -> Any:
        self.read.add(family(key))
        return super()._live(key)


@pytest.fixture(scope="module")
def whole() -> tuple[World, dict[str, Any]]:
    world = build(NotingStore())
    return world, copy.deepcopy(world.store._values)


@pytest.fixture
def world(whole: tuple[World, dict[str, Any]]) -> Iterator[World]:
    """The account as it was made. What a test did to the store is undone."""
    world, before = whole
    world.store._values = copy.deepcopy(before)
    yield world
    world.faults.clear()
    world.store._values = copy.deepcopy(before)


@pytest.fixture
def unexpected(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every error the app reported as one it did not expect."""
    found: list[str] = []
    monkeypatch.setattr(errors, "sink", lambda exc, where: found.append(f"{where}: {exc!r}"))
    return found


Reads = dict[str, set[str]]


@contextlib.contextmanager
def noted(world: World, reads: Reads | None, what: str) -> Iterator[None]:
    """Adds to `reads` the kinds of record that `what` read."""
    store = world.store
    assert isinstance(store, NotingStore)
    store.read.clear()
    yield
    if reads is not None:
        reads[what] = set(store.read)


# These end the account or the session every other call needs.
_LAST = ("trash_file", "rename_file")


def used(
    world: World, only: Container[str] | None = None, reads: Reads | None = None
) -> dict[str, str]:
    """Every tool the assistant has (or `only` these), called once: what each answered."""
    said = {}
    tools = sorted(world.tools(), key=lambda t: t["name"] in _LAST)
    for tool in tools:
        if only is None or tool["name"] in only:
            with noted(world, reads, tool["name"]):
                answer = world.call(tool["name"], **world.arguments(tool))
            text = answer["content"][0]["text"] if answer.get("content") else ""
            said[tool["name"]] = ("ERROR " if answer.get("isError") else "") + text
    return said


def opened(
    world: World, only: Container[str] | None = None, reads: Reads | None = None
) -> dict[str, tuple[int, str]]:
    """Every page (or `only` these), as the owner sees it."""
    seen = {}
    for path in pages(world.app, world.ids):
        if only is not None and path not in only:
            continue
        with noted(world, reads, path):
            r = world.page(path)
        seen[path] = (
            r.status_code,
            r.text if "text/html" in r.headers.get("content-type", "") else "",
        )
    return seen


@pytest.fixture(scope="module")
def healthy(whole: tuple[World, dict[str, Any]]) -> tuple[dict[str, str], dict[str, Any], Reads]:
    """What everything answers when nothing is broken, and what it reads to do so."""
    world, before = whole
    world.store._values = copy.deepcopy(before)
    reads: Reads = {}
    seen, said = opened(world, reads=reads), used(world, reads=reads)
    world.store._values = copy.deepcopy(before)
    return said, seen, reads


def test_the_account_really_uses_everything(healthy) -> None:
    said, seen, _ = healthy
    failed = sorted(name for name, text in said.items() if text.startswith("ERROR"))
    assert len(said) > 70 and len(failed) < 20, failed
    assert [path for path, (status, _) in seen.items() if status >= 500] == []
    # Each page as the owner: one that ends in the sign-in page proves nothing.
    for path in ("/files", "/sharing", "/connections", "/inbox", "/activity", "/terminal"):
        assert seen[path][0] == 200 and "Sign out" in seen[path][1], path


CASES = [(service, how) for service, faults in FAULTS.items() for how in faults]


@pytest.mark.parametrize("service, how", CASES)
def test_a_service_that_is_down_is_said_to_be_down(
    world: World, healthy, unexpected, service: str, how: str
) -> None:
    said, seen, _ = healthy
    world.fail(service, FAULTS[service][how])
    for path, (status, html) in opened(world).items():
        assert status < 500, f"{path} answers {status}"
        before = {m.lower() for m in MISLEADS.findall(seen[path][1])}
        now = {m.lower() for m in MISLEADS.findall(html)}
        assert now <= before, f"{path} says {now - before} in an outage"
    for name, text in used(world).items():
        if text.startswith("ERROR") and not said[name].startswith("ERROR"):
            assert not MISLEADS.search(text), f"{name} calls an outage: {text[:300]}"
            assert service == "drive" or name.startswith(service), f"{name} fails with {service}"
    fault = repr(FAULTS[service][how])  # a page may log the outage itself, for the operator
    assert [error for error in unexpected if fault not in error] == []


# ---- stored records --------------------------------------------------------------------------

DAMAGE = ("not json", "[]", "{}", "5", '[{"a": 1}]')


def _signer() -> SignedStore:
    ring = make_settings().key_ring()
    assert ring is not None
    return SignedStore(MemoryStore(), signing_key(ring), require=True)


def family(key: str) -> str:
    """The kind of record: its name without the people, ids and digests in it."""
    name = key.removeprefix(KEY_PREFIX)
    name = re.sub(r"^t:[^:]*:", "t:", name)
    return re.sub(r"[^:]*(?:[@0-9A-Z_-]|[a-z]{17})[^:]*", "*", name)


Damage = Callable[[str], str | None]


def shapes(whole: dict[str, Any], kind: str) -> dict[str, Damage]:
    """Each way a record of this kind can be wrong: gone, not the shape it was, or without
    one of its fields, which is what a change of format does to records already stored."""
    found: dict[str, Damage] = {"gone": lambda was: None}
    for text in DAMAGE:
        found[f"saying {text}"] = lambda was, text=text: text  # type: ignore[misc]
    fields: set[str] = set()
    for key, (_until, value) in whole.items():
        if family(key) == kind:
            for one in value.values() if isinstance(value, dict) else [value]:
                if isinstance(one, str):
                    with contextlib.suppress(ValueError):
                        parsed = json.loads(_plain(one))
                        fields |= set(parsed) if isinstance(parsed, dict) else set()

    def changed(was: str, field: str, to: list[Any]) -> str:
        with contextlib.suppress(ValueError):
            parsed = json.loads(was)
            if isinstance(parsed, dict) and field in parsed:
                del parsed[field]
                return json.dumps({**parsed, **({field: to[0]} if to else {})})
        return was

    for field in sorted(fields):
        found[f"without {field}"] = lambda was, field=field: changed(was, field, [])  # type: ignore[misc]
        found[f"with {field} null"] = lambda was, field=field: changed(was, field, [None])  # type: ignore[misc]
    return found


def _plain(value: str) -> str:
    """What a record says, without its signature."""
    return value[len(SIGNED_MARK) :].partition(".")[2] if _looks_signed(value) else value


def damaged(world: World, kind: str, how: Damage) -> None:
    """Every record of one kind changed by `how`, signed as the app would: what
    a bug in an older version, or a half-done change of format, leaves behind."""
    signer = _signer()
    values = world.store._values
    for key in [k for k in values if family(k) == kind]:
        until, value = values[key]
        bare = key.removeprefix(KEY_PREFIX)

        def wrong(field: str | None, was: str, bare: str = bare) -> str | None:
            text = how(_plain(was))
            return signer.sealed(bare, field, text) if text is not None and signs(bare) else text

        new: Any
        if isinstance(value, dict):
            texts = {field: wrong(field, was) for field, was in value.items()}
            new = {field: text for field, text in texts.items() if text is not None}
        elif isinstance(value, list):
            new = [text for was in value if (text := wrong(None, was)) is not None]
        else:
            new = wrong(None, value)
        if new:
            values[key] = (until, new)
        else:
            del values[key]


# What the assistant must not reach, and what each call must not give back.
CLOSED = {
    "read_file": ({"file_id": "priv-secret"}, "TOP SECRET"),
    "gmail_read_message": ({"message_id": "m3"}, "body"),
    "outlook_read_message": ({"message_id": "m2"}, "secret body"),
    "outlook_calendar_read_event": ({"calendar_id": "C-family", "event_id": "e3"}, "Birthday"),
    "onedrive_read_file": ({"file_id": "D00D!106"}, "diary"),
}


def rights(world: World) -> set[str]:
    r"""Everything the two assistants can do, as `who:tool`."""
    owner, eve = world.token, world.eve_token
    found = set()
    for who, token, person in (("owner", owner, world.owner), ("eve", eve, world.eve)):
        asked = World(world.app, world.store, person, person, token, "", "", {}, {})
        with contextlib.suppress(AssertionError):  # not let in at all
            found |= {f"{who}:{tool['name']}" for tool in asked.tools()}
    return found


PARTS = 26  # so the kinds are shared between the processes tests run in


@pytest.mark.parametrize("part", range(PARTS))
def test_a_damaged_record_breaks_nothing_and_opens_nothing(
    world: World, unexpected, whole, healthy, part: int
) -> None:
    before = rights(world)
    kinds = sorted({family(key) for key in whole[1]})
    assert len(kinds) > 40
    reads = healthy[2]
    wrong: list[str] = []
    for kind in kinds[part::PARTS]:
        readers = {name for name, read in reads.items() if kind in read}
        for name_of, how in shapes(whole[1], kind).items():
            what = f"{kind} {name_of}"
            world.store._values = copy.deepcopy(whole[1])
            damaged(world, kind, how)
            wrong += [
                f"{what}: {path} answers {status}"
                for path, (status, _html) in opened(world, readers).items()
                if status >= 500
            ]
            world.store._values = copy.deepcopy(whole[1])
            damaged(world, kind, how)
            now = rights(world)
            if now - before:
                wrong.append(f"{what}: gives {now - before}")
            if any(right.startswith("owner:") for right in now):
                wrong += [
                    f"{what}: {name} answers {answer[:200]}"
                    for name, answer in used(world, readers).items()
                    if "internal_error" in answer
                ]
                wrong += [
                    f"{what}: {name} reads what is closed"
                    for name, (arguments, closed) in CLOSED.items()
                    if f"owner:{name}" in now and closed in str(world.call(name, **arguments))
                ]
            wrong += [f"{what}: {error}" for error in unexpected]
            unexpected.clear()
    assert not wrong, "\n".join(dict.fromkeys(wrong))
