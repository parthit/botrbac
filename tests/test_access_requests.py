"""access_required errors, request dedupe, approve/deny flows and the two request tools."""

import json
import re

import pytest

from scoped_drive_mcp.access import INDEX_MAX, PENDING_INDEX, REQUEST_TTL, AccessRequests
from scoped_drive_mcp.store import MemoryStore, PrefixedStore
from tests.conftest import BASE_URL, OWNER_EMAIL, FakeClock, make_settings
from tests.dash import client, login, mcp_call, post


@pytest.fixture
def c(p2_app):
    c = client(p2_app)
    login(c)
    return c


def requests_of(app) -> AccessRequests:
    return app.state.dashboard.requests


def test_access_required_shape(c) -> None:
    result = mcp_call(c, "read_file", file_id="priv-secret")
    assert result["isError"] is True
    payload = result["structuredContent"]
    assert payload["error"] == "access_required"
    assert re.fullmatch(r"[A-Za-z0-9_-]{32}", payload["request_id"])  # 192 random bits
    assert payload["approval_url"] == f"{BASE_URL}/requests/{payload['request_id']}"
    assert payload["file_id"] == "priv-secret"
    assert "approval" in payload["message"] and payload["approval_url"] in payload["message"]
    assert json.loads(result["content"][0]["text"]) == payload
    assert "TOP SECRET" not in json.dumps(result) and "payroll" not in json.dumps(result)


def test_request_record_contents(c, p2_app) -> None:
    payload = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    req = requests_of(p2_app).get(payload["request_id"])
    assert req.status == "pending"
    assert req.tool == "read_file" and req.token_name == "viewer-tok"
    assert req.file_id == "priv-secret"
    assert req.file_name == "payroll.txt"  # the signed-in user can already see it
    assert req.reason and req.created_at


def test_unknown_file_id_gets_a_link_that_names_nothing(c, p2_app) -> None:
    """Under drive.file Google answers "not found" both for a file that does not exist and
    for one the person has not picked yet, so an unknown id gets an approval link (where
    the person can pick it). The request carries no name or content for that id."""
    for tool, args in (
        ("get_metadata", {"file_id": "stray-shared"}),  # someone else's file
        ("read_file", {"file_id": "no-such-file-123"}),
    ):
        result = mcp_call(c, tool, **args)
        assert result["isError"] is True
        payload = result["structuredContent"]
        assert payload["error"] == "access_required", tool
        req = requests_of(p2_app).get(payload["request_id"])
        assert req.file_name is None
        assert "TOP SECRET" not in json.dumps(result)
    asked = mcp_call(
        c, "request_access", description="the budget", reason="r", file_id="no-such-file-123"
    )["structuredContent"]
    assert asked["status"] == "pending" and asked["approval_url"]


def test_assistant_names_a_refused_file_it_cannot_see(c, p2_app) -> None:
    """Google gives no name for a file the person has not picked, so the refusal asks the
    assistant to describe it; request_access then fills in the same waiting request and
    the approval page names the file in those words."""
    refused = mcp_call(c, "read_file", file_id="no-such-file-123")["structuredContent"]
    assert "request_access" in refused["message"] and "description" in refused["message"]
    asked = mcp_call(
        c,
        "request_access",
        description="Maui & O'ahu trip itinerary",
        reason="You asked me to check the hotel dates.",
        file_id="no-such-file-123",
    )["structuredContent"]
    assert asked["request_id"] == refused["request_id"]  # no second request
    req = requests_of(p2_app).get(refused["request_id"])
    assert req.description == "Maui & O'ahu trip itinerary" and req.tool == "read_file"
    page = c.get(f"/requests/{req.id}").text
    assert "Maui &amp; O&#39;ahu trip itinerary" in page
    assert "something in your Drive" not in page
    # A later description does not replace the first one.
    mcp_call(c, "request_access", description="other", reason="r", file_id="no-such-file-123")
    assert requests_of(p2_app).get(req.id).description == "Maui & O'ahu trip itinerary"
    # Once named, the refusal no longer asks for a description.
    again = mcp_call(c, "read_file", file_id="no-such-file-123")["structuredContent"]
    assert "request_access" not in again["message"]


def test_only_the_requesting_app_can_label_its_request(p2_app) -> None:
    reqs = requests_of(p2_app)
    req, _ = reqs.create(tool="read_file", token_name="app-a", reason="r", file_id="f1")
    reqs.create(
        tool="request_access",
        token_name="app-b",
        reason="r",
        file_id="f1",
        description="Q3 payroll",
    )
    assert reqs.get(req.id).description is None
    reqs.create(
        tool="request_access",
        token_name="app-a",
        reason="r",
        file_id="f1",
        description="Trip notes",
    )
    assert reqs.get(req.id).description == "Trip notes"


def test_a_label_never_saves_over_a_decision(p2_app, monkeypatch) -> None:
    reqs = requests_of(p2_app)
    req, _ = reqs.create(tool="read_file", token_name="app-a", reason="r", file_id="f2")
    stale = reqs.get(req.id)
    reqs.decide(stale, "denied")
    # pending_for may still hand back the copy read before the decision
    monkeypatch.setattr(reqs, "pending_for", lambda *_: req)
    reqs.create(
        tool="request_access",
        token_name="app-a",
        reason="r",
        file_id="f2",
        description="Trip notes",
    )
    assert reqs.get(req.id).status == "denied" and reqs.get(req.id).description is None


def test_transient_drive_error_still_files_a_request(c, p2_app, monkeypatch) -> None:
    from tests.fake_drive import FakeDrive

    real = FakeDrive.get_file

    def flaky(self, file_id, fields):
        if file_id == "priv-secret" and fields == "id,name,trashed":
            raise RuntimeError("drive 503")
        return real(self, file_id, fields)

    monkeypatch.setattr(FakeDrive, "get_file", flaky)
    payload = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    assert payload["error"] == "access_required"
    assert requests_of(p2_app).get(payload["request_id"]).file_name is None


def test_pending_requests_are_deduped(c, p2_app) -> None:
    first = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    again = mcp_call(c, "get_metadata", file_id="priv-secret")["structuredContent"]
    assert first["request_id"] == again["request_id"]
    other = mcp_call(c, "read_file", file_id="priv-other")["structuredContent"]
    assert other["request_id"] != first["request_id"]
    assert len(requests_of(p2_app).recent()) == 2


def test_every_denying_tool_creates_a_request(c) -> None:
    calls = [
        ("list_folder", "viewer", {"folder_id": "priv"}),
        ("create_folder", "editor", {"name": "x", "parent_id": "priv"}),
        ("update_file_content", "editor", {"file_id": "priv-other", "content": "x"}),
        ("rename_file", "editor", {"file_id": "loose-two", "new_name": "x"}),
        ("trash_file", "admin", {"file_id": "loose-doc"}),
    ]
    for tool, role, args in calls:
        result = mcp_call(c, tool, role, **args)
        assert result["structuredContent"]["error"] == "access_required", tool


def test_refusals_that_approval_cannot_fix_file_no_request(c, p2_app) -> None:
    """A role denial, a malformed id, a Drive alias (root, appDataFolder) and a protected
    allowlisted item are refused outright: approving a request would not help."""
    post(c, "/grant", file_id="proj")
    calls = [
        ("trash_file", "viewer", {"file_id": "priv-secret"}, "Permission denied"),
        ("read_file", "viewer", {"file_id": "bad id!"}, "Invalid input"),
        ("read_file", "viewer", {"file_id": "root"}, "Invalid input"),
        ("read_file", "viewer", {"file_id": "appDataFolder"}, "Invalid input"),
        ("rename_file", "editor", {"file_id": "proj", "new_name": "x"}, "Forbidden"),
    ]
    for tool, role, args, text in calls:
        result = mcp_call(c, tool, role, **args)
        assert result["isError"] and text in result["content"][0]["text"], (tool, args)
    assert requests_of(p2_app).recent() == []


def test_offering_a_folder_names_what_was_denied_inside_it(c, p2_app, world) -> None:
    def ask(file_id: str) -> str:
        payload = mcp_call(c, "read_file", file_id=file_id)["structuredContent"]
        return str(payload["approval_url"].removeprefix(BASE_URL))

    first = ask("priv-secret")
    page = c.get(first).text
    assert "Everything in it, now and later." in page and 'id="denied-inside"' not in page
    post(c, f"{first}/deny")
    world.add("priv-other", "other.txt", "text/plain", ["priv"], owner=OWNER_EMAIL)
    page = c.get(ask("priv-other")).text
    assert "payroll.txt”, which you denied before." in page


def test_a_request_says_when_an_allowed_folder_already_opens_its_file(c, p2_app) -> None:
    payload = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    path = payload["approval_url"].removeprefix(BASE_URL)
    assert 'id="request-open"' not in c.get(path).text
    post(c, "/grant", file_id="priv")
    assert not mcp_call(c, "read_file", file_id="priv-secret").get("isError")
    assert 'id="request-open"' in c.get(path).text
    # Denying closes nothing that a folder opens, and says so.
    post(c, f"{path}/deny")
    assert "assistants can still open this" in c.get(path).text
    assert not mcp_call(c, "read_file", file_id="priv-secret").get("isError")


def test_allowing_a_folder_on_files_names_what_was_denied_inside_it(c) -> None:
    payload = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    post(c, payload["approval_url"].removeprefix(BASE_URL) + "/deny")
    post(c, "/grant", file_id="priv")
    page = c.get("/files?tab=allowed").text
    assert "payroll.txt”, which you denied before." in page


def test_approve_item_then_retry_then_revoke(c, p2_app, world) -> None:
    payload = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    path = payload["approval_url"].removeprefix(BASE_URL)
    page = c.get(path)
    assert page.status_code == 200
    assert "payroll.txt" in page.text and "viewer-tok" in page.text and "read_file" in page.text
    assert "Allow just this item" in page.text and "Allow its whole folder" in page.text

    r = post(c, f"{path}/approve", target_id="priv-secret")
    assert r.status_code == 303
    assert [p["emailAddress"] for p in world.files["priv-secret"].permissions] == []
    assert world.files["priv"].permissions == []

    result = mcp_call(c, "read_file", file_id="priv-secret")
    assert result["isError"] is False
    assert result["structuredContent"]["content"] == "TOP SECRET payroll"
    status = mcp_call(c, "check_access_request", request_id=payload["request_id"])
    assert status["structuredContent"]["status"] == "approved"
    assert status["structuredContent"]["granted_id"] == "priv-secret"
    # the sibling was not shared
    assert mcp_call(c, "read_file", file_id="priv-other")["isError"] is True

    entry = p2_app.state.dashboard.allowlist.get("priv-secret")
    assert entry.request_id == payload["request_id"]
    post(c, "/revoke", file_id="priv-secret")
    result = mcp_call(c, "read_file", file_id="priv-secret")
    new = result["structuredContent"]
    assert new["error"] == "access_required"
    assert new["request_id"] != payload["request_id"]  # the old one is no longer pending


def test_approve_parent_folder(c, world) -> None:
    payload = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    path = payload["approval_url"].removeprefix(BASE_URL)
    post(c, f"{path}/approve", target_id="priv")
    assert [p["emailAddress"] for p in world.files["priv"].permissions] == []
    assert mcp_call(c, "read_file", file_id="priv-secret")["isError"] is False
    assert mcp_call(c, "read_file", file_id="priv-other")["isError"] is False
    # The assistant is told which item was allowed, and how to look inside a folder.
    status = mcp_call(c, "check_access_request", request_id=payload["request_id"])
    status = status["structuredContent"]
    assert status["granted_name"] == "Private"
    assert "\u201cPrivate\u201d (id priv)" in status["message"]
    assert "list_folder" in status["message"]


def test_approve_rejects_other_targets(c, world, p2_app) -> None:
    payload = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    path = payload["approval_url"].removeprefix(BASE_URL)
    post(c, f"{path}/approve", target_id="proj")
    assert world.files["proj"].permissions == []
    assert requests_of(p2_app).get(payload["request_id"]).status == "pending"
    assert "Pick the requested item" in c.get(path).text


def test_substitute_item_when_the_requested_file_is_not_in_the_owners_drive(
    c, world, p2_app
) -> None:
    # A request saved before read_file stopped filing them for unknown ids.
    req, _ = requests_of(p2_app).create(
        tool="get_metadata", token_name="viewer-tok", reason="r", file_id="stray-shared"
    )
    path = f"/requests/{req.id}"
    page = c.get(path).text
    assert "Bot RBAC can\u2019t open this file yet" in page
    assert "pick it from Files" in page and "Allow just this item" not in page
    assert "Deny" in page
    # No picker on this server: the page says so instead of showing a dead button.
    assert "Sign in again" not in page and 'id="pick-drive"' not in page
    assert "GOOGLE_PICKER_API_KEY" in page
    assert "could not open that file" not in page
    listing = c.get("/requests").text
    assert ">Review<" in listing
    post(c, f"{path}/approve", target_id="loose-two")
    assert [p["emailAddress"] for p in world.files["loose-two"].permissions] == []
    status = mcp_call(c, "check_access_request", request_id=req.id)
    assert status["structuredContent"]["granted_id"] == "loose-two"
    assert status["structuredContent"]["granted_name"] == "Second memo"
    assert "\u201cSecond memo\u201d (id loose-two)" in status["structuredContent"]["message"]


def test_my_drive_root_itself_cannot_be_approved(c, world, p2_app) -> None:
    payload = mcp_call(c, "read_file", file_id="owner-root")["structuredContent"]
    path = payload["approval_url"].removeprefix(BASE_URL)
    page = c.get(path).text
    assert "Allow just this item" not in page and "pick a different item" in page
    assert "whole My Drive can’t be allowed" in page
    assert "isn't in your Drive" not in page
    post(c, f"{path}/approve", target_id="owner-root")
    assert p2_app.state.dashboard.allowlist.entries() == {}
    assert requests_of(p2_app).get(payload["request_id"]).status == "pending"
    assert "whole My Drive" in c.get(path).text
    post(c, f"{path}/approve", target_id="proj")
    assert [p["emailAddress"] for p in world.files["proj"].permissions] == []


def test_my_drive_root_is_not_offered(c) -> None:
    payload = mcp_call(c, "read_file", file_id="loose-doc")["structuredContent"]
    page = c.get(payload["approval_url"].removeprefix(BASE_URL)).text
    assert "Allow just this item" in page and "its whole folder" not in page


def test_deny_flow(c, world, p2_app) -> None:
    payload = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    path = payload["approval_url"].removeprefix(BASE_URL)
    assert post(c, f"{path}/deny").status_code == 303
    assert world.files["priv-secret"].permissions == []
    status = mcp_call(c, "check_access_request", request_id=payload["request_id"])
    assert status["structuredContent"]["status"] == "denied"
    assert mcp_call(c, "read_file", file_id="priv-secret")["isError"] is True
    # a decided request cannot be approved afterwards
    post(c, f"{path}/approve", target_id="priv-secret")
    assert world.files["priv-secret"].permissions == []
    assert requests_of(p2_app).get(payload["request_id"]).status == "denied"


def test_approval_needs_owner_and_csrf(p2_app, world) -> None:
    owner = client(p2_app)
    login(owner)
    payload = mcp_call(owner, "read_file", file_id="priv-secret")["structuredContent"]
    path = payload["approval_url"].removeprefix(BASE_URL)
    stranger = client(p2_app)
    assert stranger.get(path).status_code == 303
    assert stranger.post(f"{path}/approve", data={"target_id": "priv-secret"}).status_code == 403
    assert owner.post(f"{path}/approve", data={"target_id": "priv-secret"}).status_code == 403
    assert world.files["priv-secret"].permissions == []


def test_request_access_tool_without_file_id(c, p2_app, world) -> None:
    result = mcp_call(
        c, "request_access", description="the Q3 memo", reason="the user asked for a summary"
    )
    assert result["isError"] is False
    out = result["structuredContent"]
    assert out["status"] == "pending" and out["approval_url"].endswith(out["request_id"])
    req = requests_of(p2_app).get(out["request_id"])
    assert req.description == "the Q3 memo" and req.file_id is None
    assert req.tool == "request_access" and req.token_name == "viewer-tok"

    path = out["approval_url"].removeprefix(BASE_URL)
    page = c.get(path).text
    assert "the Q3 memo" in page and "Pick an item" in page
    picker = c.get(f"/files?request={out['request_id']}").text
    assert "Allow for this request" in picker
    post(c, f"{path}/approve", target_id="loose-two")
    assert [p["emailAddress"] for p in world.files["loose-two"].permissions] == []
    status = mcp_call(c, "check_access_request", request_id=out["request_id"])
    assert status["structuredContent"]["granted_id"] == "loose-two"
    assert mcp_call(c, "read_file", file_id="loose-two")["isError"] is False


def test_request_access_tool_with_file_id(c, p2_app) -> None:
    auto = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    out = mcp_call(c, "request_access", description="payroll", reason="r", file_id="priv-secret")[
        "structuredContent"
    ]
    assert out["request_id"] == auto["request_id"]  # deduped with the automatic request
    post(c, "/grant", file_id="loose-doc")
    out = mcp_call(c, "request_access", description="memo", reason="r", file_id="loose-doc")
    assert out["structuredContent"]["status"] == "already_allowed"


@pytest.mark.parametrize(
    "args",
    [
        {"description": "", "reason": "r"},
        {"description": "d", "reason": "  "},
        {"description": "x" * 501, "reason": "r"},
        {"description": "d", "reason": "r", "file_id": "bad id"},
    ],
)
def test_request_access_validation(c, args) -> None:
    result = mcp_call(c, "request_access", **args)
    assert result["isError"] and "Invalid input" in result["content"][0]["text"]


def test_check_access_request_tool(c) -> None:
    out = mcp_call(c, "check_access_request", request_id="A" * 32)["structuredContent"]
    assert out["status"] == "not_found"
    result = mcp_call(c, "check_access_request", request_id="../../etc")
    assert result["isError"] and "Invalid input" in result["content"][0]["text"]
    pending = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    out = mcp_call(c, "check_access_request", request_id=pending["request_id"])
    assert out["structuredContent"]["status"] == "pending"
    assert out["structuredContent"]["approval_url"] == pending["approval_url"]


def test_requests_page_lists_pending_and_decided(c) -> None:
    a = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    mcp_call(c, "read_file", file_id="priv-other")
    post(c, f"/requests/{a['request_id']}/deny")
    page = c.get("/requests").text
    # The pending row sits under "Waiting for you", which already says its status, so it has
    # no pill; the nav shows a count badge. The denied row is the bad pill.
    waiting = page.split("<h2>Waiting for you</h2>", 1)[1].split("<h2>Recent decisions</h2>", 1)[0]
    assert "priv-other" in waiting or "/approve" in waiting
    assert 'class="pill pending"' not in page and page.count('class="pill bad"') == 1
    assert page.count("<th>Status</th>") == 1  # only on Recent decisions
    assert 'aria-label="1 waiting"' in page


def test_pending_count_reads_waiting_ids_not_the_history() -> None:
    reqs = AccessRequests(MemoryStore())
    for i in range(15):
        req, _ = reqs.create(tool="read_file", token_name="t", reason="r", file_id=f"f{i}")
        reqs.decide(req, "denied")
    live, _ = reqs.create(tool="read_file", token_name="t", reason="r", file_id="live")
    assert reqs.pending_count() == 1

    reads: list[str] = []
    original = reqs.store.get

    def spy(key: str) -> str | None:
        reads.append(key)
        return original(key)

    reqs.store.get = spy
    assert reqs.pending_count() == 1
    assert [key for key in reads if key.startswith("req:")] == [f"req:{live.id}"]

    reqs.store.get = original
    reqs.decide(reqs.get(live.id), "denied")
    reads.clear()
    reqs.store.get = spy
    assert reqs.pending_count() == 0
    assert not any(key.startswith("req:") for key in reads)


def test_pending_backfill_includes_requests_older_than_the_newest_page() -> None:
    store = MemoryStore()
    reqs = AccessRequests(store)
    older, _ = reqs.create(tool="read_file", token_name="t", reason="r", file_id="older")
    for i in range(100):
        req, _ = reqs.create(tool="read_file", token_name="t", reason="r", file_id=f"n{i}")
        reqs.decide(req, "denied")
    assert older.id not in {item.id for item in reqs.recent(100)}
    # A missing waiting list is rebuilt from the whole history, not just the newest page.
    store.delete(PENDING_INDEX)
    store.delete("requests:pending_ready")
    assert reqs.pending_count() == 1
    assert store.lrange(PENDING_INDEX, 0, -1) == [older.id]


def test_requests_expire_after_7_days() -> None:
    clock = FakeClock()
    reqs = AccessRequests(PrefixedStore(MemoryStore(clock=clock)))
    req, created = reqs.create(tool="read_file", token_name="t", reason="r", file_id="f1")
    assert created and reqs.get(req.id) is not None
    clock.advance(REQUEST_TTL - 10)
    assert reqs.create(tool="read_file", token_name="t", reason="r", file_id="f1")[0].id == req.id
    clock.advance(20)
    assert reqs.get(req.id) is None
    assert reqs.recent() == []
    again, created = reqs.create(tool="read_file", token_name="t", reason="r", file_id="f1")
    assert created and again.id != req.id


def test_no_access_service_without_base_url(world) -> None:
    from scoped_drive_mcp.server import build_app

    app = build_app(
        make_settings(root_folder_id=None, app_base_url=None),
        world.as_user(OWNER_EMAIL),
        store=MemoryStore(),
    )
    c = client(app)
    result = mcp_call(c, "read_file", file_id="priv-secret")
    assert result["isError"] and "Forbidden" in result["content"][0]["text"]
    result = mcp_call(c, "request_access", description="d", reason="r")
    assert result["isError"] and "not set up on this server" in result["content"][0]["text"]


def test_waiting_list_is_capped_like_the_history(memstore) -> None:
    requests = AccessRequests(memstore)
    for n in range(INDEX_MAX + 20):
        requests.create(tool="request_access", token_name="t", reason=None, description=f"item {n}")
    assert len(memstore.lrange(PENDING_INDEX, 0, -1)) == INDEX_MAX
    assert requests.pending_count() == INDEX_MAX


def test_request_page_says_reconnect_when_google_ended_the_connection(
    c, p2_app, monkeypatch
) -> None:
    """Reloading never brings an ended connection back, so the page must not suggest it."""
    from google.auth.exceptions import RefreshError

    from tests.fake_drive import FakeDrive

    rid = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]["request_id"]

    def ended(self, *args, **kwargs):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(FakeDrive, "get_file", ended)
    page = c.get(f"/requests/{rid}")
    assert page.status_code == 200
    assert 'id="drive-ended"' in page.text and "/connections#services" in page.text
    assert "Reload the page to try again" not in page.text
    assert "invalid_grant" not in page.text

    def busy(self, *args, **kwargs):
        raise RefreshError("Internal Error", retryable=True)

    monkeypatch.setattr(FakeDrive, "get_file", busy)
    page = c.get(f"/requests/{rid}")
    assert 'id="drive-ended"' not in page.text and "Reload the page to try again" in page.text
