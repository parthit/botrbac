"""What the runs do things with: the app in its own process, people with a browser, assistants
with a real MCP client, a receiver for webhooks, and computers with the real `botrbac`.

A person does only what a page offers: `press` finds the form on the page, hidden fields and
all, and sends it. So a run that passes also shows that the button is there.
"""

import base64
import contextlib
import hashlib
import html
import html.parser
import http.server
import json
import os
import pty
import re
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import anyio
import httpx
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

from botrbac_cli.events import LIST, POLL, ListParams, PollParams
from tests.event_receiver import SECRET, signed_with

ROOT = Path(__file__).resolve().parents[2]
HOOK = "https://hooks.example.com"


def address(name: str) -> str:
    return f"{name}@example.com"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


# ---- webhooks ------------------------------------------------------------------------


class Receiver:
    """The far end of a webhook: a real HTTP server that checks every signature, answers the
    check that an address is wanted, and keeps what it was sent. A wake-up has a key instead."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.pings: list[dict[str, Any]] = []
        # Set to answer 500 to everything, as an address that stopped working does.
        self.down = False
        self.arrived = threading.Condition()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["content-length"])).decode()
                status, answer = outer.take(self.path, dict(self.headers.items()), raw)
                body = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def take(self, path: str, headers: dict[str, str], raw: str) -> tuple[int, dict[str, Any]]:
        headers = {name.lower(): value for name, value in headers.items()}
        body = json.loads(raw)
        if self.down:
            return 500, {}
        with self.arrived:
            if path.startswith("/wake/"):
                if headers.get("authorization") != "Bearer wake-key-1234":
                    return 401, {}
                self.pings.append(body)
            elif not signed_with(SECRET, headers, raw):
                return 401, {}
            elif body.get("type") == "verification":
                return 200, {"challenge": body["challenge"]}
            else:
                self.events.append(body)
            self.arrived.notify_all()
        return 200, {}

    def wait(self, count: int, what: str = "events") -> list[dict[str, Any]]:
        """The first `count` arrivals; fails when they do not come in ten seconds."""
        with self.arrived:
            got: list[dict[str, Any]] = getattr(self, what)
            assert self.arrived.wait_for(lambda: len(got) >= count, 10), f"only {got}"
            return got[:count]


# ---- the app -------------------------------------------------------------------------


class World:
    def __init__(self, at: str | None = None, listed: str = "api2.cursor.sh") -> None:
        self.receiver = Receiver()
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self._tick_secret = secrets.token_hex(24)
        self._lock = threading.Lock()
        line = [sys.executable, "-m", "tests.journeys.app", "--port", str(self.port),
                "--hook-port", str(self.receiver.port), "--tick-secret", self._tick_secret,
                "--listed", listed, *(["--at", at] if at else [])]  # fmt: skip
        # Closed in close().
        self._log = tempfile.TemporaryFile("w+", encoding="utf-8")  # noqa: SIM115
        self._app = subprocess.Popen(  # noqa: S603 - our own module
            line, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log,
            text=True,
        )  # fmt: skip
        self._people: list[Person] = []
        assert self._answer() == "ready"

    def _answer(self) -> Any:
        assert self._app.stdout is not None
        line = self._app.stdout.readline()
        if not line:
            self._log.seek(0)
            raise AssertionError(f"the app stopped:\n{self._log.read()[-4000:]}")
        return json.loads(line)

    def order(self, do: str, **more: Any) -> Any:
        """See `obey` in app.py."""
        assert self._app.stdin is not None
        with self._lock:
            print(json.dumps({"do": do, **more}), file=self._app.stdin, flush=True)
            return self._answer()

    def log(self) -> str:
        """All that the server has printed so far."""
        with open(f"/proc/self/fd/{self._log.fileno()}", encoding="utf-8", errors="replace") as out:
            return out.read()

    def advance(self, *, hours: float = 0, minutes: float = 0, seconds: float = 0) -> None:
        self.order("advance", seconds=hours * 3600 + minutes * 60 + seconds)

    def tick(self, secret: str | None = None) -> int:
        """`GET /internal/tick`, as a scheduler calls it."""
        headers = {"Authorization": f"Bearer {secret or self._tick_secret}"}
        return httpx.get(f"{self.base}/internal/tick", headers=headers, timeout=60).status_code

    def person(self, name: str, **how: Any) -> "Person":
        who = Person(self, name, **how)
        self._people.append(who)
        return who

    def close(self) -> None:
        for who in self._people:
            who.browser.close()
        assert self._app.stdin is not None and self._app.stdout is not None
        self._app.stdin.close()
        try:
            self._app.wait(15)
        except subprocess.TimeoutExpired:
            self._app.kill()
            self._app.wait()
        self._app.stdout.close()
        self._log.close()
        self.receiver.server.shutdown()
        self.receiver.server.server_close()


@contextlib.contextmanager
def world(**how: Any) -> Iterator[World]:
    made = World(**how)
    try:
        yield made
    finally:
        made.close()


# ---- a person ------------------------------------------------------------------------


class _Forms(html.parser.HTMLParser):
    """Every form of a page: where it goes, its fields as they stand, its buttons."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self._open: dict[str, Any] | None = None
        self._button = False
        self._select: str | None = None
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given = dict(attrs)
        if tag == "form":
            self._open = {"action": given.get("action") or "", "fields": {}, "says": "",
                          "ticks": set(), "names": set(), "named": set(),
                          "plain": False}  # fmt: skip
            self.forms.append(self._open)
        if self._open is None:
            return
        name, value = given.get("name"), given.get("value") or ""
        if name:
            self._open["names"].add(name)
        if tag == "input" and name:
            if given.get("type") in ("checkbox", "radio"):
                self._open["ticks"].add(name)
                if "checked" in given:
                    self._open["fields"][name] = "on" if given.get("value") is None else value
            else:
                self._open["fields"][name] = value
        elif tag == "textarea" and name:
            self._open["fields"][name] = ""
        elif tag == "select":
            self._select = name
        elif tag == "option" and self._select:
            if "selected" in given or self._select not in self._open["fields"]:
                self._open["fields"][self._select] = value
        elif tag == "button":
            self._button = True
            if name:
                if name not in self._open["fields"]:
                    self._open["fields"][name] = value
                    self._open["named"].add(name)
            elif given.get("type") != "button":
                self._open["plain"] = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._open is not None:
            # Only the button that is pressed is sent, and a plain one sends nothing of its own.
            for name in self._open["named"] if self._open["plain"] else ():
                del self._open["fields"][name]
            self._open = None
        elif tag == "button":
            self._button = False
        elif tag == "select":
            self._select = None

    def handle_data(self, data: str) -> None:
        if self._open is not None and self._button:
            self._open["says"] = f"{self._open['says']} {data.strip()}".strip()


def _words(page: str) -> str:
    text = re.sub(r"<(script|style).*?</\1>", " ", page, flags=re.S)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text)))


class Person:
    """Someone with a browser of their own, signed in, with Google Drive connected."""

    def __init__(self, w: World, name: str, drive: bool = True, signed_in: bool = True) -> None:
        self.world, self.name, self.email = w, name, address(name)
        self.browser = httpx.Client(base_url=w.base, follow_redirects=False, timeout=60)
        if signed_in:
            self._google(self.browser.get("/auth/login"))
        if signed_in and drive:
            self.connect_drive("/connections")

    def connect_drive(self, path: str) -> str:
        """The button on `path`, and Google's page; where that ended up."""
        return self._google(self.press(path, "/connect/google_drive"))

    def sign_in(self, page: str) -> str:
        """Follow the page's own links to Google and back; where that ended up."""
        for href in (r"/login\?[^\"]+", r"/auth/login\?[^\"]+"):
            found = re.search(rf'href="({href})"', page)
            assert found, f"no {href} on the page"
            sent = self.browser.get(html.unescape(found[1]))
            page = sent.text
        return self._google(sent)

    def back_again(self) -> None:
        """Sign in afresh, as someone does who comes back after days away."""
        self._google(self.browser.get("/auth/login"))

    def _google(self, sent: httpx.Response) -> str:
        """Google's page, answered as this person."""
        assert sent.status_code == 303, sent.text[:300]
        state = parse_qs(urlparse(sent.headers["location"]).query)["state"][0]
        back = self.browser.get(
            "/auth/callback", params={"code": f"{self.name}-code", "state": state}
        )
        assert back.status_code == 303, back.text[:300]
        return str(back.headers["location"])

    def page(self, path: str) -> str:
        shown = self.browser.get(path, follow_redirects=True)
        assert shown.status_code == 200, (path, shown.status_code, shown.text[:300])
        return shown.text

    def press(self, path: str, action: str, says: str = "", /, having: dict[str, str] | None = None,
              **filled: str) -> httpx.Response:  # fmt: skip
        """Send the one form on `path` that goes to `action`, whose button says `says` and whose
        hidden fields hold `having`, with `filled` typed in or ticked."""
        return self.send(path, *self.form(path, action, says, having, **filled))

    def form(self, path: str, action: str, says: str = "", /, having: dict[str, str] | None = None,
             **filled: str) -> tuple[str, dict[str, str]]:  # fmt: skip
        """That form filled in and not sent yet, as on a page somebody left open."""
        found = [
            form
            for form in _Forms(self.page(path)).forms
            if re.fullmatch(action, form["action"])
            and says in form["says"]
            and all(form["fields"].get(k) == v for k, v in (having or {}).items())
        ]
        assert found, f"{path} has no form to {action} that says {says!r} with {having}"
        # One question can be on a page twice; what is sent is the same.
        assert len({json.dumps([f["action"], sorted(f["fields"].items())]) for f in found}) == 1, [
            (f["action"], f["says"], f["fields"]) for f in found
        ]
        form = found[0]
        unknown = set(filled) - form["names"]
        assert not unknown, f"the form at {path} has no {unknown}: it has {form['names']}"
        return form["action"], {**form["fields"], **filled}

    def send(self, path: str, action: str, fields: dict[str, str]) -> httpx.Response:
        sent = self.browser.post(action, data=fields, headers={"referer": path})
        assert sent.status_code in (200, 303), (action, sent.status_code, _words(sent.text)[:900])
        return sent

    def pair(self, other: "Person") -> str:
        """Pair with another person as the Sharing page has it: a code, and both approve."""
        self.press("/sharing?tab=people", "/bridge/invite")
        page = self.page("/sharing?tab=people")
        code = re.findall(r"join with code <code>([^<]+)</code>", page)
        assert len(code) == 1, code
        other.press("/sharing?tab=people", "/bridge/join", invite_code=code[0])
        for who, peer in ((self, other), (other, self)):
            sent = who.press("/sharing?tab=people", r"/bridge/[^/]+/approve",
                             having={"peer": peer.email})  # fmt: skip
        found = re.search(r'action="/bridge/([^/"]+)/revoke"[^>]*?' + re.escape(self.email),
                          other.page("/sharing?tab=people"))  # fmt: skip
        assert found, sent.text
        return found[1]

    def words(self, path: str) -> str:
        """A page as plain words."""
        return _words(self.page(path))

    def allow(self, file: str) -> None:
        """Put a file on the Allowed list, as its page in Files does."""
        page = self.page("/files")
        token = re.search(r'name="csrf" value="([^"]+)"', page)
        assert token
        sent = self.browser.post("/grant", data={"csrf": token[1], "file_id": file})
        assert sent.status_code == 303, sent.text[:300]

    def connect(self, name: str, *parts: str, role: str = "viewer") -> "Assistant":
        """Connect an assistant as an MCP client does (register, sign in, consent), with these
        parts ticked on the consent page and the rest as it stands."""
        back = "https://grok.com/connectors-oauth-exchange-code/"
        made = self.browser.post(
            "/oauth/register",
            json={
                "client_name": name, "redirect_uris": [back],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )  # fmt: skip
        assert made.status_code in (200, 201), made.text
        client_id, verifier = made.json()["client_id"], secrets.token_urlsafe(32)
        digest = hashlib.sha256(verifier.encode()).digest()
        ask = httpx.QueryParams({
            "response_type": "code", "client_id": client_id, "redirect_uri": back, "state": "s",
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256", "resource": f"{self.world.base}/mcp",
        })  # fmt: skip
        before = set(self.grants())
        page = self.page(f"/oauth/authorize?{ask}")
        form = next(f for f in _Forms(page).forms if f["action"] == "/oauth/authorize")
        filled = {**form["fields"], **{f"feature_{part}": "on" for part in parts}}
        sent = self.browser.post(
            "/oauth/authorize", data={**filled, "decision": "allow", "role": role}
        )
        assert sent.status_code == 303, sent.text[:500]
        shown = self.browser.get(sent.headers["location"])
        found = re.search(r'content="0;url=([^"]+)"', shown.text)
        assert found, shown.text[:300]
        code = parse_qs(urlparse(html.unescape(found[1])).query)["code"][0]
        given = self.browser.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": back,
                "client_id": client_id, "code_verifier": verifier,
                "resource": f"{self.world.base}/mcp",
            },
        )  # fmt: skip
        assert given.status_code == 200, given.text
        [grant] = set(self.grants()) - before
        return Assistant(self, name, grant, client_id, given.json())

    def grants(self) -> list[str]:
        return re.findall(r'name="grant_id" value="([^"]+)"', self.page("/connections"))

    def inbox(self, kind: str) -> list[str]:
        """The keys of what waits in the Inbox, of one kind (`limit`)."""
        found = re.findall(r'item=([^"&]+)', html.unescape(self.page("/inbox")))
        return sorted({key for key in map(unquote, found) if key.startswith(f"{kind}:")})

    def role_from_template(self, template: str, computer: "Computer", *more: str) -> None:
        """Terminal, Tool roles, New tool role: pick a template and use it on a computer."""
        page = html.unescape(self.page("/terminal/roles/new"))
        found = re.search(rf'data-insert="([^"]*)" data-name="{template}"', page)
        assert found, f"no template {template}"
        ticked = re.search(rf'name="terminal" value="([^"]+)"[^>]*> <span>{computer.name}<', page)
        assert ticked, f"{computer.name} is not listed"
        self.press("/terminal/roles/new", "/terminal/roles/save", terminal=ticked[1],
                   name=f"{template} on {computer.name}",
                   patterns="\n".join([found[1], *more]))  # fmt: skip

    def activity(self) -> str:
        """Activity as plain words, newest first."""
        return self.words("/activity")


# ---- an assistant --------------------------------------------------------------------


class Refused(AssertionError):
    """A tool answered with an error, and the run did not expect one."""


class SignedIn(httpx.Auth):
    """The assistant's access token on every request, and a new one when it has run out, as an
    MCP client does."""

    requires_response_body = True

    def __init__(self, who: "Assistant") -> None:
        self.who = who

    def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:  # type: ignore[override]
        who = self.who
        request.headers["Authorization"] = f"Bearer {who.token}"
        answer = yield request
        if answer.status_code != 401:
            return
        base = who.world.base
        given = yield httpx.Request(
            "POST", f"{base}/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": who.refresh_token,
                  "client_id": who.client_id, "resource": f"{base}/mcp"},
        )  # fmt: skip
        if given.status_code == 200:
            who.token, who.refresh_token = (
                given.json()["access_token"],
                given.json()["refresh_token"],
            )
            request.headers["Authorization"] = f"Bearer {who.token}"
            yield request


class Assistant:
    """A connected assistant. `session()` gives it the SDK's own MCP client over HTTP."""

    def __init__(self, person: Person, name: str, grant: str, client: str, given: dict) -> None:
        self.person, self.name, self.grant = person, name, grant
        self.world = person.world
        self.client_id, self.refresh_token = client, given["refresh_token"]
        self.token = given["access_token"]

    @contextlib.asynccontextmanager
    async def session(self, mode: str = "auto") -> AsyncIterator["Session"]:
        """`mode="legacy"` opens with `initialize`, as clients of the older protocols do."""
        failed: BaseException | None = None
        async with httpx.AsyncClient(auth=SignedIn(self), timeout=60) as web:
            way = streamable_http_client(f"{self.world.base}/mcp", http_client=web)
            async with Client(way, mode=mode, cache=None) as client:
                try:
                    yield Session(self, client)
                except Exception as exc:  # noqa: BLE001 - raised again below, not inside a group
                    failed = exc
        if failed is not None:
            raise failed


class Session:
    def __init__(self, who: Assistant, client: Client) -> None:
        self.who, self.client = who, client
        self._cursors: dict[str, str | None] = {}

    async def _call(self, tool: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
        said = await self.client.call_tool(tool, arguments)
        if said.structured_content is not None:
            return bool(said.is_error), said.structured_content
        return bool(said.is_error), "".join(getattr(p, "text", "") for p in said.content)

    async def do(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """Use a tool that must work."""
        failed, said = await self._call(tool, arguments)
        if failed:
            raise Refused(f"{self.who.name}: {tool} was refused: {said}")
        return said

    async def refused(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """Use a tool that must be refused; what it said."""
        failed, said = await self._call(tool, arguments)
        assert failed, f"{self.who.name}: {tool}{arguments} was not refused: {said}"
        return said

    async def events(self) -> set[str]:
        return {e["name"] for e in (await self.client.request(LIST, ListParams())).events}

    async def poll(self, name: str, **more: Any) -> list[dict[str, Any]]:
        """What is new since this session last asked. The first time: from now on."""
        asked = PollParams(name=name, cursor=self._cursors.get(name), **more)
        answer = await self.client.request(POLL, asked)
        self._cursors[name] = answer.cursor
        self.next_poll = (answer.next_poll_ms or 0) / 1000
        return answer.events

    async def poll_code(self, name: str) -> int:
        """The error a poll that must be refused gives."""
        try:
            await self.poll(name)
        except MCPError as exc:
            return exc.error.code
        raise AssertionError(f"{self.who.name} was let in on {name}")

    async def until(self, name: str, event_id: str | None = None) -> dict[str, Any]:
        """Wait as an agent that listens does: polling, no faster than it is told to, until the
        event comes."""
        with anyio.fail_after(60):
            while True:
                for event in await self.poll(name):
                    if event_id in (None, event["data"]["id"]):
                        return event
                await anyio.sleep(min(self.next_poll, 5))

    async def subscribe(self, name: str, path: str) -> dict[str, Any]:
        """A webhook for an event, as the Events extension has it."""
        from tests.journeys.wire import SUBSCRIBE, SubscribeParams

        delivery = {"mode": "webhook", "url": f"{HOOK}{path}", "secret": SECRET}
        asked = SubscribeParams(name=name, delivery=delivery)
        answer = await self.client.request(SUBSCRIBE, asked)
        return answer.model_dump()

    async def subscribe_waits(self, name: str, path: str) -> None:
        """Ask for a webhook to an address the person has not approved yet."""
        try:
            await self.subscribe(name, path)
        except MCPError as exc:
            assert exc.error.code == -32024, exc.error
            assert "/activity?tab=mailbox#wake-asks" in exc.error.message, exc.error
            return
        raise AssertionError("the address was used and nobody had approved it")


# ---- a computer ----------------------------------------------------------------------


class Computer:
    """A computer with the real `botrbac`, in a home folder of its own."""

    def __init__(self, folder: Path, name: str) -> None:
        self.folder, self.name = folder / name, name
        self.home = self.folder / "botrbac-home"
        self.home.mkdir(parents=True)
        kept = ("PATH", "LANG", "LC_ALL", "VIRTUAL_ENV", "SSL_CERT_FILE")
        self.env = {
            **{k: os.environ[k] for k in kept if k in os.environ},
            "HOME": str(self.folder), "NO_PROXY": "127.0.0.1", "PYTHONUNBUFFERED": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
        }  # fmt: skip

    def line(self, *args: str) -> list[str]:
        return [sys.executable, "-m", "botrbac_cli", "--home", str(self.home), *args]

    def run(self, *args: str, cwd: Path | None = None, code: int | None = 0, typed: str = "",
            **env: str) -> str:  # fmt: skip
        """Run `botrbac` to its end; what it printed. `code=None` takes any exit code."""
        done = subprocess.run(  # noqa: S603 - our own program
            self.line(*args), cwd=cwd or self.folder, env={**self.env, **env}, input=typed,
            capture_output=True, text=True, timeout=120, check=False,
        )  # fmt: skip
        said = done.stdout + done.stderr
        assert code is None or done.returncode == code, f"{args} ended {done.returncode}:\n{said}"
        self.ended = done.returncode
        return said

    def ask(self, *args: str, answers: str = "", cwd: Path | None = None, code: int = 0) -> str:
        """Run `botrbac` as a person does, at a terminal of its own, typing one letter of
        `answers` and Enter at each question. Another question than expected fails."""
        ours, theirs = pty.openpty()
        program = subprocess.Popen(  # noqa: S603 - our own program
            self.line(*args), cwd=cwd or self.folder, env=self.env,
            stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True,
        )  # fmt: skip
        os.close(theirs)
        said, left = b"", list(answers)
        try:
            while True:
                ready, _, _ = select.select([ours], [], [], 60)
                assert ready, f"{args} is waiting:\n{said.decode()}"
                try:
                    more = os.read(ours, 65536)
                except OSError:  # the program closed its end
                    break
                if not more:
                    break
                said += more
                if said.endswith(b"[y/N] "):
                    assert left, f"{args} asks one more question:\n{said.decode()}"
                    os.write(ours, left.pop(0).encode() + b"\n")
            ended = program.wait(60)
        finally:
            program.kill()
            program.wait()
            os.close(ours)
        text = said.decode("utf-8", "replace").replace("\r\n", "\n")
        assert ended == code and not left, f"{args} ended {ended}, unasked {left}:\n{text}"
        return text

    @property
    def id(self) -> str:
        """As `botrbac handoff keys` prints it."""
        found = re.search(r"This computer: (\S+)", self.run("handoff", "keys"))
        assert found
        return found[1]

    def log_in(self, person: Person, role: str = "read-only") -> None:
        """`botrbac login`, and the person approving it on the website with this tool role."""
        program = subprocess.Popen(  # noqa: S603 - our own program
            self.line("login", "--server", person.world.base), cwd=self.folder, env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip
        assert program.stdout is not None
        said: list[str] = []
        for line in program.stdout:
            said.append(line)
            if found := re.match(r"Link: (\S+)", line):
                link = urlparse(found[1])
                sent = person.press(f"{link.path}?{link.query}", "/device/approve",
                                    name=self.name, role_id=role)  # fmt: skip
                assert sent.status_code == 303 or "Approved" in sent.text, sent.text[:500]
        assert program.wait(60) == 0, "".join(said)
        program.stdout.close()
