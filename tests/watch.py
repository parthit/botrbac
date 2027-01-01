"""What must hold in every test, checked while the tests run.

A test looks at what it is about. The faults that shipped were mostly beside that: a store
call that lost another request's change, a button that posted to nowhere, an answer naming
a tool its reader does not have. So the store, the test client, the tools and the log are
watched during every test, and a test fails when one of these happens in it:

- `overwrite`: a request reads a record and writes over it, so a change made in between by
  another request (on another server, where no lock in the process reaches) is lost.
- `event loop`: a request calls the store from async code, which holds up all the others.
- `page`: HTML with a link or form that no route answers, a form with no CSRF field, an id
  used twice, a label pointing nowhere, markup shown as text, or a hidden character.
- `tool answer`: an answer to an assistant names a tool this caller cannot call.
- `log`: a line that holds an email address or a sign-in token.

`tests/test_watch.py` proves each of them still notices. What is allowed stands in the
tables here, each with its reason; docs/maintainers/guardrails.md says when to add to them.
"""

import asyncio
import collections
import functools
import inspect
import json
import logging
import re
import sys
from collections.abc import Callable, Iterator
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.routing import Match
from starlette.testclient import TestClient

from botrbac_server import audit, observability, request_memo
from botrbac_server.auth import current_principal
from botrbac_server.policy import ALL_TOOLS, may_call
from botrbac_server.server import ScopedMCP
from botrbac_server.store import MemoryStore

# "file:function" that reads a record and then writes over it, and why nothing is lost.
OVERWRITES_ON_PURPOSE = {
    "access.py:save": "the person's own answer to a request; the last one stands",
    "access.py:create": "which request is waiting for an item; the newest one is",
    "agent_roles.py:save": "one form that sends the whole file list; only its owner has it",
    "agent_roles.py:set_audience": "as save: see its docstring",
    "bridge/collab.py:touch": "when an assistant was last here; the later time stands",
    "bridge/collab.py:set_status": "what an assistant says about itself; it says it again",
    "bridge/collab.py:write_board": "the version it replaces is claimed first",
    "bridge/mail.py:_retire_unloadable": "says read, and never anything else after that",
    "bridge/mail.py:_mark_inbox_read": "says read, and never anything else after that",
    "bridge/mail.py:_save_message": "only `read_at` changes once a message is sent",
    "bridge/webhooks.py:_put_hook": "a new wake-up takes the place of the old one, whole",
    "inbox.py:_save": "which items look new; at worst one looks new again",
    "key_rotation.py:run": "where the daily pass got to; doing a part twice changes nothing",
    "mcp_oauth.py:_listed": "a field that only ever says 1",
    "mcp_oauth.py:_note_use": "when an app was last used; the later time stands",
    "mcp_oauth.py:_save_grant": "the code is claimed first, so one exchange writes; role, "
    "switches and hours have keys of their own",
    "mcp_oauth.py:set_features": "one form that sends every switch",
    "mcp_oauth.py:set_role": "the record is one word, and the last choice stands",
    "store/records.py:_new_epoch": "a random mark; any change of it does its job",
    "store/records.py:_put_refreshed": "checked against the epoch right after",
    "store/records.py:<lambda>": "the same, inside _put_refreshed",
    "terminal/device.py:_issue": "the refresh token it replaces is claimed first",
    "terminal/device.py:touch": "what a terminal says about itself; it says it again",
    "terminal/roles.py:save": "one form that sends the whole role",
    "tool_listing.py:used": "worked out again at the next call",
    "twitter/service.py:set": "a field for each switch, one word in each",
    "wag.py:__call__": "a copy of another site's keys",
}

problems: list[str] = []


def app_source() -> Path:
    return Path(__file__).resolve().parent.parent / "src" / "botrbac_server"


def note(kind: str, what: str) -> None:
    line = f"{kind}: {what}"
    if line not in problems:
        problems.append(line)


# ---- the store ---------------------------------------------------------------------------

LOCK_NAMES = re.compile(r"lock|saving")
SOURCE = "/botrbac_server/"


# How often one function may call the store in one request. Each call is a round trip to a
# database that can be 50 ms away: forty of them are two seconds of waiting.
MANY = 40
# "file:function" that may go over it, and why nobody waits for it.
ONE_BY_ONE = {
    "metrics.py:summary": "a week of counters, 800 a time, and the answer is cached",
    "terminal/roles.py:note_tools": "each tool once ever, MAX_SEEN_TOOLS of them",
}


def _caller() -> str:
    """The app's own function that made a store call: "drops.py:_save". Empty when the test
    itself made it."""
    frame = sys._getframe(2)
    while frame is not None:
        name = frame.f_code.co_filename
        if SOURCE in name:
            place = name.rpartition(SOURCE)[2]
            if place == "store/records.py" and frame.f_code.co_name == "add":
                pass  # writes what it was given: the one who read it is further up
            elif not place.startswith("store/") or place == "store/records.py":
                return f"{place}:{frame.f_code.co_name}"
        frame = frame.f_back  # type: ignore[assignment]
    return ""


class _Seen:
    """What one request read, and the locks it holds."""

    def __init__(self) -> None:
        self.read: dict[Any, str | None] = {}
        self.locks: set[str] = set()
        self.calls: collections.Counter[str] = collections.Counter()
        self.inside = False  # the store calling itself: read_many is one round trip


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _watched_store(name: str, call: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(call)
    def watched(self: MemoryStore, *args: Any, **kwargs: Any) -> Any:
        memo = request_memo._current.get()
        if memo is None or memo.closed:
            return call(self, *args, **kwargs)
        by = _caller()
        if by and _on_loop():
            note("event loop", f"{by} calls store.{name} on the event loop: wrap it in blocking()")
        seen: _Seen = memo.__dict__.setdefault("seen_by_tests", _Seen())
        seen.calls[by] += not seen.inside
        if by and seen.calls[by] == MANY + 1 and not seen.inside and by not in ONE_BY_ONE:
            note(
                "round trips",
                f"{by} calls the store more than {MANY} times in one request, a round trip each: "
                "read or write them together (read_many, push_new)",
            )
        if name in ("set", "hset"):
            slot = args[0] if name == "set" else args[:2]
            before = seen.read.get(slot)
            if (
                by
                and not seen.locks
                and before not in (None, args[-1])
                and by not in OVERWRITES_ON_PURPOSE
            ):
                note(
                    "overwrite",
                    f"{by} read {slot!r} and wrote over it: a change made in between is lost. "
                    "Use store/change.py (change_key, change_field)",
                )
        outer, seen.inside = seen.inside, True
        try:
            answer = call(self, *args, **kwargs)
        finally:
            seen.inside = outer
        if name == "get":
            seen.read[args[0]] = answer
        elif name == "hget":
            seen.read[args[:2]] = answer
        elif name == "hgetall":
            seen.read.update({(args[0], field): value for field, value in answer.items()})
        elif name == "set_if_absent" and answer and LOCK_NAMES.search(args[0]):
            seen.locks.add(args[0])
        elif name in ("set", "swap", "getdel", "delete", "set_if_absent"):
            seen.read.pop(args[0], None)
            seen.locks.discard(args[0])
        elif name in ("hset", "hswap", "hdel"):
            seen.read.pop(args[:2], None)
        return answer

    return watched


# ---- pages -------------------------------------------------------------------------------

_POINTS_AT = ("for", "aria-labelledby", "aria-describedby", "aria-controls", "popovertarget")
_VERBATIM = ("script", "style", "code", "pre", "textarea")
_MARKUP = re.compile(r"&(?:lt|gt|amp|quot|#\d+);|</?(?:time|span|strong|code|svg|div)\b")
_HIDDEN = re.compile("[\u202a-\u202e\u2066-\u2069]")


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: collections.Counter[str] = collections.Counter()
        self.points: list[tuple[str, str]] = []
        self.links: list[str] = []
        self.forms: list[tuple[str, str, set[str]]] = []
        self.words: list[str] = []
        self.verbatim = 0
        self.in_form = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given = {name: value or "" for name, value in attrs}
        if given.get("id"):
            self.ids[given["id"]] += 1
        for name in _POINTS_AT:
            self.points += [(name, target) for target in given.get(name, "").split()]
        if tag == "a" and given.get("href"):
            self.links.append(given["href"])
        if tag == "form":
            self.in_form = True
            self.forms.append((given.get("method", "get").upper(), given.get("action", ""), set()))
        if self.in_form and given.get("name"):
            self.forms[-1][2].add(given["name"])
        self.verbatim += tag in _VERBATIM

    def handle_endtag(self, tag: str) -> None:
        self.in_form = self.in_form and tag != "form"
        self.verbatim -= tag in _VERBATIM

    def handle_data(self, data: str) -> None:
        if not self.verbatim:
            self.words.append(data)


def _answers(app: Any, method: str, path: str) -> bool:
    """Whether some route of the app takes this, also inside a mounted app."""
    while not hasattr(app, "routes"):
        app = getattr(app, "app", None)
        if app is None:
            return True  # not an app whose routes can be read
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
    for route in app.routes:
        match, _ = route.matches(dict(scope))
        if match is Match.FULL:
            inner = getattr(route, "app", None)
            if hasattr(inner, "routes") and not hasattr(route, "methods"):
                return _answers(inner, method, path)
            return True
    return False


def check_page(app: Any, path: str, html: str) -> list[str]:
    """What is wrong with this page, in words."""
    page = _Page()
    page.feed(html)
    wrong = [f"id {name!r} is used {n} times" for name, n in page.ids.items() if n > 1]
    wrong += [
        f"{name}={target!r} points at nothing"
        for name, target in page.points
        if target not in page.ids
    ]
    for href in page.links:
        target, _, anchor = href.partition("#")
        if not target and anchor and anchor not in page.ids:
            wrong.append(f"the link #{anchor} points at nothing")
        elif target.startswith("//") or not target.startswith("/"):
            continue
        elif not _answers(app, "GET", target.partition("?")[0]):
            wrong.append(f"no page answers the link {target}")
    for method, action, names in page.forms:
        where = action.partition("?")[0]
        if method == "POST" and "csrf" not in names:
            wrong.append(f"the form to {where or path} has no csrf field")
        if where.startswith("/") and not _answers(app, method, where):
            wrong.append(f"nothing answers the form {method} {where}")
    for words in page.words:
        if found := _MARKUP.search(words):
            wrong.append(f"markup is shown as text: {found[0]} in {words.strip()[:80]!r}")
    if _HIDDEN.search(html):
        wrong.append("a character that turns text around is on the page")
    return [f"{path}: {line}" for line in dict.fromkeys(wrong)]


_send = TestClient.request
_checked: set[int] = set()


def _request(self: TestClient, method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
    answer = _send(self, method, url, *args, **kwargs)
    if "text/html" in answer.headers.get("content-type", ""):
        # Many tests open the same page; the same bytes are checked once.
        mark = hash((answer.text, id(type(self.app))))
        if mark not in _checked:
            _checked.add(mark)
            path = re.sub(r"^https?://[^/]+", "", str(url)).partition("?")[0]
            for line in check_page(self.app, path, answer.text):
                note("page", line)
    return answer


# ---- tool answers ------------------------------------------------------------------------

_TOOL_NAMES = re.compile(
    r"(?<![\w/])(" + "|".join(sorted((t for t in ALL_TOOLS if "_" in t), key=len, reverse=True))
    + r")(?![\w/])"
)  # fmt: skip


def unknown_tools(principal: Any, called: str, answer: str) -> list[str]:
    """Tools the answer names that this caller cannot call."""
    named = dict.fromkeys(_TOOL_NAMES.findall(answer))
    return [name for name in named if name != called and not may_call(principal, name)]


_call_tool = ScopedMCP.call_tool


async def _watched_call(
    self: ScopedMCP, name: str, arguments: dict[str, Any], context: Any = None
) -> Any:
    principal = current_principal.get()

    def look(said: str) -> None:
        given = json.dumps(arguments, default=str)
        if "Permission denied" in said or "permission_denied" in said:
            return  # it says which tool is refused, and that is its point
        for tool in unknown_tools(principal, name, said):
            if tool not in given:
                at = said.find(tool)
                near = said[max(0, at - 90) : at + 60]
                note("tool answer", f"{name} names {tool}, which this caller lacks: …{near}…")

    try:
        result = await _call_tool(self, name, arguments, context)
    except Exception as exc:
        look(str(exc))
        raise
    look(str(result))
    return result


# ---- the log -----------------------------------------------------------------------------

_PRIVATE = re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}|\bbrt_[a-z]+_\w{8}|\bBearer [\w-]{8}|\bya29\.")


class _LogWatch(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("botrbac_server") and _PRIVATE.search(record.getMessage()):
            note("log", f"{record.name} wrote an address or a token: {record.msg!r}")


class _Stdout:
    """Where the app writes its log lines. Everything goes on to the real one."""

    def write(self, text: str) -> int:
        if found := _PRIVATE.search(text):
            near = text[max(0, found.start() - 60) : found.end()]
            note("log", f"a log line holds an address or a token: …{near}…")
        return sys.stdout.write(text)

    def flush(self) -> None:
        sys.stdout.flush()


def install() -> None:
    """Once per test process, from conftest."""
    for name, call in inspect.getmembers(MemoryStore, inspect.isfunction):
        if not name.startswith("_"):
            setattr(MemoryStore, name, _watched_store(name, call))
    TestClient.request = _request  # type: ignore[method-assign]
    ScopedMCP.call_tool = _watched_call  # type: ignore[method-assign]
    for module in (audit, observability):
        module.sys = SimpleNamespace(stdout=_Stdout())
    logging.getLogger("botrbac_server").addHandler(_LogWatch())


@pytest.fixture(autouse=True)
def nothing_beside_the_test_went_wrong() -> Iterator[None]:
    problems.clear()
    yield
    found, problems[:] = list(problems), []
    assert not found, "tests/watch.py noticed:\n" + "\n".join(found)
