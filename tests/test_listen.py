"""`botrbac listen` as a person runs it: a real process, a server that sends events, and a
role that lets some of them through."""

import json
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from botrbac_cli import policy, state
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from tests.terminal_helpers import cache_policy, log_in_offline

UPSTREAM = str(Path(__file__).parent / "fixtures" / "event_upstream.py")


@pytest.fixture(autouse=True)
def botrbac_home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    log_in_offline()
    talks = {"command": sys.executable, "args": [UPSTREAM, "talks"]}
    quiet = {"command": sys.executable, "args": [UPSTREAM, "none"]}
    state.write_json("config.json", {"servers": {"ev": talks, "quiet": quiet}})
    return tmp_path / "botrbac"


class Listening:
    def __init__(self, *args: str):
        self.program = subprocess.Popen(  # noqa: S603 (fixed argv)
            [sys.executable, "-m", "botrbac_cli.main", "listen", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.guard = threading.Timer(60, self.program.kill)
        self.guard.start()

    def line(self) -> str:
        assert self.program.stdout is not None
        return self.program.stdout.readline()

    def stop(self) -> tuple[int, str]:
        self.program.send_signal(signal.SIGINT)
        _out, err = self.program.communicate(timeout=30)
        return self.program.returncode, err

    def close(self) -> None:
        self.guard.cancel()
        if self.program.poll() is None:
            self.program.kill()
        self.program.communicate()


@pytest.fixture
def listening() -> Iterator[type[Listening]]:
    started: list[Listening] = []

    class Kept(Listening):
        def __init__(self, *args: str):
            super().__init__(*args)
            started.append(self)

    yield Kept
    for one in started:
        one.close()


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGINT")
def test_prints_one_line_an_event_and_ends_on_ctrl_c(listening) -> None:
    cache_policy(["event/ev/news", "event/ev/polled", "event/ev/mine"])
    one = listening()
    lines = [one.line(), one.line()]
    assert all(line.isascii() and "\x1b" not in line for line in lines)
    got = {(e := json.loads(line))["name"]: e for line in lines}
    assert set(got) == {"ev__news", "ev__polled"}
    assert got["ev__news"] == {
        "name": "ev__news",
        "eventId": "e1",
        "timestamp": "2026-12-31T00:00:00Z",
        "data": {"text": "caf\u00e9 \x1b[31m"},
    }
    code, err = one.stop()
    assert code == 130 and "Traceback" not in err and "never retrieved" not in err, err
    # Not allowed: not mentioned. Allowed, but it cannot be guessed what to ask for: said.
    assert "ev__alerts" not in err and "ev__mine needs agent" in err
    rows = [r for r in AuditQueue().pending() if r.get("tool", "").startswith("event/")]
    assert {r["agent"] for r in rows} == {"listen"} and {r["decision"] for r in rows} == {"allow"}
    said = json.dumps(rows, ensure_ascii=False)
    assert "café" not in said and "[31m" not in said  # "caf" alone can be in a random id
    # No agent can call this gateway's tools, so the hook is told of none.
    assert not (state.home() / state.ROUTES_FILE).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGINT")
def test_one_event_with_arguments(listening) -> None:
    cache_policy(["event/ev/*"])
    one = listening("--server", "ev", "--event", "mine", "--arguments", '{"agent": "me"}')
    assert json.loads(one.line())["name"] == "ev__mine"
    assert one.stop()[0] == 130


def test_what_the_role_does_not_allow_is_refused(capfd) -> None:
    cache_policy(["*/read*", "ev/*"])
    assert main(["listen", "--event", "ev__news"]) == 1
    out, err = capfd.readouterr()
    assert out == "" and "event/ev/news is not in role 'Test role'" in err
    assert main(["listen"]) == 1
    assert "Blocked by Bot RBAC" in capfd.readouterr().err
    denied = [r for r in AuditQueue().pending() if r["decision"] == "deny"]
    assert [r["tool"] for r in denied] == ["event/ev/news"]


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["--server", "nope"], "no server called nope"),
        (["--server", "quiet"], "none of these servers offers events"),
        (["--event", "nope"], "no event called nope"),
        (["--arguments", "{}"], "goes with one --event"),
        (["--event", "news", "--arguments", "[1]"], "not a JSON object"),
        (["--event", "news", "--arguments", "{"], "not a JSON object"),
    ],
)
def test_what_cannot_be_listened_to_is_said(args, said, capfd) -> None:
    cache_policy(["*"])
    assert main(["listen", *args]) in (1, 2)
    out, err = capfd.readouterr()
    assert out == "" and re.search(re.escape(said), err), err


# ---- botrbac servers add --template --------------------------------------------------------


def test_the_croncierge_template(capsys) -> None:
    fields = ["from", "agent", "unread_by"]
    assert main(["servers", "add", "--template", "croncierge"]) == 0
    assert main(["servers", "add", "own", "--template", "croncierge", "--", "uvx", "c"]) == 0
    assert (
        main(["servers", "add", "far", "--template", "croncierge", "--url", "https://x.test"]) == 0
    )
    servers = state.read_json("config.json")["servers"]
    assert servers["croncierge"] == {"url": "http://127.0.0.1:8765/mcp", "sender_fields": fields}
    assert servers["own"] == {"command": "uvx", "args": ["c"], "sender_fields": fields}
    assert servers["far"] == {"url": "https://x.test", "sender_fields": fields}
    # The same name without the sender fields would let agents type any name: not replaced.
    assert main(["servers", "add", "croncierge", "--url", "http://127.0.0.1:8765/mcp"]) == 1
    assert state.read_json("config.json")["servers"]["croncierge"]["sender_fields"] == fields


def test_a_server_may_not_be_called_event(capsys) -> None:
    assert main(["servers", "add", "Event", "--url", "https://x.test/mcp"]) == 2
    assert "event/<server>/<name> patterns" in capsys.readouterr().err
