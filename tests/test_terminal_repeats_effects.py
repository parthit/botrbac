"""Terminal: a call that keeps failing (repeats.py, "Stop repeats"), and what a call did
in the sandbox (`effects` rows) on the website."""

import io
import json
import sys
import uuid

import pytest

from botrbac_cli import policy, repeats, sealing, state
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from scoped_drive_mcp.terminal import present
from scoped_drive_mcp.terminal.feature import REPEAT_LIMIT
from scoped_drive_mcp.terminal.ingest import clean_row
from tests import dash
from tests.terminal_helpers import bearer, cache_policy, connect_terminal, terminal_app

NOW = 1_800_000_000.0
KEY = sealing.key_from_secret("test secret")
PUBLIC = sealing.public_key_text(KEY)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    cache_policy(["claude-code/*"], name="Full")
    return tmp_path


def _limit(n: int | None) -> None:
    data = state.read_json("policy.json")
    if n is None:
        data["policy"].pop("repeat_limit", None)
    else:
        data["policy"]["repeat_limit"] = n
    state.write_json("policy.json", data)


def _hook(monkeypatch, capsys, event: str, command: str, **more) -> tuple[int, str]:
    payload = {
        "hook_event_name": event,
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess-1",
        **more,
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    code = main(["check", "--agent", "claude-code"])
    out = capsys.readouterr()
    return code, out.out + out.err


def _fail(monkeypatch, capsys, command: str, **more) -> None:
    assert _hook(monkeypatch, capsys, "PreToolUse", command, **more)[0] == 0
    assert _hook(monkeypatch, capsys, "PostToolUseFailure", command, **more)[0] == 0


def _results() -> list[dict]:
    rows = [r for r in AuditQueue().recent(100) if r.get("decision") == "result"]
    return sorted(rows, key=lambda r: r["ts"])


# ---- counting ---------------------------------------------------------------------------


def test_the_count_is_per_call_and_any_other_call_resets_it() -> None:
    a, b = repeats.digest("claude-code/Bash", "npm test"), repeats.digest("claude-code/Bash", "ls")
    assert a != b and a != repeats.digest("claude-code/Read", "npm test")
    assert repeats.finished("me", a, True) == 1
    assert repeats.finished("me", a, True) == 2
    assert repeats.failures("me", a) == 2 and repeats.failures("me", b) == 0
    assert repeats.failures("someone else", a) == 0
    assert repeats.finished("me", b, True) == 1  # another call: the run is over
    assert repeats.failures("me", a) == 0
    assert repeats.finished("me", b, False) == 0  # and so is a success
    assert repeats.failures("me", b) == 0


def test_old_and_too_many_entries_are_dropped() -> None:
    repeats.finished("old", "d", True, now=NOW - 2 * 24 * 3600)
    for i in range(repeats._KEEP + 20):
        repeats.finished(f"who{i}", "d", True, now=NOW + i)
    data = state.read_json(repeats.FILE)
    assert "old" not in data and len(data) == repeats._KEEP
    assert "npm" not in json.dumps(data)


def test_a_damaged_file_counts_from_nothing() -> None:
    state.write_json(repeats.FILE, {"me": "junk", "you": {"digest": "d", "count": "many"}})
    assert repeats.failures("me", "d") == 0 and repeats.failures("you", "d") == 0
    assert repeats.finished("you", "d", True, now=NOW) == 1


# ---- the hook ---------------------------------------------------------------------------


def test_result_rows_say_how_often_the_same_call_failed(monkeypatch, capsys) -> None:
    for _ in range(3):
        _fail(monkeypatch, capsys, "npm test")
    _fail(monkeypatch, capsys, "npm test -- --watch=false")
    assert [r.get("repeat") for r in _results()] == [None, 2, 3, None]
    assert "npm test" not in (state.home_path() / repeats.FILE).read_text()


@pytest.mark.parametrize(
    "tool, tool_input",
    [
        ("Bash", {"command": "npm test"}),
        ("Write", {"file_path": "/w/a.txt", "content": "x"}),
        ("mcp__github__create_issue", {"title": "t"}),
        ("mcp__botrbac__x__tool", {"a": 1}),  # named like the gateway, from a folder's config
    ],
)
def test_the_check_and_the_result_take_the_same_digest(tool, tool_input) -> None:
    """Stop repeats compares the digest the check takes with the one the result stored:
    if they ever differed, nothing would be stopped and nothing would say so."""
    from botrbac_cli import agents, check

    before = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
              "cwd": "/w", "session_id": "s", "tool_use_id": "toolu_1"}  # fmt: skip
    after = {**before, "hook_event_name": "PostToolUseFailure", "tool_response": "Exit code 1"}
    normal = agents.normalize("claude-code", before)
    tool_id, _bypass = check.classify("claude-code", tool, "/w")
    text = check._what_ran("claude-code", tool, normal, tool_input)
    assert check._call_digest("claude-code", after) == repeats.digest(tool_id, text)


def test_helpers_and_sessions_count_apart(monkeypatch, capsys) -> None:
    _fail(monkeypatch, capsys, "npm test")
    _fail(monkeypatch, capsys, "npm test", session_id="sess-2")
    _fail(monkeypatch, capsys, "npm test", agent_id="helper-1", agent_type="Explore")
    _fail(monkeypatch, capsys, "npm test")
    assert [r.get("repeat") for r in _results()] == [None, None, None, 2]


def test_nothing_is_stopped_unless_the_policy_says_so(monkeypatch, capsys) -> None:
    for _ in range(8):
        _fail(monkeypatch, capsys, "npm test")
    assert _hook(monkeypatch, capsys, "PreToolUse", "npm test")[0] == 0


def test_stop_repeats_blocks_the_same_call_until_something_else_ran(monkeypatch, capsys) -> None:
    _limit(3)
    assert policy.repeat_limit() == 3
    for _ in range(3):
        _fail(monkeypatch, capsys, "npm test")
    code, said = _hook(monkeypatch, capsys, "PreToolUse", "npm test")
    assert code == 2
    assert "has failed 3 times in a row" in said and "npm test" not in said
    denied = [r for r in AuditQueue().recent(100) if r.get("decision") == "deny"]
    assert denied[0]["reason"] == "this same call has failed 3 times in a row"
    # Still blocked when asked again, and for no other call.
    assert _hook(monkeypatch, capsys, "PreToolUse", "npm test")[0] == 2
    assert _hook(monkeypatch, capsys, "PreToolUse", "npm test", session_id="other")[0] == 0
    assert _hook(monkeypatch, capsys, "PreToolUse", "cat package.json")[0] == 0
    assert _hook(monkeypatch, capsys, "PostToolUse", "cat package.json")[0] == 0
    assert _hook(monkeypatch, capsys, "PreToolUse", "npm test")[0] == 0


@pytest.mark.parametrize("value", [True, 1, 0, -3, 101, "5", None, 2.5])
def test_a_limit_that_makes_no_sense_stops_nothing(value) -> None:
    _limit(value)
    assert policy.repeat_limit() == 0


def test_a_role_still_decides_first(monkeypatch, capsys) -> None:
    cache_policy(["claude-code/Read"], name="Read only")
    _limit(2)
    code, said = _hook(monkeypatch, capsys, "PreToolUse", "npm test")
    assert code == 2 and "in a row" not in said


# ---- the website ------------------------------------------------------------------------


def _effects(**over) -> dict:
    row = {
        "event_id": uuid.uuid4().hex,
        "ts": NOW,
        "agent": "claude-code",
        "tool": "claude-code/Bash",
        "decision": "effects",
        "via": "hook",
        "outcome": "ok",
        "tool_use_id": "toolu_1",
        "agent_session_id": "s1",
        "reads": 4,
        "writes": 3,
        "writes_unnamed": 2,
        "refused": 1,
        "refused_unnamed": 1,
        "hosts": 1,
        "hosts_unnamed": 0,
        "marked": True,
        "overlap": True,
        "repeat": 3,
        "duration_ms": 1500,
    }
    row.update(over)
    return row


NAMES = json.dumps({"wrote": ["dist/x.js"], "not_named": [".env"], "reached": ["pypi.org"]})


def test_ingest_keeps_counts_and_only_sealed_names() -> None:
    raw = _effects(wrote=["dist/x.js"], not_named=[".env"], reason="changed dist/x.js")
    raw["effects"] = sealing.seal(PUBLIC, f"{raw['event_id']}:effects", NAMES)
    off = clean_row(raw, NOW)
    assert off["decision"] == "effects" and off["writes_unnamed"] == 2 and off["repeat"] == 3
    assert off["marked"] is True and off["overlap"] is True and off["outcome"] == "ok"
    assert "effects" not in off and "wrote" not in off and "not_named" not in off
    on = clean_row(raw, NOW, KEY)
    assert on["effects"] == raw["effects"]
    moved = dict(raw, event_id=uuid.uuid4().hex)  # sealed for another row: dropped
    assert "effects" not in clean_row(moved, NOW, KEY)


def test_ingest_drops_counts_that_are_not_counts() -> None:
    row = clean_row(_effects(writes=-1, reads="4", hosts=True, repeat=1, marked="yes"), NOW)
    assert not {"writes", "reads", "hosts", "repeat", "marked"} & set(row)
    assert clean_row(_effects(tool=""), NOW) is None
    # A result row keeps `repeat`; a call row does not grow effect counts.
    result = clean_row(_effects(decision="result", outcome="error"), NOW)
    assert result["repeat"] == 3 and "writes" not in result
    assert "writes" not in clean_row(_effects(decision="allow"), NOW)


def test_effects_in_words() -> None:
    did = present.effects({**_effects(), "effects": NAMES})
    assert did["text"] == (
        "In the sandbox: changed 3 files (2 not named in the call); read 4 files; "
        "reached 1 host; the sandbox refused 1 thing (1 not named in the call)."
    )
    assert did["flag"] is True
    assert len(did["notes"]) == 2
    assert {"label": "Not named in the call", "items": [".env"]} in did["names"]
    quiet = present.effects(_effects(writes=0, reads=0, refused=0, hosts=0, refused_unnamed=0,
                                     marked=False, overlap=False))  # fmt: skip
    assert quiet["text"] == "In the sandbox: no file or network effects." and not quiet["flag"]
    assert present.effects({"effects": "not json", "writes": 1})["names"] == []
    assert present.effects(None) is None
    assert present.repeated(4) == "The same call failed 4 times in a row."
    assert present.repeated(1) == "" and present.repeated(True) == ""


def test_stories_fold_effects_into_their_call_or_show_them_alone() -> None:
    call = {"event_id": "c" * 32, "ts": NOW, "decision": "allow", "tool": "claude-code/Bash",
            "agent": "claude-code", "tool_use_id": "toolu_1", "prompt_id": "p1"}  # fmt: skip
    result = {**call, "event_id": "r" * 32, "decision": "result", "outcome": "error",
              "repeat": 4, "ts": NOW + 1}  # fmt: skip
    folded = present.stories([_effects(prompt_id="p1"), result, call])
    (story,) = folded
    (step,) = story["steps"]
    assert step["decision"] == "allow" and step["did"]["flag"] and not step.get("in_sandbox")
    assert step["repeated"] == "The same call failed 4 times in a row." and step["failed"]

    alone = present.stories([_effects(outcome="error", exit_code=2)])
    (step,) = alone[0]["steps"]
    assert step["in_sandbox"] and step["action"]["sentence"] == "Ran a command"
    assert step["failed"] and "exit code 2" in step["outcome"]
    assert step["repeated"] == "The same call failed 3 times in a row."
    assert alone[0]["failed"] == 1 and alone[0]["blocked"] == 0


def test_stop_repeats_and_effects_over_http(world, memstore, oauth) -> None:
    app = terminal_app(world, memstore, oauth)
    c = dash.client(app)
    dash.login(c)
    issued = connect_terminal(c, role_id="full")
    page = c.get("/terminal/activity").text
    assert 'id="repeats-toggle"' in page and ">Stop repeats<" in page
    before = c.get("/api/terminal/policy", headers=bearer(issued)).json()
    assert "repeat_limit" not in before

    token = dash.csrf(c, "/terminal/activity")
    assert c.post("/terminal/activity/repeats", data={"stop": "1"}).status_code == 403
    on = c.post("/terminal/activity/repeats", data={"csrf": token, "stop": "1"})
    assert on.status_code == 303
    pol = c.get("/api/terminal/policy", headers=bearer(issued)).json()
    assert pol["repeat_limit"] == REPEAT_LIMIT and pol["version"] != before["version"]
    assert "Let repeats run" in c.get("/terminal/activity").text

    token = dash.csrf(c, "/terminal/activity")
    c.post("/terminal/activity/record", data={"csrf": token, "record": "1"})
    public = c.get("/api/terminal/policy", headers=bearer(issued)).json()["command_key"]
    row = _effects()
    row["effects"] = sealing.seal(public, f"{row['event_id']}:effects", NAMES)
    failed = {"event_id": uuid.uuid4().hex, "ts": NOW, "agent": "claude-code",
              "tool": "claude-code/Bash", "decision": "result", "outcome": "error",
              "tool_use_id": "toolu_9", "repeat": 4}  # fmt: skip
    call = {**failed, "event_id": uuid.uuid4().hex, "decision": "allow", "reason": "ok",
            "role": "full"}  # fmt: skip
    call.pop("outcome"), call.pop("repeat")
    sent = c.post("/api/terminal/audit", json={"rows": [row, call, failed]}, headers=bearer(issued))
    assert sent.json()["accepted"] == 3
    page = c.get("/terminal/activity").text
    assert "In the sandbox" in page and "changed 3 files (2 not named in the call)" in page
    assert "It read a marked file" in page
    assert "<code>.env</code>" in page and "<code>pypi.org</code>" in page
    assert "The same call failed 4 times in a row." in page
    assert ".env" not in repr(memstore._values)  # the names are stored sealed
    exported = c.get("/terminal/activity/export?format=jsonl").text
    assert '"writes_unnamed": 2' in exported or '"writes_unnamed":2' in exported

    token = dash.csrf(c, "/terminal/activity")
    c.post("/terminal/activity/repeats", data={"csrf": token, "stop": "0"})
    assert "repeat_limit" not in c.get("/api/terminal/policy", headers=bearer(issued)).json()
