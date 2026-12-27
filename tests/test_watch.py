"""tests/watch.py still notices what it is there for. A watcher that went blind would keep
every test green, so each kind of fault is made here once, on purpose."""

import asyncio
import logging
import sys
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.responses import HTMLResponse
from starlette.routing import Mount, Route

from scoped_drive_mcp import audit, request_memo
from scoped_drive_mcp.auth import Principal, Role
from scoped_drive_mcp.store import MemoryStore
from tests import watch
from tests.dash import client, login


def noticed() -> str:
    """What the watcher wrote down, taken away so that this test itself passes."""
    found, watch.problems[:] = "\n".join(watch.problems), []
    return found


def as_app_code(source: str, name: str = "drops.py") -> dict:
    """Run `source` as if it stood in a module of the app."""
    names: dict = {}
    exec(compile(source, f"/x/scoped_drive_mcp/{name}", "exec"), names)  # noqa: S102 - our own text
    return names


@pytest.fixture
def in_a_request():
    memo = request_memo._Memo()
    token = request_memo._current.set(memo)
    yield
    request_memo._current.reset(token)


BLIND = """
def rename(store):
    before = store.get("item")
    store.set("item", before + "!")
def rename_field(store):
    before = store.hgetall("items")["a"]
    store.hset("items", "a", before + "!")
def rename_locked(store):
    assert store.set_if_absent("item:lock", "1", ex=5)
    rename(store)
    store.delete("item:lock")
def rename_well(store):
    store.swap("item", store.get("item"), "new")
def replace(store):
    store.set("item", "whole")
"""


def test_a_blind_overwrite_is_noticed_and_a_guarded_one_is_not(in_a_request) -> None:
    store, code = MemoryStore(), as_app_code(BLIND)
    store.set("item", "a")
    store.hset("items", "a", "b")
    code["rename"](store)
    assert "drops.py:rename read 'item'" in noticed()
    code["rename_field"](store)
    assert "drops.py:rename_field" in noticed()
    for fine in ("rename_locked", "rename_well", "replace"):
        code[fine](store)
        assert noticed() == "", fine


def test_a_store_call_for_each_item_is_noticed(in_a_request) -> None:
    code = as_app_code(
        "def one_each(store):\n    for n in range(60):\n        store.get(f'k{n}')\n"
        "def together(store):\n    store.read_many([(f'k{n}', None) for n in range(200)])\n"
    )
    code["together"](MemoryStore())
    assert noticed() == ""
    code["one_each"](MemoryStore())
    assert "drops.py:one_each calls the store more than" in noticed()


def test_every_overwrite_on_purpose_still_exists() -> None:
    """An entry whose function is gone would excuse whatever takes its name next."""
    src = watch.app_source()
    for place in [*watch.OVERWRITES_ON_PURPOSE, *watch.ONE_BY_ONE]:
        name, _, function = place.partition(":")
        assert (src / name).is_file(), place
        assert function == "<lambda>" or f"def {function}(" in (src / name).read_text(
            encoding="utf-8"
        )


def test_a_store_call_on_the_event_loop_is_noticed(in_a_request) -> None:
    code = as_app_code("async def look(store):\n    store.get('k')\n")
    asyncio.run(code["look"](MemoryStore()))
    assert "on the event loop" in noticed()


@pytest.mark.parametrize(
    ("html", "said"),
    [
        ('<p id="a"></p><p id="a"></p>', "used 2 times"),
        ('<label for="gone">x</label>', "points at nothing"),
        ('<a href="#gone">x</a>', "points at nothing"),
        ('<a href="/gone?x=1">x</a>', "no page answers"),
        ('<form method="post" action="/gone"><input name="csrf"></form>', "nothing answers"),
        ('<form method="post" action="/save"></form>', "no csrf"),
        ("<p>Expires &lt;time&gt; soon</p>", "markup is shown"),
        ("<p>Tom &amp;amp; Jo</p>", "markup is shown"),
        ("<p>a\u202eb</p>", "turns text around"),
    ],
)
def test_a_broken_page_is_noticed(html: str, said: str) -> None:
    inner = Starlette(
        routes=[
            Route("/page", lambda _: HTMLResponse(html)),
            Route("/save", lambda _: HTMLResponse("ok"), methods=["POST"]),
        ]
    )
    client(Starlette(routes=[Mount("/", inner)])).get("/page")
    assert said in noticed()


def test_a_good_page_is_left_alone(p2_app) -> None:
    c = client(p2_app)
    login(c)
    assert c.get("/overview").status_code == 200
    page = '<p id="a"></p><a href="#a">x</a><a href="/files">y</a><code>&lt;b&gt;</code>'
    assert watch.check_page(p2_app, "/x", page) == []
    form = '<form method="post" action="/grant"><input name="csrf"></form>'
    assert watch.check_page(p2_app, "/x", form) == []


def test_a_tool_the_caller_lacks_is_noticed() -> None:
    viewer = Principal(token_name="t", role=Role.VIEWER)
    assert watch.unknown_tools(viewer, "read_file", "Use upload_file next") == ["upload_file"]
    assert watch.unknown_tools(viewer, "read_file", "Use list_folder, then read_file") == []


def test_an_address_in_the_log_is_noticed() -> None:
    logging.getLogger("scoped_drive_mcp.x").warning("could not mail %s", "eve@example.com")
    assert "an address or a token" in noticed()
    audit.sys.stdout.write('{"who":"eve@example.com"}\n')
    assert "an address or a token" in noticed()
    assert isinstance(audit.sys, SimpleNamespace) and sys is not audit.sys
