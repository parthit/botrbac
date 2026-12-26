"""An assistant says what a refused Drive file is, and its approval page uses those words."""

import html
import threading
from collections.abc import Callable

import pytest

from scoped_drive_mcp.store import MemoryStore
from tests.dash import client, csrf, login, mcp_call

UNSEEN = "no-such-file-123"  # Google shows neither the file nor its name until it is picked
WORDS = "Maui & O'ahu trip itinerary"


class PausingStore(MemoryStore):
    """Runs `meanwhile` once, right after a request's record was read for the first time, as
    another server instance could. It gets a moment to finish and is not waited for longer, so
    code that holds a lock around the read and the write is not stuck here."""

    request_id = ""
    meanwhile: Callable[[], None] | None = None
    other: threading.Thread | None = None

    def get(self, key: str) -> str | None:
        value = super().get(key)
        if value and self.meanwhile and key.endswith(f"req:{self.request_id}"):
            self.other = threading.Thread(target=self.meanwhile, daemon=True)
            self.meanwhile = None
            self.other.start()
            self.other.join(0.8)
        return value


@pytest.fixture
def memstore() -> PausingStore:
    return PausingStore()


@pytest.fixture
def c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    return c


def refused(c, file_id: str = UNSEEN, role: str = "viewer") -> dict:
    payload = mcp_call(c, "read_file", role, file_id=file_id)["structuredContent"]
    assert payload["error"] == "access_required"
    return payload


def ask(c, words: str, file_id: str = UNSEEN, role: str = "viewer") -> dict:
    return mcp_call(
        c, "request_access", role, description=words, reason="You asked for it.", file_id=file_id
    )


def approval_page(c, request_id: str) -> str:
    page = c.get(f"/requests/{request_id}")
    assert page.status_code == 200
    return html.unescape(page.text)


def test_the_refusal_asks_the_assistant_to_describe_the_file(c) -> None:
    message = refused(c)["message"]
    assert "request_access" in message and "description" in message


def test_a_description_names_the_waiting_request(c) -> None:
    waiting = refused(c)["request_id"]
    assert WORDS not in approval_page(c, waiting)
    assert ask(c, WORDS)["structuredContent"]["request_id"] == waiting
    page = approval_page(c, waiting)
    assert WORDS in page and "something in your Drive" not in page


@pytest.mark.parametrize(
    ("file_id", "decision", "form", "status"),
    [
        (UNSEEN, "deny", {}, "denied"),
        ("priv-secret", "approve", {"target_id": "priv-secret"}, "approved"),
    ],
)
def test_a_decision_made_while_the_description_arrives_stands(
    c, p2_app, memstore, file_id, decision, form, status
) -> None:
    waiting = refused(c, file_id)["request_id"]
    person = client(p2_app)
    assert login(person).status_code == 303
    form = {"csrf": csrf(person, f"/requests/{waiting}"), **form}
    answers = []

    def decide() -> None:
        answers.append(person.post(f"/requests/{waiting}/{decision}", data=form))

    memstore.request_id, memstore.meanwhile = waiting, decide
    ask(c, WORDS, file_id)
    if memstore.other is None:
        decide()
    else:
        memstore.other.join(5)
    assert [a.status_code for a in answers] == [303]

    now = mcp_call(c, "check_access_request", request_id=waiting)["structuredContent"]
    assert now["status"] == status


def test_another_apps_words_are_not_shown_as_the_asking_apps(c) -> None:
    waiting = refused(c, role="viewer")["request_id"]
    ask(c, "Q3 payroll", role="editor")
    page = approval_page(c, waiting)
    # Showing them is fine if the page says whose words they are.
    assert "Q3 payroll" not in page or "editor-tok" in page
    ask(c, WORDS, role="viewer")
    assert WORDS in approval_page(c, waiting)
