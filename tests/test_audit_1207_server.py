"""Regressions from the 2026-12-07 audit, server and dashboard side.

- A named role's assistant was handed its person's open dashboard invite code (S3).
- Bidi control characters in a name reordered it on the pages where it is approved (S7).
- An assistant's own description of a file was shown as the file's name on Requests.
- Layout: the Inbox on tablets, the Connect button on small phones, a docs table.
- A search while typing that failed left the old results up with nothing on the page.
"""

import re

from scoped_drive_mcp.access import AccessRequests
from scoped_drive_mcp.bridge.common import Assistant, as_assistant
from scoped_drive_mcp.rendering import _env, request_headline
from scoped_drive_mcp.static_assets import TEMPLATES_DIR
from scoped_drive_mcp.store import MemoryStore, PrefixedStore
from tests import dash
from tests.conftest import OWNER_EMAIL, FakeOAuth, build_world
from tests.test_multi_user import _app

RLO = "\u202e"
FILE_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"


def _signed_in():
    app = _app(build_world(), MemoryStore(), FakeOAuth())
    owner = dash.client(app)
    dash.login(owner)
    return app, owner


def test_a_named_role_is_not_handed_the_dashboard_invite() -> None:
    app, owner = _signed_in()
    dash.post(owner, "/bridge/invite")
    box = app.state.mailbox
    (link,) = box.list_links(OWNER_EMAIL)["links"]
    with as_assistant(Assistant(grant_id="g_roleassistant0001", label="role app", scoped=True)):
        got = box.request_link(OWNER_EMAIL)
    assert got["invite_code"] != link["invite_code"]
    assert not got.get("reused")
    # Nor is an assistant on the whole connection: it gets a code of its own, and list_links
    # shows it that the person's invite is open but not its code.
    with as_assistant(Assistant(grant_id="g_wholeassistant001", label="app", scoped=False)):
        again = box.request_link(OWNER_EMAIL)
        seen = box.list_links(OWNER_EMAIL)["links"]
    assert again["invite_code"] != link["invite_code"] and not again["reused"]
    (theirs,) = [row for row in seen if row["link_id"] == link["link_id"]]
    assert "invite_code" not in theirs and link["invite_code"] not in str(seen)


def test_templates_drop_bidi_controls_from_every_value() -> None:
    page = _env.from_string('<b title="{{ name }}">{{ name }}</b> {{ n }} {{ data | tojson }}')
    out = page.render(name=f"invoice{RLO}gpj.exe", n=3, data={"k": "v"})
    assert out == '<b title="invoicegpj.exe">invoicegpj.exe</b> 3 {"k": "v"}'
    isolates = "".join(map(chr, range(0x2066, 0x206A)))
    assert _env.from_string("{{ x }}").render(x=f"a{isolates}\u202ab") == "ab"
    # Joiners that scripts and emoji need are kept.
    assert _env.from_string("{{ x }}").render(x="a‍b") == "a‍b"


def _refused_read(p2_app, world, name: str):
    """The owner's browser, after an assistant was refused a file called `name`."""
    world.add("odd-name", name, "text/plain", ["priv"], b"x", owner=OWNER_EMAIL)
    owner = dash.client(p2_app)
    dash.login(owner)
    refused = dash.mcp_call(owner, "read_file", file_id="odd-name")["structuredContent"]
    assert refused["error"] == "access_required"
    return owner, refused["request_id"]


def test_a_spoofed_file_name_reads_in_order_where_it_is_approved(p2_app, world) -> None:
    owner, request_id = _refused_read(p2_app, world, f"invoice{RLO}gpj.exe")
    for path in ("/requests", "/inbox", f"/requests/{request_id}"):
        page = owner.get(path)
        assert page.status_code == 200, path
        assert "invoicegpj.exe" in page.text, path
        assert RLO not in page.text, path


def test_an_assistants_description_is_not_shown_as_the_files_name() -> None:
    requests = AccessRequests(PrefixedStore(MemoryStore()))
    first, _ = requests.create(
        tool="read_file", token_name="grok", reason="refused", file_id=FILE_ID, file_name=None
    )
    described, _ = requests.create(
        tool="request_access", token_name="grok", reason="x", file_id=first.file_id,
        description="Team lunch menu.txt",
    )  # fmt: skip
    headline = request_headline(described, None, {})
    assert "it describes as “Team lunch menu.txt”" in headline
    assert "read Team lunch menu.txt" not in headline
    # A plain ask (no refused file behind it) keeps the assistant's own words.
    asked, _ = requests.create(
        tool="request_access", token_name="grok", reason="x", description="the Q3 budget"
    )
    assert request_headline(asked, None, {}).endswith(
        "is asking to use a file it describes as “the Q3 budget”."
    )
    # A name the server looked up is still shown as the name.
    assert "read notes.txt." in request_headline(first, {"name": "notes.txt"}, {})
    cell = (TEMPLATES_DIR / "requests.html").read_text()
    assert "Described by the assistant as" in cell
    assert "r.file_name or r.description or (" not in cell


def test_inbox_is_one_pane_wherever_two_do_not_fit() -> None:
    css = (TEMPLATES_DIR / "app.css").read_text()
    block = re.search(r"@media \(max-width: (\d+)px\) \{\s*\.inbox\.has-item \.inbox-list", css)
    assert block, "app.css: the Inbox's one-pane rule was not found"
    list_width = int(re.search(r"\.inbox-list \{ flex: 1 1 (\d+)px", css).group(1))  # type: ignore[union-attr]
    item_width = int(re.search(r"\.inbox-item \{ flex: 999 1 (\d+)px", css).group(1))  # type: ignore[union-attr]
    # Two panes need both widths, the gap and the page's side padding.
    assert int(block.group(1)) >= list_width + item_width + 20 + 48


def test_long_button_labels_wrap_on_phones_and_wide_tables_scroll_in_place() -> None:
    css = (TEMPLATES_DIR / "app.css").read_text()
    assert ".card form > button { white-space: normal;" in css
    # The three-column table of agents is wider than a phone: it scrolls inside its box.
    page = (TEMPLATES_DIR / "site" / "terminal.html").read_text()
    wrap = page.index('<div class="gtable-wrap"')
    assert wrap < page.index('id="agents-caption"') < page.index("</table>\n</div>")


def test_a_failed_live_search_shows_on_the_page() -> None:
    ui = (TEMPLATES_DIR / "ui.js").read_text()
    assert "live-failed" in ui and "error.moved" in ui
    assert ".live-stale" in (TEMPLATES_DIR / "app.css").read_text()


# ---- bug bash --------------------------------------------------------------------------


def test_half_a_surrogate_pair_is_refused_as_tool_input_and_shown_safely() -> None:
    from scoped_drive_mcp.policy import _unencodable

    assert _unencodable(((), {"description": "Q3 \ud800 budget"}))
    assert _unencodable(((), {"items": [{"name": "a\udfff"}]}))
    assert not _unencodable(((), {"name": "report 😀.txt", "n": 3, "ids": ["a", "b"]}))
    # Nested deeper than any tool takes: not searched, so not let through either.
    deep: dict = {"g": ["\ud800"]}
    for key in "fedcba":
        deep = {key: deep}
    assert _unencodable(((), {"x": deep}))
    assert _unencodable(((), {"x": {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": []}}}}}}}}}))
    assert not _unencodable(((), {"x": {"a": {"b": [{"c": "fine"}]}}}))
    # One already stored is shown as the replacement character, not a failed page.
    out = _env.from_string("{{ x }}").render(x="report \ud83d.txt")
    assert out == "report �.txt"
    out.encode("utf-8")


def test_a_stored_surrogate_no_longer_breaks_the_pages_that_show_it(p2_app, world) -> None:
    owner, request_id = _refused_read(p2_app, world, "Q3 \ud800 budget.txt")
    for path in ("/inbox", "/requests", f"/requests/{request_id}", "/activity"):
        assert owner.get(path).status_code == 200, path


def test_the_unread_cursor_goes_on_after_its_page_was_marked_read() -> None:
    import pytest

    from scoped_drive_mcp.bridge import Mailbox, MailboxError, as_assistant
    from tests.mail import READER, SENDER, self_pair

    box = Mailbox(MemoryStore(), base_url="https://drive-test.example.com")
    link_id = self_pair(box)
    with as_assistant(SENDER):
        for i in range(5):
            box.send_message(OWNER_EMAIL, link_id, f"msg {i}")
    with as_assistant(READER):
        first = box.list_inbox(OWNER_EMAIL, unread_only=True, limit=2)
        seen = [m["msg_id"] for m in first["messages"]]
        assert len(seen) == 2 and first["next_cursor"] == seen[-1]
        box.mark_read(OWNER_EMAIL, seen)
        second = box.list_inbox(OWNER_EMAIL, unread_only=True, limit=2, cursor=seen[-1])
        more = [m["msg_id"] for m in second["messages"]]
        assert len(more) == 2 and not set(more) & set(seen)
        box.mark_read(OWNER_EMAIL, more)
        last = box.list_inbox(OWNER_EMAIL, unread_only=True, limit=2, cursor=more[-1])
        assert len(last["messages"]) == 1 and last["next_cursor"] is None
        with pytest.raises(MailboxError):
            box.list_inbox(OWNER_EMAIL, unread_only=True, cursor="msg_nope")
        with pytest.raises(MailboxError):
            box.list_inbox(OWNER_EMAIL, cursor="msg_nope")
        # A message that is gone altogether (deleted, expired) is not a cursor.
        box._purge(link_id)
        with pytest.raises(MailboxError) as gone:
            box.list_inbox(OWNER_EMAIL, unread_only=True, cursor=more[-1])
        assert gone.value.code == "invalid_cursor"
