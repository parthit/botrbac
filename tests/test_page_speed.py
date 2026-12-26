"""Dashboard pages make as few Drive and store round trips as they can.

Each round trip is a network call in production (Drive API, Upstash REST), so these pin the
number of lookups, not timings."""

import pytest

from scoped_drive_mcp.access import AccessRequests
from scoped_drive_mcp.grants import GrantService
from scoped_drive_mcp.pages.common import fetch_parents
from scoped_drive_mcp.store import Allowlist, MemoryStore, PrefixedStore
from tests.conftest import OWNER_EMAIL
from tests.dash import client, csrf, login, post


def _grants(world, ids):
    owner = world.as_user(OWNER_EMAIL)
    kv = PrefixedStore(MemoryStore())
    grants = GrantService(lambda: owner, Allowlist(kv), AccessRequests(kv))
    for fid in ids:
        grants.grant(fid)
    return owner, grants


def test_entry_status_matches_covering_entry(world) -> None:
    allowed = ["proj", "proj-sub", "proj-deep-doc", "proj-notes", "loose-doc", "priv-secret"]
    owner, grants = _grants(world, allowed)
    ids = [*allowed, "no-such-file"]
    covers, not_found = grants.entry_status(ids, lambda batch: fetch_parents(owner, batch))
    for fid in allowed:
        assert covers.get(fid) == grants.covering_entry(fid), fid
    # The nearest allowed folder wins, as in covering_entry.
    assert covers["proj-deep-doc"] == ("proj-sub", "Sub")
    assert covers["proj-sub"] == ("proj", "Projects")
    assert "proj" not in covers and "loose-doc" not in covers
    assert not_found == {"no-such-file"}


def test_entry_status_looks_up_each_folder_once(world) -> None:
    owner, grants = _grants(world, ["proj-deep-doc", "proj-notes", "loose-doc"])
    batches: list[list[str]] = []

    def fetch(batch):
        batches.append(sorted(batch))
        return fetch_parents(owner, batch)

    grants.entry_status(["proj-deep-doc", "proj-notes", "loose-doc"], fetch)
    looked_up = [fid for batch in batches for fid in batch]
    assert len(looked_up) == len(set(looked_up))
    # One batch per folder level, not one call per item per level.
    assert batches[0] == ["loose-doc", "proj-deep-doc", "proj-notes"]
    assert len(batches) <= 4


def test_entry_status_failed_lookup_gives_no_answer(world) -> None:
    owner, grants = _grants(world, ["proj", "proj-notes"])

    def fetch(batch):
        out = fetch_parents(owner, batch)
        if "proj-notes" in out:
            out["proj-notes"] = RuntimeError("drive is down")
        return out

    covers, not_found = grants.entry_status(["proj", "proj-notes"], fetch)
    assert covers == {} and not_found == set()


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    login(c)
    return c


@pytest.fixture
def get_file_calls(world, monkeypatch) -> list[tuple[str, str]]:
    """Every (file_id, fields) the dashboard asks Drive for, from when it is used."""
    calls: list[tuple[str, str]] = []
    original = type(world).get_file

    def get_file(self, file_id, fields):
        calls.append((file_id, fields))
        return original(self, file_id, fields)

    monkeypatch.setattr(type(world), "get_file", get_file)
    return calls


def test_allowed_tab_notes_covered_items(owner_c) -> None:
    c = owner_c
    for fid in ("proj", "proj-sub", "loose-doc"):
        post(c, "/grant", file_id=fid)
    page = c.get("/files?tab=allowed").text
    assert "Also covered by “Projects”" in page
    assert page.count("Also covered by") == 1
    assert 'id="needs-pick"' not in page


def test_allowed_tab_reads_each_item_once(owner_c, request) -> None:
    for fid in ("proj-notes", "proj-deep-doc", "loose-doc", "loose-two"):
        post(owner_c, "/grant", file_id=fid)
    calls = request.getfixturevalue("get_file_calls")  # count from here on
    assert owner_c.get("/files?tab=allowed").status_code == 200
    ids = [fid for fid, _ in calls]
    assert len(ids) == len(set(ids)), ids


def test_files_asks_for_my_drive_once(owner_c, get_file_calls) -> None:
    calls = get_file_calls
    for _ in range(3):
        assert owner_c.get("/files").status_code == 200
    assert [fid for fid, _ in calls].count("root") == 1
    assert "owner-root" not in [fid for fid, _ in calls]


def test_files_by_my_drive_id_matches_the_top(owner_c, request) -> None:
    top = owner_c.get("/files")
    assert top.status_code == 200
    calls = request.getfixturevalue("get_file_calls")  # count from here on
    by_id = owner_c.get("/files?folder=owner-root")
    assert by_id.status_code == 200
    # My Drive by its real id: no lookup of the folder itself, and the same breadcrumb.
    assert "owner-root" not in [fid for fid, _ in calls]
    assert "My Drive" in by_id.text
    for name in ("Projects", "Private", "Loose memo"):
        assert (name in by_id.text) == (name in top.text), name


def test_allowed_tab_logs_failed_lookups(owner_c, world, monkeypatch, caplog) -> None:
    c = owner_c
    for fid in ("proj", "proj-notes"):
        post(c, "/grant", file_id=fid)
    original = type(world).get_file

    def flaky(self, file_id, fields):
        if file_id == "proj-notes" and fields == "id,parents":
            raise RuntimeError("rate limited")
        return original(self, file_id, fields)

    monkeypatch.setattr(type(world), "get_file", flaky)
    with caplog.at_level("WARNING", logger="scoped_drive_mcp.dashboard"):
        page = c.get("/files?tab=allowed")
    assert page.status_code == 200
    # No guess for the item whose lookup failed: neither covered nor "needs pick".
    assert "Also covered by" not in page.text
    assert 'id="needs-pick"' not in page.text
    assert any("1 Drive lookups failed" in r.getMessage() for r in caplog.records)


def _counting_grant(monkeypatch, delay: float = 0.0) -> list[str]:
    import datetime
    import time

    calls: list[str] = []

    def fake_refresh_grant(request, token_uri, refresh_token, client_id, client_secret, **kw):
        calls.append(refresh_token)
        time.sleep(delay)
        expiry = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        token = f"at-{len(calls)}"
        response = {"access_token": token, "scope": "https://www.googleapis.com/auth/drive.file"}
        return token, refresh_token, expiry + datetime.timedelta(hours=1), response, None

    monkeypatch.setattr("google.oauth2.reauth.refresh_grant", fake_refresh_grant)
    return calls


def test_parallel_lookups_refresh_an_expired_token_once(monkeypatch) -> None:
    """The Allowed tab's parallel lookups all find the token missing or expired. One
    thread asks Google; the others wait and use its (already checked) token."""
    import threading

    from scoped_drive_mcp.drive_client import oauth_credentials
    from tests.conftest import make_settings

    calls = _counting_grant(monkeypatch, delay=0.05)
    creds = oauth_credentials(make_settings(), "rt-owner")
    start = threading.Barrier(8)

    def lookup() -> None:
        start.wait()
        creds.before_request(None, "GET", "https://www.googleapis.com/drive/v3/files", {})

    threads = [threading.Thread(target=lookup) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert creds.valid and creds.token == "at-1"


def test_refresh_after_a_rejected_token_still_asks_google(monkeypatch) -> None:
    """A 401 makes the HTTP layer call refresh() on a token that still looks valid. That
    must not be mistaken for "another thread just refreshed"."""
    from scoped_drive_mcp.drive_client import oauth_credentials
    from tests.conftest import make_settings

    calls = _counting_grant(monkeypatch)
    creds = oauth_credentials(make_settings(), "rt-owner")
    creds.refresh(None)
    assert creds.valid and creds.token == "at-1"
    creds.refresh(None)
    assert len(calls) == 2 and creds.token == "at-2"


def test_entry_status_reads_every_level_it_fetches(world, monkeypatch) -> None:
    from scoped_drive_mcp import grants as grants_module

    monkeypatch.setattr(grants_module, "MAX_COVER_DEPTH", 1)
    owner, grants = _grants(world, ["proj-notes"])
    fetched: list[str] = []

    def fetch(batch):
        fetched.extend(batch)
        return fetch_parents(owner, batch)

    # One level allowed: proj-notes itself, then its parent "proj" is read in that level.
    # Nothing above it may be fetched only to be thrown away.
    grants.entry_status(["proj-notes"], fetch)
    assert fetched == ["proj-notes"]


# ---- looking folders up together, and remembering them for a moment -------------------


def test_folder_memo_keeps_folders_for_a_while_and_no_longer() -> None:
    from scoped_drive_mcp.pages.common import FolderMemo

    now = [100.0]
    memo = FolderMemo(60, clock=lambda: now[0])
    assert memo.get("a") is None
    memo.put("a", {"id": "a", "name": "Projects"})
    assert memo.get("a") == {"id": "a", "name": "Projects"}
    now[0] += 61
    assert memo.get("a") is None
    memo.put("a", {"id": "a"})
    memo.clear()
    assert memo.get("a") is None
    # A time of 0 keeps nothing.
    off = FolderMemo(0)
    off.put("a", {"id": "a"})
    assert off.get("a") is None


def test_lookup_folders_never_keeps_not_visible(world) -> None:
    """Picking a folder is what makes it visible, and the next page must show that."""
    from scoped_drive_mcp.pages.common import FolderMemo, lookup_folders

    owner = world.as_user(OWNER_EMAIL)
    memo = FolderMemo(60)
    found = lookup_folders(owner, memo, ["proj", "not-picked-yet"], "id,name")
    assert found == {"proj": {"id": "proj", "name": "Projects"}, "not-picked-yet": None}
    assert memo.get("proj") == {"id": "proj", "name": "Projects"}
    assert memo.get("not-picked-yet") is None
    world.add("not-picked-yet", "Picked now", "text/plain", ["proj"], owner=OWNER_EMAIL)
    assert lookup_folders(owner, memo, ["not-picked-yet"], "id,name")["not-picked-yet"] == {
        "id": "not-picked-yet",
        "name": "Picked now",
    }


def test_folder_memo_is_one_per_person_and_per_connection(p2_app) -> None:
    from scoped_drive_mcp.auth import current_actor

    ctx = p2_app.state.dashboard
    reset = current_actor.set("ann@example.com")
    try:
        ann = ctx.folder_memo("rt-ann")
        ann.put("folder", {"id": "folder", "name": "Ann's taxes"})
        assert ctx.folder_memo("rt-ann") is ann
        # Reconnecting (another token) starts empty.
        assert ctx.folder_memo("rt-ann-2").get("folder") is None
    finally:
        current_actor.reset(reset)
    reset = current_actor.set("bob@example.com")
    try:
        # Another person never sees it, even with the same token text.
        assert ctx.folder_memo("rt-ann-2").get("folder") is None
    finally:
        current_actor.reset(reset)


def test_fetch_metas_uses_one_batch_and_falls_back_when_it_fails(world, caplog) -> None:
    from scoped_drive_mcp.pages.common import fetch_metas

    owner = world.as_user(OWNER_EMAIL)
    found = fetch_metas(owner, ["proj", "no-such-file", "proj"], "id,parents")
    assert found == {"proj": {"id": "proj", "parents": ["owner-root"]}, "no-such-file": None}

    class NoBatch:
        """A client whose batch request fails as a whole."""

        def get_files(self, ids, fields):
            raise OSError("connection reset")

        def get_file(self, file_id, fields):
            return owner.get_file(file_id, fields)

    with caplog.at_level("WARNING", logger="scoped_drive_mcp.dashboard"):
        again = fetch_metas(NoBatch(), ["proj", "no-such-file"], "id,parents")
    assert again == found
    assert any("batch lookup failed" in r.getMessage() for r in caplog.records)


def test_fetch_metas_asks_again_for_what_the_batch_answered_with_an_error(world) -> None:
    """A throttled part of a batch is asked for again on its own (get_file retries)."""
    from scoped_drive_mcp.pages.common import fetch_metas

    owner = world.as_user(OWNER_EMAIL)
    single: list[str] = []

    class Throttled:
        def get_files(self, ids, fields):
            return {fid: RuntimeError("rate limited") for fid in ids}

        def get_file(self, file_id, fields):
            single.append(file_id)
            return owner.get_file(file_id, fields)

    found = fetch_metas(Throttled(), ["proj", "no-such-file"], "id,parents")
    assert found == {"proj": {"id": "proj", "parents": ["owner-root"]}, "no-such-file": None}
    assert sorted(single) == ["no-such-file", "proj"]


def test_a_throttled_pick_is_still_allowed(owner_c, world, monkeypatch) -> None:
    """When Drive throttles the batch lookup, each item is looked up on its own instead,
    and nothing is refused as "not found"."""
    c = owner_c
    token = csrf(c)

    def get_files(self, file_ids, fields):
        return {fid: RuntimeError("rate limited") for fid in file_ids}

    monkeypatch.setattr(type(world), "get_files", get_files)
    ids = ["loose-doc", "loose-two"]
    r = c.post("/files/batch", data={"csrf": token, "action": "allow", "file_id": ids})
    assert r.status_code == 303
    entries = c.app.state.dashboard.allowlist.entries()
    assert all(fid in entries for fid in ids)
    assert "not found" not in c.get("/files").text


def test_files_looks_each_folder_up_once_then_remembers_it(owner_c, request) -> None:
    c = owner_c
    post(c, "/grant", file_id="proj")
    calls = request.getfixturevalue("get_file_calls")  # count from here on
    first = c.get("/files")
    assert first.status_code == 200
    asked = [fid for fid, _ in calls]
    assert asked and len(asked) == len(set(asked)), asked
    calls.clear()
    # The same page again, and a folder under it: the folders above are remembered.
    again = c.get("/files")
    assert [fid for fid, _ in calls] == []
    assert again.text.count("Also covered by") == first.text.count("Also covered by")
    c.get("/files?folder=proj-sub")
    assert [fid for fid, _ in calls] == ["proj-sub"]


def test_allowing_several_items_looks_them_up_together(owner_c, world, monkeypatch) -> None:
    c = owner_c
    token = csrf(c)
    batches: list[list[str]] = []
    original = type(world).get_files

    def get_files(self, file_ids, fields):
        batches.append(list(file_ids))
        return original(self, file_ids, fields)

    monkeypatch.setattr(type(world), "get_files", get_files)
    single: list[str] = []
    one = type(world).get_file

    def get_file(self, file_id, fields):
        single.append(file_id)
        return one(self, file_id, fields)

    monkeypatch.setattr(type(world), "get_file", get_file)
    ids = ["loose-doc", "loose-two", "proj-shortcut"]
    r = c.post("/files/batch", data={"csrf": token, "action": "allow", "file_id": ids})
    assert r.status_code == 303
    # One round trip for the ticked items, one for the shortcut's target. Nothing is
    # asked for twice, and My Drive's id is not asked for at all: none of these is a
    # folder without a parent, so none can be My Drive.
    assert batches == [ids, ["priv-secret"]]
    assert sorted(single) == sorted([*ids, "priv-secret"])
    allowed = c.get("/files?tab=allowed").text
    for name in ("Loose memo", "Second memo", "payroll.txt"):
        assert name in allowed


def test_picking_a_shortcut_and_its_target_together(owner_c, world, monkeypatch) -> None:
    """The target is already among the picked ids, so it is not fetched in a second
    batch, and allowing both leaves one entry for the target."""
    c = owner_c
    token = csrf(c)
    batches: list[list[str]] = []
    original = type(world).get_files

    def get_files(self, file_ids, fields):
        batches.append(list(file_ids))
        return original(self, file_ids, fields)

    monkeypatch.setattr(type(world), "get_files", get_files)
    ids = ["proj-shortcut", "priv-secret"]
    r = c.post("/files/batch", data={"csrf": token, "action": "allow", "file_id": ids})
    assert r.status_code == 303
    assert batches == [ids]
    entries = c.app.state.dashboard.allowlist.entries()
    assert "priv-secret" in entries and "proj-shortcut" not in entries


def test_my_drive_itself_is_still_refused(owner_c) -> None:
    r = post(owner_c, "/grant", file_id="owner-root")
    assert r.status_code == 303
    assert "whole My Drive cannot be shared" in owner_c.get("/files").text
    assert "owner-root" not in owner_c.app.state.dashboard.allowlist.entries()


def test_pages_say_how_long_they_took(owner_c) -> None:
    r = owner_c.get("/files")
    assert r.headers["server-timing"].startswith("app;dur=")
    assert owner_c.get("/health").headers["server-timing"].startswith("app;dur=")


def test_the_picker_allows_everything_picked_in_one_request() -> None:
    from pathlib import Path

    script = (Path(__file__).parents[1] / "src/scoped_drive_mcp/templates/ui.js").read_text()
    assert 'postForm("/files/batch", { action: "allow", file_id: group, next: next })' in script
    # Not one request per picked item, one after another.
    assert 'postForm("/grant"' not in script


def test_refresh_reports_whether_google_renewed_the_connection(monkeypatch) -> None:
    """The Services card learns from here that Google ended a Drive connection."""
    import pytest
    from google.auth import exceptions

    from scoped_drive_mcp.drive_client import oauth_credentials
    from tests.conftest import make_settings

    _counting_grant(monkeypatch)
    seen: list[tuple[str, bool]] = []
    creds = oauth_credentials(make_settings(), "rt-owner", lambda t, e: seen.append((t, e)))
    creds.refresh(None)
    assert seen == [("rt-owner", False)]

    def refused(*_a, **_k):
        raise exceptions.RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr("google.oauth2.reauth.refresh_grant", refused)
    with pytest.raises(exceptions.RefreshError):
        creds.refresh(None)
    assert seen[-1] == ("rt-owner", True)

    def busy(*_a, **_k):
        raise exceptions.RefreshError("server busy", retryable=True)

    monkeypatch.setattr("google.oauth2.reauth.refresh_grant", busy)
    with pytest.raises(exceptions.RefreshError):
        creds.refresh(None)
    assert len(seen) == 2  # only for now: not reported


def test_a_failing_refresh_note_does_not_fail_the_drive_call(monkeypatch) -> None:
    from scoped_drive_mcp.drive_client import oauth_credentials
    from tests.conftest import make_settings

    _counting_grant(monkeypatch)

    def broken(_token: str, _ended: bool) -> None:
        raise RuntimeError("store down")

    creds = oauth_credentials(make_settings(), "rt-owner", broken)
    creds.refresh(None)
    assert creds.valid
