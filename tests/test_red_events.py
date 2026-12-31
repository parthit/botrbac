"""Red team (events): where a webhook can be led, who may tick, and a role that changes after
subscribing. Each test states what should hold."""

import asyncio
import json
from dataclasses import replace

import pytest
from mcp import MCPError
from starlette.testclient import TestClient

from botrbac_cli import events, policy, session, state
from botrbac_server.events.webhooks import SUBS_KEY
from botrbac_server.server import build_app
from botrbac_server.store import MemoryStore
from botrbac_server.wake import _public
from tests.conftest import OWNER_EMAIL, build_tree, make_settings
from tests.event_receiver import HOST, URL
from tests.test_events_webhooks import GRANT, MAIL, OTHER, World
from tests.test_gateway_events import allow, botrbac_home, news, rig  # noqa: F401


@pytest.fixture
def w() -> World:
    return World()


@pytest.mark.parametrize(
    "address",
    [
        "::ffff:127.0.0.1", "::ffff:7f00:1", "0:0:0:0:0:ffff:a9fe:a9fe", "::ffff:0:10.0.0.1",
        "::127.0.0.1", "::10.0.0.1", "::a9fe:a9fe", "64:ff9b::7f00:1", "64:ff9b:1::a00:1",
        "2002:7f00:1::", "2002:a9fe:a9fe::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
        "fe80::1%eth0", "fec0::1", "fd00:ec2::254", "ff02::1", "::", "100::1", "2001:db8::1",
        "3fff::1", "5f00::1", "2001:10::1", "0.1.2.3", "127.1.2.3", "169.254.170.2",
        "192.0.0.1", "192.0.0.192", "192.88.99.1", "198.18.0.1", "203.0.113.9", "224.0.0.1",
        "240.0.0.1", "255.255.255.255", "100.100.100.200", "127.1", "0x7f000001", "2130706433",
        "0177.0.0.1", "", "localhost",
    ],
)  # fmt: skip
def test_no_inside_address_counts_as_public(w: World, address: str) -> None:
    assert not _public(address)
    w.receiver.address = address
    assert w.refused().why == "address" and w.receiver.sent == []


@pytest.mark.parametrize(
    "url",
    [
        "https://127.1/x", "https://2130706433/x", "https://0x7f000001/x", "https://0177.0.0.1/x",
        "https://[::ffff:127.0.0.1]/x", "https://[fe80::1%25eth0]/x", "https://127.0.0.1./x",
        "https://hooks.example.com:0/x", "https://hooks.example.com:80/x",
        "https://hooks.example.com:443@evil.example/x",
        "https://evil.example\\@hooks.example.com/x",
        "https://hooks.example.com%2f@evil.example/x", "https://hooks.example.com\t.evil.example/x",
        "https://@hooks.example.com/x", "https://hooks.example.com/x\nHost: a",
        "//hooks.example.com/x",
        "https://\u24d7ooks.example.com/x", "https://hooks.example.com\u3002evil.example/x",
    ],
)  # fmt: skip
def test_no_odd_spelling_gets_past(w: World, url: str) -> None:
    """Refused, or read as the very host it names; never sent anywhere else."""
    try:
        w.subscribe(url=url)
    except Exception as refused:  # noqa: BLE001
        assert type(refused).__name__ == "SubscribeError", refused
    assert {sent["hostname"] for sent in w.receiver.sent} <= {HOST}


def test_a_changed_address_or_app_in_the_store_is_not_used(w: World) -> None:
    ident = w.subscribe()["id"]
    key = f"sdm:{SUBS_KEY}"
    raw = w.store.hget(key, ident)
    before = len(w.receiver.sent)
    for old, new in ((GRANT, OTHER), (URL, "https://evil.example/x"), (MAIL, "plan.turn")):
        w.store.hset(key, ident, raw.replace(old, new))
        w.mail(f"to-{new}", to=OTHER)
        w.mail(f"mine-{new}")
    # Its own good record under another id, and the host list of another assistant.
    w.store.hset(key, ident, raw)
    w.store.hset(key, "sub_" + "0" * 32, raw)
    w.store.hset(key, f"hosts|{OTHER}", w.store.hget(key, f"hosts|{GRANT}"))
    w.store.hset(key, f"hosts|{OTHER}", json.dumps({"ok": ["evil.example"]}))
    assert len(w.subs()) == 1 and len(w.receiver.sent) == before
    assert w.refused(url="https://evil.example/x", grant=OTHER).why == "host"
    assert len(w.receiver.sent) == before


def test_an_approved_host_says_nothing_for_another(w: World) -> None:
    w.subscribe()
    for url in (
        "https://evil.hooks.example.com/x",
        "https://hooks.example.com.evil.example/x",
        "https://example.com/x",
    ):
        assert w.refused(url=url).why == "host"
    # What one assistant was allowed is not another's.
    [ask] = w.hooks.host_asks(OWNER_EMAIL)
    assert w.hooks.decide_host(OWNER_EMAIL, GRANT, ask["id"], True)
    assert w.refused(url=f"https://{ask['host']}/x", grant=OTHER).why == "host"
    assert not w.hooks.decide_host("eve@example.com", GRANT, ask["id"], True)
    assert {sent["hostname"] for sent in w.receiver.sent} == {HOST}


@pytest.mark.parametrize("how", ["gone", "level", "switch", "other person", "during"])
def test_nothing_is_delivered_after_access_ended(w: World, how: str) -> None:
    w.subscribe()
    w.receiver.status = 500
    w.mail("waits")  # a try that is left over must not go out later either
    w.receiver.status = 200
    app = w.apps[GRANT]
    if how == "gone":
        w.apps.pop(GRANT)
    elif how == "level":
        w.tools.clear()
    elif how == "switch":
        w.apps[GRANT] = replace(app, tools_off=frozenset({"get_thread", "check_messages"}))
    elif how == "other person":
        w.apps[GRANT] = replace(app, email="eve@example.com")
    else:
        w.clock.now += 61
        w.receiver.before = lambda: w.apps.pop(GRANT, None)
        for n in range(3):
            w.mail(f"m{n}")
        assert len(w.receiver.got) <= 1
        return
    before = len(w.receiver.sent)
    for _ in range(3):
        w.clock.now += 3601
        w.mail(f"later-{w.clock.now}")
        w.events.runner.tick()
    assert len(w.receiver.sent) == before
    assert w.subs() == []


# ---- the tick ------------------------------------------------------------------------------

CRON = "c" * 24


def _app(**settings):
    return build_app(make_settings(**settings), build_tree(), store=MemoryStore())


@pytest.mark.parametrize("path", ["/internal/tick", "/internal/sweep"])
def test_only_the_very_secret_ticks(path: str) -> None:
    app = _app(cron_secret=CRON)
    ran: list[int] = []
    runner = app.state.events.runner

    class Bell:
        events = frozenset()

        def run(self, *_a, **_k) -> bool:
            ran.append(1)
            return False

    runner.register(Bell())
    runner.known = lambda _email: True
    runner.watch(OWNER_EMAIL)
    c = TestClient(app)
    for sent in (
        None, "", "Bearer", "Bearer ", f"bearer {CRON}", f"Bearer  {CRON}", f"Bearer {CRON} ",
        f"Bearer {CRON[:-1]}", f"Bearer {CRON}c", f"Basic {CRON}", CRON, "Bearer \u00e9",
    ):  # fmt: skip
        headers = {} if sent is None else {"Authorization": sent.encode()}
        code = c.get(path, headers=headers).status_code
        # Spaces at the end are taken off by the server before it is a header value.
        assert code == 401 or (sent or "").strip() == f"Bearer {CRON}", sent
    ran.clear()
    assert c.get(path, params={"secret": CRON}).status_code == 401
    cookies = {"Cookie": f"authorization=Bearer {CRON}"}
    assert c.get(path, headers=cookies).status_code == 401
    assert ran == []


@pytest.mark.parametrize("secret", [None, "", " ", " " * 40, "x" * 15, "x" * 15 + " " * 9])
def test_an_empty_or_short_secret_opens_nothing(secret) -> None:
    c = TestClient(_app(cron_secret=secret))
    for path in ("/internal/tick", "/internal/sweep"):
        for sent in ("Bearer ", "Bearer", f"Bearer {secret or ''}", "Bearer None"):
            assert c.get(path, headers={"Authorization": sent}).status_code in (401, 404)


# ---- a role narrowed further after subscribing ---------------------------------------------

LOOK = {"id": "look", "name": "Look", "patterns": ["event/ev/news", "ev/*"]}
LESS = {"id": "less", "name": "Less", "patterns": ["event/ev/alerts", "ev/*"]}


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["outer", "revoked", "file gone", "run role"])
async def test_a_narrowed_run_loses_its_stream_when_a_role_changes(monkeypatch, how: str) -> None:
    allow("event/ev/*", roles=[LOOK])
    narrowed = session.start("look", "true", "claude-code")
    monkeypatch.setenv(policy.SESSION_ENV, narrowed["id"])
    async with rig() as r, r.stream() as heard:
        await heard.next()
        await r.drive("say", lines=[["event", news(1)]])
        assert (await heard.next())[0] == "event"
        path = f"sessions/{narrowed['id']}.json"
        say = r.gateway.events.routes["ev__news"][0].session
        if how == "outer":
            allow("event/ev/alerts", roles=[LOOK])
        elif how == "revoked":
            allow("event/ev/*", roles=[LOOK], revoked=[narrowed["id"]])
        elif how == "run role":
            allow("event/ev/*", roles=[{**LOOK, "patterns": ["event/ev/alerts", "ev/*"]}])
        else:
            files = [p for p in state.home().rglob("*") if narrowed["id"] in p.name]
            assert files, path
            for one in files:
                one.unlink()
        await say.call_tool("say", {"lines": [["event", news(2)]]})
        kind, _params = await heard.next()
        assert kind == "terminated", (how, kind)
        await asyncio.wait_for(heard.task, 10)
        with pytest.raises(MCPError):
            await r.poll()


@pytest.mark.anyio
async def test_a_subagent_has_no_more_events_than_what_started_it(monkeypatch) -> None:
    allow("event/ev/*", roles=[LOOK, LESS])
    outer = session.start("look", "true", "claude-code")
    monkeypatch.setenv(policy.SESSION_ENV, outer["id"])
    inner = session.start("less", "true", "claude-code")  # wider in one event: gets neither
    monkeypatch.setenv(policy.SESSION_ENV, inner["id"])
    async with rig() as r:
        assert await r.names() == []
        for name in ("ev__news", "ev__alerts"):
            with pytest.raises(MCPError) as refused:
                await r.poll(name)
            assert refused.value.error.code == events.FORBIDDEN
    monkeypatch.setenv(policy.SESSION_ENV, "ses_made_up")
    async with rig() as r:
        assert await r.names() == []


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["outer narrowed", "wider", "deleted", "same id, other role"])
async def test_roles_of_a_nested_run_as_they_are_now(monkeypatch, how: str) -> None:
    wide = {"id": "wide", "name": "Wide", "patterns": ["event/ev/*", "ev/*"]}
    allow("event/ev/*", roles=[wide, LOOK])
    outer = session.start("wide", "true", "claude-code")
    monkeypatch.setenv(policy.SESSION_ENV, outer["id"])
    inner = session.start("look", "true", "claude-code")
    monkeypatch.setenv(policy.SESSION_ENV, inner["id"])
    async with rig() as r:
        assert await r.names() == ["ev__news"]
        if how == "outer narrowed":
            allow("event/ev/*", roles=[{**wide, "patterns": ["event/ev/alerts"]}, LOOK])
            assert await r.names() == []
        elif how == "wider":
            allow("event/ev/*", roles=[wide, {**LOOK, "patterns": ["*"]}])
            assert await r.names() == ["ev__news"]
        elif how == "deleted":
            allow("event/ev/*", roles=[wide])
            assert set(await r.names()) <= {"ev__news"}
        else:
            allow("event/ev/*", roles=[wide, {**LESS, "id": "look"}])
            assert await r.names() == []


@pytest.mark.parametrize(
    "text",
    ["{}", "[]", "", "null", '{"id": "ID"}', '{"id": "ID", "chain": []}', '{"chain": [["*"]]}',
     '{"id": "ID", "chain": [[]]}', '{"id": "ID", "chain": [null]}',
     '{"id": "ID", "chain": {"a": 1}}', '{"id": "ID", "chain": 7}'],
)  # fmt: skip
def test_a_damaged_session_file_allows_nothing(monkeypatch, text: str) -> None:
    allow("event/ev/*", roles=[LOOK])
    ident = session.start("look", "true", "claude-code")["id"]
    monkeypatch.setenv(policy.SESSION_ENV, ident)
    assert policy.Enforcer().decide("event/ev/news").allowed
    [path] = [p for p in state.home().rglob("*.json") if ident in p.name]
    path.write_text(text.replace("ID", ident))
    try:
        said = policy.Enforcer().decide("event/ev/news").allowed
    except (TypeError, ValueError, AttributeError):
        said = False  # `botrbac check` refuses when it cannot decide
    assert said is False
