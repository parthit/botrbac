"""Every way another service can fail, at every call this app makes to one.

The clients are found, not listed: a class that talks HTTP is tried method by method with
made-up arguments, so a new method is covered the day it is written. What it must do:

- fail only with an error its own module defines. Anything else became a 500;
- when the service is down, slow or busy, or answers something that is no answer, say that,
  and not "sign in again", "not found" or "not allowed". People reconnected, and lost their
  setup, over an outage.
"""

import datetime
import importlib
import inspect
import re
import typing
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from botrbac_server import oauth

SRC = Path(__file__).resolve().parent.parent / "src" / "botrbac_server"
_TALKS = re.compile(r"\bhttpx\.(?:Client|get|post|request|stream|put|delete)\(")
MODULES = {
    str(p.relative_to(SRC)): p.read_text(encoding="utf-8")
    for p in sorted(SRC.rglob("*.py"))
    if _TALKS.search(p.read_text(encoding="utf-8"))
}
# Modules that talk HTTP outside a client class, and the tests that cover how they fail.
ELSEWHERE = {"webpush.py": "test_webpush.py"}


def answer(status: int, body: str, kind: str = "application/json") -> Callable[[Any], Any]:
    return lambda request: httpx.Response(
        status, text=body, headers={"content-type": kind}, request=request
    )


def broken(error: type[Exception]) -> Callable[[Any], Any]:
    def handle(request: httpx.Request) -> httpx.Response:
        raise error("made up")

    return handle


DOWN = {
    "refused": broken(httpx.ConnectError),
    "slow": broken(httpx.ReadTimeout),
    "cut off": broken(httpx.RemoteProtocolError),
    "500": answer(500, '{"error": "internal"}'),
    "502 page": answer(502, "<html>Bad gateway</html>", "text/html"),
    "503 empty": answer(503, ""),
    "429": answer(429, '{"error": {"code": "tooManyRequests"}}'),
}
ODD = {
    "200 page": answer(200, "<html>Sign in to the Wi-Fi</html>", "text/html"),
    "200 empty": answer(200, ""),
    **{f"200 {body}": answer(200, body) for body in (
        "null", "[]", "{}", '"text"', "5", '{"data": 5}', '{"data": null}', '{"error": "x"}',
        '{"error": null}', '{"access_token": 5}', '{"access_token": "a", "expires_in": "soon"}',
        '{"access_token": "a", "scope": 5}', '{"user": []}', '{"id": 5, "value": 5}',
        '{"errors": 5}', '{"errors": [5]}', '{"results": 5}', '{"@odata.nextLink": 5}',
    )},
    **{f"{status} {body}": answer(status, body) for status in (400, 401, 403, 404) for body in (
        "", "[]", '"text"', '{"error": "x"}', '{"error": {"code": 5}}', '{"code": []}',
        '{"errors": {}}', '{"detail": 5, "title": 5, "error": {"errors": 5}}',
        '{"error": {"errors": [5], "message": 5}}',
    )},
}  # fmt: skip
MISLEADS = re.compile("Unauthorized|NotFound|Forbidden|NotConnected")


def clients() -> list[type]:
    found = []
    for name in MODULES:
        module = importlib.import_module(
            "botrbac_server." + name.removesuffix(".py").replace("/", ".")
        )
        for thing in vars(module).values():
            if (
                inspect.isclass(thing)
                and thing.__module__ == module.__name__
                and not getattr(thing, "_is_protocol", False)
                and re.search(_TALKS.pattern + r"|self\._client\.", inspect.getsource(thing))
            ):
                found.append(thing)
    return found


def made_up(kind: Any) -> Any:
    origin = typing.get_origin(kind) or kind
    if kind is Any or origin is typing.Union or "|" in str(kind):
        return "a1" if "str" in str(kind) or kind is Any else None
    values: dict[Any, Any] = {str: "a1", int: 5, float: 5.0, bool: True, bytes: b"x"}
    return {
        **values,
        tuple: ("a",),
        list: ["a1"],
        dict: {},
        set: set(),
        datetime.datetime: datetime.datetime(2027, 1, 1, tzinfo=datetime.UTC),
    }.get(origin)


def calls() -> list[tuple[type, str]]:
    return [
        (cls, name)
        for cls in clients()
        for name, fn in inspect.getmembers(cls, inspect.isfunction)
        if not name.startswith("_") and name != "close" and not name.endswith("_url")
    ]


def build(cls: type) -> Any:
    given = inspect.signature(cls).parameters.values()
    return cls(**{p.name: made_up(p.annotation) for p in given if p.default is p.empty})


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[Any], Any]], None]:
    """Every request this process sends gets this answer."""

    def use(handler: Callable[[Any], Any]) -> None:
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, r: handler(r))

    return use


def attempt(cls: type, name: str) -> Any:
    fn = getattr(build(cls), name)
    given = inspect.signature(fn).parameters.values()
    values = {p.name: made_up(p.annotation) for p in given if p.default is p.empty}
    if "which" in values:
        values["which"] = "following"  # one of two words
    return fn(**values)


def is_own(cls: type, exc: Exception) -> bool:
    return type(exc).__module__ == cls.__module__


@pytest.mark.parametrize("cls, name", calls(), ids=lambda x: getattr(x, "__name__", x))
def test_a_service_that_is_down_is_said_to_be_down(cls, name, answers) -> None:
    for how, handler in DOWN.items():
        answers(handler)
        try:
            got = attempt(cls, name)
        except Exception as exc:
            assert is_own(cls, exc), f"{how}: {type(exc).__name__}: {exc}"
            kind = type(exc).__name__
            assert not MISLEADS.search(kind), f"{how} is reported as {kind}"
            unavailable = [
                n for n in vars(importlib.import_module(cls.__module__)) if "OAuthUnavailable" in n
            ]
            if unavailable and "OAuth" in kind:
                assert kind in unavailable, f"{how} is reported as {kind}: reconnect"
        else:
            assert got in (None, False), f"{how}: the call answered {got!r}"


@pytest.mark.parametrize("cls, name", calls(), ids=lambda x: getattr(x, "__name__", x))
def test_an_answer_of_the_wrong_kind_is_an_error_of_the_clients_own(cls, name, answers) -> None:
    for how, handler in ODD.items():
        answers(handler)
        try:
            attempt(cls, name)
        except Exception as exc:
            assert is_own(cls, exc), f"{how}: {type(exc).__name__}: {exc}"


def test_every_module_that_talks_http_is_tried() -> None:
    tried = {inspect.getfile(cls) for cls, _ in calls()}
    missed = [name for name in MODULES if str(SRC / name) not in tried and name not in ELSEWHERE]
    assert not missed, f"put the calls in a client class, or name their test here: {missed}"
    assert len(calls()) > 40


def test_google_refresh_says_when_google_is_down(answers) -> None:
    for how, handler in {**DOWN, "200 page": ODD["200 page"]}.items():
        answers(handler)
        with pytest.raises(oauth.OAuthError):
            oauth.refresh_access_token("i", "s", "r")
            pytest.fail(how)
