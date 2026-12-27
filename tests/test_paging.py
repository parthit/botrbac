"""Continuing a listing, a search or a long read, and the one call that says what a
connection can reach. A page token must never show more than a first call would."""

import base64
import json

import pytest
from starlette.testclient import TestClient

from scoped_drive_mcp import paging
from tests.conftest import ROOT
from tests.test_app import auth, rpc
from tests.test_mcp_oauth import INIT

FOLDER = "sub-a"


@pytest.fixture
def mcp(app):
    with TestClient(app, base_url="https://example.vercel.app") as client:

        def call(role: str, tool: str, **arguments) -> dict:
            assert client.post("/mcp", json=INIT, headers=auth(role)).status_code == 200
            body = rpc("tools/call", {"name": tool, "arguments": arguments})
            r = client.post("/mcp", json=body, headers=auth(role))
            assert r.status_code == 200, r.text
            return r.json()["result"]

        yield call


@pytest.fixture
def many(drive):
    """Twelve more text files in the Projects folder (it already has three items)."""
    for n in range(12):
        drive.add(f"bulk-{n:02d}", f"report {n:02d}.txt", "text/plain", [FOLDER], b"quarterly")
    return drive


def ok(result: dict) -> dict:
    assert result["isError"] is False, result
    return result["structuredContent"]


def refused(result: dict) -> dict:
    assert result["isError"] is True, result
    return result["structuredContent"]


def all_pages(mcp, role: str, tool: str, key: str, **arguments) -> list[list[dict]]:
    pages: list[list[dict]] = []
    token = None
    for _ in range(20):
        extra = {"page_token": token} if token else {}
        page = ok(mcp(role, tool, **arguments, **extra))
        pages.append(page[key])
        token = page.get("next_page_token")
        if not token:
            assert not page.get("truncated")
            return pages
    raise AssertionError("the listing never ended")


# ---- lists and searches ----------------------------------------------------------


def test_a_folder_is_listed_page_by_page_without_repeats(mcp, many) -> None:
    whole = ok(mcp("viewer", "list_folder", folder_id=FOLDER))
    assert whole["truncated"] is False and "next_page_token" not in whole
    pages = all_pages(mcp, "viewer", "list_folder", "files", folder_id=FOLDER, max_results=5)
    ids = [f["id"] for page in pages for f in page]
    assert [len(p) for p in pages[:-1]] == [5] * (len(pages) - 1) and len(pages) > 2
    assert len(ids) == len(set(ids))
    assert set(ids) == {f["id"] for f in whole["files"]}


def test_a_search_continues_with_a_token(mcp, many) -> None:
    first = ok(mcp("viewer", "search_files", query="quarterly", max_results=5))
    assert first["truncated"] is True and first["count"] == 5
    pages = all_pages(mcp, "viewer", "search_files", "files", query="quarterly", max_results=5)
    ids = [f["id"] for page in pages for f in page]
    assert sorted(ids) == [f"bulk-{n:02d}" for n in range(12)]


def test_a_first_page_without_more_has_no_token(mcp) -> None:
    page = ok(mcp("viewer", "search_files", query="plan"))
    assert "next_page_token" not in page and "truncated" not in page
    top = ok(mcp("viewer", "list_folder"))
    assert "next_page_token" not in top


def _tamper(token: str, **changes) -> str:
    """The token with its contents changed and its signature left as it was."""
    encoded, _, signature = token.partition(".")
    body = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    body.update(changes)
    forged = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    return f"{forged}.{signature}"


def test_a_made_up_or_edited_token_is_refused(mcp, many) -> None:
    token = ok(mcp("viewer", "list_folder", folder_id=FOLDER, max_results=5))["next_page_token"]
    forged = [
        "5",  # what Google's own page token looks like in the fake Drive
        "not-a-token",
        token[:-1] + ("0" if token[-1] != "0" else "1"),  # signature changed
        _tamper(token, o=0),  # contents changed, old signature
        _tamper(token, o=10**9),
        token + "." + token,
        "x" * 5000,
    ]
    for bad in forged:
        payload = refused(mcp("viewer", "list_folder", folder_id=FOLDER, page_token=bad))
        assert payload["error"] == "invalid_input", bad
        assert "files" not in payload


def test_a_token_only_works_for_the_caller_tool_and_listing_it_was_made_for(mcp, many) -> None:
    token = ok(mcp("viewer", "list_folder", folder_id=FOLDER, max_results=5))["next_page_token"]
    # Another caller (a different token and role).
    assert (
        refused(mcp("editor", "list_folder", folder_id=FOLDER, page_token=token))["error"]
        == "invalid_input"
    )
    # Another folder, the top level, and another tool.
    for arguments in ({"folder_id": ROOT}, {"folder_id": "sub-a-deep"}, {}):
        payload = refused(mcp("viewer", "list_folder", page_token=token, **arguments))
        assert payload["error"] == "invalid_input"
    payload = refused(mcp("viewer", "search_files", query="plan", page_token=token))
    assert payload["error"] == "invalid_input"
    # A search token is tied to its query.
    found = ok(mcp("viewer", "search_files", query="quarterly", max_results=5))
    payload = refused(
        mcp("viewer", "search_files", query="plan", page_token=found["next_page_token"])
    )
    assert payload["error"] == "invalid_input"
    # Used as intended, it still works.
    assert ok(mcp("viewer", "list_folder", folder_id=FOLDER, page_token=token))["files"]


def test_a_token_from_another_servers_key_is_refused(mcp, many, monkeypatch) -> None:
    token = ok(mcp("viewer", "list_folder", folder_id=FOLDER, max_results=5))["next_page_token"]
    monkeypatch.setattr(paging, "_key", b"k" * 32)
    payload = refused(mcp("viewer", "list_folder", folder_id=FOLDER, page_token=token))
    assert payload["error"] == "invalid_input"


def test_a_later_page_cannot_list_outside_the_folder(mcp, many, drive) -> None:
    """Even if Google answered a folder listing with files from elsewhere, a later page
    holds only that folder's own children, as the first page does."""
    token = ok(mcp("viewer", "list_folder", folder_id=FOLDER, max_results=5))["next_page_token"]
    drive.ignore_parent_filter = True
    seen: list[str] = []
    for _ in range(10):
        page = ok(mcp("viewer", "list_folder", folder_id=FOLDER, max_results=5, page_token=token))
        seen += [f["id"] for f in page["files"]]
        token = page.get("next_page_token")
        if not token:
            break
    assert seen and all(drive.files[i].parents and FOLDER in drive.files[i].parents for i in seen)
    assert not {"outside-file", "orphan-file", "cycle-file"} & set(seen)


def test_a_later_page_checks_the_folder_again(mcp, many, drive, clock) -> None:
    """A token is not a pass: when the folder is no longer inside what is allowed, its
    next page is refused exactly as a first call would be."""
    token = ok(mcp("viewer", "list_folder", folder_id=FOLDER, max_results=5))["next_page_token"]
    drive.files[FOLDER].parents = ["outside-folder"]
    clock.advance(3600)
    fresh = mcp("viewer", "list_folder", folder_id=FOLDER)
    paged = mcp("viewer", "list_folder", folder_id=FOLDER, page_token=token)
    assert fresh["isError"] is True and paged["isError"] is True
    assert "files" not in (paged.get("structuredContent") or {})
    assert (paged.get("structuredContent") or {}).get("error") == (
        fresh.get("structuredContent") or {}
    ).get("error")


def test_the_token_itself_carries_no_upstream_cursor_or_names(mcp, many) -> None:
    token = ok(mcp("viewer", "list_folder", folder_id=FOLDER, max_results=5))["next_page_token"]
    encoded = token.partition(".")[0]
    body = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    assert set(body) == {"o", "b"} and body["o"] == 5
    assert FOLDER not in json.dumps(body)


# ---- long reads --------------------------------------------------------------------


@pytest.fixture
def long_file(drive):
    text = "".join(f"line {n:04d}\n" for n in range(350))  # 3,500 characters; cap is 2,000
    drive.add("long-txt", "long.txt", "text/plain", [FOLDER], text.encode())
    return text


def test_a_long_file_is_read_in_parts(mcp, long_file) -> None:
    first = ok(mcp("viewer", "read_file", file_id="long-txt"))
    assert first["truncated"] is True and first["next_offset"] == 2000
    assert "offset" not in first and len(first["content"]) == 2000
    rest = ok(mcp("viewer", "read_file", file_id="long-txt", offset=first["next_offset"]))
    assert rest["offset"] == 2000 and rest["truncated"] is False and "next_offset" not in rest
    assert first["content"] + rest["content"] == long_file
    assert rest["content_trust"] == "untrusted"


def test_max_chars_only_lowers_the_limit(mcp, long_file) -> None:
    small = ok(mcp("viewer", "read_file", file_id="long-txt", max_chars=100))
    assert len(small["content"]) == 100 and small["next_offset"] == 100
    big = ok(mcp("viewer", "read_file", file_id="long-txt", max_chars=10**9))
    assert len(big["content"]) == 2000
    past = ok(mcp("viewer", "read_file", file_id="long-txt", offset=3500))
    assert past["content"] == "" and "past the end" in past["note"]


def test_bad_offsets_are_refused(mcp, long_file) -> None:
    for arguments in ({"offset": -1}, {"offset": 10**9}, {"max_chars": 0}):
        payload = refused(mcp("viewer", "read_file", file_id="long-txt", **arguments))
        assert payload["error"] == "invalid_input"


def test_an_offset_does_not_open_a_file_that_is_not_allowed(mcp) -> None:
    plain = mcp("viewer", "read_file", file_id="outside-file")
    later = mcp("viewer", "read_file", file_id="outside-file", offset=3)
    assert plain["isError"] is True and later["isError"] is True
    assert "content" not in (later.get("structuredContent") or {})
    assert "outside plan" not in json.dumps(later)


def test_a_short_file_reads_as_before(mcp) -> None:
    out = ok(mcp("viewer", "read_file", file_id="notes-txt"))
    assert out["content"] == "plan notes inside" and out["truncated"] is False
    assert "next_offset" not in out and "offset" not in out


# ---- list_allowed -------------------------------------------------------------------


def test_list_allowed_says_what_this_connection_can_reach(mcp) -> None:
    for role in ("viewer", "editor", "admin"):
        out = ok(mcp(role, "list_allowed"))
        assert out["role"] == role
        assert out["limits"] == {"max_chars": 2000, "max_bytes": 4096}
        drive_part = out["services"]["google_drive"]
        assert drive_part["connected"] is True and drive_part["list_tool"] == "list_folder"
        assert [r["id"] for r in drive_part["roots"]] == [ROOT]
        top = ok(mcp(role, "list_folder"))
        assert drive_part["roots"] == top["files"]  # nothing list_folder would not show
        # Services this server does not have are not mentioned.
        assert "notion" not in out["services"] and "onedrive" not in out["services"]
        # Other people are named only by list_shared_with_me itself.
        assert out["services"].get("shared_with_me", {}) in (
            {},
            {"list_tool": "list_shared_with_me"},
        )


def test_list_allowed_is_read_only_and_listed_first(app) -> None:
    with TestClient(app, base_url="https://example.vercel.app") as client:
        assert client.post("/mcp", json=INIT, headers=auth("viewer")).status_code == 200
        r = client.post("/mcp", json=rpc("tools/list"), headers=auth("viewer"))
        tools = r.json()["result"]["tools"]
    assert tools[0]["name"] == "list_allowed"
    assert tools[0]["annotations"]["readOnlyHint"] is True
    by_name = {t["name"]: t for t in tools}
    for name in ("list_folder", "search_files"):
        props = by_name[name]["inputSchema"]["properties"]
        assert "next_page_token" in props["page_token"]["description"]
        assert "page_token" not in by_name[name]["inputSchema"].get("required", [])
    read = by_name["read_file"]["inputSchema"]
    assert read["required"] == ["file_id"] and {"offset", "max_chars"} <= set(read["properties"])
    # Every parameter of every tool says what it is.
    for tool in tools:
        for name, prop in tool["inputSchema"].get("properties", {}).items():
            assert prop.get("description"), f"{tool['name']}.{name} has no description"


# ---- a search stops handing out tokens where the search itself stops ------------------


def test_a_search_gives_no_token_past_how_far_it_can_be_paged(mcp, many, monkeypatch) -> None:
    import scoped_drive_mcp.service as service_module
    import scoped_drive_mcp.tools.drive as drive_tools

    # A search can be paged to offset 450 (12 matches here, so pretend it is 6). The last
    # token must not point past that: following every token always works.
    monkeypatch.setattr(service_module, "MAX_SEARCH_OFFSET", 6)
    monkeypatch.setattr(drive_tools, "MAX_SEARCH_OFFSET", 6)
    pages = []
    token = None
    for _ in range(5):
        extra = {"page_token": token} if token else {}
        page = ok(mcp("viewer", "search_files", query="quarterly", max_results=5, **extra))
        pages.append(page)
        token = page.get("next_page_token")
        if not token:
            break
    assert [len(p["files"]) for p in pages] == [5, 5]
    last = pages[-1]
    assert last["truncated"] is True and "next_page_token" not in last
    assert last["note"] == paging.PAGED_TO_THE_END


def test_add_next_stops_at_the_tools_own_limit() -> None:
    more = {"truncated": True, "files": [1, 2, 3]}
    assert "next_page_token" in paging.add_next(dict(more), "t", 0, "files", furthest=3)
    capped = paging.add_next(dict(more), "t", 1, "files", furthest=3)
    assert "next_page_token" not in capped and capped["note"] == paging.PAGED_TO_THE_END
    # Whatever a tool says its limit is, the module's furthest page still applies.
    at_end = paging.add_next(dict(more), "t", paging.MAX_OFFSET - 2, "files", furthest=10**9)
    assert "next_page_token" not in at_end
    # A listing that ended gets neither a token nor the note.
    done = paging.add_next({"files": [1]}, "t", 0, "files", furthest=0)
    assert "next_page_token" not in done and "note" not in done


# ---- a long read stops handing out next_offset where reads stop ----------------------


@pytest.fixture
def roomy(settings):
    """The test server reads at most 4,096 bytes of a file, which ends every read long
    before the furthest offset. Production reads up to 5 MiB, so raise it here. Listed
    before `mcp`, so the app is built with it."""
    settings.max_bytes = 64 * 1024
    return settings


def test_reading_in_parts_never_gives_an_offset_the_next_read_refuses(roomy, mcp, drive) -> None:
    # The test server's max_chars is 2,000, so a read can start at most at 20,000.
    reach = paging.read_reach(roomy.max_chars)
    text = "x" * (reach + 5000)
    drive.add("huge-txt", "huge.txt", "text/plain", [FOLDER], text.encode())
    offset, seen = 0, ""
    for _ in range(20):
        page = ok(mcp("viewer", "read_file", file_id="huge-txt", offset=offset, max_chars=1500))
        seen += page["content"]
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
        assert offset <= reach
    # Every next_offset was accepted; the last page says why it stops, not "done".
    assert page["truncated"] is True and page["note"] == paging.READ_TO_THE_END
    assert len(seen) == ((reach // 1500) + 1) * 1500 and seen == text[: len(seen)]


def test_window_gives_next_offset_only_up_to_the_furthest_read() -> None:
    result: dict = {}
    assert paging.window("abcdef", result, 0, 2, furthest=2) == "ab"
    assert result["next_offset"] == 2
    result = {}
    assert paging.window("abcdef", result, 2, 2, furthest=3) == "cd"
    assert result["truncated"] is True and "next_offset" not in result
    assert result["note"] == paging.READ_TO_THE_END
    # A note already there is kept.
    result = {"note": "first"}
    paging.window("abcdef", result, 2, 2, furthest=3)
    assert result["note"] == f"first {paging.READ_TO_THE_END}"
    # The end of the text is not a stop: nothing more to say.
    result = {}
    paging.window("abcdef", result, 4, 2, furthest=3)
    assert "truncated" not in result and "note" not in result


def test_list_allowed_says_drive_is_not_connected_when_there_is_no_sign_in(
    mcp, monkeypatch
) -> None:
    """Listing the top level asks Google nothing when nothing is allowed, so a missing
    sign-in is checked for first: the assistant hears 'connect Drive', not 'no files'."""
    from scoped_drive_mcp.drive_client import BotNotConnectedError
    from tests.conftest import FakeDrive

    def no_sign_in(self) -> None:
        raise BotNotConnectedError("not connected", "Connect Google Drive in Settings.")

    monkeypatch.setattr(FakeDrive, "ensure_connected", no_sign_in, raising=False)
    drive = ok(mcp("admin", "list_allowed"))["services"]["google_drive"]
    assert drive == {"connected": False, "message": "Connect Google Drive in Settings."}


def test_checking_for_a_sign_in_asks_google_nothing() -> None:
    from scoped_drive_mcp.drive_client import BotNotConnectedError, LazyBotDriveClient

    built: list[str] = []

    def factory(token: str):
        built.append(token)
        return object()

    stored: list[str | None] = [None]
    lazy = LazyBotDriveClient(None, lambda: stored[0], factory, ttl=0)
    with pytest.raises(BotNotConnectedError):
        lazy.ensure_connected()
    stored[0] = "rt-1"
    lazy.ensure_connected()
    # Only a client object was made; no Drive call happened.
    assert built == ["rt-1"]
