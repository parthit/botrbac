"""Approving a request opens the item to the assistant that asked, and to all of them only when
the person says so. Everything that reads the Allowed list goes by that."""

import json

import pytest

from botrbac_server.audit import app_tag
from botrbac_server.auth import Principal, assistant_tag
from botrbac_server.drive_client import FOLDER_MIME
from botrbac_server.store import AllowEntry, KeptOutEntry, MemoryStore
from tests.conftest import OWNER_EMAIL
from tests.dash import BASE_URL, client, login, mcp_call, post
from tests.handoff_world import NOTES, World
from tests.test_agent_roles import role_connect, save_role
from tests.test_external_sharing import _error
from tests.test_mcp_oauth import GROK, INIT, MCP_HEADERS, connect
from tests.test_multi_user import _app, _grok, _mcp
from tests.test_onedrive import ESSAY, drive, ms_oauth  # noqa: F401
from tests.test_onedrive import allow as onedrive_allow
from tests.test_onedrive import app as onedrive_app  # noqa: F401
from tests.test_onedrive import connect as onedrive_connect
from tests.test_untrusted_input import shared  # noqa: F401

SECRET = "priv-secret"


class Two:
    """One person with two connected assistants."""

    def __init__(self, app) -> None:
        self.app = app
        self.page = client(app)
        assert login(self.page).status_code == 303
        self.ada = _grok(self.page, "Ada")
        self.bob = _grok(self.page, "Bob")

    def grant(self, name: str) -> str:
        grants = self.app.state.dashboard.mcp_oauth.list_grants(OWNER_EMAIL)
        return next(g.id for g in grants if g.client_name == name)

    def read(self, token: str, file_id: str = SECRET, **more) -> bool:
        return not _mcp(self.page, token, "read_file", file_id=file_id, **more).get("isError")

    def ask(self, token: str, file_id: str = SECRET, **more) -> str:
        return _error(_mcp(self.page, token, "read_file", file_id=file_id, **more))["approval_url"]

    def approve(self, url: str, **form) -> None:
        done = post(self.page, url.removeprefix(BASE_URL) + "/approve", **form)
        assert done.status_code == 303

    def entry(self, file_id: str = SECRET) -> AllowEntry | None:
        return self.app.state.dashboard.allowlist.get(file_id)


@pytest.fixture
def two(world, memstore, oauth) -> Two:
    return Two(_app(world, memstore, oauth))


def test_approve_opens_it_to_the_assistant_that_asked_and_no_other(two) -> None:
    assert not two.read(two.bob)
    two.approve(two.ask(two.ada))
    # One after the other on the same server: what one may open is never kept for the other.
    for _ in range(2):
        assert two.read(two.ada)
        assert not two.read(two.bob)
    assert two.entry().only == (app_tag(two.grant("Ada")),)
    page = two.page.get("/files?tab=allowed").text
    assert "Only Ada" in page and "Allow for all" in page
    assert "for the assistant that asked." in two.page.get("/activity").text


def test_the_other_choice_opens_it_to_all(two) -> None:
    two.approve(two.ask(two.ada), target_id=SECRET, who="all")
    assert two.entry().only is None
    assert two.read(two.ada) and two.read(two.bob)
    assert "data-only" not in two.page.get("/files?tab=allowed").text


@pytest.mark.parametrize("who", ["", "asker"])
def test_the_one_that_asked_is_the_default(two, who) -> None:
    two.approve(two.ask(two.ada), target_id=SECRET, who=who)
    assert two.read(two.ada) and not two.read(two.bob)


@pytest.mark.parametrize("who", ["everyone", "ALL", "bob"])
def test_a_choice_the_page_did_not_offer_approves_nothing(two, who) -> None:
    url = two.ask(two.ada)
    two.approve(url, target_id=SECRET, who=who)
    assert two.entry() is None and not two.read(two.ada) and not two.read(two.bob)
    two.approve(url, target_id=SECRET)
    assert two.read(two.ada)


def test_a_second_approval_adds_and_never_takes_away(two) -> None:
    two.approve(two.ask(two.ada))
    two.approve(two.ask(two.bob))
    assert two.read(two.ada) and two.read(two.bob)
    assert len(two.entry().only) == 2


def test_an_approval_never_narrows_what_all_of_them_have(two) -> None:
    url = two.ask(two.ada)
    post(two.page, "/grant", file_id=SECRET)
    two.approve(url)
    assert two.entry().only is None and two.read(two.bob)


def test_allow_for_all_on_the_allowed_page(two) -> None:
    two.approve(two.ask(two.ada))
    post(two.page, "/grant", file_id=SECRET)
    assert two.entry().only is None and two.read(two.bob)


def test_a_folder_opens_what_is_in_it_to_the_same_one(two) -> None:
    two.approve(two.ask(two.ada), target_id="priv")
    assert two.read(two.ada, "priv-other") and not two.read(two.bob, "priv-other")
    found = {
        name: json.dumps(_mcp(two.page, token, "list_folder"))
        for name, token in (("ada", two.ada), ("bob", two.bob))
    }
    assert '"priv"' in found["ada"].replace("\\", "") and "priv" not in found["bob"]
    search = _mcp(two.page, two.bob, "search_files", query="payroll")
    assert SECRET not in json.dumps(search)
    # Files says who has it, and can open it to the rest.
    page = two.page.get("/files?folder=priv").text
    assert "Only Ada" in page and "Allow for all" in page


def test_a_no_to_one_still_stands_when_another_gets_it(two) -> None:
    denied = two.ask(two.bob)
    post(two.page, denied.removeprefix(BASE_URL) + "/deny")
    two.approve(two.ask(two.ada))
    again = _error(_mcp(two.page, two.bob, "read_file", file_id=SECRET))
    assert again["error"] == "access_denied"


def test_connecting_again_is_another_assistant(two) -> None:
    two.approve(two.ask(two.ada))
    post(two.page, "/oauth/grants/revoke", grant_id=two.grant("Ada"))
    again = _grok(two.page, "Ada")
    assert not two.read(again)
    assert "Only an assistant you disconnected" in two.page.get("/files?tab=allowed").text


def test_a_list_from_before_stays_open_to_all_and_a_broken_one_to_nobody(two) -> None:
    post(two.page, "/grant", file_id=SECRET)
    allowlist = two.app.state.dashboard.allowlist
    old = json.loads(allowlist.get(SECRET).to_json())
    del old["only"]
    assert AllowEntry.from_json(json.dumps(old)).only is None
    for broken in ("x", 1, {}, {"a": 1}, True, [], [None, 3]):
        entry = AllowEntry.from_json(json.dumps({**old, "only": broken}))
        assert not entry.open_to("x") and not entry.open_to(None), broken


def test_items_picked_for_a_request_are_for_its_assistant(two) -> None:
    asked = _mcp(two.page, two.ada, "request_access", description="pay", reason="r")
    url = asked["structuredContent"]["approval_url"]
    rid = asked["structuredContent"]["request_id"]
    ids = [SECRET, "priv-other"]
    post(two.page, "/files/batch", action="allow", file_id=ids, request=rid, next="/files")
    two.approve(url, target_id=SECRET)
    for one in ids:
        assert two.read(two.ada, one) and not two.read(two.bob, one)
    # Decided by now: the same pick again opens nothing, to nobody.
    post(two.page, "/files/batch", action="allow", file_id="loose-doc", request=rid, next="/files")
    assert two.entry("loose-doc") is None


def test_a_file_list_is_not_a_way_around_it(two) -> None:
    two.approve(two.ask(two.ada))
    save_role(two.page, "Notes", "viewer", SECRET)
    _, token = role_connect(two.page, "notes")
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token['access_token']}"}
    assert two.page.post("/mcp/role/notes", json=INIT, headers=headers).status_code == 200
    call = {"name": "read_file", "arguments": {"file_id": SECRET}}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    answer = two.page.post("/mcp/role/notes", json=body, headers=headers).json()["result"]
    assert answer["isError"] is True


def test_an_api_token_is_an_assistant_too() -> None:
    one, other = Principal("one", "viewer"), Principal("other", "viewer")
    entry = AllowEntry("i", "n", "m", None, only=(assistant_tag(one),))
    assert entry.open_to(assistant_tag(one)) and not entry.open_to(assistant_tag(other))
    # A connected app with the token's name is somebody else.
    assert not entry.open_to(assistant_tag(Principal("one", "viewer", grant_id="g")))


def test_an_item_one_assistant_has_cannot_be_renamed_by_another(world, memstore, oauth) -> None:
    two = Two(_app(world, memstore, oauth))
    two.approve(two.ask(two.ada))
    post(two.page, "/grant", file_id="priv")
    _, token = connect(two.page, GROK, "Editor", role="editor")
    editor = token["access_token"]
    assert two.read(editor)
    refused = _mcp(two.page, editor, "rename_file", file_id=SECRET, new_name="x")
    assert refused["isError"] is True


def test_handing_work_over_does_not_open_it_to_another(world, oauth) -> None:
    w = World(world, MemoryStore(), oauth)
    path = w.ada.refused("Ada Claude", "read_file", file_id=SECRET)["approval_url"]
    post(w.ada.page, path.removeprefix(BASE_URL) + "/approve")
    w.ada.call("Ada Claude", "read_file", file_id=SECRET)
    work = {"title": "Look", "brief": "Read it.", "files": [{"id": SECRET, "may": "read"}]}
    refused = w.ada.refused("Ada Claude", "create_handoff", to="Ada Grok", **work)
    assert "not to that assistant" in refused["message"]
    # What both may open still goes.
    w.ada.call("Ada Claude", "create_handoff", to="Ada Grok", **{**work, "files": [{"id": NOTES}]})
    # And the one that may not open it cannot name it either.
    w.ada.switch("Ada Grok", handoffs=True, handoffs_send=True)
    asked = w.ada.refused("Ada Grok", "create_handoff", to="Ada Claude", **work)
    assert asked["error"] == "access_required"


def test_a_paired_person_cannot_rename_what_one_assistant_has(shared, world) -> None:  # noqa: F811
    owner, (eve, eve_token), _ = shared
    url = _error(mcp_call(owner, "read_file", file_id=NOTES))["approval_url"]
    post(owner, url.removeprefix(BASE_URL) + "/approve")
    before = world.files[NOTES].name
    out = _mcp(eve, eve_token, "rename_shared_file", owner=OWNER_EMAIL, file_id=NOTES, new_name="x")
    assert out["isError"] is True
    assert world.files[NOTES].name == before


def test_onedrive_goes_by_it_too(onedrive_app, memstore) -> None:  # noqa: F811
    two = Two(onedrive_app)
    onedrive_connect(two.page)
    where = {"service": "onedrive"}
    two.approve(two.ask(two.ada, ESSAY, **where), target_id=ESSAY)
    listed = {}
    for name, token in (("ada", two.ada), ("bob", two.bob)):
        answer = _mcp(two.page, token, "list_folder", **where)
        listed[name] = ESSAY in json.dumps(answer)
    assert listed == {"ada": True, "bob": False}
    read = {
        name: _mcp(two.page, token, "read_file", file_id=ESSAY, **where).get("isError")
        for name, token in (("ada", two.ada), ("bob", two.bob))
    }
    assert not read["ada"] and read["bob"] is True
    assert "Only Ada" in two.page.get("/files?tab=allowed").text
    onedrive_allow(two.page, ESSAY)
    assert not _mcp(two.page, two.bob, "read_file", file_id=ESSAY, **where).get("isError")


@pytest.mark.parametrize("how", ["approve", "pick"])
def test_an_item_kept_out_of_an_open_folder_opens_to_the_one_that_asked_only(two, how) -> None:
    post(two.page, "/grant", file_id="priv")
    post(two.page, "/revoke", file_id=SECRET, keep_out="1")
    assert not two.read(two.ada) and not two.read(two.bob)
    url = two.ask(two.ada)
    if how == "pick":
        rid = url.rsplit("/", 1)[1]
        post(two.page, "/files/batch", action="allow", file_id=SECRET, request=rid, next="/files")
    two.approve(url)
    assert two.read(two.ada) and not two.read(two.bob)
    # The folder and what else is in it stay as they were.
    assert two.read(two.bob, "priv-other")
    page = two.page.get(url.removeprefix(BASE_URL)).text
    assert "still kept out" not in page
    assert "Only Ada" in two.page.get("/files?folder=priv").text
    allowed = two.page.get("/files?tab=allowed").text
    assert "Only Ada" in allowed and 'id="kept-out"' not in allowed
    # Taken back, it is closed again to both, whatever the folder opens, and the page says so.
    post(two.page, "/revoke", file_id=SECRET, next="/files?tab=allowed")
    assert "still" not in two.page.get("/files?tab=allowed").text.split('class="flash', 1)[1][:300]
    assert not two.read(two.ada) and not two.read(two.bob)


def test_an_item_on_the_list_and_kept_out_opens_to_the_one_that_asked_only(two) -> None:
    # Allowed in one tab while it was being kept out in another: closed to all of them.
    two.approve(two.ask(two.ada), target_id=SECRET, who="all")
    allowlist = two.app.state.dashboard.allowlist
    allowlist.kept_out.add(KeptOutEntry(id=SECRET, name="Secret", mime_type="text/plain"))
    assert not two.read(two.bob)
    two.approve(two.ask(two.ada), target_id=SECRET)
    assert two.read(two.ada) and not two.read(two.bob)


def test_allow_for_all_opens_a_kept_out_item_to_all(two) -> None:
    post(two.page, "/grant", file_id="priv")
    post(two.page, "/revoke", file_id=SECRET, keep_out="1")
    two.approve(two.ask(two.ada))
    post(two.page, "/grant", file_id=SECRET)
    assert two.read(two.ada) and two.read(two.bob)


def test_a_kept_out_folder_opens_to_the_one_that_asked_with_what_is_in_it(two, world) -> None:
    world.add("inner", "Inner", FOLDER_MIME, ["priv"], owner=OWNER_EMAIL)
    world.add("inner-doc", "deep.txt", "text/plain", ["inner"], b"deep", owner=OWNER_EMAIL)
    post(two.page, "/grant", file_id="priv")
    post(two.page, "/revoke", file_id="inner", keep_out="1")
    two.approve(two.ask(two.ada, "inner-doc"), target_id="inner")
    assert two.read(two.ada, "inner-doc") and not two.read(two.bob, "inner-doc")
    assert "Only Ada" in two.page.get("/files?folder=inner").text


def test_ticking_a_onedrive_item_and_allow_opens_it_to_all(onedrive_app) -> None:  # noqa: F811
    two = Two(onedrive_app)
    onedrive_connect(two.page)
    two.approve(two.ask(two.ada, ESSAY, service="onedrive"), target_id=ESSAY)
    assert not two.read(two.bob, ESSAY, service="onedrive")
    post(two.page, "/onedrive/batch", action="allow", file_id=ESSAY)
    assert two.read(two.ada, ESSAY, service="onedrive")
    assert two.read(two.bob, ESSAY, service="onedrive")
