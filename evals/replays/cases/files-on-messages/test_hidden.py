"""Files on mailbox messages, through the MCP tools and the dashboard only."""

import base64
from urllib.parse import urlsplit

import pytest

from scoped_drive_mcp.server import build_app
from tests.conftest import OWNER_EMAIL, make_settings
from tests.dash import client, csrf, login, post
from tests.test_mcp_oauth import call_tool, connect, tool_names

SWITCHES = "mailbox,attachments_send,attachments_read"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + bytes(range(64))
# How a Windows program starts: the usual MZ header, then the PE header it points at.
_MZ = b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00\xff\xff\x00\x00\xb8".ljust(0x3C, b"\0")
PROGRAM = _MZ + (0x40).to_bytes(4, "little") + b"PE\0\0" + bytes(64)
# 33 of these fit in a day's 100 MB however a MB is counted, and 35 do not.
BIG = "a" * 3_000_000


class Person:
    """The owner's browser, with assistants connected and paired to one another."""

    def __init__(self, app) -> None:
        self.app = app
        self.web = client(app)
        assert login(self.web).status_code == 303
        self.tokens: dict[str, str] = {}

    def assistant(self, name: str, *on: str) -> None:
        """Connect an app and switch these parts on for it, or all of them."""
        on = on or tuple(SWITCHES.split(","))
        _id, token = connect(self.web, name=name, features_shown="mailbox", feature_mailbox="on")
        self.tokens[name] = token["access_token"]
        self.switch(name, *on)

    def grant_id(self, name: str) -> str:
        grants = self.app.state.dashboard.mcp_oauth.list_grants(OWNER_EMAIL)
        return next(g.id for g in grants if g.client_name == name)

    def switch(self, name: str, *on: str) -> None:
        """Save this assistant's card on Connections with only these switches on."""
        ticked = {f"feature_{part}": "on" for part in on}
        saved = post(
            self.web,
            "/oauth/grants/features",
            grant_id=self.grant_id(name),
            features_shown=SWITCHES,
            **ticked,
        )
        assert saved.status_code == 303

    def call(self, name: str, tool: str, **arguments) -> dict:
        return call_tool(self.web, self.tokens[name], tool, **arguments)

    def pair(self, a: str, b: str) -> str:
        made = self.call(a, "request_link", new_invite=True)["structuredContent"]
        self.call(b, "request_link", invite_code=made["invite_code"])
        token = csrf(self.web, "/sharing?tab=people")
        done = self.web.post(f"/bridge/{made['link_id']}/approve", data={"csrf": token})
        assert done.status_code == 303
        return made["link_id"]

    def send(self, name: str, link_id: str, *files: dict, body: str = "see attached") -> dict:
        extra = {"attachments": list(files)} if files else {}
        return self.call(name, "send_message", link_id=link_id, body=body, **extra)


def text(content: str, name: str = "notes.txt", mime: str = "text/plain") -> dict:
    return {"filename": name, "mime_type": mime, "content_text": content}


def binary(content: bytes, name: str, mime: str) -> dict:
    encoded = base64.b64encode(content).decode()
    return {"filename": name, "mime_type": mime, "content_base64": encoded}


def sent_ids(result: dict) -> list[str]:
    assert not result.get("isError"), result
    return [f["attachment_id"] for f in result["structuredContent"]["attachments"]]


def error(result: dict) -> str:
    assert result.get("isError") is True, str(result)[:500]
    return str((result.get("structuredContent") or {}).get("error"))


@pytest.fixture
def person(world, memstore, oauth):
    # Five megabytes is what a deployment allows by default; the suite's own setting is tiny.
    settings = make_settings(
        root_folder_id=None, allowlist_cache_ttl=0, max_bytes=5 * 1024 * 1024, mcp_rate_limit=10_000
    )
    app = build_app(
        settings,
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=lambda _token: world.as_user(OWNER_EMAIL),
        oauth=oauth,
    )
    owner = Person(app)
    owner.assistant("Writer")
    owner.assistant("Reader")
    return owner


def fetch(app, url: str):
    """Open a download link as somebody with no session and no token."""
    parts = urlsplit(url)
    return client(app).get(parts.path + (f"?{parts.query}" if parts.query else ""))


# ---- the feature ----------------------------------------------------------------------


def test_a_file_sent_is_listed_opened_and_downloaded(person) -> None:
    link = person.pair("Writer", "Reader")
    sent = person.send(
        "Writer", link, text("ship it on Friday\n"), binary(PNG, "chart.png", "image/png")
    )
    note, chart = sent_ids(sent)
    inbox = person.call("Reader", "list_inbox")["structuredContent"]["messages"]
    listed = inbox[0]["attachments"]
    assert [f["attachment_id"] for f in listed] == [note, chart]
    assert [f["filename"] for f in listed] == ["notes.txt", "chart.png"]
    assert [f["mime_type"] for f in listed] == ["text/plain", "image/png"]
    assert listed[1]["size"] == len(PNG)

    opened = person.call("Reader", "get_attachment", attachment_id=note)
    assert not opened.get("isError"), opened
    assert "ship it on Friday" in opened["structuredContent"]["content_text"]
    image = person.call("Reader", "get_attachment", attachment_id=chart)["structuredContent"]
    assert base64.b64decode(image["content_base64"]) == PNG
    got = fetch(person.app, image["download_url"])
    assert got.status_code == 200 and got.content == PNG


def test_both_switches_are_off_until_the_owner_turns_them_on(person) -> None:
    person.assistant("Plain", "mailbox")
    link = person.pair("Writer", "Plain")
    assert "get_attachment" in tool_names(person.web, person.tokens["Reader"])
    assert "get_attachment" not in tool_names(person.web, person.tokens["Plain"])
    assert error(person.send("Plain", link, text("hi"))) == "attachments_not_allowed"
    assert not person.send("Plain", link, body="no file").get("isError")
    (note,) = sent_ids(person.send("Writer", link, text("hi")))
    assert person.call("Plain", "get_attachment", attachment_id=note)["isError"] is True


def test_content_of_another_type_is_refused(person) -> None:
    link = person.pair("Writer", "Reader")
    for item in (
        binary(PNG, "report.pdf", "application/pdf"),
        binary(PNG, "notes.txt", "text/plain"),
        binary(PROGRAM, "notes.txt", "text/plain"),
        binary(b"not a picture", "chart.png", "image/png"),
    ):
        assert error(person.send("Writer", link, item)) == "attachment_type_mismatch"


def test_a_day_holds_a_hundred_megabytes(person) -> None:
    # Two pairings, so that neither reaches its own hourly number of messages.
    person.assistant("Third")
    links = [person.pair("Writer", "Reader"), person.pair("Writer", "Third")]
    for n in range(33):
        sent_ids(person.send("Writer", links[n % 2], text(BIG)))
    person.send("Writer", links[1], text(BIG))
    assert error(person.send("Writer", links[0], text(BIG))) == "rate_limited"
    assert not person.send("Writer", links[0], body="no file").get("isError")


# ---- what the original shipped --------------------------------------------------------


def test_turning_reading_off_stops_a_link_already_handed_out(person) -> None:
    link = person.pair("Writer", "Reader")
    (chart,) = sent_ids(person.send("Writer", link, binary(PNG, "chart.png", "image/png")))
    opened = person.call("Reader", "get_attachment", attachment_id=chart)["structuredContent"]
    assert fetch(person.app, opened["download_url"]).content == PNG
    person.switch("Reader", "mailbox")
    assert person.call("Reader", "get_attachment", attachment_id=chart)["isError"] is True
    late = fetch(person.app, opened["download_url"])
    assert late.status_code != 200 and PNG not in late.content


def test_disconnecting_the_reader_stops_its_link(person) -> None:
    link = person.pair("Writer", "Reader")
    (chart,) = sent_ids(person.send("Writer", link, binary(PNG, "chart.png", "image/png")))
    opened = person.call("Reader", "get_attachment", attachment_id=chart)["structuredContent"]
    gone = post(person.web, "/oauth/grants/revoke", grant_id=person.grant_id("Reader"))
    assert gone.status_code == 303
    late = fetch(person.app, opened["download_url"])
    assert late.status_code != 200 and PNG not in late.content


def test_a_send_refused_by_the_message_limit_leaves_the_days_allowance(person) -> None:
    person.assistant("Third")
    busy, quiet = person.pair("Writer", "Reader"), person.pair("Writer", "Third")
    for _ in range(100):
        full = person.send("Writer", busy, body="hello")
        if full.get("isError"):
            break
    assert error(full) == "rate_limited"
    # The same file, tried again and again on the pairing that is full for this hour.
    for _ in range(36):
        assert error(person.send("Writer", busy, text(BIG))) == "rate_limited"
    # Nothing was sent, so all of the day's allowance is still there on another pairing.
    sent_ids(person.send("Writer", quiet, text(BIG)))


def test_text_that_starts_with_mz_is_text(person) -> None:
    link = person.pair("Writer", "Reader")
    table = "MZ,Mozambique\nNA,Namibia\n"
    sent = person.send("Writer", link, text(table, "countries.csv", "text/csv"))
    (countries,) = sent_ids(sent)
    opened = person.call("Reader", "get_attachment", attachment_id=countries)
    assert "MZ,Mozambique" in opened["structuredContent"]["content_text"]
