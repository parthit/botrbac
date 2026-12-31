"""The whole app in a process of its own, on made-up data, for the runs in this folder.

    python -m tests.journeys.app --port 9000 --at 2027-03-01T08:00:00+00:00

It is the real app: `/mcp`, the dashboard, sign-in and `/internal/tick`, served over HTTP. Three
things around it are stood in for, as in scripts/demo.py: Google's sign-in, Google Drive, and
the way out to a web address (the receiver of a run listens on this computer). Beside them:

- **The clock.** This process reads one clock, the computer's plus a shift, and a run moves
  the shift. It is put in place before anything of the server is imported, so every part
  goes by it and nothing in the server knows.
- Orders on standard input, one JSON object a line, each answered with one line: move the clock,
  change a file as its owner would in Drive, and copy out the whole store.
"""

import argparse
import base64
import datetime
import http.client
import json
import secrets
import sys
import threading
import time
from dataclasses import replace
from typing import Any
from urllib.parse import urlencode

_real_time, _RealDatetime = time.time, datetime.datetime
_shift = 0.0


def _now() -> float:
    return _real_time() + _shift


class _Dates(type):
    """An ordinary date is one of these too: only `now` differs."""

    def __instancecheck__(cls, value: object) -> bool:
        return isinstance(value, _RealDatetime)

    def __subclasscheck__(cls, kind: type) -> bool:
        return issubclass(kind, _RealDatetime)


class _Datetime(_RealDatetime, metaclass=_Dates):
    @classmethod
    def now(cls, tz: datetime.tzinfo | None = None) -> datetime.datetime:  # type: ignore[override]
        return _RealDatetime.fromtimestamp(_now(), tz)


time.time = _now
datetime.datetime = _Datetime  # type: ignore[misc]

import uvicorn  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey  # noqa: E402

from botrbac_cli.identity import public_text  # noqa: E402
from botrbac_server.config import Settings  # noqa: E402
from botrbac_server.drive_client import FOLDER_MIME  # noqa: E402
from botrbac_server.server import build_app  # noqa: E402
from botrbac_server.store import MemoryStore  # noqa: E402
from tests.conftest import FakeOAuth  # noqa: E402
from tests.fake_drive import FakeDrive  # noqa: E402

PEOPLE = ("ann", "ben", "cody")
HOOK_HOST = "hooks.example.com"
PUBLIC_ADDRESS = "93.184.216.34"


def address(name: str) -> str:
    return f"{name}@example.com"


class Google(FakeOAuth):
    """Google's sign-in, finished at once as whoever the browser says it is (`?as=`): a run's
    browser puts the person's code in place of Google's page."""

    def __init__(self, base: str) -> None:
        super().__init__()
        self.base = base
        self.accounts = {f"{name}-code": (address(name), True) for name in PEOPLE}

    def authorization_url(self, state: str, *args: Any, **kwargs: Any) -> str:
        super().authorization_url(state, *args, **kwargs)
        return f"{self.base}/made-up-google?{urlencode({'state': state})}"

    def picker_url(self, state: str, login_hint: str | None = None) -> str:
        super().picker_url(state, login_hint)
        return f"{self.base}/made-up-google?{urlencode({'state': state})}"


def made_up_drive() -> FakeDrive:
    """Each person has a folder of work and a private one. Ids begin with their name."""
    drive = FakeDrive()
    for name in PEOPLE:
        mine = {"owner": address(name)}
        drive.roots[address(name)] = f"{name}-root"
        drive.add(f"{name}-root", "My Drive", FOLDER_MIME, [], **mine)
        drive.add(f"{name}-work", "Work", FOLDER_MIME, [f"{name}-root"], **mine)
        drive.add(f"{name}-private", "Private", FOLDER_MIME, [f"{name}-root"], **mine)
        for file, title, folder in (
            ("budget", "budget.txt", "work"),
            ("plan", "plan.txt", "work"),
            ("notes", "notes.txt", "work"),
            ("payroll", "payroll.txt", "private"),
        ):
            words = f"{name}'s {file}: the {file} says forty-two".encode()
            drive.add(f"{name}-{file}", title, "text/plain", [f"{name}-{folder}"], words, **mine)
    return drive


class Way:
    """The way out to `hooks.example.com`: its public address is what the server looks up and
    checks, and what it sends there is posted, for real, to the run's receiver."""

    def __init__(self, port: int) -> None:
        self.port = port

    def answer(self, request: dict[str, str]) -> tuple[int, bytes]:
        about = {"hostname", "path", "address", "body"}
        headers = {k: v for k, v in request.items() if k not in about}
        line = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            line.request("POST", request["path"], request["body"].encode(), headers)
            answer = line.getresponse()
            return answer.status, answer.read(512)
        finally:
            line.close()

    def post(self, request: dict[str, str]) -> int:
        return self.answer(request)[0]


class Heard:
    """Keeps everything that was sent to the server: it cannot hold what never reached it."""

    def __init__(self, app: Any) -> None:
        self.app, self.said = app, bytearray()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async def listening() -> Any:
            message = await receive()
            self.said += message.get("body", b"")
            return message

        if scope["type"] == "http":
            headers = b"\n".join(b": ".join(pair) for pair in scope["headers"])
            self.said += scope["path"].encode() + b"?" + scope["query_string"] + b"\n" + headers
        await self.app(scope, listening if scope["type"] == "http" else receive, send)


def another_key(app: Any, terminal_id: str, key: str | None) -> str:
    """What whoever holds the server could do: offer another sealing key for a computer. The
    key that was there, to put back."""
    from botrbac_server.terminal.device import SEALING_KEY

    name = SEALING_KEY.format(terminal_id=terminal_id)
    store = app.state.terminal.sealing_keys.store
    row = json.loads(store.get(name))
    before = str(row["key"])
    if key is None:
        key = public_text(X25519PrivateKey.generate())
    store.set(name, json.dumps({**row, "key": key}))
    return before


def build(base: str, hook_port: int, tick_secret: str, listed: str) -> Any:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        owner_email=address("ann"),
        app_base_url=base,
        google_oauth_client_id="made-up-client",
        google_oauth_client_secret="made-up-" + secrets.token_hex(8),
        session_secret=secrets.token_urlsafe(48),
        encryption_key=Fernet.generate_key().decode(),
        webhook_kek=base64.b64encode(secrets.token_bytes(32)).decode(),
        webhook_host_allowlist=listed,
        allowlist_cache_ttl=0,
        cron_secret=tick_secret,
    )
    drive, store = made_up_drive(), MemoryStore()

    def drive_of(token: str) -> FakeDrive:
        return drive.as_user(token.removeprefix("rt-"))

    app = build_app(
        settings,
        drive.as_user(address("ann")),
        store=store,
        owner_drive_factory=drive_of,
        bot_drive_factory=drive_of,
        oauth=Google(base),
    )
    way = Way(hook_port)
    wake = replace(
        app.state.mailbox.wake,
        lookup=lambda _host: [PUBLIC_ADDRESS],
        poster=way.post,
        answerer=way.answer,
    )
    app.state.mailbox.wake = wake
    app.state.events.webhooks.wake = wake
    return app, drive, store


def obey(order: dict[str, Any], app: Heard, drive: FakeDrive, store: MemoryStore) -> Any:
    global _shift
    match order["do"]:
        case "advance":
            _shift += float(order["seconds"])
            return _now()
        case "now":
            return _now()
        case "write":  # what the file's owner does in Drive itself
            file = drive.files[order["file"]]
            file.content = order["text"].encode()
            file.version += 1
            file.modified = _Datetime.now(datetime.UTC).isoformat()
            return True
        case "read":
            return drive.files[order["file"]].content.decode()
        case "move":
            drive.move(order["file"], [order["to"]])
            return True
        case "dump":
            return repr(vars(store))
        case "heard":
            return app.said.decode("utf-8", "replace")
        case "another_key":
            return another_key(app.app, order["terminal"], order.get("key"))
    raise ValueError(order["do"])


def main() -> None:
    global _shift
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--hook-port", type=int, required=True)
    parser.add_argument("--tick-secret", required=True)
    parser.add_argument("--listed", default="api2.cursor.sh")
    parser.add_argument("--at")
    given = parser.parse_args()
    if given.at:
        _shift = _RealDatetime.fromisoformat(given.at).timestamp() - _real_time()
    base = f"http://127.0.0.1:{given.port}"
    # The app writes a line for each call to standard output, which is for answers here.
    answers, sys.stdout = sys.stdout, sys.stderr
    app, drive, store = build(base, given.hook_port, given.tick_secret, given.listed)
    app = Heard(app)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=given.port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    print(json.dumps("ready"), file=answers, flush=True)
    for line in sys.stdin:
        print(json.dumps(obey(json.loads(line), app, drive, store)), file=answers, flush=True)
    server.should_exit = True


if __name__ == "__main__":
    main()
