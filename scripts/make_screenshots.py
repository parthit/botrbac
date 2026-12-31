"""Take the README screenshots and the demo animation from the real dashboard.

    uv run python scripts/make_screenshots.py            # writes docs/images/*.png and demo.gif
    uv run python scripts/make_screenshots.py --out /tmp/shots

Nothing here talks to Google. The app is built in this process the way the tests build it:
an in-memory store, the fake Drive from `tests/fake_drive.py` and the fake Google sign-in
from `tests/conftest.py`. It is served on a free local port and seeded over HTTP with
made-up data (every name is fictional, every address is at example.com): a person signs
in, allows some files, connects two assistants, and the assistants make real `/mcp` calls.
The time stamped on each record is moved back as this goes (see `Backdate`), so the history
reads like a few days of use.
A headless Chromium, driven by Playwright for Node, then opens the pages.

Needs, besides `uv sync`: Node with the `playwright` package and a Chromium it can launch
(`npm i -g playwright && npx playwright install chromium`). ImageMagick (`convert`) shrinks
the PNGs and builds the animation when it is installed. Without it the stills are saved as
captured and the animation is skipped.
"""

import argparse
import base64
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import uvicorn
from cryptography.fernet import Fernet

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from botrbac_cli.handoffs import bundle  # noqa: E402
from botrbac_server import audit  # noqa: E402
from botrbac_server.config import Settings  # noqa: E402
from botrbac_server.drive_client import FOLDER_MIME  # noqa: E402
from botrbac_server.external import acting_as  # noqa: E402
from botrbac_server.gmail.client import SCOPES as GMAIL_SCOPES  # noqa: E402
from botrbac_server.google_calendar.client import SCOPES as CALENDAR_SCOPES  # noqa: E402
from botrbac_server.server import build_app  # noqa: E402
from botrbac_server.service import DOC_MIME, SHEET_MIME  # noqa: E402
from botrbac_server.store import MemoryStore, protocol  # noqa: E402
from tests.conftest import FakeOAuth  # noqa: E402
from tests.fake_drive import FakeDrive  # noqa: E402
from tests.handoff_world import PATCH, Computer  # noqa: E402

OWNER = "sam@example.com"
SIGN_IN_CODE = "demo-code"
# The person Sam works with, for handoffs. Signs in with a code of her own.
MAYA = "maya@example.com"
MAYA_CODE = "maya-code"
# Looks like a key and is none, for the page that warns of one.
KEY = b"ghp_" + b"Ab3" * 12
WIDTH = 1600  # widest saved image, in pixels
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
# Redirects the OAuth server accepts for these assistants (the same ones the tests use).
CLAUDE = ("Claude", "https://claude.ai/api/mcp/auth_callback")
CHATGPT = ("ChatGPT", "https://chatgpt.com/connector_platform_oauth_redirect")
CURSOR = ("Cursor", "cursor://anysphere.cursor-mcp/oauth/callback")

# The made-up Drive. Ids look like Drive ids; none is real.
ROOT = "demoRootMyDrive0001"
MAYAS = "demoFolderMaya00001"
PLANNING = "demoFolderPlanning01"
BRIEFS = "demoFolderBriefs0001"
FINANCE = "demoFolderFinance001"
CHECKLIST = "demoDocChecklist0001"
NOTES = "demoTxtNotes00000001"
BUDGET = "demoSheetBudget00001"
PAYROLL = "demoSheetPayroll0001"
CONTRACTS = "demoDocContracts0001"
HANDBOOK = "demoDocHandbook00001"
PRESS = "demoDocPressDraft001"
SALARY = "demoSheetSalary00001"


HANDBOOK_TEXT = """Team handbook

Working hours: core hours are 10:00 to 15:00.
Time off: ask a week ahead in the team calendar.
Expenses: send receipts by the 25th of the month.
"""


def demo_drive() -> FakeDrive:
    """One person's Drive: a few folders and files, some of them private."""
    d = FakeDrive()
    d.roots[OWNER] = ROOT
    d.roots[MAYA] = "demoRootMaya000001"
    o = {"owner": OWNER}
    d.add(PLANNING, "Q1 planning", FOLDER_MIME, [ROOT], **o)
    d.add(MAYAS, "Launch, with Sam", FOLDER_MIME, ["demoRootMaya000001"], owner=MAYA)
    d.add(BRIEFS, "Client briefs", FOLDER_MIME, [ROOT], **o)
    d.add(FINANCE, "Finance", FOLDER_MIME, [ROOT], **o)
    d.add(CHECKLIST, "Launch checklist", DOC_MIME, [PLANNING], b"1. Freeze the copy\n", **o)
    d.add(NOTES, "Meeting notes.txt", "text/plain", [PLANNING], b"Mon: agreed the plan\n", **o)
    d.add("demoDocBriefAcme0001", "Brief: Acme Example Co", DOC_MIME, [BRIEFS], b"Scope\n", **o)
    d.add(BUDGET, "Budget 2027", SHEET_MIME, [FINANCE], b"team,amount\nweb,1200\n", **o)
    d.add(PAYROLL, "Payroll 2026", SHEET_MIME, [FINANCE], b"name,amount\n", **o)
    d.add(CONTRACTS, "Vendor contracts", DOC_MIME, [FINANCE], b"Contract list\n", **o)
    d.add(SALARY, "Salary bands", SHEET_MIME, [FINANCE], b"band,amount\n", **o)
    d.add(HANDBOOK, "Team handbook", DOC_MIME, [ROOT], HANDBOOK_TEXT.encode(), **o)
    d.add(PRESS, "Press release draft", DOC_MIME, [ROOT], b"For release in January\n", **o)
    return d


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


EVERY_SERVICE = ("notion", "onedrive", "twitter", "gmail", "google_calendar", "outlook")


def every_service() -> dict[str, object]:
    """Made-up app keys for every optional service, so the site offers all of them. Nothing
    is sent to one: connecting it here only goes as far as its sign-in address."""
    keys: dict[str, object] = {"keys_enabled": True, "notion_allow_create": True}
    for name in EVERY_SERVICE:
        keys[f"{name}_oauth_client_id"] = "11111111-2222-3333-4444-555555555555"
        keys[f"{name}_oauth_client_secret"] = "demo-" + secrets.token_hex(12)
    return keys | {"twitter_allow_post": True, "twitter_allow_engage": True}


def serve(
    base: str,
    port: int,
    picker: bool = True,
    offer_services: bool = False,
    connect_services: bool = False,
) -> uvicorn.Server:
    """Build the app as the tests do and serve it from a thread.

    `picker=False` leaves Google's file picker out, as a copy without its key does: the
    demo, where the picker could never open, shows no **Add from Google Drive** at all."""
    settings = Settings(
        owner_email=OWNER,
        app_base_url=base,
        google_oauth_client_id="demo-client-id",
        google_oauth_client_secret="demo-" + secrets.token_hex(8),
        session_secret=secrets.token_urlsafe(48),
        encryption_key=Fernet.generate_key().decode(),
        # Made-up, so the Files page shows its Add from Google Drive button as a real site
        # does. Google's picker itself cannot open here.
        google_picker_api_key="demo-picker-key" if picker else None,
        google_cloud_project_number="000000000000" if picker else None,
        allowlist_cache_ttl=0,
        **(every_service() if offer_services or connect_services else {}),  # type: ignore[arg-type]
    )
    drive = demo_drive()
    oauth = LocalOAuth(base)
    oauth.accounts[SIGN_IN_CODE] = (OWNER, True)
    oauth.accounts[MAYA_CODE] = (MAYA, True)
    app = build_app(
        settings,
        drive.as_user(OWNER),
        store=MemoryStore(),
        owner_drive_factory=lambda token: drive.as_user(token.removeprefix("rt-")),
        bot_drive_factory=lambda token: drive.as_user(token.removeprefix("rt-")),
        oauth=oauth,
    )
    if connect_services:
        # Connected, as after each service's own consent screen. Their tokens are made up.
        vault = app.state.dashboard.vault
        with acting_as(OWNER):
            vault.set_notion("demo", None, OWNER)
            vault.set_onedrive("demo", "demo", OWNER, 4e9)
            vault.set_twitter("demo", "demo", OWNER, 4e9)
            vault.set_gmail("demo", "demo", OWNER, 4e9, " ".join(GMAIL_SCOPES))
            vault.set_google_calendar("demo", "demo", OWNER, 4e9, " ".join(CALENDAR_SCOPES))
            vault.set_outlook("outlook", "demo", "demo", OWNER, 4e9, "demo", OWNER, "mail.read")
            vault.set_outlook(
                "outlook_calendar", "demo", "demo", OWNER, 4e9, "demo", OWNER, "calendars.read"
            )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return server
        time.sleep(0.05)
    raise SystemExit(
        f"the app did not start on port {port}. If another program uses that port, "
        "scripts/demo.py takes another: --port 9000"
    )


def serve_unconfigured(base: str, port: int) -> uvicorn.Server:
    """The same app before its Google settings are filled in: the "Setup incomplete" page."""
    os.environ.pop("VERCEL", None)  # the page a server on your own computer shows
    settings = Settings(
        app_base_url=base,
        session_secret=secrets.token_urlsafe(48),
        encryption_key=Fernet.generate_key().decode(),
    )
    server = uvicorn.Server(
        uvicorn.Config(build_app(settings), host="127.0.0.1", port=port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return server
        time.sleep(0.05)
    raise SystemExit("the unconfigured app did not start")


class LocalOAuth(FakeOAuth):
    """The fake Google sign-in, with its "Google" pages pointed back at this server: any
    sign-in or Drive connection finishes at once as OWNER, so a browser can sign in too."""

    def __init__(self, base: str) -> None:
        super().__init__()
        self.base = base

    def authorization_url(self, state: str, *args: object, **kwargs: object) -> str:
        super().authorization_url(state, *args, **kwargs)  # type: ignore[arg-type]
        return f"{self.base}/auth/callback?code={SIGN_IN_CODE}&state={state}"

    def picker_url(self, state: str, login_hint: str | None = None) -> str:
        super().picker_url(state, login_hint)
        return f"{self.base}/auth/callback?code={SIGN_IN_CODE}&state={state}"


class Person:
    """The signed-in person, as a browser would be: a cookie jar and the CSRF field."""

    def __init__(self, base: str, code: str = SIGN_IN_CODE) -> None:
        self.base, self.code = base, code
        self.c = httpx.Client(base_url=base, follow_redirects=False, timeout=30)

    def csrf(self, page: str = "/overview") -> str:
        r = self.c.get(page)
        r.raise_for_status()
        m = re.search(r'name="csrf" value="([^"]+)"', r.text)
        assert m, f"no csrf field on {page}"
        return m.group(1)

    def post(self, path: str, **data: str) -> httpx.Response:
        r = self.c.post(path, data={"csrf": self.csrf(), **data})
        assert r.status_code in (200, 303), (path, r.status_code, r.text[:300])
        return r

    def _google(self, r: httpx.Response) -> None:
        """Finish the fake Google round trip a sign-in or connect redirect started."""
        assert r.status_code == 303, r.text[:300]
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        self.c.get("/auth/callback", params={"code": self.code, "state": state})

    def decide(self, request_id: str, decision: str) -> None:
        self.post(f"/requests/{request_id}/{decision}")

    def sign_in_and_connect_drive(self) -> None:
        self._google(self.c.get("/auth/login"))
        token = self.csrf("/connections")
        self._google(self.c.post("/connect/google_drive", data={"csrf": token, "next": "/"}))

    def authorize_url(self, client_id: str, redirect: str, verifier: str) -> str:
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect,
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii"),
            "code_challenge_method": "S256",
            "state": "demo",
            "resource": f"{self.base}/mcp",
        }
        return "/oauth/authorize?" + str(httpx.QueryParams(query))

    def register(self, name: str, redirect: str) -> str:
        r = self.c.post(
            "/oauth/register",
            json={
                "client_name": name,
                "redirect_uris": [redirect],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        r.raise_for_status()
        return str(r.json()["client_id"])

    def connect_app(self, app: tuple[str, str], role: str) -> str:
        """Register an assistant, approve it on the consent page, and return its token."""
        name, redirect = app
        client_id = self.register(name, redirect)
        verifier = secrets.token_urlsafe(32)
        page = self.c.get(self.authorize_url(client_id, redirect, verifier))
        page.raise_for_status()
        form = {
            m.group(1): html.unescape(m.group(2))
            for m in re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page.text)
        }
        features = {f"feature_{f}": "on" for f in form.get("features_shown", "").split(",") if f}
        r = self.c.post(
            "/oauth/authorize", data={**form, **features, "decision": "allow", "role": role}
        )
        assert r.status_code == 303, r.text[:300]
        handoff = self.c.get(r.headers["location"])
        m = re.search(r'http-equiv="refresh" content="0;url=([^"]+)"', handoff.text)
        assert m, handoff.text[:300]
        code = parse_qs(urlparse(html.unescape(m.group(1))).query)["code"][0]
        token = self.c.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": f"{self.base}/mcp",
            },
        )
        token.raise_for_status()
        return str(token.json()["access_token"])


def call_tool(
    base: str, token: str, tool: str, expect_ok: bool = True, **arguments: object
) -> dict:
    """One real `tools/call` to /mcp, as an assistant makes it."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    r = httpx.post(
        f"{base}/mcp",
        json=body,
        headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
        timeout=30,
    )
    r.raise_for_status()
    result = dict(r.json()["result"])
    if expect_ok and result.get("isError"):
        raise SystemExit(f"{tool} failed: {result}")
    return result


def refused(base: str, token: str, file_id: str) -> str:
    """Read a file nobody allowed. Returns the id of the request the refusal filed."""
    result = call_tool(base, token, "read_file", expect_ok=False, file_id=file_id)
    error = result["structuredContent"]
    assert error["error"] == "access_required", error
    return str(error["approval_url"]).rstrip("/").rsplit("/", 1)[1]


def work(base: str, claude: str, chatgpt: str) -> None:
    """Shared tasks in each state, an alarm and a watch, for the Tasks page."""

    def ask(token: str, tool: str, **arguments: object) -> dict:
        return dict(call_tool(base, token, tool, **arguments)["structuredContent"])

    def add(title: str, **more: object) -> str:
        return str(ask(claude, "add_task", title=title, **more)["task_id"])

    done = add("List the open questions from Monday", files=[NOTES])
    held = ask(chatgpt, "claim_task", task_id=done)["claim"]
    ask(
        chatgpt,
        "finish_task",
        task_id=done,
        claim=held,
        result="Three are open: dates, copy, price.",
    )
    copy = add(
        "Check the launch copy against the checklist",
        detail="Mark each line that is missing. Do not change the copy.",
        files=[CHECKLIST],
    )
    held = ask(chatgpt, "claim_task", task_id=copy)["claim"]
    ask(chatgpt, "update_task", task_id=copy, claim=held, note="Halfway. Two lines are missing.")
    add("Write the summary for the team", needs=[copy])
    add("Move the budget notes into the plan")
    ask(claude, "set_alarm", note="Check the renewals", zone="Europe/Paris", at="09:00", days=[0])
    ask(chatgpt, "watch_item", service="drive", item=BUDGET)


def handoffs(sam: Person, claude: str) -> None:
    """Sam and Maya paired, and a handoff in each state: one that waits for him, one to
    approve, a free run under way, and one that is done."""
    maya = Person(sam.base, MAYA_CODE)
    maya.sign_in_and_connect_drive()
    hers = maya.connect_app(CLAUDE, "editor")
    sam.post("/bridge/invite")
    page = sam.c.get("/sharing?tab=people").text
    code = re.search(r"with code <code>([^<]+)</code>", page)
    link = re.search(r'id="link-([^"]+)"', page)
    assert code and link, "no invite on the page"
    maya.post("/bridge/join", invite_code=code[1])
    pairing = link[1]
    for person, peer in ((sam, MAYA), (maya, OWNER)):
        person.post(f"/bridge/{pairing}/approve", peer=peer)
    for person in (sam, maya):
        person.post(
            f"/handoffs/with/{pairing}",
            free="on",
            where="any",
            warned="on",
            reads="100",
            changes="20",
            hours="24",
            open="2",
        )

    def ask(token: str, tool: str, **arguments: object) -> dict:
        return dict(call_tool(sam.base, token, tool, **arguments)["structuredContent"])

    def write(person: Person, to: str, title: str, brief: str, **form: str) -> str:
        fields = {"email": to, "title": title, "brief": brief, "hours": "24", "accept_hours": "24"}
        r = person.post("/handoffs/new", action="save", **{"mode": "ask", **fields, **form})
        assert r.status_code == 303, r.text[-3000:]
        return r.headers["location"]

    def send(person: Person, path: str) -> str:
        digest = re.search(r'name="digest" value="([^"]+)"', person.c.get(path).text)
        assert digest, "nothing to send"
        person.post(f"{path}/send", digest=digest[1])
        return path.rsplit("/", 1)[1]

    def accept(person: Person, one: str) -> None:
        grant = re.search(
            r'<option value="([^"]+)" selected', person.c.get(f"/handoffs/{one}").text
        )
        assert grant, "no assistant to take it"
        person.post(f"/handoffs/{one}/act", action="accept", turn="1", grant=grant[1])

    checklist = {f"file:{CHECKLIST}": "edit", f"name:{CHECKLIST}": "Launch checklist"}
    notes = {f"file:{NOTES}": "read", f"name:{NOTES}": "Meeting notes.txt"}
    done = send(sam, write(sam, MAYA, "Read Monday’s notes", "List what is still open.", **notes))
    accept(maya, done)
    ask(
        hers,
        "return_handoff",
        handoff_id=done,
        summary="Two points are open: dates and price.",
        changed=[],
    )
    maya.post(f"/handoffs/{done}/act", action="result_send")
    sam.post(f"/handoffs/{done}/act", action="close")

    brief = "Go through the checklist and mark what is missing. Keep the order."
    form = sam.c.get("/handoffs/new").text
    follows = re.search(r'name="assistant".*?value="([^"]+)">Claude', form)
    assert follows, "no assistant to follow it"
    run = send(
        sam,
        write(
            sam,
            MAYA,
            "Finish the launch checklist",
            brief,
            mode="free",
            where="any",
            warned="on",
            assistant=follows[1],
            reads="40",
            **checklist,
        ),
    )
    accept(maya, run)
    ask(hers, "read_handoff_file", handoff_id=run, file_id=CHECKLIST)
    said = (
        (hers, "I have the checklist. Is the copy final, or can lines still change?"),
        (claude, "The copy is final. Only mark what is missing."),
        (hers, "Then two things are missing: a date for the press note, and who sends it."),
        (claude, "Put 12 January, and leave the name open. Sam decides that on Friday."),
    )
    for token, text in said:
        ask(token, "message_handoff", handoff_id=run, kind="message", text=text)

    more = {**checklist, **notes, "reads": "20", "backup1": "lee@example.com"}
    write(sam, MAYA, "Prepare the press note", "Draft it from the checklist and the notes.", **more)
    send(
        maya, write(maya, OWNER, "Check my renewal dates", "Are these dates right? 3 March, 9 May.")
    )

    shared_list(sam, maya, pairing, claude, hers)

    # Code from a computer, with one file that looks like it holds a key.
    example = bundle.Untracked("config.example", "100644", b'user = "sam"\ntoken = "%s"\n' % KEY)
    code_brief = "The tests in tests/test_add.py say what is missing."
    Computer(None, SimpleNamespace(page=sam.c), "Work laptop").create(
        MAYA,
        bundle.Bundle(
            "a" * 40, "b" * 40, PATCH, (example,), title="Finish the parser", brief=code_brief
        ),
    )


def shared_list(sam: Person, maya: Person, pairing: str, claude: str, hers: str) -> None:
    """A task list the two share: one task done, one under way, and one that asks Sam for a
    file from outside the folder."""
    half = {"hours": "168", "tasks_open": "20", "tasks_a_day": "50", "warned": "on"}
    for person, folder, may in ((sam, PLANNING, "edit"), (maya, MAYAS, "read")):
        path = f"/handoffs/list/{pairing}"
        mine = re.search(
            r'name="(with:[^"]+)" value="on"[^>]*> <span>Claude', person.c.get(path).text
        )
        assert mine, "no assistant for the shared list"
        r = person.post(path, folder=folder, may=may, reads="40", **{mine[1]: "on"}, **half)
        assert r.status_code == 303, r.text[-3000:]

    def do(token: str, tool: str, **arguments: object) -> dict:
        return dict(call_tool(sam.base, token, tool, **arguments)["structuredContent"])

    def add(title: str, *files: str) -> str:
        return str(do(claude, "add_task", title=title, files=[*files], with_person=MAYA)["task_id"])

    done, now = add("Check the dates in the checklist", CHECKLIST), add("Collect open questions")
    claim = do(hers, "claim_task", task_id=done)["claim"]
    do(hers, "read_handoff_file", handoff_id=done, file_id=CHECKLIST)
    do(hers, "finish_task", task_id=done, claim=claim, result="All dates are right.", changed=[])
    do(hers, "claim_task", task_id=now)
    add("Compare with last year’s budget", BUDGET)


class Backdate:
    """Moves the time the app stamps on new records into the past, so the seeded history
    reads like a few days of use and not like one second. Two stamps are moved: the audit
    row's (what Activity shows) and `utc_now()` (list entries and requests). Expiry checks
    that use `time.time()` keep the real clock, so `records` stays at zero while an
    assistant signs in: the OAuth server compares the two."""

    def __init__(self) -> None:
        self.seconds = 0.0
        self.records = True
        backdate = self

        class Then(datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[no-untyped-def,override]
                return datetime.now(tz) - timedelta(seconds=backdate.seconds)

        class ThenRecords(datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[no-untyped-def,override]
                shift = backdate.seconds if backdate.records else 0
                return datetime.now(tz) - timedelta(seconds=shift)

        audit.datetime = Then  # type: ignore[attr-defined]
        protocol.datetime = ThenRecords  # type: ignore[attr-defined]

    def ago(self, *, days: float = 0, hours: float = 0, minutes: float = 0) -> None:
        self.seconds = days * 86400 + hours * 3600 + minutes * 60


def seed(base: str) -> dict:
    """Sign in, allow files, connect assistants and let them work. Returns what the
    browser script needs."""
    clock = Backdate()
    clock.ago(days=6)
    sam = Person(base)
    sam.sign_in_and_connect_drive()
    for file_id in (PLANNING, BRIEFS, BUDGET):
        sam.post("/grant", file_id=file_id)
    clock.records = False
    clock.ago(days=5)
    claude = sam.connect_app(CLAUDE, "viewer")
    clock.ago(days=3)
    chatgpt = sam.connect_app(CHATGPT, "editor")
    clock.records = True
    # A file list (named role) for docs/roles.md: one agent limited to the planning folder.
    clock.ago(days=2, hours=20)
    sam.post("/roles/save", new="1", name="Planning only", level="viewer", item=PLANNING)

    # What the Activity log shows: ordinary reads, a search, an edit and refusals.
    clock.ago(days=2, hours=3)
    call_tool(base, claude, "list_allowed")
    call_tool(base, claude, "list_folder", folder_id=PLANNING)
    clock.ago(days=2, hours=2)
    call_tool(base, claude, "read_file", file_id=CHECKLIST)
    clock.ago(days=1, hours=5)
    call_tool(base, claude, "search_files", query="brief")
    # Two refusals the person has already decided: one approved, one denied.
    clock.ago(hours=26)
    press = refused(base, chatgpt, PRESS)
    clock.ago(hours=25)
    sam.decide(press, "approve")
    call_tool(base, chatgpt, "read_file", file_id=PRESS)
    clock.ago(hours=7)
    salary = refused(base, claude, SALARY)
    clock.ago(hours=6)
    sam.decide(salary, "deny")
    clock.ago(hours=4)
    call_tool(base, chatgpt, "read_file", file_id=BUDGET)
    call_tool(
        base, chatgpt, "create_doc", title="Launch summary", content="Draft", parent_id=PLANNING
    )
    clock.ago(hours=1, minutes=10)
    call_tool(base, claude, "read_file", file_id=NOTES)
    # Two more that still wait for the person.
    clock.ago(minutes=42)
    refused(base, chatgpt, PAYROLL)
    clock.ago(minutes=9)
    call_tool(
        base,
        claude,
        "request_access",
        description="Vendor contracts",
        reason="To check the renewal dates you asked about for the Q1 plan.",
        file_id=CONTRACTS,
    )
    work(base, claude, chatgpt)
    clock.ago()
    handoffs(sam, claude)
    sam.c.get("/files")  # shows, and so uses up, the "Allowed ..." notice from the last change

    name, redirect = CURSOR
    cursor_id = sam.register(name, redirect)
    return {
        "base": base,
        "cookies": [{"name": k, "value": v, "url": base} for k, v in sam.c.cookies.items()],
        "claude": claude,
        "consent_url": base + sam.authorize_url(cursor_id, redirect, secrets.token_urlsafe(32)),
        "demo_file": {"id": HANDBOOK, "name": "Team handbook"},
    }


def run_browser(config: dict, raw: Path) -> None:
    script = (Path(__file__).parent / "make_screenshots.cjs").read_text()
    try:
        subprocess.run(  # noqa: S603 - our own script, fixed arguments
            ["node", "-", str(raw)],  # noqa: S607
            input=script.replace("__CONFIG__", json.dumps(config)),
            text=True,
            check=True,
            stdout=sys.stderr,
        )
    except FileNotFoundError:
        raise SystemExit("node is not installed; see the top of this file") from None


def save_stills(raw: Path, out: Path) -> None:
    """Shrink each still to WIDTH and to a 256-colour palette, when ImageMagick is here."""
    convert = shutil.which("magick") or shutil.which("convert")
    for png in sorted(raw.glob("*.png")):
        target = out / png.name
        if convert:
            subprocess.run(  # noqa: S603
                [convert, str(png), "-resize", f"{WIDTH}x>", "-strip", "-dither", "None",
                 "-colors", "256", "-define", "png:compression-level=9", f"PNG8:{target}"],
                check=True,
            )  # fmt: skip
        else:
            shutil.copyfile(png, target)
        print(f"{target}  {target.stat().st_size // 1024} KB", file=sys.stderr)


def save_demo(raw: Path, out: Path) -> None:
    """Build demo.gif, a loop of the frames in raw/demo, each shown for its own time."""
    frames = sorted((raw / "demo").glob("*.png"))
    timing = json.loads((raw / "demo" / "frames.json").read_text())
    convert = shutil.which("magick") or shutil.which("convert")
    if not convert:
        print("demo.gif skipped: ImageMagick is not installed", file=sys.stderr)
        return
    command = [convert, "-loop", "0"]
    for frame in frames:
        command += ["-delay", str(timing[frame.name] // 10), str(frame)]  # hundredths of a second
    target = out / "demo.gif"
    command += ["-resize", "1200x", "-dither", "None", "-colors", "128", "-layers", "Optimize"]
    subprocess.run([*command, str(target)], check=True)  # noqa: S603
    print(f"{target}  {target.stat().st_size // 1024} KB", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", type=Path, default=REPO / "docs" / "images")
    parser.add_argument("--keep-raw", type=Path, help="also keep the full-size captures here")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    # The app writes one audit line per call to stdout; they are not wanted here.
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - for the life of the process
    server = serve(base, port)
    bare = None
    try:
        config = seed(base)
        # Built after the seeding: building an app points the audit log at that app.
        bare_port = free_port()
        bare = serve_unconfigured(f"http://127.0.0.1:{bare_port}", bare_port)
        config["setup_url"] = f"http://127.0.0.1:{bare_port}/"
        with tempfile.TemporaryDirectory() as tmp:
            raw = args.keep_raw or Path(tmp)
            (raw / "demo").mkdir(parents=True, exist_ok=True)
            run_browser(config, raw)
            save_stills(raw, args.out)
            save_demo(raw, args.out)
    finally:
        server.should_exit = True
        if bare is not None:
            bare.should_exit = True


if __name__ == "__main__":
    main()
