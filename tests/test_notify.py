"""Emails about new access requests (notify.py)."""

import logging
from email.message import EmailMessage

import pytest
from pydantic import ValidationError

from scoped_drive_mcp import notify
from scoped_drive_mcp.access import SOURCE_ONEDRIVE, AccessRequest
from scoped_drive_mcp.notify import MailSettings, RequestNotifier, plain_name, send_smtp
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import MemoryStore
from tests.conftest import BASE_URL, OWNER_EMAIL, FakeOAuth, build_world, make_settings
from tests.dash import client, login, mcp_call, post

MAIL = {"smtp_host": "smtp.example.com", "notify_from": "noreply@example.com"}


def request(**fields) -> AccessRequest:
    values = {
        "id": "r" * 32,
        "file_id": "file-1",
        "file_name": "Payroll http://evil.example/x",
        "description": "URGENT sign in at http://evil.example",
        "tool": "read_file",
        "token_name": "Claude",
        "reason": "see http://evil.example",
    }
    return AccessRequest(**{**values, **fields})


def notifier(sent: list[EmailMessage], store=None, **kwargs) -> RequestNotifier:
    return RequestNotifier(
        store or MemoryStore(),
        sent.append,
        sender="noreply@example.com",
        app_base_url=BASE_URL + "/",
        recipient=lambda: OWNER_EMAIL,
        **kwargs,
    )


def test_email_links_to_the_request_and_names_the_app():
    sent: list[EmailMessage] = []
    assert notifier(sent).request_created(request()) is True
    (msg,) = sent
    assert msg["To"] == OWNER_EMAIL
    assert msg["From"] == "noreply@example.com"
    body = msg.get_content()
    assert f"{BASE_URL}/requests/{'r' * 32}" in body
    assert body.startswith("Claude asked to use something in your Google Drive")
    assert f"{BASE_URL}/settings#notifications" in body


def test_email_never_carries_the_assistants_words_or_a_file_name():
    sent: list[EmailMessage] = []
    notifier(sent).request_created(request())
    text = sent[0].as_string()
    assert "evil.example" not in text
    assert "Payroll" not in text
    assert "URGENT" not in text


@pytest.mark.parametrize(
    "name",
    [
        "evil.example",
        "see http://evil.example",
        "a@b",
        "line\nBcc: x@example.com",
        "x" * 61,
        "",
        None,
    ],
)
def test_an_app_name_that_could_become_a_link_is_not_printed(name):
    assert plain_name(name) is None
    sent: list[EmailMessage] = []
    notifier(sent).request_created(request(token_name=name))
    assert sent[0].get_content().startswith("An assistant asked")


def test_plain_app_names_are_kept():
    assert plain_name(" Claude Code (work) ") == "Claude Code (work)"
    assert plain_name("Grok Bot") == "Grok Bot"


def test_onedrive_request_says_onedrive():
    sent: list[EmailMessage] = []
    notifier(sent).request_created(request(source=SOURCE_ONEDRIVE))
    assert "in your OneDrive" in sent[0].get_content()


def test_turned_off_sends_nothing_and_on_again_sends():
    sent: list[EmailMessage] = []
    n = notifier(sent)
    assert n.enabled()
    n.set_enabled(False)
    assert not n.enabled()
    assert n.request_created(request()) is False
    assert sent == []
    n.set_enabled(True)
    assert n.request_created(request()) is True


def test_hourly_limit_and_its_window(clock):
    sent: list[EmailMessage] = []
    n = notifier(sent, MemoryStore(clock=clock), hourly_limit=2)
    assert [n.request_created(request()) for _ in range(4)] == [True, True, False, False]
    clock.advance(3601)
    assert n.request_created(request()) is True
    assert len(sent) == 3


def test_no_recipient_sends_nothing():
    sent: list[EmailMessage] = []
    n = RequestNotifier(
        MemoryStore(),
        sent.append,
        sender="noreply@example.com",
        app_base_url=BASE_URL,
        recipient=lambda: None,
    )
    assert n.request_created(request()) is False
    assert sent == []


def test_a_failing_mail_server_is_logged_without_its_answer(caplog):
    def refuse(_: EmailMessage) -> None:
        raise OSError("535 bad login for hunter2")

    n = RequestNotifier(
        MemoryStore(),
        refuse,
        sender="noreply@example.com",
        app_base_url=BASE_URL,
        recipient=lambda: OWNER_EMAIL,
    )
    with caplog.at_level(logging.WARNING, logger=notify.__name__):
        assert n.request_created(request()) is False
    assert "OSError" in caplog.text
    assert "hunter2" not in caplog.text


class FakeSMTP:
    made: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.calls: list[str] = []
        FakeSMTP.made.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")

    def starttls(self, context=None):
        assert context is not None
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(f"login {user}")

    def send_message(self, message):
        self.calls.append("send")


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.made = []
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", type("FakeSSL", (FakeSMTP,), {}))
    return FakeSMTP.made


def test_smtp_upgrades_to_tls_before_logging_in(smtp):
    send_smtp(MailSettings("smtp.example.com", 587, "u", "p", "a@example.com"), EmailMessage())
    (conn,) = smtp
    assert type(conn) is FakeSMTP
    assert conn.calls == ["starttls", "login u", "send", "quit"]
    assert conn.timeout == notify.SEND_TIMEOUT


def test_smtp_port_465_is_tls_from_the_start(smtp):
    send_smtp(MailSettings("smtp.example.com", 465, None, None, "a@example.com"), EmailMessage())
    (conn,) = smtp
    assert type(conn).__name__ == "FakeSSL"
    assert conn.context is not None
    assert conn.calls == ["send", "quit"]


def test_settings_validate_the_mail_values():
    assert not make_settings().notify_configured
    assert not make_settings(smtp_host="smtp.example.com").notify_configured
    assert make_settings(**MAIL, smtp_password=" ").smtp_password is None
    assert make_settings(**MAIL).notify_configured
    with pytest.raises(ValidationError):
        make_settings(smtp_host="smtp://smtp.example.com:587", notify_from="a@example.com")
    with pytest.raises(ValidationError):
        make_settings(smtp_host="smtp.example.com", notify_from="Bot RBAC <a@example.com>")


def app_with(send, **settings):
    world = build_world()
    return build_app(
        make_settings(root_folder_id=None, allowlist_cache_ttl=0, **settings),
        world.as_user(OWNER_EMAIL),
        store=MemoryStore(),
        owner_drive_factory=lambda token: world.as_user(OWNER_EMAIL),
        oauth=FakeOAuth(),
        mail_sender=send,
    )


def call(c, tool: str, **arguments) -> dict:
    return mcp_call(c, tool, **arguments)["structuredContent"]


def test_a_refused_read_emails_the_owner_once():
    sent: list[EmailMessage] = []
    with client(app_with(sent.append, **MAIL)) as c:
        login(c)
        first = call(c, "read_file", file_id="priv-secret")
        again = call(c, "read_file", file_id="priv-secret")
    assert first["error"] == "access_required"
    assert again["request_id"] == first["request_id"]
    (msg,) = sent
    assert msg["To"] == OWNER_EMAIL
    assert first["approval_url"] in msg.get_content()
    assert "payroll" not in msg.as_string()


def test_request_access_emails_too():
    sent: list[EmailMessage] = []
    with client(app_with(sent.append, **MAIL)) as c:
        login(c)
        out = call(c, "request_access", description="the budget", reason="to add it up")
    assert out["status"] == "pending"
    (msg,) = sent
    assert out["approval_url"] in msg.get_content()
    assert "budget" not in msg.as_string()


def test_a_broken_mail_server_does_not_fail_the_tool():
    def boom(_: EmailMessage) -> None:
        raise TimeoutError

    with client(app_with(boom, **MAIL)) as c:
        login(c)
        out = call(c, "read_file", file_id="priv-secret")
    assert out["error"] == "access_required"
    assert out["approval_url"]


def test_without_a_mail_server_nothing_is_sent_or_shown():
    sent: list[EmailMessage] = []
    with client(app_with(sent.append)) as c:
        login(c)
        assert call(c, "read_file", file_id="priv-secret")["error"] == "access_required"
        assert 'id="notifications"' not in c.get("/settings").text
        assert post(c, "/settings/notifications", requests="on").status_code == 303
    assert sent == []


def test_the_settings_switch_stops_the_emails():
    sent: list[EmailMessage] = []
    with client(app_with(sent.append, **MAIL)) as c:
        login(c)
        page = c.get("/settings").text
        assert 'id="notifications"' in page
        assert 'name="requests" value="on" checked' in page
        r = post(c, "/settings/notifications")
        assert r.status_code == 303 and r.headers["location"] == "/settings#notifications"
        assert 'name="requests" value="on">' in c.get("/settings").text
        call(c, "read_file", file_id="priv-secret")
        assert sent == []
        post(c, "/settings/notifications", requests="on")
        call(c, "read_file", file_id="priv-other")
        assert "turned emails about access requests on" in c.get("/activity").text
    assert len(sent) == 1


def test_the_switch_needs_a_csrf_token():
    with client(app_with(lambda _: None, **MAIL)) as c:
        login(c)
        assert c.post("/settings/notifications", data={"requests": "on"}).status_code in (400, 403)
        assert 'name="requests" value="on" checked' in c.get("/settings").text
