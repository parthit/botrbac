"""The `botrbac` command while the website is away, refuses everything, or answers with
something else than it should. For each command: no traceback, no more than a handful of
requests, nothing waiting is lost, and the hook goes on as it was."""

import io
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from tests.test_cli_with_damaged_files import CALLS, COMMANDS, computer, set_up

__all__ = ["computer"]

HTML = "<html><body>We will be back</body></html>"
Answer = Callable[[httpx.Request], httpx.Response]


def _raise(kind: type[httpx.TransportError]) -> Answer:
    def answer(request: httpx.Request) -> httpx.Response:
        raise kind("no", request=request)

    return answer


def _says(status: int, body: object, **headers: str) -> Answer:
    def answer(request: httpx.Request) -> httpx.Response:
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        return httpx.Response(status, content=content, headers=headers, request=request)

    return answer


ANSWERS: dict[str, Answer] = {
    "cannot be reached": _raise(httpx.ConnectError),
    "never answers": _raise(httpx.ReadTimeout),
    "hangs up": _raise(httpx.RemoteProtocolError),
    **{f"answers {n} in HTML": _says(n, HTML.encode()) for n in (200, 404, 500, 502, 503)},
    **{f"answers {n}": _says(n, {"error": "no"}) for n in (400, 401, 403, 409, 413, 422, 429)},
    "asks to wait oddly": _says(429, {"error": "slow_down"}, **{"Retry-After": "soon"}),
    "sends nothing": _says(200, b""),
    "sends a list": _says(200, []),
    "sends an empty object": _says(200, {}),
    "sends numbers": _says(200, dict.fromkeys(
        ("access_token", "refresh_token", "expires_in", "interval", "user_code", "device_code",
         "verification_uri_complete", "role", "email", "server_key", "policy", "accepted"), 5)),
    "sends not UTF-8": _says(200, b'{"a": "\xff"}'),
    "sends you elsewhere": _says(302, b"", Location="https://elsewhere.example/"),
}  # fmt: skip
WAITING = 450
MOST = 60  # a sync narrows a refusal to the bad row in 24


@pytest.mark.parametrize("what", ANSWERS)
def test_no_command_breaks(
    computer: Path, monkeypatch: pytest.MonkeyPatch, capsys, what: str
) -> None:
    asked: list[str] = []

    def answer(_self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        assert request.url.host != "elsewhere.example", "the login went to another site"
        return ANSWERS[what](request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    set_up(computer)
    queue = AuditQueue()
    for n in range(WAITING):
        queue.add(agent="claude-code", tool="Bash", decision="allow", reason=f"row {n}")
    wrong = []
    for command in [["login"], *(c for commands in COMMANDS.values() for c in commands)]:
        set_up(computer)
        asked.clear()
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        try:
            main(command)
        except SystemExit:
            pass
        except Exception as exc:
            wrong.append(f"botrbac {' '.join(command)}: {exc!r}")
        if len(asked) > MOST:
            wrong.append(f"botrbac {' '.join(command)} asked {len(asked)} times")
        out, err = capsys.readouterr()
        if "Traceback" in out + err:
            wrong.append(f"botrbac {' '.join(command)} prints a traceback")
    assert not wrong, "\n".join(wrong)
    assert queue.waiting() + queue.rejected() + queue.sent_kept() == WAITING
    set_up(computer)
    for agent, call in CALLS.items():
        text = json.dumps({**call, "cwd": str(computer), "hook_event_name": "PreToolUse"})
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        code = main(["check", "--agent", agent])
        assert code == 2 or '"deny"' in capsys.readouterr().out, f"{agent} was let through"
