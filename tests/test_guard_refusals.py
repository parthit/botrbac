"""The allowlist and role guards where they refuse, give up, or meet something broken.

Three layers: the scope walk (`ScopeGuard`), the wrapper every tool runs under (`require`), and
access requests (`AccessService`). Each test asks what the assistant gets back and what was
filed for the owner, in the cases where the safe answer is "no": a walk that hits its cap, a
handler that fails while refusing, an id of the wrong shape, an owner who already said no.
"""

import json
from typing import Any

import pytest
from mcp.types import CallToolResult

from scoped_drive_mcp.access import DENIED, PENDING, AccessRequests, AccessService
from scoped_drive_mcp.auth import Principal, current_principal
from scoped_drive_mcp.config import Role
from scoped_drive_mcp.drive_client import FOLDER_MIME
from scoped_drive_mcp.notion.client import NotionApiError
from scoped_drive_mcp.onedrive.client import OneDriveApiError
from scoped_drive_mcp.policy import CodedToolError, PayloadToolError, require
from scoped_drive_mcp.scope import (
    ForbiddenError,
    InvalidInputError,
    OutOfScopeError,
    ScopeGuard,
    TrashedError,
)
from scoped_drive_mcp.store import MemoryStore, PrefixedStore
from scoped_drive_mcp.twitter.client import TwitterApiError
from tests.conftest import BASE_URL, ROOT, FakeClock, build_tree
from tests.fake_drive import FakeDrive

APP = "oauth:Grok"
ITEM = "01ABCDEF2345GHIJKL"  # shaped like a OneDrive item id


# ---- the scope walk --------------------------------------------------------------------


def tree() -> FakeDrive:
    d = build_tree()
    d.add("bin", "Old", FOLDER_MIME, [ROOT], trashed=True)
    d.add("in-bin", "plan kept in a trashed folder.txt", "text/plain", ["bin"], b"plan")
    for i in range(6):
        d.add(f"far-{i}", f"Far {i}", FOLDER_MIME, [])
    d.add("wide", "plan wide.txt", "text/plain", [f"far-{i}" for i in range(6)] + ["sub-a"], b"x")
    return d


def guard_over(drive: FakeDrive, root: str = ROOT, **caps: Any) -> ScopeGuard:
    return ScopeGuard(drive, root, ttl=60, clock=FakeClock(), **caps)


def test_a_walk_that_runs_out_of_lookups_refuses_what_a_longer_walk_would_allow() -> None:
    drive = tree()
    assert guard_over(drive).is_in_scope("wide")  # one of its seven parents is allowed
    capped = guard_over(drive, max_lookups=3)
    with pytest.raises(OutOfScopeError):
        capped.assert_in_scope("wide")
    assert capped.is_in_scope("notes-txt")  # the cap is per walk, not a broken guard


def test_nothing_is_reachable_through_a_trashed_folder() -> None:
    guard = guard_over(tree())
    with pytest.raises(OutOfScopeError):
        guard.assert_in_scope("in-bin")
    assert guard.parent_in_scope("bin") is False
    with pytest.raises(TrashedError):
        guard.assert_in_scope("bin")
    assert guard.trashed_in_scope("bin") is True
    assert guard.trashed_in_scope("trashed-txt") is True


def test_trashed_in_scope_is_only_for_items_that_are_both() -> None:
    guard = guard_over(tree())
    for file_id in ("notes-txt", "outside-file", "does-not-exist", "root", "not an id"):
        assert guard.trashed_in_scope(file_id) is False


def test_only_folders_inside_the_allowlist_are_named_as_parents() -> None:
    guard = guard_over(tree())
    assert guard.parent_in_scope(ROOT) is True and guard.parent_in_scope("sub-a-deep") is True
    for parent in ("outside-folder", "bot-my-drive-root", "missing-parent", "cycle-a", "far-0"):
        assert guard.parent_in_scope(parent) is False


def test_an_allowed_folder_drive_does_not_show_still_covers_what_names_it_as_parent() -> None:
    """The owner chose the id. Not being able to look it up is not evidence it is trashed."""
    guard = guard_over(tree(), root="missing-parent")
    assert guard.assert_in_scope("dangling-file").id == "dangling-file"
    assert guard.parent_in_scope("missing-parent") is True
    assert guard.is_in_scope("notes-txt") is False


def test_a_folder_that_holds_an_allowed_item_cannot_be_trashed() -> None:
    drive = tree()
    guard = guard_over(drive)
    with pytest.raises(ForbiddenError):
        guard.assert_not_above_allowed(ROOT)  # the allowed item itself
    with pytest.raises(ForbiddenError):
        guard.assert_not_above_allowed("bot-my-drive-root")  # its parent
    with pytest.raises(InvalidInputError):
        guard.assert_not_above_allowed("root")
    for elsewhere in ("sub-a", "outside-folder", "far-0"):
        guard.assert_not_above_allowed(elsewhere)  # no refusal
    # A walk that cannot finish refuses: nobody can say the folder holds nothing allowed.
    with pytest.raises(ForbiddenError):
        guard_over(drive, max_lookups=0).assert_not_above_allowed("sub-a")
    with pytest.raises(ForbiddenError):
        guard_over(drive, root="sub-a-deep", max_depth=1).assert_not_above_allowed("far-0")


def test_an_allowed_item_whose_parent_cannot_be_seen_protects_nothing_above_it() -> None:
    guard = guard_over(tree(), root="dangling-file")
    guard.assert_not_above_allowed("outside-folder")
    guard.assert_not_above_allowed("sub-a")
    with pytest.raises(ForbiddenError):
        guard.assert_not_above_allowed("dangling-file")


def test_the_folder_cap_stops_the_tree_walk_and_says_so() -> None:
    drive = tree()
    whole = guard_over(drive)
    assert set(whole.folders_in_scope()) == {ROOT, "sub-a", "sub-a-deep"}
    assert whole.folder_cap_reached() is False
    for cap in (1, 2):
        capped = guard_over(drive, max_folders=cap)
        folders = capped.folders_in_scope()
        assert len(folders) == cap and folders[0] == ROOT
        assert capped.folder_cap_reached() is True
    assert "bin" not in whole.folders_in_scope()  # a trashed folder is not searched


class PagedDrive(FakeDrive):
    """Drive answering a search one result per page, with a row that has no id among them."""

    def list_files(self, q: str, **kwargs: Any) -> dict[str, Any]:
        if "contains" not in q:
            return super().list_files(q, **kwargs)
        kwargs.pop("page_size", None)
        token = kwargs.pop("page_token", None)
        everything = super().list_files(q, page_size=1000, **kwargs)["files"]
        at = int(token or 0)
        page: dict[str, Any] = {"files": [{"name": "plan with no id"}, *everything[at : at + 1]]}
        if at + 1 < len(everything):
            page["nextPageToken"] = str(at + 1)
        return page


def test_search_keeps_only_in_scope_results_across_pages_and_ignores_rows_without_an_id() -> None:
    drive = PagedDrive()
    drive.files = tree().files
    guard = guard_over(drive)
    found = guard.search("plan", 50, fields="id,name")
    ids = {f["id"] for f in found}
    assert {"notes-txt", "doc-deep", "multi-parent", "wide"} <= ids
    assert all("id" in f for f in found) and len(ids) == len(found)
    assert not ids & {"outside-file", "cycle-file", "orphan-file", "trashed-txt", "in-bin"}
    assert len(guard.search("plan", 2, fields="id")) == 2


# ---- the wrapper around every tool -----------------------------------------------------


def as_caller(role: Role = Role.ADMIN, **more: Any) -> Any:
    return current_principal.set(Principal(token_name=APP, role=role, **more))


async def refused(call: Any) -> CodedToolError:
    with pytest.raises(CodedToolError) as raised:
        await call
    return raised.value


def payload_of(result: Any) -> dict[str, Any]:
    assert isinstance(result, CallToolResult) and result.isError is True
    assert result.structuredContent is not None
    return result.structuredContent


@pytest.mark.anyio
async def test_a_caller_the_role_check_does_not_pass_never_reaches_the_tool() -> None:
    ran: list[str] = []

    @require("trash_file")
    async def trash_file(file_id: str) -> str:
        ran.append(file_id)
        return "trashed"

    assert current_principal.get() is None
    assert (await refused(trash_file(file_id="notes-txt"))).code == "permission_denied"
    for principal in (
        {"role": Role.VIEWER},
        {"role": Role.ADMIN, "tools_off": frozenset({"trash_file"})},
        {"role": Role.ADMIN, "bound_role": "research"},  # off the address it was approved for
        {"role": Role.ADMIN, "bound_role": "research", "agent_role": "other"},
    ):
        token = as_caller(**principal)
        try:
            assert (await refused(trash_file(file_id="notes-txt"))).code == "permission_denied"
        finally:
            current_principal.reset(token)
    assert ran == []
    token = as_caller()
    try:
        assert await trash_file(file_id="notes-txt") == "trashed"
    finally:
        current_principal.reset(token)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "arguments",
    [
        {"name": "half \ud83d of a pair"},
        {"name": "fine", "tags": ["ok", "\udc00"]},
        {"name": "fine", "meta": {"\ud800": "key"}},
        {"name": "fine", "meta": {"a": ("b", {"c": "\udfff"})}},
        {"name": "fine", "meta": [[[[[[[[[["too deep to search"]]]]]]]]]]},
    ],
)
async def test_text_that_cannot_be_stored_is_refused_before_the_tool_runs(
    arguments: dict[str, Any],
) -> None:
    ran: list[Any] = []

    @require("create_folder")
    async def create_folder(name: str, tags: Any = None, meta: Any = None) -> str:
        ran.append(name)
        return "made"

    token = as_caller()
    try:
        error = await refused(create_folder(**arguments))
        assert error.code == "invalid_input" and ran == []
        assert await create_folder(name="fine \U0001f600", meta={"a": [1, None, 2.5]}) == "made"
    finally:
        current_principal.reset(token)


@pytest.mark.anyio
async def test_a_scope_refusal_stays_a_refusal_when_the_request_cannot_be_filed() -> None:
    asked: list[tuple[str, str, str | None]] = []

    def filing_fails(file_id: str, tool: str, token_name: str | None) -> dict[str, Any]:
        asked.append((file_id, tool, token_name))
        raise RuntimeError("store unavailable")

    @require("read_file", on_scope_denied=filing_fails)
    async def read_file(file_id: str) -> str:
        raise OutOfScopeError(file_id)

    @require("read_file")
    async def read_file_plain(file_id: str) -> str:
        raise OutOfScopeError(file_id)

    token = as_caller(Role.VIEWER)
    try:
        error = await refused(read_file(file_id="outside-file"))
        assert error.code == "forbidden" and "store unavailable" not in str(error)
        assert asked == [("outside-file", "read_file", APP)]
        assert (await refused(read_file_plain(file_id="outside-file"))).code == "forbidden"
    finally:
        current_principal.reset(token)


@pytest.mark.anyio
async def test_a_scope_refusal_carries_the_owners_approval_link_when_one_was_filed() -> None:
    def filed(file_id: str, tool: str, token_name: str | None) -> dict[str, Any]:
        return {"error": "access_required", "file_id": file_id, "approval_url": "https://x/y"}

    @require("read_file", on_scope_denied=filed)
    async def read_file(file_id: str) -> str:
        raise OutOfScopeError(file_id)

    @require("read_file", on_scope_denied=filed)
    async def read_trashed(file_id: str) -> str:
        raise TrashedError(file_id)

    token = as_caller(Role.VIEWER)
    try:
        payload = payload_of(await read_file(file_id="outside-file"))
        assert payload["error"] == "access_required" and payload["file_id"] == "outside-file"
        # In the trash: approving would not help, so no link is offered.
        assert (await refused(read_trashed(file_id="trashed-txt"))).code == "trashed"
    finally:
        current_principal.reset(token)


@pytest.mark.anyio
async def test_a_onedrive_refusal_files_a_request_only_for_a_plain_connection() -> None:
    asked: list[str] = []
    answer: list[Any] = [None]

    def on_denied(item_id: str, tool: str, token_name: str | None) -> dict[str, Any] | None:
        asked.append(item_id)
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]

    @require("onedrive_read_file", on_onedrive_denied=on_denied)
    async def onedrive_read_file(
        file_id: str | None = None, error: str = "onedrive_not_allowed"
    ) -> str:
        payload = {"error": error, "message": "refused"}
        if file_id:
            payload["file_id"] = file_id
        raise PayloadToolError(payload)

    token = as_caller()
    try:
        # Nothing filed (handler declines), or filing failed: the refusal is unchanged.
        for outcome in (None, RuntimeError("store unavailable")):
            answer[0] = outcome
            payload = payload_of(await onedrive_read_file(file_id=ITEM))
            assert payload == {
                "error": "onedrive_not_allowed",
                "message": "refused",
                "file_id": ITEM,
                "retryable": False,
                "action": "tell_human",
            }
        answer[0] = {"error": "access_required", "approval_url": "https://x/y"}
        assert payload_of(await onedrive_read_file(file_id=ITEM))["error"] == "access_required"
        assert asked == [ITEM] * 3
        # No item named, or another error: there is nothing to ask the owner for.
        assert payload_of(await onedrive_read_file())["error"] == "onedrive_not_allowed"
        assert payload_of(await onedrive_read_file(file_id=ITEM, error="too_large"))["error"] == (
            "too_large"
        )
        assert asked == [ITEM] * 3
    finally:
        current_principal.reset(token)
    # Through a named role no request is filed: the role's list is the owner's decision.
    token = as_caller(agent_role="research")
    try:
        result = await onedrive_read_file(file_id=ITEM)
        if isinstance(result, CallToolResult):
            assert payload_of(result)["error"] == "onedrive_not_allowed"
    except CodedToolError as exc:
        assert exc.code == "permission_denied"
    finally:
        current_principal.reset(token)
    assert asked == [ITEM] * 3


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "code", "retryable"),
    [
        (NotionApiError(400, "validation_error"), "notion_unsupported", False),
        (NotionApiError(502, "bad_gateway"), "upstream_error", True),
        (OneDriveApiError(503, "serviceNotAvailable"), "upstream_error", True),
        (TwitterApiError(500, "secret-detail"), "upstream_error", True),
        (ForbiddenError("this item cannot be renamed"), "forbidden", False),
        (InvalidInputError("file_id must be a Google Drive ID"), "invalid_input", False),
    ],
)
async def test_an_upstream_failure_becomes_a_coded_error_without_the_upstream_detail(
    failure: Exception, code: str, retryable: bool
) -> None:
    @require("read_file")
    async def read_file(file_id: str) -> str:
        raise failure

    token = as_caller()
    try:
        error = await refused(read_file(file_id="notes-txt"))
    finally:
        current_principal.reset(token)
    assert (error.code, error.retryable) == (code, retryable)
    assert error.payload()["error"] == code
    for detail in ("secret-detail", "bad_gateway", "serviceNotAvailable"):
        assert detail not in str(error)


def test_a_tool_that_is_in_no_roles_list_cannot_be_wrapped() -> None:
    with pytest.raises(ValueError, match="not in the role map"):
        require("format_the_disk")


# ---- access requests -------------------------------------------------------------------


@pytest.fixture
def requests() -> AccessRequests:
    return AccessRequests(PrefixedStore(MemoryStore()))


def service_for(requests: AccessRequests, **options: Any) -> AccessService:
    return AccessService(requests, BASE_URL, guard_over(tree()), lambda file_id: None, **options)


def waiting(requests: AccessRequests) -> int:
    return requests.pending_from(APP)


@pytest.mark.parametrize(
    ("description", "reason"),
    [
        ("", "to answer a question"),
        ("   ", "to answer a question"),
        (None, "to answer a question"),
        ("the budget sheet", ""),
        ("the budget sheet", None),
        (5, "to answer a question"),
        ("the budget sheet", ["a", "list"]),
    ],
)
def test_a_request_without_words_for_the_owner_is_not_filed(
    requests: AccessRequests, description: Any, reason: Any
) -> None:
    access = service_for(requests)
    with pytest.raises(InvalidInputError):
        access.request_access(description, reason, None, token_name=APP)
    assert waiting(requests) == 0 and requests.recent() == []


@pytest.mark.parametrize("service", ["dropbox", "", "ONEDRIVE", "Google Drive", None])
def test_a_request_for_a_service_that_does_not_exist_is_not_filed(
    requests: AccessRequests, service: Any
) -> None:
    access = service_for(requests, onedrive_allowed=lambda item: False)
    with pytest.raises(InvalidInputError):
        access.request_access("the sheet", "to read it", None, token_name=APP, service=service)
    assert waiting(requests) == 0


def test_a_malformed_or_trashed_drive_id_gets_no_request(requests: AccessRequests) -> None:
    access = service_for(requests)
    for bad in ("root", "not an id", "../etc"):
        with pytest.raises(InvalidInputError):
            access.request_access("the sheet", "to read it", bad, token_name=APP)
    with pytest.raises(TrashedError):
        access.request_access("the old plan", "to read it", "trashed-txt", token_name=APP)
    allowed = access.request_access("notes", "to read them", "notes-txt", token_name=APP)
    assert allowed["status"] == "already_allowed"
    assert waiting(requests) == 0


def test_onedrive_requests_exist_only_where_onedrive_is_set_up(requests: AccessRequests) -> None:
    access = service_for(requests)
    with pytest.raises(InvalidInputError, match="not set up"):
        access.request_access("the deck", "to read it", ITEM, token_name=APP, service="onedrive")
    assert access.onedrive_denial(ITEM, "onedrive_read_file", APP) is None
    assert waiting(requests) == 0


def test_a_onedrive_request_needs_a_real_item_id_and_is_filed_once(
    requests: AccessRequests,
) -> None:
    told: list[str] = []
    access = service_for(
        requests,
        onedrive_allowed=lambda item: item == "01ALLOWED23456789",
        notify=lambda req: told.append(req.id),
    )

    def ask(file_id: str | None) -> dict[str, Any]:
        return access.request_access(
            "the deck", "to read it", file_id, token_name=APP, service="onedrive"
        )

    with pytest.raises(InvalidInputError, match="OneDrive item id"):
        ask("../../etc/passwd")
    assert access.onedrive_denial("not/an id", "onedrive_read_file", APP) is None
    assert ask("01ALLOWED23456789")["status"] == "already_allowed"
    assert waiting(requests) == 0 and told == []
    first = ask(ITEM)
    assert first["status"] == PENDING and first["approval_url"].startswith(BASE_URL)
    assert ask(ITEM)["request_id"] == first["request_id"]
    refused = access.onedrive_denial(ITEM, "onedrive_read_file", APP)
    assert refused is not None and refused["request_id"] == first["request_id"]
    assert waiting(requests) == 1 and told == [first["request_id"]]  # one email, not three
    status = access.check_access_request(first["request_id"])
    assert status["status"] == PENDING and status["service"] == "onedrive"
    # The same id on Google Drive is a different item with its own request.
    assert requests.pending_for(ITEM) is None
    undescribed = ask(None)  # "I cannot find it": still a request, in words only
    assert undescribed["status"] == PENDING and undescribed["request_id"] != first["request_id"]


def test_after_the_owner_says_no_the_same_app_is_told_no_and_nothing_new_is_filed(
    requests: AccessRequests,
) -> None:
    access = service_for(requests, onedrive_allowed=lambda item: False)
    filed = access.request_access(
        "the deck", "to read it", ITEM, token_name=APP, service="onedrive"
    )
    request = requests.get(filed["request_id"])
    assert request is not None
    requests.decide(request, DENIED)
    again = access.request_access("the deck", "please", ITEM, token_name=APP, service="onedrive")
    assert (again["error"], again["request_id"]) == ("access_denied", filed["request_id"])
    refused = access.onedrive_denial(ITEM, "onedrive_read_file", APP)
    assert refused is not None and refused["error"] == "access_denied"
    assert waiting(requests) == 0
    assert "denied" in access.check_access_request(filed["request_id"])["message"]
    # Another app was not the one refused: it may ask.
    other = access.onedrive_denial(ITEM, "onedrive_read_file", "oauth:Claude")
    assert other is not None and other["error"] == "access_required"


def test_a_denial_record_that_cannot_be_read_does_not_block_or_crash(
    requests: AccessRequests,
) -> None:
    access = service_for(requests)
    filed = access.handle_denial("outside-file", "read_file", APP)
    request = requests.get(filed["request_id"])
    assert request is not None
    requests.decide(request, DENIED)
    assert access.handle_denial("outside-file", "read_file", APP)["error"] == "access_denied"
    (key,) = [k for k in requests.store.inner._values if "req:denied:" in k]  # type: ignore[attr-defined]
    requests.store.inner.set(key, f"{request.id} not-a-time")  # type: ignore[attr-defined]
    assert requests.recent_denial("outside-file", APP) is None
    fresh = access.handle_denial("outside-file", "read_file", APP)
    assert fresh["error"] == "access_required" and fresh["request_id"] != request.id


def test_one_app_cannot_bury_the_owner_in_requests(requests: AccessRequests) -> None:
    access = service_for(requests, max_pending=2, onedrive_allowed=lambda item: False)
    access.handle_denial("outside-file", "read_file", APP)
    access.request_access("something", "to read it", None, token_name=APP)
    assert waiting(requests) == 2
    by_tool = access.handle_denial("orphan-file", "read_file", APP)
    assert by_tool["error"] == "too_many_requests" and "approval_url" not in by_tool
    assert by_tool["file_id"] == "orphan-file"
    asked = access.request_access("another", "to read it", "cycle-file", token_name=APP)
    assert asked["status"] == "too_many_requests" and "request_id" not in asked
    in_words = access.request_access("another", "to read it", None, token_name=APP)
    assert in_words["status"] == "too_many_requests" and "file_id" not in in_words
    onedrive = access.onedrive_denial(ITEM, "onedrive_read_file", APP)
    assert onedrive is not None and onedrive["error"] == "too_many_requests"
    asked = access.request_access("a deck", "to read it", ITEM, token_name=APP, service="onedrive")
    assert asked["status"] == "too_many_requests"
    assert waiting(requests) == 2
    # The item already waiting is still answered with its own link, and another app may ask.
    assert access.handle_denial("outside-file", "read_file", APP)["error"] == "access_required"
    assert access.handle_denial("orphan-file", "read_file", "oauth:Claude")["error"] == (
        "access_required"
    )


def test_a_request_is_kept_when_telling_the_owner_about_it_fails() -> None:
    def broken(*args: Any) -> None:
        raise RuntimeError("mail server is down")

    requests = AccessRequests(PrefixedStore(MemoryStore()), on_create=broken)
    access = service_for(requests, notify=broken)
    filed = access.handle_denial("outside-file", "read_file", APP)
    assert filed["error"] == "access_required" and filed["approval_url"].startswith(BASE_URL)
    assert access.check_access_request(filed["request_id"])["status"] == PENDING
    assert waiting(requests) == 1


def test_no_request_is_filed_for_an_id_the_owner_could_not_approve(
    requests: AccessRequests,
) -> None:
    sharer: list[Any] = [None]

    def sharer_of(file_id: str) -> str | None:
        if isinstance(sharer[0], Exception):
            raise sharer[0]
        return sharer[0]

    limited = [False]
    access = service_for(
        requests,
        probe=lambda file_id: ("missing", None),
        sharer_of=sharer_of,
        limited_sign_in=lambda: limited[0],
    )
    for outcome in (None, RuntimeError("pairing store unavailable")):
        sharer[0] = outcome
        by_tool = access.handle_denial("orphan-file", "read_file", APP)
        assert by_tool["error"] == "not_found" and "approval_url" not in by_tool
        asked = access.request_access("a file", "to read it", "orphan-file", token_name=APP)
        assert asked["status"] == "not_found" and "request_id" not in asked
    sharer[0] = "carol@example.com"
    token = as_caller(Role.VIEWER)
    try:
        shared = access.handle_denial("orphan-file", "read_file", APP)
    finally:
        current_principal.reset(token)
    assert (shared["error"], shared["owner"]) == ("shared_with_you", "carol@example.com")
    assert waiting(requests) == 0
    # A sign-in that only covers picked files cannot tell missing from not picked: ask.
    sharer[0], limited[0] = None, True
    assert access.handle_denial("orphan-file", "read_file", APP)["error"] == "access_required"
    assert waiting(requests) == 1


@pytest.mark.parametrize(
    "caller",
    [
        None,  # no tool call at all
        {"role": Role.EDITOR, "tools_off": frozenset({"read_shared_file"})},  # switched off
        {"role": Role.EDITOR, "agent_role": "research"},  # a named role has no shared tools
    ],
    ids=["no-caller", "shared-switched-off", "named-role"],
)
def test_who_shares_a_file_is_told_only_to_an_app_that_may_read_shared_files(
    requests: AccessRequests, caller: dict[str, Any] | None
) -> None:
    """Audit 2026-12-11: `shared_with_you` named the paired person even to an app whose
    "Shared with me" switch was off."""
    asked: list[str] = []

    def sharer_of(file_id: str) -> str | None:
        asked.append(file_id)
        return "carol@example.com"

    access = service_for(
        requests,
        probe=lambda file_id: ("missing", None),
        sharer_of=sharer_of,
        limited_sign_in=lambda: True,
    )
    token = as_caller(**caller) if caller is not None else None
    try:
        answer = access.handle_denial("orphan-file", "read_file", APP)
        asked_too = access.request_access("a file", "to read it", "orphan-file", token_name=APP)
    finally:
        if token is not None:
            current_principal.reset(token)
    assert answer["error"] == "access_required"
    assert "carol" not in json.dumps(answer) and "carol" not in json.dumps(asked_too)
    assert asked == []  # the pairings were not even looked at


def test_an_approval_link_reads_the_same_for_a_real_file_and_a_made_up_id(
    requests: AccessRequests,
) -> None:
    """Audit 2026-12-11: the hint about request_access was left out when the sign-in could
    see the file's name, so the message told a real file from a made-up id."""
    names = {"real-file": "payroll.txt"}
    access = service_for(
        requests,
        probe=lambda file_id: ("found", names[file_id]) if file_id in names else ("missing", None),
        limited_sign_in=lambda: True,
    )
    real = access.handle_denial("real-file", "read_file", APP)
    made_up = access.handle_denial("madeUpId12345", "read_file", APP)
    assert real["error"] == made_up["error"] == "access_required"

    def shape(payload: dict[str, Any]) -> str:
        return payload["message"].replace(payload["request_id"], "<id>")

    assert shape(real) == shape(made_up)
    assert "payroll" not in json.dumps(real)
    # The name is still recorded for the owner's approval page.
    stored = requests.get(real["request_id"])
    assert stored is not None and stored.file_name == "payroll.txt"


def test_a_stale_pointer_to_a_decided_request_does_not_stand_in_for_a_new_one(
    requests: AccessRequests,
) -> None:
    access = service_for(requests)
    filed = access.handle_denial("outside-file", "read_file", APP)
    request = requests.get(filed["request_id"])
    assert request is not None
    request.status = "approved"  # decided, but the pending pointer was left behind
    requests.save(request)
    assert requests.pending_for("outside-file") is None
    again = access.handle_denial("outside-file", "read_file", APP)
    assert again["request_id"] != filed["request_id"]
    status = access.check_access_request(filed["request_id"])
    assert status["status"] == "approved" and status["message"] == "Approved. Retry your call."
    assert json.dumps(status)  # what the tool returns is plain JSON
    assert access.check_access_request("A" * 32)["status"] == "not_found"
    with pytest.raises(InvalidInputError):
        access.check_access_request("../../etc")
