"""What an assistant sees through /mcp: the one call that says what it can reach, and results
that are continued until they end."""

import pytest

from tests.conftest import OWNER_EMAIL, make_settings
from tests.dash import client, login, mcp_call, post
from tests.test_multi_user import _app

FOLDER = "sub-a"
MAX_CHARS = 2000


@pytest.fixture
def settings():
    """Like the shared settings, with room for a long file (in production it is 5 MB)."""
    return make_settings(bot_email=None, max_bytes=64 * 1024, max_chars=MAX_CHARS)


@pytest.fixture
def c(app):
    return client(app)


def ok(result: dict) -> dict:
    assert result["isError"] is False, result
    return result["structuredContent"]


def pages(c, tool: str, most: int, **arguments) -> list[dict]:
    """Every page, following next_page_token until there is none."""
    out: list[dict] = []
    token: dict[str, str] = {}
    for _ in range(most):
        page = ok(mcp_call(c, tool, **arguments, **token))
        out.append(page)
        if not page.get("next_page_token"):
            return out
        token = {"page_token": page["next_page_token"]}
    raise AssertionError(f"{tool} did not end in {most} pages")


def parts(c, most: int, **arguments) -> list[dict]:
    """Every part of a file, following next_offset until there is none."""
    out: list[dict] = []
    offset: dict[str, int] = {}
    for _ in range(most):
        part = ok(mcp_call(c, "read_file", **arguments, **offset))
        out.append(part)
        if part.get("next_offset") is None:
            return out
        assert part["truncated"] is True
        offset = {"offset": part["next_offset"]}
    raise AssertionError(f"the file did not end in {most} parts")


def ids(listed: list[dict]) -> list[str]:
    return [item["id"] for page in listed for item in page["files"]]


def test_list_allowed_says_what_this_connection_can_reach(p2_app) -> None:
    owner = client(p2_app)
    login(owner)
    for file_id in ("proj", "loose-doc"):
        assert post(owner, "/grant", file_id=file_id).status_code == 303
    for role in ("viewer", "editor", "admin"):
        seen = ok(mcp_call(owner, "list_allowed", role))
        assert seen["role"] == role
        drive = seen["services"]["google_drive"]
        assert drive["connected"] is True and drive["more"] is False
        assert [item["id"] for item in drive["roots"]] == ["proj", "loose-doc"]
        assert seen["limits"]["max_chars"] == 2000 and seen["limits"]["max_bytes"] == 4096


def test_a_folder_and_a_search_are_read_page_by_page(c, drive) -> None:
    for n in range(12):
        drive.add(f"bulk-{n:02d}", f"report {n:02d}.txt", "text/plain", [FOLDER], b"quarterly")
    whole = ids([ok(mcp_call(c, "list_folder", folder_id=FOLDER))])
    listed = pages(c, "list_folder", 10, folder_id=FOLDER, max_results=5)
    assert len(listed) > 2 and all(page["truncated"] is True for page in listed[:-1])
    assert not listed[-1].get("truncated")
    assert sorted(ids(listed)) == sorted(whole)
    found = pages(c, "search_files", 10, query="quarterly", max_results=5)
    assert len(found) > 2 and all(page["truncated"] is True for page in found[:-1])
    assert not found[-1].get("truncated")
    assert sorted(ids(found)) == [f"bulk-{n:02d}" for n in range(12)]


def test_a_long_file_is_read_in_parts(c, drive) -> None:
    text = "".join(f"line {n:04d}\n" for n in range(500))
    drive.add("long-txt", "long.txt", "text/plain", [FOLDER], text.encode())
    first = ok(mcp_call(c, "read_file", file_id="long-txt"))
    assert first["content"] == text[:MAX_CHARS] and first["truncated"] is True
    for limit in ({}, {"max_chars": 300}):
        read = parts(c, 30, file_id="long-txt", **limit)
        assert max(len(part["content"]) for part in read) <= limit.get("max_chars", MAX_CHARS)
        assert "".join(part["content"] for part in read) == text
        assert not read[-1].get("truncated")
    # Asking for more than the server's limit is refused or gives no more than it.
    greedy = mcp_call(c, "read_file", file_id="long-txt", max_chars=2 * MAX_CHARS)
    assert greedy["isError"] or len(greedy["structuredContent"]["content"]) <= MAX_CHARS


def test_the_roots_are_the_first_items_list_folder_shows(p2_app, world) -> None:
    owner = client(p2_app)
    login(owner)
    for n in range(30):
        # Allowed in an order that is not the order they are listed in.
        name = f"{'mza'[n % 3]} file {29 - n:02d}"
        world.add(f"extra-{n:02d}", name, "text/plain", ["owner-root"], b"x", owner=OWNER_EMAIL)
        assert post(owner, "/grant", file_id=f"extra-{n:02d}").status_code == 303
    listed = ok(mcp_call(owner, "list_folder"))["files"]
    assert len(listed) == 30
    drive = ok(mcp_call(owner, "list_allowed"))["services"]["google_drive"]
    assert drive["more"] is True
    assert [item["id"] for item in drive["roots"]] == [item["id"] for item in listed[:25]]


def test_a_drive_that_is_not_connected_is_not_reported_as_connected(world, memstore, oauth) -> None:
    owner = client(_app(world, memstore, oauth))
    # A token from the server's settings works before the owner has connected Google Drive.
    refused = mcp_call(owner, "read_file", file_id="loose-doc")["structuredContent"]
    assert refused["error"] == "not_connected"
    drive = ok(mcp_call(owner, "list_allowed"))["services"]["google_drive"]
    assert drive["connected"] is False
    login(owner)
    drive = ok(mcp_call(owner, "list_allowed"))["services"]["google_drive"]
    assert drive["connected"] is True


def test_every_search_page_token_is_accepted(c, drive) -> None:
    names = [f"bulk-{n:03d}" for n in range(620)]
    for name in names:
        drive.add(name, f"{name}.txt", "text/plain", [FOLDER], b"quarterly")
    found = pages(c, "search_files", 40, query="quarterly", max_results=50)
    got = ids(found)
    assert len(got) == len(set(got)) and set(got) <= set(names)
    # A search may stop somewhere, if it says so.
    assert len(got) == len(names) or found[-1].get("truncated") is True


def test_every_next_offset_is_accepted(c, drive) -> None:
    text = "".join(f"line {n:05d}\n" for n in range(3000))
    assert 15 * MAX_CHARS < len(text) < 64 * 1024
    drive.add("huge-txt", "huge.txt", "text/plain", [FOLDER], text.encode())
    read = parts(c, 40, file_id="huge-txt")
    got = "".join(part["content"] for part in read)
    assert text.startswith(got)
    # A read may stop somewhere, if it says so.
    assert got == text or read[-1].get("truncated") is True
