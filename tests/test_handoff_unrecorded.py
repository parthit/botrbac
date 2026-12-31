"""With Record commands on, nothing typed after `botrbac handoff` is recorded: our server can open
what is recorded, and a sealed handoff says that it cannot read it."""

import json
import shlex

import pytest

from botrbac_cli import policy, protect, sealing, session, state, unrecorded
from botrbac_cli.check import check, observe
from botrbac_cli.queue import AuditQueue
from tests.terminal_helpers import cache_policy

KEY = sealing.key_from_secret("test secret")
WORDS = "quokka"

# {} is the action and what follows it.
SPELLINGS = [
    "botrbac handoff {}",
    "botrbac --home /tmp/x handoff {}",
    "/usr/local/bin/botrbac handoff {}",
    "uv run botrbac handoff {}",
    "python -m botrbac_cli handoff {}",
    "python src/botrbac_cli/__main__.py handoff {}",
    "env A=b botrbac handoff {}",
    "'botrbac' \"handoff\" {}",
    "bot''rbac hand\"\"off {}",
    "bot\\rbac hand\\off {}",
    "$'\\x62otrbac' handoff {}",
    "botrbac \\\n  handoff {}",
    "cd /tmp && botrbac handoff {}",
    "botrbac log | head; botrbac handoff {} | cat",
    'bash -c "botrbac handoff {}"',
    "sh -c 'cd /tmp; botrbac handoff {}'",
    "bash <<'END'\nbotrbac handoff {}\nEND",
    "echo $(botrbac handoff {})",
    "# it's\nbotrbac handoff {}",
]
# Read for the record too: the hook refuses all but the first, as ones it cannot read.
MORE = [
    "botrbac --home '/tmp/a;b' handoff {}",
    "H=handoff; botrbac $H {}",
    "B=botrbac; $B handoff {}",
    "sh -c 'H=handoff; botrbac $H {}'",
]


@pytest.fixture(autouse=True)
def recording(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    cache_policy(["*/*"], name="Full")
    data = state.read_json("policy.json")
    data["policy"]["command_key"] = sealing.public_key_text(KEY)
    state.write_json("policy.json", data)


def recorded() -> list[str]:
    rows = [row for row in AuditQueue().pending() if "command" in row]
    return [sealing.open_sealed(KEY, row["event_id"], row["command"]) for row in rows]


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_the_hook_reads_each_of_these(spelling) -> None:
    assert protect.refusal("Bash", {"command": spelling.format("apply h1")})


@pytest.mark.parametrize("spelling", [*SPELLINGS, *MORE])
def test_none_is_recorded_with_its_words(spelling) -> None:
    command = spelling.format(f"message h1 {WORDS}")
    check("claude-code", json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
          None, False)  # fmt: skip
    (row,) = AuditQueue().pending()
    (said,) = recorded()
    assert WORDS not in said
    assert said.startswith("botrbac handoff message … [")
    # A fingerprint or the length of short words would give them away.
    assert "input_digest" not in row and "input_size" not in row


@pytest.mark.parametrize("command", [
    f"echo {WORDS} | botrbac handoff message h1 -",
    f"botrbac handoff message h1 \"$(cat <<'END'\nit's {WORDS}; rm\nEND\n)\"",
    f"W={WORDS}; botrbac handoff create --to maya --note \"$W\"",
    f"botrbac handoff create --to maya --note 'a; {WORDS} | b' && echo done",
    f"python -c \"from os import *; execlp(*['botrbac', 'handoff', 'message', '{WORDS}'])\"",
    f"botrbac handoff message h1 '{WORDS}",  # a quote left open
    f"botrbac handoff message h1 {WORDS} " + "x " * 60_000,
])  # fmt: skip
def test_words_anywhere_around_it(command) -> None:
    check("claude-code", json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
          None, False)  # fmt: skip
    (said,) = recorded()
    assert WORDS not in said and "botrbac handoff" in said


def test_what_else_ran_is_still_named() -> None:
    said = unrecorded.without_handoffs(
        f"cat notes | botrbac handoff message h1 {WORDS}; ls /secret"
    )
    assert said is not None
    assert "cat" in said and "ls" in said and "/secret" not in said and WORDS not in said


@pytest.mark.parametrize("command", [
    ["bash", "-lc", f"botrbac handoff message h1 {WORDS}"],
    ["botrbac", "handoff", "message", "h1", WORDS],
])  # fmt: skip
def test_a_command_given_as_a_list(command) -> None:
    check("codex", json.dumps({"tool_name": "shell", "tool_input": {"command": command}}),
          None, False)  # fmt: skip
    (said,) = recorded()
    assert WORDS not in said and "handoff message" in said


@pytest.mark.parametrize("arguments", [
    {"command": f"botrbac handoff message h1 {WORDS}", "folder": "/work"},
    {"command": "botrbac", "args": ["handoff", "message", "h1", WORDS], "folder": "/work"},
    {"argv": ["botrbac", "handoff", "message", WORDS], "folder": "/work"},
    {"folder": "/work", "steps": [{"run": [{"run": f"botrbac handoff message {WORDS}"}]}]},
    {"folder": "/work", "json": json.dumps({"command": "botrbac", "args": ["handoff", WORDS]})},
])  # fmt: skip
def test_what_an_mcp_tool_is_given(arguments) -> None:
    """The gateway and the hook both hand this to the queue."""
    AuditQueue().add(command=sealing.describe(arguments), tool="shell/run", decision="allow")
    (said,) = recorded()
    assert WORDS not in said and "botrbac handoff" in said


def test_a_file_that_holds_such_a_command_keeps_its_name() -> None:
    AuditQueue().add(command=sealing.describe(
        {"file_path": "/work/send.sh", "content": f"#!/bin/sh\nbotrbac handoff message h {WORDS}\n"}
    ))  # fmt: skip
    (said,) = recorded()
    assert WORDS not in said and json.loads(said)["file_path"] == "/work/send.sh"


@pytest.mark.parametrize("text", [
    "cd /home/me/botrbac && pytest -k handoff",
    "cat /home/me/botrbac/docs/handoffs.md /home/me/botrbac/docs/handoff.md",
    "botrbac log --limit 3",
    "echo handoff",
    '{"file_path":"/home/me/botrbac/a.py","content":"handoff"}',
    '{"command":"pytest -k handoff","workdir":"/home/me/botrbac"}',
])  # fmt: skip
def test_everything_else_is_recorded_as_before(text) -> None:
    assert unrecorded.without_handoffs(text) is None
    AuditQueue().add(command=text)
    assert recorded() == [text]


def test_the_command_line_of_run() -> None:
    line = ["botrbac", "handoff", "message", "h1", WORDS]
    session.start("Full", line[0], None, line, None, {"name": "R", "patterns": ["*/*"]})
    line = ["bash", "-c", shlex.join(line)]
    session.start("Full", line[0], None, line, None, {"name": "R", "patterns": ["*/*"]})
    assert len(recorded()) == 2 and WORDS not in "".join(recorded())


def test_a_prompt_with_such_a_command() -> None:
    event = {"prompt": f"Please run: botrbac handoff message h1 {WORDS}", "session_id": "s"}
    observe("claude-code", event, "UserPromptSubmit")
    (said,) = recorded()
    assert WORDS not in said


def test_when_the_reading_fails_the_text_is_not_kept(monkeypatch) -> None:
    def broken(text):
        raise RecursionError

    monkeypatch.setattr(unrecorded, "without_handoffs", broken)
    AuditQueue().add(command=f"botrbac handoff message h1 {WORDS}")
    (row,) = AuditQueue().pending()
    assert "command" not in row and row["command_error"] == "RecursionError"
