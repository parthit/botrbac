"""`event/<server>/<name>`: events and tools never match each other's patterns, on this
computer, on the website and on a computer whose botrbac is older than events."""

import re
from pathlib import Path

import pytest

from botrbac_cli import patterns
from botrbac_cli.patterns import PatternError, allows, event_id, is_event_id, matches, validate
from botrbac_server.terminal import present
from botrbac_server.terminal.ingest import clean_row
from botrbac_server.terminal.roles import BUILTIN, FULL, READ_ONLY, TEMPLATES, TerminalRoles
from tests import dash
from tests.conftest import OWNER_EMAIL
from tests.terminal_helpers import bearer, connect_terminal, terminal_app

NEWS = "event/ev/news"


@pytest.mark.parametrize(
    "pattern", ["*", NEWS, "event/ev/*", "event/ev/ne*", "event/*/news", "event/*/n*", "event/*/*"]
)
def test_what_allows_an_event(pattern) -> None:
    assert validate(pattern) == pattern
    assert matches(pattern, NEWS)


@pytest.mark.parametrize(
    "pattern",
    [
        "*/*", "*/news", "*/ne*", "*/ev*", "*/ev/news", "ev/*", "ev/news", "event/*", "event/ev",
        "event/ev*", "event/news", "event/other/*", "event/ev/new", "event/ev/news/x",
        "event/e*/news", "event//news", "event/", "event", "Event/ev/news", "",
    ],
)  # fmt: skip
def test_what_does_not(pattern) -> None:
    assert not matches(pattern, NEWS)


@pytest.mark.parametrize(
    "tool", ["ev/news", "event/news", "ev/event", "claude-code/Bash", "cmd/ls"]
)
@pytest.mark.parametrize("pattern", [NEWS, "event/*/*", "event/ev/*", "event/*", "event/news"])
def test_an_event_pattern_allows_no_tool(pattern, tool) -> None:
    assert not matches(pattern, tool)


def test_look_only_has_no_events_and_no_limits_has_all() -> None:
    for name in ("read", "list_all", "get", "search"):
        assert not allows(BUILTIN[READ_ONLY].patterns, event_id("ev", name))
        assert allows(BUILTIN[FULL].patterns, event_id("ev", name))


@pytest.mark.parametrize(
    "bad",
    ["event/*", "event/news", "event/", "event/ev/", "event/ev/a b", "event/e*/x", "event/a/b/c"],
)
def test_a_pattern_that_would_do_nothing_is_not_saved(bad) -> None:
    with pytest.raises(PatternError, match="event/server/name"):
        validate(bad)


def test_ids() -> None:
    assert event_id("My Server", "a b/c") == "event/my-server/a_b_c"
    assert is_event_id(NEWS) and not is_event_id("event/news")
    assert "event" in patterns.RESERVED_SERVERS


# ---- a computer with an older botrbac --------------------------------------------------


def _matches_before_events(pattern: str, tool: str) -> bool:
    """`patterns.matches` as it was in every release before events. Do not update it."""
    if pattern == "*":
        return True
    p_server, _, p_tool = pattern.partition("/")
    server, sep, name = tool.partition("/")
    if not sep:
        return False
    if p_server not in ("*", server):
        return False
    if p_tool == "*":
        return True
    if p_tool.endswith("*"):
        return name.startswith(p_tool[:-1])
    return name == p_tool


def test_an_older_botrbac_gets_nothing_from_an_event_pattern() -> None:
    tools = ["event/news", "event/ev", "event/ev_news", "ev/news", "news/ev", "cmd/ls"]
    for pattern in (NEWS, "event/ev/*", "event/*/*", "event/*/news", "event/ev/n*"):
        validate(pattern)
        assert not any(_matches_before_events(pattern, tool) for tool in tools)


def test_an_older_role_gives_this_botrbac_no_events() -> None:
    """`event/*` was a tool pattern for a server called "event"."""
    for pattern in ("event/*", "event/read*", "*/read*", "*/*", "ev/*"):
        assert _matches_before_events(pattern, "event/read_x") or pattern == "ev/*"
        assert not matches(pattern, "event/ev/read_x")


# ---- the website -------------------------------------------------------------------------


def test_the_role_page_and_activity_know_events(world, memstore, oauth) -> None:
    app = terminal_app(world, memstore, oauth)
    c = dash.client(app)
    dash.login(c)
    issued = connect_terminal(c, role_id="read-only", name="work-laptop")
    row = {"event_id": "a" * 32, "ts": 1.0, "tool": NEWS, "decision": "deny", "agent": "x"}
    seen = [NEWS, "ev/read_all", "event/old"]
    sent = c.post(
        "/api/terminal/audit", json={"rows": [row], "tools": seen}, headers=bearer(issued)
    )
    assert sent.status_code == 200, sent.text
    page = c.get("/terminal/roles/new").text
    assert "Events from ev" in page and f'value="{NEWS}" data-tool' in page
    assert 'value="event/ev/*" data-all' in page and "event/old" not in page
    box = page.split(f'value="{NEWS}"', 1)[1].split(">", 1)[0]
    assert "data-read" not in box  # "Look only" does not tick it
    # The link from a refused event opens the role with the event added.
    adding = c.get("/terminal/roles/new", params={"add": NEWS}).text
    assert f"Adding <code>{NEWS}</code>" in adding


def test_an_event_row_is_kept_and_reads_well() -> None:
    row = {"event_id": "a" * 32, "ts": 1.0, "tool": NEWS, "decision": "allow"}
    kept = clean_row(row, now=2.0)
    assert kept is not None and kept["tool"] == NEWS
    said = present.action(kept)["sentence"]
    assert said == "Got news events from ev"
    assert present.tried(said) == "Tried to get news events from ev"


def test_events_in_a_roles_summary() -> None:
    chosen = [NEWS, "event/ev/alerts", "event/*/*", "event/ev/n*", "ev/x"]
    assert present.role_summary(chosen) == [
        "Events from ev: news, alerts",
        "Every event from any server",
        "Events from ev starting with “n”",
        "ev: x",
    ]


def test_seen_events_are_their_own_group(memstore) -> None:
    roles = TerminalRoles(memstore)
    roles.note_tools(OWNER_EMAIL, [NEWS, "ev/read", "event/gone", "event/a/b/c"])
    assert roles.seen_tools(OWNER_EMAIL) == {"ev": ["read"], "event/ev": ["news"]}


def test_the_page_script_matches_as_the_cli_does() -> None:
    """The script says "allowed by ..." next to a tick box, so it needs the same rule."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = (Path(present.__file__).parents[1] / "templates" / "ui.js").read_text()
    rule = re.search(r"var matches = (function \(pattern, tool\) \{.*?\n    \});", script, re.S)
    assert rule is not None
    wide = ["*", "*/*", "*/ne*", "ev/*", "event/*", "event/ev/*", "event/*/*", "event/*/n*", NEWS]
    tools = [NEWS, "event/other/news", "ev/news", "ev/x", "cmd/ls"]
    code = (
        f"var m = {rule[1]}; var w = {json.dumps(wide)}, t = {json.dumps(tools)};"
        "console.log(JSON.stringify(w.map(p => t.map(x => m(p, x)))))"
    )
    ran = subprocess.run([node, "-e", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert json.loads(ran.stdout) == [[matches(p, t) for t in tools] for p in wide]


def test_the_templates_can_be_saved_and_the_viewer_only_reads(memstore) -> None:
    roles = TerminalRoles(memstore)
    by_name = {name: chosen for name, _what, chosen in TEMPLATES}
    for name, chosen in by_name.items():
        assert roles.save(OWNER_EMAIL, None, name, chosen).patterns == chosen
    viewer, worker = by_name["Croncierge viewer"], by_name["Croncierge worker"]
    for tool in ("delete_board", "claim_task", "post", "mark_read", "send_ping", "create_clock"):
        assert not allows(viewer, f"croncierge/{tool}")
    assert not any(p.startswith("event/") or "*" in p for p in viewer)
    assert allows(worker, "croncierge/claim_task") and allows(worker, "event/croncierge/tasks")
    for tool in ("delete_board", "create_task", "post", "delete_task", "update_board"):
        assert not allows(worker, f"croncierge/{tool}")
    assert not allows(worker, "event/croncierge/pings")
