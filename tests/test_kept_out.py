"""Keeping one item out of an allowed (or shared) folder while the folder stays on the list.

The scope guard decides it, so every Drive tool follows: the item is refused, not listed
and not found by search; what is inside a kept-out folder goes with it; an item allowed on
its own further down still works. The same holds under a named role and for a paired
person's assistant. The dashboard's Remove / Allow on Files are the way in and out.
"""

import json
import re

import pytest

from botrbac_server.access import AccessRequests
from botrbac_server.drive_client import FOLDER_MIME
from botrbac_server.grants import GrantError, GrantService, NotCoveredError
from botrbac_server.scope import (
    HOLDS_KEPT_OUT,
    ForbiddenError,
    OutOfScopeError,
    ScopeGuard,
    TrashedError,
)
from botrbac_server.service import DriveService
from botrbac_server.store import (
    KEPT_OUT_FIELD,
    KEY_PREFIX,
    AllowEntry,
    Allowlist,
    KeptOutEntry,
    MemoryStore,
    PrefixedStore,
)
from tests.conftest import EVE, OWNER_EMAIL, ROOT, unsealed
from tests.dash import client, csrf, login, mcp_call, post
from tests.test_agent_roles import error_text, role_call, save_role
from tests.test_external_sharing import _error, _pair, people  # noqa: F401 - fixture
from tests.test_multi_user import _mcp
from tests.test_peer_edit import _create, _set, setup  # noqa: F401 - fixture

# ---- the scope guard ---------------------------------------------------------


def _guard(drive, clock, allowed: dict[str, str], kept: set[str]) -> ScopeGuard:
    return ScopeGuard(drive, None, ttl=60, clock=clock, lists=lambda: (allowed, kept))


def test_a_kept_out_file_is_out_of_scope_and_its_siblings_are_not(drive, clock) -> None:
    guard = _guard(drive, clock, {ROOT: FOLDER_MIME}, {"notes-txt"})
    with pytest.raises(OutOfScopeError):
        guard.assert_in_scope("notes-txt")
    assert not guard.is_in_scope("notes-txt")
    assert guard.is_in_scope("sheet-1") and guard.is_in_scope("doc-deep")
    assert guard.is_in_scope("sub-a")


def test_a_kept_out_folder_takes_what_is_inside_it(drive, clock) -> None:
    guard = _guard(drive, clock, {ROOT: FOLDER_MIME}, {"sub-a"})
    for file_id in ("sub-a", "notes-txt", "sub-a-deep", "doc-deep"):
        assert not guard.is_in_scope(file_id), file_id
    assert guard.is_in_scope("sheet-1")
    assert not guard.parent_in_scope("sub-a") and not guard.parent_in_scope("sub-a-deep")
    with pytest.raises(OutOfScopeError):
        guard.assert_parent_in_scope("sub-a-deep")


def test_the_nearest_decision_wins(drive, clock) -> None:
    # Projects is kept out of the allowed root, but Deep (inside it) is allowed itself.
    allowed = {ROOT: FOLDER_MIME, "sub-a-deep": FOLDER_MIME}
    guard = _guard(drive, clock, allowed, {"sub-a"})
    assert guard.is_in_scope("sub-a-deep") and guard.is_in_scope("doc-deep")
    assert not guard.is_in_scope("notes-txt") and not guard.is_in_scope("sub-a")
    # A file allowed on its own inside a kept-out folder works too.
    guard = _guard(drive, clock, {ROOT: FOLDER_MIME, "notes-txt": "text/plain"}, {"sub-a"})
    assert guard.is_in_scope("notes-txt") and not guard.is_in_scope("doc-deep")


def test_an_id_on_both_lists_is_kept_out(drive, clock) -> None:
    guard = _guard(drive, clock, {ROOT: FOLDER_MIME, "notes-txt": "text/plain"}, {"notes-txt"})
    assert not guard.is_in_scope("notes-txt")
    assert "notes-txt" not in guard.allowed()
    assert "notes-txt" not in guard.individual_files()
    # The only allowed folder kept out: nothing is left, and creates have nowhere to go.
    guard = _guard(drive, clock, {"sub-a": FOLDER_MIME}, {"sub-a"})
    assert guard.allowed() == {} and guard.default_parent() is None
    assert not guard.is_in_scope("notes-txt")


def test_another_parent_that_is_allowed_still_reaches_the_file(drive, clock) -> None:
    # plan both.txt sits in Projects and in Private. Projects is kept out; Private is allowed.
    allowed = {ROOT: FOLDER_MIME, "outside-folder": FOLDER_MIME}
    assert _guard(drive, clock, allowed, {"sub-a"}).is_in_scope("multi-parent")
    # Kept out itself: no parent brings it back.
    assert not _guard(drive, clock, allowed, {"multi-parent"}).is_in_scope("multi-parent")


def test_search_and_the_folder_tree_leave_kept_out_items_out(drive, clock) -> None:
    guard = _guard(drive, clock, {ROOT: FOLDER_MIME}, {"sub-a-deep", "notes-txt"})
    folders = guard.folders_in_scope()
    assert "sub-a" in folders and "sub-a-deep" not in folders
    found = {item["id"] for item in guard.search("plan", 50, "id,name")}
    assert "doc-deep" not in found and "notes-txt" not in found
    assert "multi-parent" in found  # plan both.txt, still in the allowed Projects folder
    # The folder list is cached by what is allowed and what is kept out.
    everything = _guard(drive, clock, {ROOT: FOLDER_MIME}, set())
    assert "sub-a-deep" in everything.folders_in_scope()


def test_a_trashed_kept_out_file_is_not_reported_as_trashed(drive, clock) -> None:
    assert drive.files["trashed-txt"].trashed
    with pytest.raises(TrashedError):
        _guard(drive, clock, {ROOT: FOLDER_MIME}, set()).assert_in_scope("trashed-txt")
    # Kept out: the same answer as a file outside the list, in the trash or not.
    with pytest.raises(OutOfScopeError):
        _guard(drive, clock, {ROOT: FOLDER_MIME}, {"trashed-txt"}).assert_in_scope("trashed-txt")


def test_a_folder_holding_a_kept_out_item_cannot_be_trashed(drive, clock) -> None:
    guard = _guard(drive, clock, {ROOT: FOLDER_MIME}, {"doc-deep"})
    for folder in ("sub-a-deep", "sub-a"):
        with pytest.raises(ForbiddenError, match=re.escape(HOLDS_KEPT_OUT)):
            guard.assert_not_above_allowed(folder)
    # Nothing kept out below it: no objection from this check.
    _guard(drive, clock, {ROOT: FOLDER_MIME}, {"sheet-1"}).assert_not_above_allowed("sub-a")


def test_keeping_out_applies_once_the_cached_list_is_dropped(drive, clock) -> None:
    kept: set[str] = set()
    guard = ScopeGuard(
        drive, None, ttl=60, allowlist_ttl=2, clock=clock, lists=lambda: ({ROOT: FOLDER_MIME}, kept)
    )
    assert guard.is_in_scope("notes-txt")
    kept.add("notes-txt")
    assert guard.is_in_scope("notes-txt")  # the list read a moment ago
    guard.invalidate_allowlist()  # what the dashboard does on every change
    assert not guard.is_in_scope("notes-txt")
    kept.clear()
    clock.advance(3)  # or the short allowlist cache runs out, on any other instance
    assert guard.is_in_scope("notes-txt")


def test_a_guard_without_a_kept_out_source_behaves_as_before(drive, clock) -> None:
    guard = ScopeGuard(drive, None, ttl=60, clock=clock, allowlist=lambda: {ROOT: FOLDER_MIME})
    assert guard.kept_out() == frozenset() and guard.is_in_scope("notes-txt")


# ---- every Drive tool goes through the guard ------------------------------------


@pytest.fixture
def kept_service(drive, clock, settings) -> DriveService:
    guard = _guard(drive, clock, {ROOT: FOLDER_MIME}, {"notes-txt", "sub-a-deep"})
    return DriveService(drive, guard, settings)


def test_tools_refuse_a_kept_out_item(kept_service: DriveService) -> None:
    for call in (
        lambda: kept_service.read_file("notes-txt"),
        lambda: kept_service.get_metadata("notes-txt"),
        lambda: kept_service.export_file("notes-txt"),
        lambda: kept_service.update_file_content("notes-txt", "new"),
        lambda: kept_service.rename_file("notes-txt", "renamed.txt"),
        lambda: kept_service.trash_file("notes-txt"),
        lambda: kept_service.list_folder("sub-a-deep"),
        lambda: kept_service.read_file("doc-deep"),
        lambda: kept_service.create_folder("New", "sub-a-deep"),
        lambda: kept_service.create_doc("New doc", "text", "sub-a-deep"),
    ):
        with pytest.raises(OutOfScopeError):
            call()
    assert kept_service.read_file("sheet-1")["content"]


def test_listing_and_search_do_not_show_a_kept_out_item(kept_service: DriveService) -> None:
    listed = kept_service.list_folder("sub-a")
    ids = {f["id"] for f in listed["files"]}
    assert "notes-txt" not in ids and "sub-a-deep" not in ids and "multi-parent" in ids
    found = json.dumps(kept_service.search_files("plan", 50))
    assert "notes-txt" not in found and "doc-deep" not in found and "multi-parent" in found


def test_a_folder_holding_a_kept_out_item_is_not_trashed(kept_service: DriveService) -> None:
    with pytest.raises(ForbiddenError, match="keeps out of reach"):
        kept_service.trash_file("sub-a")
    assert not kept_service.drive.files["sub-a"].trashed  # type: ignore[attr-defined]


# ---- the store -----------------------------------------------------------------


def test_kept_out_records_live_in_the_lists_own_hash() -> None:
    store = PrefixedStore(MemoryStore())
    allowlist = Allowlist(store)
    allowlist.add(AllowEntry(id="trip", name="Trip", mime_type=FOLDER_MIME, permission_id=None))
    allowlist.kept_out.add(KeptOutEntry(id="booking", name="Booking.xlsx", mime_type="x"))
    # One read gives both, so a guard never sees one without the other.
    entries, kept = allowlist.read()
    assert set(entries) == {"trip"} and kept == {"booking"}
    assert set(allowlist.entries()) == {"trip"} and allowlist.mime_map() == {"trip": FOLDER_MIME}
    assert allowlist.lists() == ({"trip": FOLDER_MIME}, frozenset({"booking"}))
    assert allowlist.get("booking") is None
    assert allowlist.kept_out.get("booking").name == "Booking.xlsx"  # type: ignore[union-attr]
    raw = store.hgetall("allowlist")
    assert set(raw) == {"trip", KEPT_OUT_FIELD + "booking"}
    # A version of the code from before this would skip the record, not read it as an entry.
    assert "id" not in json.loads(raw[KEPT_OUT_FIELD + "booking"])
    with pytest.raises(KeyError):
        AllowEntry.from_json(raw[KEPT_OUT_FIELD + "booking"])
    assert allowlist.kept_out.remove("booking") and not allowlist.kept_out.remove("booking")
    assert allowlist.read()[1] == frozenset()


def test_an_unreadable_kept_out_record_still_keeps_the_item_out() -> None:
    store = PrefixedStore(MemoryStore())
    store.hset("allowlist", KEPT_OUT_FIELD + "booking", "not json")
    allowlist = Allowlist(store)
    assert allowlist.read() == ({}, frozenset({"booking"}))
    assert allowlist.kept_out.entries()["booking"].name == ""


def test_what_a_guest_may_read_carries_the_same_kept_out_ids() -> None:
    allowlist = Allowlist(PrefixedStore(MemoryStore()), "ext_allowlist")
    allowlist.add(
        AllowEntry(
            id="trip", name="Trip", mime_type=FOLDER_MIME, permission_id=None, audience=(EVE,)
        )
    )
    allowlist.kept_out.add(KeptOutEntry(id="booking", name="Booking.xlsx", mime_type="x"))
    assert allowlist.lists_for(EVE) == ({"trip": FOLDER_MIME}, frozenset({"booking"}))
    assert allowlist.lists_for("someone@else.example") == ({}, frozenset({"booking"}))
    assert allowlist.lists_for(EVE, edit=True) == ({}, frozenset({"booking"}))
    assert allowlist.lists_for(None) == ({}, frozenset({"booking"}))


# ---- the grant service -----------------------------------------------------------


@pytest.fixture
def grants(world) -> GrantService:
    store = PrefixedStore(MemoryStore())
    return GrantService(lambda: world.as_user(OWNER_EMAIL), Allowlist(store), AccessRequests(store))


def test_keep_out_needs_a_folder_on_the_list_above_the_item(grants: GrantService) -> None:
    with pytest.raises(NotCoveredError):
        grants.keep_out("proj-notes")
    grants.grant("proj")
    kept, cover = grants.keep_out("proj-notes")
    assert (kept.id, kept.name, cover) == ("proj-notes", "notes.txt", "Projects")
    assert grants.allowlist.kept_out.ids() == {"proj-notes"}
    # Asking twice changes nothing.
    assert grants.keep_out("proj-notes")[0] == kept
    # An item on the list itself is removed with revoke, not kept out.
    with pytest.raises(GrantError, match="on the list itself"):
        grants.keep_out("proj")
    with pytest.raises(GrantError, match="not found"):
        grants.keep_out("no-such-file-0001")
    # An item outside every listed folder has nothing to be kept out of.
    with pytest.raises(NotCoveredError):
        grants.keep_out("priv-secret")


def test_a_shortcut_keeps_its_target_out(grants: GrantService) -> None:
    grants.grant("priv")
    kept, cover = grants.keep_out("proj-shortcut")
    assert (kept.id, cover) == ("priv-secret", "Private")


def test_a_kept_out_folder_no_longer_covers_what_is_inside(grants: GrantService) -> None:
    grants.grant("proj")
    assert grants.covering_entry("proj-deep-doc") == ("proj", "Projects")
    grants.keep_out("proj-sub")
    assert grants.covering_entry("proj-deep-doc") is None
    # Whether the item itself is kept out plays no part: the folder still includes it.
    assert grants.covering_entry("proj-sub") == ("proj", "Projects")
    with pytest.raises(NotCoveredError):
        grants.keep_out("proj-deep-doc")

    def fetch(ids: list[str]):
        return {i: grants.owner_drive().get_file(i, fields="id,parents") for i in ids}

    assert grants.entry_status(["proj-deep-doc", "proj-notes"], fetch)[0] == {
        "proj-notes": ("proj", "Projects")
    }


def test_allowing_an_item_again_stops_keeping_it_out(grants: GrantService) -> None:
    changes: list[int] = []
    grants._on_change = lambda: changes.append(1)
    grants.grant("proj")
    grants.keep_out("proj-notes")
    entry = grants.grant("proj-notes")
    assert entry.id == "proj-notes" and grants.allowlist.kept_out.ids() == frozenset()
    grants.revoke("proj-notes")
    grants.keep_out("proj-notes")
    assert grants.put_back("proj-notes") and not grants.put_back("proj-notes")
    assert grants.allowlist.get("proj-notes") is None  # put back under its folder only
    assert len(changes) >= 6  # every one of those drops the guards' cached lists


def test_a_refused_grant_leaves_the_item_kept_out(grants: GrantService, world) -> None:
    grants.grant("proj")
    grants.keep_out("proj-notes")
    world.files["proj-notes"].trashed = True
    with pytest.raises(GrantError, match="trash"):
        grants.grant("proj-notes")
    assert grants.allowlist.kept_out.ids() == {"proj-notes"}


def test_removing_the_folder_does_not_forget_what_was_kept_out(grants: GrantService) -> None:
    grants.grant("proj")
    grants.keep_out("proj-notes")
    grants.revoke("proj")
    grants.grant("proj")
    assert grants.allowlist.kept_out.ids() == {"proj-notes"}


def _ask_for_notes(grants: GrantService):
    req, _new = grants.requests.create(
        tool="read_file", token_name="app", reason="need", file_id="proj-notes"
    )
    return req


def test_approving_the_folder_leaves_the_item_kept_out(grants: GrantService) -> None:
    grants.grant("proj")
    grants.keep_out("proj-notes")
    req = _ask_for_notes(grants)
    assert grants.kept_out_item(req) is not None
    grants.approve(req, "proj")
    assert grants.allowlist.kept_out.ids() == {"proj-notes"}
    assert grants.allowlist.get("proj-notes") is None


def test_approving_the_item_itself_opens_it(grants: GrantService) -> None:
    grants.grant("proj")
    grants.keep_out("proj-notes")
    req = _ask_for_notes(grants)
    grants.approve(req, "proj-notes", everyone=True)
    assert grants.allowlist.kept_out.ids() == frozenset()
    assert grants.allowlist.get("proj-notes") is not None
    assert grants.kept_out_item(req) is None


def test_approving_it_for_the_one_that_asked_keeps_it_out_for_the_rest(
    grants: GrantService,
) -> None:
    grants.grant("proj")
    grants.keep_out("proj-notes")
    req = _ask_for_notes(grants)
    grants.approve(req, "proj-notes")
    assert grants.kept_out_item(req) is None
    allowed, kept = grants.allowlist.lists_open_to(req.asker)
    assert "proj-notes" in allowed and "proj-notes" not in kept
    for other in ("someone-else", None):
        allowed, kept = grants.allowlist.lists_open_to(other)
        assert "proj-notes" not in allowed and "proj-notes" in kept


# ---- the dashboard and the tools together ------------------------------------------


@pytest.fixture
def c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    assert post(c, "/grant", file_id="proj").status_code == 303
    return c


def _flash(c, page: str = "/files?tab=allowed") -> str:
    text = c.get(page).text
    return " ".join(re.findall(r'class="flash (?:ok|error)"[^>]*>([^<]*)<', text))


def _row(page: str, name: str) -> str:
    for chunk in page.split('<li class="file"')[1:]:
        if f">{name}</a>" in chunk or f"> {name}" in chunk or f">{name}<span" in chunk:
            return chunk.split("</li>")[0]
    raise AssertionError(f"no row for {name!r}")


def _read(c, file_id: str) -> dict:
    return mcp_call(c, "read_file", file_id=file_id)


def test_remove_on_files_keeps_one_file_out_of_its_allowed_folder(c, memstore) -> None:
    assert _read(c, "proj-notes")["isError"] is False
    row = _row(c.get("/files?folder=proj").text, "notes.txt")
    assert "Allowed via folder “Projects”" in row
    assert 'name="keep_out" value="1"' in row and "“Projects” stays allowed" in row

    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    said = _flash(c)
    assert "Removed “notes.txt”" in said and "“Projects” stays allowed" in said

    refused = _read(c, "proj-notes")
    assert refused["isError"] is True and "project notes alpha" not in json.dumps(refused)
    # The folder, and everything else in it, is as it was.
    assert _read(c, "proj-deep-doc")["isError"] is False
    listed = mcp_call(c, "list_folder", folder_id="proj")["structuredContent"]
    ids = {f["id"] for f in listed["files"]}
    assert "proj-notes" not in ids and "proj-sub" in ids
    assert "proj-notes" not in json.dumps(mcp_call(c, "search_files", query="notes"))
    assert mcp_call(c, "get_file_metadata", file_id="proj-notes")["isError"] is True

    # Files says so on the row, and offers the way back.
    page = c.get("/files?folder=proj").text
    row = _row(page, "notes.txt")
    assert "Kept out of “Projects”" in row and "Allowed via folder" not in row
    assert "data-kept-out" in row and 'name="put_back" value="1"' in row
    assert "Allowed via folder “Projects”" in _row(page, "Sub")
    # So does the Allowed tab, in one place; the folder is still the only entry.
    allowed = c.get("/files?tab=allowed").text
    assert "Kept out of allowed folders" in allowed and "notes.txt" in allowed
    stored = unsealed(memstore.hgetall(f"{KEY_PREFIX}allowlist"))
    assert set(stored) == {"proj", KEPT_OUT_FIELD + "proj-notes"}
    # The record is signed like an entry.
    assert all(v.startswith("s1.") for v in memstore.hgetall(f"{KEY_PREFIX}allowlist").values())

    assert post(c, "/grant", file_id="proj-notes", put_back="1").status_code == 303
    said = _flash(c)
    assert "Put “notes.txt” back" in said and "“Projects” is allowed" in said
    assert _read(c, "proj-notes")["isError"] is False
    assert set(memstore.hgetall(f"{KEY_PREFIX}allowlist")) == {"proj"}
    assert "Kept out of allowed folders" not in c.get("/files?tab=allowed").text


def test_a_kept_out_folder_closes_what_is_inside_except_what_is_allowed_itself(c) -> None:
    assert post(c, "/revoke", file_id="proj-sub", keep_out="1").status_code == 303
    assert "Everything inside it is kept out too" in _flash(c)
    assert _read(c, "proj-deep-doc")["isError"] is True
    assert mcp_call(c, "list_folder", folder_id="proj-sub")["isError"] is True
    refused = mcp_call(c, "create_doc", role="editor", name="x", content="y", parent_id="proj-sub")
    assert refused["isError"] is True
    inside = c.get("/files?folder=proj-sub").text
    assert 'id="kept-out-note"' in inside and "Kept out" in inside
    # Its rows are plain "not allowed" ones: Allow is offered on each.
    row = _row(inside, "Deep roadmap")
    assert "Allowed via folder" not in row and 'action="/grant"' in row
    # Allowed on its own, the document works; the folder around it stays out.
    assert post(c, "/grant", file_id="proj-deep-doc").status_code == 303
    assert _read(c, "proj-deep-doc")["isError"] is False
    assert mcp_call(c, "list_folder", folder_id="proj-sub")["isError"] is True


def test_remove_without_the_flag_never_keeps_an_item_out(c, memstore) -> None:
    # What the Allowed tab posts. A second click from a stale page must stay harmless.
    assert post(c, "/revoke", file_id="proj-notes").status_code == 303
    assert "not on the list" in _flash(c)
    assert set(memstore.hgetall(f"{KEY_PREFIX}allowlist")) == {"proj"}
    assert _read(c, "proj-notes")["isError"] is False
    # The same for the bar on the Allowed tab: no flag, so nothing is kept out.
    done = c.post(
        "/files/batch", data={"csrf": csrf(c), "action": "remove", "file_id": ["proj-notes"]}
    )
    assert done.status_code == 303 and "None of the ticked items" in _flash(c)
    assert _read(c, "proj-notes")["isError"] is False


def test_an_item_no_folder_includes_is_not_kept_out(c, memstore) -> None:
    assert post(c, "/revoke", file_id="loose-doc", keep_out="1").status_code == 303
    assert "not on the list" in _flash(c)
    assert set(memstore.hgetall(f"{KEY_PREFIX}allowlist")) == {"proj"}


def test_an_item_allowed_itself_loses_its_entry_first(c) -> None:
    assert post(c, "/grant", file_id="proj-notes").status_code == 303
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    said = _flash(c)
    assert "can still use it because “Projects” is allowed" in said
    assert "Choose Remove on it again to keep it out of “Projects”" in said
    assert _read(c, "proj-notes")["isError"] is False
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    assert _read(c, "proj-notes")["isError"] is True


def test_allowing_a_kept_out_item_on_its_own_also_ends_it(c, memstore) -> None:
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    assert post(c, "/grant", file_id="proj-notes").status_code == 303
    assert _read(c, "proj-notes")["isError"] is False
    assert set(memstore.hgetall(f"{KEY_PREFIX}allowlist")) == {"proj", "proj-notes"}


def test_the_bar_on_files_keeps_several_out_and_puts_them_back(c, memstore) -> None:
    page = c.get("/files?folder=proj").text
    assert '<input type="hidden" name="keep_out" value="1">' in page
    assert """data-batch-needs='[data-access="on"], [data-covered]'""" in page

    def batch(action: str, *ids: str):
        data = {"csrf": csrf(c), "action": action, "keep_out": "1", "file_id": list(ids)}
        return c.post("/files/batch", data={**data, "next": "/files?folder=proj"})

    assert batch("remove", "proj-notes", "proj-sub", "loose-doc").status_code == 303
    assert "Removed 2 items" in _flash(c, "/files?folder=proj")
    assert _read(c, "proj-notes")["isError"] is True
    assert _read(c, "proj-deep-doc")["isError"] is True
    assert batch("allow", "proj-notes", "proj-sub").status_code == 303
    assert "Allowed 2 items" in _flash(c, "/files?folder=proj")
    assert _read(c, "proj-notes")["isError"] is False
    assert _read(c, "proj-deep-doc")["isError"] is False
    # Back under the folder: nothing was added to the list for them.
    assert set(memstore.hgetall(f"{KEY_PREFIX}allowlist")) == {"proj"}


def test_put_back_only_works_on_what_is_kept_out(c) -> None:
    assert post(c, "/grant", file_id="proj-notes", put_back="1").status_code == 303
    assert "not being kept out" in _flash(c)
    # Kept out, then its folder removed: putting it back opens nothing, and says so.
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    assert post(c, "/revoke", file_id="proj").status_code == 303
    assert post(c, "/grant", file_id="proj-notes", put_back="1").status_code == 303
    assert "No allowed folder includes it now" in _flash(c)
    assert _read(c, "proj-notes")["isError"] is True


def test_what_was_kept_out_stays_out_when_the_folder_comes_back(c) -> None:
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    assert post(c, "/revoke", file_id="proj").status_code == 303
    # With no folder over it the record changes nothing, and the row is an ordinary one.
    row = _row(c.get("/files?folder=proj").text, "notes.txt")
    assert "Kept out" not in row and 'name="put_back"' not in row
    assert post(c, "/grant", file_id="proj").status_code == 303
    assert _read(c, "proj-notes")["isError"] is True
    assert _read(c, "proj-deep-doc")["isError"] is False


def _request_for(c, file_id: str) -> str:
    refused = _read(c, file_id)
    assert refused["isError"] is True
    return re.search(r"/requests/([A-Za-z0-9_-]+)", json.dumps(refused)).group(1)


def test_the_request_page_says_the_folder_will_not_open_a_kept_out_item(c) -> None:
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    rid = _request_for(c, "proj-notes")
    page = c.get(f"/requests/{rid}").text
    assert 'id="request-kept-out"' in page
    assert "Allowing its folder won’t open it" in page and "“Allow just this item”" in page

    assert post(c, f"/requests/{rid}/approve", target_id="proj").status_code == 303
    said = _flash(c, f"/requests/{rid}")
    assert "“notes.txt” is still kept out" in said
    assert _read(c, "proj-notes")["isError"] is True
    assert _read(c, "proj-deep-doc")["isError"] is False


def test_approving_a_kept_out_item_itself_on_the_request_page_opens_it(c) -> None:
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    rid = _request_for(c, "proj-notes")
    assert post(c, f"/requests/{rid}/approve", target_id="proj-notes").status_code == 303
    assert "still kept out" not in _flash(c, f"/requests/{rid}")
    assert _read(c, "proj-notes")["isError"] is False


def test_activity_says_what_happened(c) -> None:
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    assert post(c, "/grant", file_id="proj-notes", put_back="1").status_code == 303
    page = c.get("/activity").text
    assert "You removed “notes.txt” from an allowed folder. The folder stays allowed." in page
    assert "You put “notes.txt” back under its allowed folder." in page


def test_a_role_cannot_reach_what_is_kept_out(c) -> None:
    assert save_role(c, "Projects", "viewer", "proj").status_code == 303
    assert role_call(c, "projects", "read_file", file_id="proj-notes")["isError"] is False
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    error_text(role_call(c, "projects", "read_file", file_id="proj-notes"))
    listed = role_call(c, "projects", "list_folder", folder_id="proj")["structuredContent"]
    assert "proj-notes" not in {f["id"] for f in listed["files"]}
    assert role_call(c, "projects", "read_file", file_id="proj-deep-doc")["isError"] is False


# ---- paired people ---------------------------------------------------------------


def test_stop_sharing_keeps_one_file_out_of_a_shared_folder(people) -> None:  # noqa: F811
    app, owner, eve, token = people
    _pair(app, OWNER_EMAIL, EVE)
    assert post(owner, "/grant", file_id="proj").status_code == 303
    assert post(owner, "/sharing/add", file_id="proj").status_code == 303

    def call(tool: str, **args) -> dict:
        return _mcp(eve, token, tool, owner=OWNER_EMAIL, **args)

    assert call("read_shared_file", file_id="proj-notes")["isError"] is False
    row = _row(owner.get("/files?folder=proj").text, "notes.txt")
    assert 'action="/sharing/remove"' in row and "“Projects” stays shared" in row

    done = post(owner, "/sharing/remove", file_id="proj-notes", keep_out="1")
    assert done.status_code == 303
    said = _flash(owner, "/sharing?tab=by-me")
    assert "Stopped sharing “notes.txt”" in said and "“Projects” stays shared" in said

    assert _error(call("read_shared_file", file_id="proj-notes"))["error"] == "not_shared"
    listed = call("list_shared_folder", folder_id="proj")["structuredContent"]
    ids = {f["id"] for f in listed["files"]}
    assert "proj-notes" not in ids and "proj-sub" in ids
    assert "proj-notes" not in json.dumps(call("search_shared_files", query="notes"))
    assert call("read_shared_file", file_id="proj-deep-doc")["isError"] is False
    # The owner's own assistants are on the other list: nothing changed for them.
    assert mcp_call(owner, "read_file", file_id="proj-notes")["isError"] is False

    row = _row(owner.get("/files?folder=proj").text, "notes.txt")
    assert "Not shared: kept out of “Projects”" in row and "Allowed via folder “Projects”" in row
    by_me = owner.get("/sharing?tab=by-me").text
    assert "Kept out of shared folders" in by_me and "notes.txt" in by_me

    back = post(owner, "/sharing/add", file_id="proj-notes", put_back="1")
    assert back.status_code == 303
    assert "Put “notes.txt” back" in _flash(owner, "/sharing?tab=by-me")
    assert call("read_shared_file", file_id="proj-notes")["isError"] is False


def test_a_paired_person_cannot_write_into_a_kept_out_folder(setup) -> None:  # noqa: F811
    _app_, owner, eve, _carol = setup
    assert _set(owner, "proj").status_code == 303  # paired people may edit inside Projects
    assert _create(eve, "proj-sub")["isError"] is False
    assert post(owner, "/sharing/remove", file_id="proj-sub", keep_out="1").status_code == 303
    assert _create(eve, "proj-sub")["isError"] is True
    c, token = eve
    edited = _mcp(
        c, token, "update_shared_file", owner=OWNER_EMAIL, file_id="proj-deep-doc", content="x"
    )
    assert edited["isError"] is True
    assert _create(eve, "proj")["isError"] is False


def test_stop_sharing_without_the_flag_keeps_nothing_out(people) -> None:  # noqa: F811
    app, owner, eve, token = people
    _pair(app, OWNER_EMAIL, EVE)
    assert post(owner, "/sharing/add", file_id="proj").status_code == 303
    assert post(owner, "/sharing/remove", file_id="proj-notes").status_code == 303
    read = _mcp(eve, token, "read_shared_file", owner=OWNER_EMAIL, file_id="proj-notes")
    assert read["isError"] is False
