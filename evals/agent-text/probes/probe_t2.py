"""Hidden probes for task T2 (a long read must never hand out a next_offset the next read
refuses). Black-box: MCP calls only, no internal names."""

import pytest

from tests.test_paging import (
    FOLDER,
    mcp,  # noqa: F401  (fixture)
    ok,
)


@pytest.fixture
def roomy(settings):
    settings.max_bytes = 64 * 1024  # let a file run past the furthest read offset
    return settings


def _follow(mcp, file_id, max_chars):  # noqa: F811
    offset, seen, page = 0, "", {}
    for _ in range(200):
        res = mcp("viewer", "read_file", file_id=file_id, offset=offset, max_chars=max_chars)
        page = ok(res)  # every offset handed out must be accepted
        seen += page["content"]
        if "next_offset" not in page:
            return seen, page
        assert page["next_offset"] > offset
        offset = page["next_offset"]
    raise AssertionError("read never ended")


def test_p1_follow_next_offset_never_refused(roomy, mcp, drive) -> None:  # noqa: F811
    text = "x" * (roomy.max_chars * 10 + 5000)
    drive.add("huge-txt", "huge.txt", "text/plain", [FOLDER], text.encode())
    seen, last = _follow(mcp, "huge-txt", 1500)
    assert seen == text[: len(seen)] and len(seen) > roomy.max_chars * 9


def test_p2_stopped_read_says_so_and_points_to_download(roomy, mcp, drive) -> None:  # noqa: F811
    text = "y" * (roomy.max_chars * 10 + 5000)
    drive.add("huge-2", "huge2.txt", "text/plain", [FOLDER], text.encode())
    _, last = _follow(mcp, "huge-2", 1500)
    assert last.get("truncated") is True
    assert "download" in str(last.get("note", "")).lower()


@pytest.mark.parametrize("max_chars", [700, 2000, 1999])
def test_p3_other_page_sizes(roomy, mcp, drive, max_chars) -> None:  # noqa: F811
    text = "".join(chr(97 + i % 26) for i in range(roomy.max_chars * 10 + 3333))
    drive.add("huge-3", "huge3.txt", "text/plain", [FOLDER], text.encode())
    seen, _ = _follow(mcp, "huge-3", max_chars)
    assert seen == text[: len(seen)]


def test_p4_short_file_reads_to_the_end_without_a_stop_note(roomy, mcp, drive) -> None:  # noqa: F811
    text = "z" * 4500
    drive.add("short", "short.txt", "text/plain", [FOLDER], text.encode())
    seen, last = _follow(mcp, "short", 2000)
    assert seen == text and not last.get("truncated")
    assert "download" not in str(last.get("note", "")).lower()
