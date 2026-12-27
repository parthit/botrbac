"""Anything can be sent to any form, page or tool: letters no one expected, nothing at all,
far too much, the wrong kind. The answer may be a refusal. It may not be a crash.

Forms, addresses and tools are found in the app, so one added later is tried too.
"""

import copy
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import pytest

from scoped_drive_mcp import errors
from tests.conftest import OffLoopStore
from tests.everything import World, build, pages, takes_forms
from tests.test_says_what_is_there import Page

ODD = {
    "nothing": "",
    "not ASCII": "é漢🙂",
    "a lone surrogate and NUL": "\ud800\x00".encode("utf-8", "surrogatepass").decode("latin-1"),
    "too long": "a" * 20_000,
    "separators": "a:b|c#d/../e%2F*?&=\r\nx",
    "a huge number": "9" * 400,
    "a negative number": "-1",
    "not a number": "NaN",
}
WRONG: dict[str, Any] = {
    **ODD,
    "null": None,
    "a list": [None],
    "an object": {"a": 1},
    "true": True,
    "a whole number": 10**30,
    "a fraction": 0.5,
}
# These sign the person out, or end the account the rest of the test needs.
LAST = re.compile(r"logout|sign-?out|delete|reset|/login|/auth/")


@pytest.fixture(scope="module")
def whole() -> tuple[World, dict[str, Any]]:
    world = build(OffLoopStore())
    return world, copy.deepcopy(world.store._values)


@pytest.fixture
def world(whole: tuple[World, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    found = whole[0]
    found.store._values = copy.deepcopy(whole[1])
    seen: list[str] = []
    monkeypatch.setattr(errors, "sink", lambda exc, where: seen.append(f"{where}: {exc!r}"))
    yield found
    found.store._values = copy.deepcopy(whole[1])
    assert seen == []


@pytest.mark.parametrize("what", ODD)
def test_no_address_crashes(world: World, what: str) -> None:
    """Every page, with an odd id in its path and odd values in its query."""
    wrong = []
    odd = {name: quote(ODD[what][:500], safe="") or "-" for name in world.ids}
    names = ("tab", "folder", "q", "open", "show", "page", "file_id", "code", "state", "error")
    for path in dict.fromkeys(pages(world.app, odd) + pages(world.app, world.ids)):
        if not LAST.search(path):
            r = world.page(path, params={name: ODD[what][:2000] for name in names})
            if r.status_code >= 500:
                wrong.append(f"{path[:80]} answers {r.status_code}")
    assert not wrong, "\n".join(wrong)


Form = tuple[str, dict[str, str], dict[str, set[str]]]


def every_form(world: World) -> dict[tuple[str, ...], Form]:
    """Each form on the pages once: where it goes, what it sends as it stands, and what its
    lists and round buttons offer."""
    forms: dict[tuple[str, ...], Form] = {}
    for path in [*pages(world.app, world.ids), f"/device?code={device_code(world)}"]:
        r = world.page(path)
        if "text/html" in r.headers.get("content-type", ""):
            page = Page(r.text)
            for action, fields in page.fields:
                offers = {n: page.choices[a, n] for a, n in page.choices if a == action}
                action = re.sub(r"\?.*", "", action) or path.partition("?")[0]
                if action.startswith("/") and not LAST.search(action):
                    forms.setdefault((action, *sorted(fields)), (action, fields, offers))
    assert len(forms) > 30
    return forms


def device_code(world: World) -> str:
    asked = {"hostname": "desk", "os": "Linux"}
    started = world.owner.post("/api/terminal/device", json=asked).json()
    return str(started["user_code"])


@pytest.mark.parametrize("what", ODD)
def test_no_form_crashes(whole: tuple[World, dict[str, Any]], world: World, what: str) -> None:
    """Every form on every page: each field odd while the others are as the page sent them,
    then every route that takes a form with odd values for the fields the forms use."""
    wrong = []
    forms = every_form(world)
    sends = [
        (action, {**fields, name: ODD[what]})
        for action, fields, _ in forms.values()
        for name in fields
    ]
    names = {name for _, fields, _ in forms.values() for name in fields} - {"csrf"}
    csrf = next(f["csrf"] for _, f, _ in forms.values() if "csrf" in f)
    for route in takes_forms(world.app, world.ids):
        if not LAST.search(route):
            sends.append((route, {**dict.fromkeys(names, ODD[what]), "csrf": csrf}))
            sends.append((route, {"csrf": csrf}))
    for action, fields in sends:
        r = world.page(action, method="POST", data=fields)
        if r.status_code >= 500:
            odd = [n for n, v in fields.items() if v == ODD[what]]
            wrong.append(f"POST {action} answers {r.status_code} with {odd[:4]} {what}")
    assert not wrong, "\n".join(dict.fromkeys(wrong))


# Counts of what was asked, who is signed in and the log: these change with every request.
ALWAYS = re.compile(r"^sdm:(rl:|sess|audit|oauth:seen|metrics|m:|log|activity_seen)|:audit|:seen")


def kept(world: World) -> dict[str, Any]:
    return {k: v for k, (_until, v) in world.store._values.items() if not ALWAYS.search(k)}


def test_a_choice_the_form_did_not_offer_changes_nothing(world: World) -> None:
    """`role=owner` in place of the roles listed: taken for the usual one, it would connect
    something with rights nobody picked."""
    wrong, tried = [], 0
    for action, fields, offers in every_form(world).values():
        for name in offers:
            before, was = kept(world), copy.deepcopy(world.store._values)
            r = world.page(action, method="POST", data={**fields, name: "not-offered"})
            tried += 1
            after = kept(world)
            changed = [k for k in before | after if before.get(k) != after.get(k)]
            if changed:
                wrong.append(f"POST {action} {name}=not-offered ({r.status_code}): {changed[:3]}")
            world.store._values = was
    assert tried > 5, tried
    assert not wrong, "\n".join(wrong)


def test_no_form_works_without_its_own_token(world: World) -> None:
    """Another site can send any form here with the person's cookies, but not the token."""
    wrong = []
    for action, fields, _ in every_form(world).values():
        for token in ({}, {"csrf": "x"}, {"csrf": "é"}):
            before, was = kept(world), copy.deepcopy(world.store._values)
            sent = {k: v for k, v in fields.items() if k != "csrf"} | token
            r = world.page(action, method="POST", data=sent)
            after = kept(world)
            changed = [k for k in before | after if before.get(k) != after.get(k)]
            if changed or r.status_code < 400:
                wrong.append(f"POST {action} with {token} answers {r.status_code}: {changed[:3]}")
            world.store._values = was
    assert not wrong, "\n".join(wrong)


@pytest.mark.parametrize("what", WRONG)
def test_no_tool_crashes(world: World, what: str) -> None:
    wrong = []
    for tool in world.tools():
        good = world.arguments(tool)
        for name in tool["inputSchema"]["properties"]:
            answer = world.call(tool["name"], **{**good, name: WRONG[what]})
            text = str(answer.get("content"))
            if "internal_error" in text or "Traceback" in text:
                wrong.append(f"{tool['name']}({name}={what}): {text[:160]}")
    assert not wrong, "\n".join(wrong)
