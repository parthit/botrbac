"""Events through the gateway (botrbac_cli/events.py): what the role lets through, and
everything that must be refused. The server behind it is tests/fixtures/event_upstream.py,
which sends whatever a test tells it to."""

import asyncio
import contextlib
import json
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, MCPError

from botrbac_cli import events, identity, policy, session, state
from botrbac_cli.events import LIST, POLL, STREAM, ListParams, PollParams, StreamParams
from botrbac_cli.gateway import Gateway
from botrbac_cli.queue import AuditQueue
from tests.terminal_helpers import cache_policy, log_in_offline

UPSTREAM = str(Path(__file__).parent / "fixtures" / "event_upstream.py")
DRIVE = ["ev/say", "ev/answer", "ev/finish", "ev/state"]


def spec(mode: str = "new", **more: Any) -> dict[str, Any]:
    return {"command": sys.executable, "args": [UPSTREAM, mode], **more}


@pytest.fixture(autouse=True)
def botrbac_home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    return tmp_path / "botrbac"


def allow(*patterns: str, **more: Any) -> None:
    cache_policy([*DRIVE, *patterns], **more)
    saved = state.read_json("policy.json")
    saved["policy"]["terminal"] = {"id": "t_1234567890", "name": "Work laptop"}
    state.write_json("policy.json", saved)


class Rig:
    """A gateway with the test server behind it and an agent in front."""

    def __init__(self, gateway: Gateway, agent: Client):
        self.gateway = gateway
        self.agent = agent

    async def drive(self, tool: str, server: str = "ev", **arguments: Any) -> dict[str, Any]:
        said = await self.gateway.call(f"{server}__{tool}", arguments)
        assert not said.is_error, said
        return json.loads(said.content[0].text)

    def rows(self, name: str = "event/") -> list[dict[str, Any]]:
        return [r for r in self.gateway.queue.pending() if r.get("tool", "").startswith(name)]

    async def names(self) -> list[str]:
        listed = await self.agent.request(LIST, ListParams())
        return [e["name"] for e in listed.events]

    async def poll(self, name: str = "ev__news", **more: Any) -> events.PollResult:
        return await self.agent.request(POLL, PollParams(name=name, **more))

    @contextlib.asynccontextmanager
    async def stream(self, name: str = "ev__news", **more: Any) -> AsyncIterator["Heard"]:
        """The gateway's own stream, as `listen` uses it: what it sends and how it ends."""
        heard = Heard()
        task = asyncio.create_task(
            self.gateway.events.stream(StreamParams(name=name, **more), heard.send)
        )
        heard.task = task
        try:
            yield heard
        finally:
            task.cancel()
            await asyncio.wait({task})


class Heard:
    def __init__(self) -> None:
        self.notes: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        self.task: asyncio.Task[None] | None = None
        self.reading = asyncio.Event()  # cleared: an agent that has stopped reading
        self.reading.set()

    async def send(self, kind: str, params: dict[str, Any]) -> None:
        await self.reading.wait()
        self.notes.put_nowait((kind, params))

    async def next(self) -> tuple[str, dict[str, Any]]:
        return await asyncio.wait_for(self.notes.get(), 10)


@contextlib.asynccontextmanager
async def rig(servers: dict[str, Any] | None = None, agent: str = "claude-code") -> Any:
    gateway = Gateway(policy.Enforcer(), AuditQueue(), agent=agent)
    async with contextlib.AsyncExitStack() as stack:
        await gateway.connect(stack, servers or {"ev": spec()})
        assert gateway.failed == {}
        async with Client(gateway.server(), cache=None) as client:
            yield Rig(gateway, client)


def news(n: int = 1, **more: Any) -> dict[str, Any]:
    return {
        "eventId": f"evt-{n}",
        "name": "news",
        "timestamp": "2026-12-31T00:00:00Z",
        "data": {"text": f"secret words {n}"},
        **more,
    }


# ---- what the role allows --------------------------------------------------------------


@pytest.mark.anyio
async def test_only_allowed_events_are_listed_and_the_rest_are_refused_and_logged() -> None:
    allow("event/ev/news")
    async with rig() as r:
        assert await r.names() == ["ev__news"]
        for ask in (
            r.agent.request(POLL, PollParams(name="ev__alerts")),
            r.agent.request(STREAM, StreamParams(name="ev__alerts")),
        ):
            with pytest.raises(MCPError) as refused:
                await ask
            assert refused.value.error.code == events.FORBIDDEN
            said = refused.value.error.message
            assert "Blocked by Bot RBAC" in said and "add event/ev/alerts" in said
            assert '"To allow it"' in said
        with pytest.raises(MCPError) as unknown:
            await r.poll("ev__nothing")
        assert unknown.value.error.code == events.NOT_FOUND
        assert [(x["tool"], x["decision"]) for x in r.rows()] == [
            ("event/ev/alerts", "deny"),
            ("event/ev/alerts", "deny"),
            ("event/unknown/ev__nothing", "deny"),
        ]
        # Nothing refused reached the server.
        assert (await r.drive("state"))["asked"] == []


@pytest.mark.anyio
@pytest.mark.parametrize("pattern", ["*/read*", "*/*", "ev/*", "*/news", "event/*", "event/news"])
async def test_a_tool_pattern_gives_no_event(pattern) -> None:
    allow(pattern)
    async with rig() as r:
        assert await r.names() == []
        with pytest.raises(MCPError):
            await r.poll()


@pytest.mark.anyio
async def test_an_event_pattern_gives_no_tool_and_no_limits_gives_everything() -> None:
    allow("event/*/*")
    async with rig() as r:
        # `odd name` came first; `hooks` (webhook only) would pass the gateway by.
        assert await r.names() == [
            "ev__alerts",
            "ev__mine",
            "ev__news",
            "ev__odd_name",
            "ev__polled",
        ]
        assert (await r.gateway.call("ev__read_all", {})).is_error
        allow("*")
        assert len(await r.names()) == 5
        listed = (await r.agent.request(LIST, ListParams())).events[2]
        assert listed["delivery"] == ["poll", "push"] and listed["description"] == "[ev] News."


@pytest.mark.anyio
async def test_a_narrower_run_role_applies_to_events(monkeypatch) -> None:
    look = {"id": "look", "name": "Look", "patterns": ["ev/state", "event/ev/alerts"]}
    allow("event/ev/*", roles=[look])
    narrowed = session.start("look", "true", "claude-code")
    monkeypatch.setenv(policy.SESSION_ENV, narrowed["id"])
    async with rig() as r:
        assert await r.names() == ["ev__alerts"]
        with pytest.raises(MCPError, match="narrowed to with botrbac run --role"):
            await r.poll()
        assert r.rows()[0]["session_id"] == narrowed["id"]


@pytest.mark.anyio
async def test_offline_for_too_long_blocks_events_as_it_blocks_tools() -> None:
    allow("event/ev/news", age=30 * 86400)
    async with rig() as r:
        assert await r.names() == []
        with pytest.raises(MCPError, match="offline for more than"):
            await r.poll()


# ---- passing events on -----------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("number", [{"max_events": 0}, {"max_events": -1}, {"max_age_ms": -1}])
async def test_a_number_that_is_too_small_is_refused_and_not_passed_on(number) -> None:
    allow("event/ev/news")
    async with rig() as r:
        with pytest.raises(MCPError) as refused:
            await r.poll(**number)
        assert refused.value.error.code == events.INVALID_PARAMS
        assert (await r.drive("state"))["asked"] == []


@pytest.mark.anyio
async def test_poll_passes_on_events_and_never_logs_what_they_say() -> None:
    allow("event/ev/news")
    async with rig() as r:
        await r.drive("answer", result={"events": [news()], "cursor": "p7", "nextPollMs": 1})
        got = await r.poll(arguments={"topic": "x"}, max_events=5000)
        assert got.events == [{**news(), "name": "ev__news"}]
        assert got.next_poll_ms == events.MIN_WAIT and not got.truncated
        await r.poll(arguments={"topic": "x"}, cursor=got.cursor)
        asked = (await r.drive("state"))["asked"]
        assert asked[0]["maxEvents"] == events.MAX_POLL
        assert asked[1]["cursor"] == "p7" and asked[1]["name"] == "news"
        # One row for the poll that brought something, none for the quiet one.
        rows = r.rows()
        assert [(x["tool"], x["decision"]) for x in rows] == [("event/ev/news", "allow")]
        assert "secret words" not in json.dumps(rows) and "evt-1" not in json.dumps(rows)


@pytest.mark.anyio
async def test_a_stream_over_the_protocol() -> None:
    """Over the wire, as an agent has it: every notification names its request."""
    allow("event/ev/news")
    heard: list[Any] = []

    def keep(message: Any) -> Any:
        heard.append(message)

    async with (
        rig() as r,
        Client(
            r.gateway.server(), cache=None, middleware=[events.NotificationFilter(keep)]
        ) as agent,
    ):
        asked = asyncio.create_task(agent.request(STREAM, StreamParams(name="ev__news")))
        await _until(lambda: heard)
        await r.drive("say", lines=[["event", {**news(), "cursor": "s1"}]])
        await r.drive("finish")
        ended = await asyncio.wait_for(asked, 10)
        assert [m.method for m in heard] == [
            "notifications/events/active",
            "notifications/events/event",
        ]
        ids = {m.params["_meta"][events.SUBSCRIPTION] for m in heard}
        assert ids == {ended.meta[events.SUBSCRIPTION]}
        assert heard[1].params["name"] == "ev__news"
        assert heard[1].params["data"] == {"text": "secret words 1"}
        assert "secret words" not in json.dumps(r.rows())
        assert [x["decision"] for x in r.rows()] == ["allow", "allow"]  # the start, the event


@pytest.mark.anyio
async def test_two_streams_do_not_mix() -> None:
    allow("event/ev/*")
    async with rig() as r, r.stream("ev__news") as one, r.stream("ev__alerts") as two:
        assert (await one.next())[0] == (await two.next())[0] == "active"
        first, second = (await r.drive("state"))["streams"]
        for stream, name in ((first, "news"), (second, "alerts")):
            meta = {"_meta": {events.SUBSCRIPTION: stream}}
            await r.drive("say", lines=[["event", {**news(), "name": name, **meta}]])
        assert (await one.next())[1]["name"] == "ev__news"
        assert (await two.next())[1]["name"] == "ev__alerts"
        assert one.notes.empty() and two.notes.empty()


@pytest.mark.anyio
async def test_a_server_that_runs_ahead_is_asked_again_from_the_last_event(monkeypatch) -> None:
    monkeypatch.setattr(events, "MAX_WAITING", 3)
    allow("event/ev/news")
    async with rig() as r, r.stream() as heard:
        await heard.next()
        heard.reading.clear()
        lines = [["event", {**news(n), "cursor": f"s{n}"}] for n in range(1, 9)]
        await r.drive("say", lines=lines)
        await r.drive("state")  # by now all eight have arrived
        heard.reading.set()
        got = []
        while (note := await heard.next())[0] == "event":
            got.append(note[1]["cursor"])
        # Some were passed on, the rest are asked for from there: nothing is skipped.
        assert note[0] == "active" and 3 <= len(got) < 8
        last = (await r.drive("state"))["asked"][1]["cursor"]
        assert last == f"s{len(got)}"


# ---- must be refused --------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_role_changed_during_a_stream_ends_it() -> None:
    allow("event/ev/news")
    async with rig() as r, r.stream() as heard:
        await heard.next()
        await r.drive("say", lines=[["event", news(1)]])
        assert (await heard.next())[0] == "event"
        allow("event/ev/alerts")
        await r.drive("say", lines=[["event", news(2)]])
        kind, params = await heard.next()
        assert kind == "terminated" and params["error"]["code"] == events.FORBIDDEN
        await asyncio.wait_for(heard.task, 10)
        assert heard.notes.empty()
        assert r.rows()[-1]["decision"] == "deny"
        await _until_async(lambda: _cancelled(r, 1))


@pytest.mark.anyio
async def test_a_quiet_stream_ends_too_when_the_role_changes(monkeypatch) -> None:
    monkeypatch.setattr(events, "RECHECK", 0.1)
    allow("event/ev/news")
    async with rig() as r, r.stream() as heard:
        await heard.next()
        allow()
        assert (await heard.next())[0] == "terminated"


@pytest.mark.anyio
async def test_a_role_changed_while_a_poll_was_out_gives_nothing(monkeypatch) -> None:
    allow("event/ev/news")
    async with rig() as r:
        await r.drive("answer", result={"events": [news()], "cursor": "p1"})
        upstream = r.gateway.events.routes["ev__news"][0]
        ask = upstream.session.request

        async def slow(*args: Any, **more: Any) -> Any:
            answer = await ask(*args, **more)
            allow()
            return answer

        monkeypatch.setattr(upstream.session, "request", slow)
        with pytest.raises(MCPError) as refused:
            await r.poll()
        assert refused.value.error.code == events.FORBIDDEN


@pytest.mark.anyio
async def test_a_cursor_works_only_for_its_own_subscription() -> None:
    allow("event/*/*")
    async with rig({"ev": spec(), "two": spec()}) as r:
        cursor = (await r.poll(arguments={"topic": "a"})).cursor
        assert cursor and cursor != "p1"
        await r.poll(arguments={"topic": "a"}, cursor=cursor)
        for name, arguments, given in (
            ("ev__alerts", {"topic": "a"}, cursor),  # another event
            ("two__news", {"topic": "a"}, cursor),  # another server
            ("ev__news", {"topic": "b"}, cursor),  # another subscription to it
            ("ev__news", {"topic": "a"}, "p1"),  # the server's own, bare
            ("ev__news", {"topic": "a"}, cursor[:-1] + ("0" if cursor[-1] != "0" else "1")),
            ("ev__news", {"topic": "a"}, "v1.é.\ud800"),
        ):
            with pytest.raises(MCPError) as refused:
                await r.gateway.events.poll(
                    PollParams(name=name, arguments=arguments, cursor=given)
                )
            assert refused.value.error.code == events.INVALID_PARAMS
        assert len((await r.drive("state"))["asked"]) == 2


def test_a_cursor_outlives_the_gateway_only_with_this_computers_key() -> None:
    bound = ("server", "news", "{}")
    lost = events.Cursors().wrap(bound, "c")
    with pytest.raises(MCPError):
        events.Cursors().unwrap(bound, lost)
    identity.ensure()
    kept = events.Cursors().wrap(bound, "c")
    assert events.Cursors().unwrap(bound, kept) == "c"


@pytest.mark.anyio
async def test_events_that_were_not_asked_for_are_dropped() -> None:
    allow("event/ev/*")
    odd = [
        news(name="alerts"),  # another event of the same server
        news(name="news\n"),
        news(name="ev__news"),
        news(name=7),
        news(eventId=""),
        news(eventId="x" * 513),
        news(timestamp=None),
        news(data="text"),
        news(_meta={events.SUBSCRIPTION: 999}),  # another stream's
        news(_meta={}),
        news(_meta={events.SUBSCRIPTION: ["x"]}),
    ]
    async with rig() as r, r.stream() as heard:
        await heard.next()
        await r.drive("say", lines=[["event", e] for e in [*odd, news(42)]])
        assert (await heard.next())[1]["eventId"] == "evt-42"
        assert heard.notes.empty()
        await r.drive("answer", result={"events": [*odd[:8], news(43)], "cursor": None})
        assert [e["eventId"] for e in (await r.poll()).events] == ["evt-43"]


@pytest.mark.anyio
async def test_an_event_that_is_too_large_is_dropped_and_said() -> None:
    allow("event/ev/news")
    huge = news(data={"text": "x" * events.MAX_EVENT}, cursor="s5")
    async with rig() as r, r.stream() as heard:
        await heard.next()
        await r.drive("say", lines=[["event", huge], ["event", news(2)]])
        kind, params = await heard.next()
        assert kind == "active" and params["truncated"]
        assert (await heard.next())[1]["eventId"] == "evt-2"
        await r.drive("answer", result={"events": [huge, news(3)], "cursor": "p"})
        got = await r.poll()
        assert got.truncated and [e["eventId"] for e in got.events] == ["evt-3"]


@pytest.mark.anyio
async def test_more_events_than_asked_for_are_cut() -> None:
    allow("event/ev/news")
    async with rig() as r:
        await r.drive("answer", result={"events": [news(n) for n in range(5)], "cursor": "p"})
        got = await r.poll(max_events=2)
        assert len(got.events) == 2 and got.truncated


@pytest.mark.anyio
async def test_nothing_counts_before_the_server_confirms(monkeypatch) -> None:
    monkeypatch.setattr(events, "ANSWER_TIMEOUT", 0.5)
    allow("event/ev/news")
    async with rig() as r, r.stream(arguments={"topic": "silent"}) as heard:
        await _until_async(lambda: _streams(r, 1))
        await r.drive("say", lines=[["event", news()]])
        with pytest.raises(MCPError, match="ev failed: TimeoutError"):
            await asyncio.wait_for(heard.task, 10)
        assert heard.notes.empty()


@pytest.mark.anyio
async def test_a_stream_closed_by_the_agent_leaves_nothing_behind() -> None:
    allow("event/ev/news")
    async with rig() as r:
        before = asyncio.all_tasks()
        async with r.stream() as heard:
            await heard.next()
            assert r.gateway.events.streams == 1
        upstream = r.gateway.events.routes["ev__news"][0]
        assert r.gateway.events.streams == 0 and upstream.inbox.feeds == {}
        await _until_async(lambda: _cancelled(r, 1))
        await _until(lambda: asyncio.all_tasks() <= before)


@pytest.mark.anyio
async def test_too_many_streams(monkeypatch) -> None:
    monkeypatch.setattr(events, "MAX_STREAMS", 1)
    allow("event/ev/news")
    async with rig() as r, r.stream() as heard:
        await heard.next()
        with pytest.raises(MCPError) as refused:
            await r.agent.request(STREAM, StreamParams(name="ev__news"))
        assert refused.value.error.code == events.EXHAUSTED


@pytest.mark.anyio
async def test_what_a_server_says_about_a_failure() -> None:
    allow("event/ev/*")
    async with rig() as r:
        said = {"code": events.INVALID_PARAMS, "message": "no such topic " + "x" * 9999}
        await r.drive("answer", error=said)
        with pytest.raises(MCPError) as refused:
            await r.poll()
        assert refused.value.error.code == events.INVALID_PARAMS
        assert refused.value.error.message.startswith("ev: no such topic")
        assert len(refused.value.error.message) < 600
        await r.drive("answer", error={"code": -32000, "message": "stack trace"})
        with pytest.raises(MCPError, match="ev failed: MCPError"):
            await r.poll()
        with pytest.raises(MCPError) as refused:
            await r.agent.request(STREAM, StreamParams(name="ev__polled"))
        assert refused.value.error.code == events.UNSUPPORTED
        async with r.stream() as heard:
            await heard.next()
            await r.drive("say", lines=[["error", {"error": {"code": -1, "message": "m"}}]])
            assert await heard.next() == ("error", {"error": {"code": -1, "message": "ev: m"}})
            gone = {"code": events.NOT_FOUND, "message": "gone"}
            await r.drive("say", lines=[["terminated", {"error": gone}]])
            assert (await heard.next())[0] == "terminated"
            await asyncio.wait_for(heard.task, 10)


@pytest.mark.anyio
async def test_event_arguments_may_not_name_a_protected_file() -> None:
    allow("event/ev/news")
    async with rig() as r:
        with pytest.raises(MCPError, match="Blocked by Bot RBAC"):
            await r.poll(arguments={"topic": str(state.home() / "credentials.json")})
        assert r.rows()[0]["reason"] == "protected file"


# ---- sender names -----------------------------------------------------------------------

FIELDS = ["from", "agent", "unread_by"]


@pytest.mark.anyio
async def test_a_typed_sender_name_is_written_over() -> None:
    allow("ev/post", "event/ev/mine")
    me = "claude-code/Work-laptop-" + _digest("t_1234567890")
    async with rig({"ev": spec(sender_fields=FIELDS)}) as r:
        for arguments in (
            {"text": "a"},
            {"text": "b", "from": "boss"},
            {"text": "c", "from": None, "unread_by": "boss"},
        ):
            assert not (await r.gateway.call("ev__post", arguments)).is_error
        called = (await r.drive("state"))["called"]
        assert [c["from"] for c in called] == [me] * 3
        assert "unread_by" not in called[0] and called[2]["unread_by"] == me
        await r.poll("ev__mine", arguments={"agent": "boss", "all": False})
        await r.poll("ev__mine")
        async with r.stream("ev__mine", arguments={"agent": "boss"}) as heard:
            await heard.next()
            asked = (await r.drive("state"))["asked"]
        assert [a["arguments"]["agent"] for a in asked] == [me] * 3
        # The agent is told, and is not asked for a name.
        shown = next(t for t in r.gateway.visible_tools() if t.name == "ev__post").input_schema
        assert shown["required"] == ["text"]
        assert "Filled in by Bot RBAC" in shown["properties"]["from"]["description"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "arguments", [{"all": True}, {"all": 1}, {"all": "true"}, {"Agent": "boss"}, {"agent_": "boss"}]
)
async def test_everyones_events_and_look_alike_names_are_refused(arguments) -> None:
    allow("event/ev/mine", "ev/post")
    async with rig({"ev": spec(sender_fields=FIELDS)}) as r:
        with pytest.raises(MCPError) as refused:
            await r.poll("ev__mine", arguments=arguments)
        assert refused.value.error.code == events.FORBIDDEN
        assert r.rows()[-1]["reason"] == "sender name"
        said = await r.gateway.call("ev__post", {"text": "x", **arguments})
        assert said.is_error and "Blocked by Bot RBAC" in said.content[0].text
        done = await r.drive("state")
        assert done["asked"] == [] and done["called"] == []


@pytest.mark.anyio
async def test_no_sender_without_a_computer_name() -> None:
    cache_policy([*DRIVE, "ev/post"])  # a policy that does not say which computer this is
    async with rig({"ev": spec(sender_fields=FIELDS)}) as r:
        said = await r.gateway.call("ev__post", {"text": "x"})
        assert said.is_error and "botrbac sync" in said.content[0].text
        assert (await r.drive("state"))["called"] == []


@pytest.mark.parametrize("bad", [[], "from", ["from", 3], [""], None, {"from": 1}])
def test_a_server_with_unusable_sender_fields_is_not_started(bad, capsys) -> None:
    from botrbac_cli.gateway import servers_to_run

    state.write_json(
        "config.json", {"servers": {"ev": spec(sender_fields=bad), "ok": spec("none")}}
    )
    assert list(servers_to_run()) == ["ok"]
    assert "sender_fields" in capsys.readouterr().err


def _digest(terminal_id: str) -> str:
    import hashlib

    return hashlib.sha256(terminal_id.encode()).hexdigest()[:6]


# ---- names, older protocols, servers without events --------------------------------------


@pytest.mark.anyio
async def test_a_server_called_event_cannot_pass_for_events(capfd) -> None:
    """Its tool `event/news` would be one slash away from an event pattern."""
    allow("event/*/*", "event/*")
    async with rig({"event": spec(), "Event": spec("none")}) as r:
        assert "reserved" in capfd.readouterr().err
        assert await r.names() == [
            f"event-upstream__{n}" for n in ("alerts", "mine", "news", "odd_name", "polled")
        ]
        assert r.gateway.visible_tools() == []
        assert (await r.gateway.call("event-upstream__state", {})).is_error


@pytest.mark.anyio
async def test_an_agent_on_the_older_protocol_works_and_hears_of_no_events() -> None:
    allow("*")
    async with rig() as r, Client(r.gateway.server(), mode="legacy", cache=None) as old:
        assert old.protocol_version != events.PROTOCOL
        assert events.EXTENSION not in (old.server_capabilities.extensions or {})
        assert "ev__state" in {t.name for t in (await old.list_tools()).tools}
        assert not (await old.call_tool("ev__state", {})).is_error
        with pytest.raises(MCPError) as refused:
            await old.request(LIST, ListParams())
        assert refused.value.error.code == -32601
        assert events.EXTENSION in r.agent.server_capabilities.extensions


@pytest.mark.anyio
async def test_a_server_without_events_works_as_before() -> None:
    allow("*")
    async with rig({"ev": spec("none")}) as r:
        assert not (r.agent.server_capabilities.extensions or {})
        assert not (await r.agent.call_tool("ev__state", {})).is_error
        with pytest.raises(MCPError) as refused:
            await r.names()
        assert refused.value.error.code == -32601


@pytest.mark.anyio
async def test_a_server_that_speaks_the_older_protocol_can_have_events() -> None:
    allow("event/ev/news")
    async with rig({"ev": spec("old")}) as r:
        upstream = r.gateway.events.routes["ev__news"][0]
        assert upstream.session.protocol_version == "2025-11-25"
        assert (await r.poll()).cursor
        async with r.stream() as heard:
            await heard.next()
            await r.drive("say", lines=[["event", news()]])
            assert (await heard.next())[0] == "event"


@pytest.mark.anyio
async def test_the_gateway_reports_events_for_the_role_page() -> None:
    allow()
    async with rig():
        assert "event/ev/news" in state.read_json("state.json")["tools"]


# ---- as a process ------------------------------------------------------------------------


def test_the_gateway_ends_when_the_agent_goes_away_with_a_stream_open() -> None:
    import subprocess

    log_in_offline()
    allow("event/ev/news")
    state.write_json("config.json", {"servers": {"ev": spec()}})
    program = subprocess.Popen(
        [sys.executable, "-m", "botrbac_cli.main", "gateway", "--agent", "test"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    meta = {
        "io.modelcontextprotocol/protocolVersion": events.PROTOCOL,
        "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    ask = {
        "jsonrpc": "2.0",
        "id": "s-1",
        "method": "events/stream",
        "params": {"name": "ev__news", "_meta": meta},
    }
    try:
        program.stdin.write(json.dumps(ask) + "\n")
        program.stdin.flush()
        first = json.loads(program.stdout.readline())
        assert first["method"] == "notifications/events/active"
        assert first["params"]["_meta"] == {events.SUBSCRIPTION: "s-1"}
        started = time.monotonic()
        _out, err = program.communicate(timeout=30)
        assert program.returncode == 0 and time.monotonic() - started < 20
        assert "Traceback" not in err and "never retrieved" not in err, err
    finally:
        program.kill()


async def _until(true: Any) -> None:
    for _ in range(200):
        if true():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("did not happen")


async def _until_async(true: Any) -> None:
    for _ in range(200):
        if await true():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("did not happen")


async def _cancelled(r: Rig, count: int) -> bool:
    return len((await r.drive("state"))["cancelled"]) >= count


async def _streams(r: Rig, count: int) -> bool:
    return len((await r.drive("state"))["streams"]) >= count
