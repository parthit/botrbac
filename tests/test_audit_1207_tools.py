"""Regressions from the 2026-12-07 audit (server bugs) and the 2026-12-03 audit (U13 to U16):
what the MCP tools answer.

- A trashed file inside the allowed items filed an approval request nobody can approve.
- `request_access` after a denial answered `isError: false`.
- `list_drops` cut its list short without saying so.
- UTF-16 and Latin-1 text files read as binary or with replacement characters.
- The top level stopped at 500 items with `truncated: false` (U13).
- Search missed files past the folder cap without saying so (U14).
- `download_file` stopped at 1 MiB with no way on, while hints sent assistants there (U15).
- `upload_file` refused base64 wrapped across lines; a Sheets note said later tabs were not
  shown while also giving `next_offset`; named roles left out export and chunked uploads (U16).

Writing into a read-only shared folder (`read_only`, not `not_shared`) is in test_peer_edit and
test_uploads; the OneDrive and Notion "read to the end" notes are in their own test files.
"""

import base64
import hashlib

import pytest

from scoped_drive_mcp import paging
from scoped_drive_mcp.drive_client import FOLDER_MIME
from scoped_drive_mcp.policy import AGENT_ROLE_TOOLS
from scoped_drive_mcp.scope import InvalidInputError, OutOfScopeError, ScopeGuard, TrashedError
from scoped_drive_mcp.service import XLSX_MIME, DriveService, decode_text
from tests.conftest import BASE_URL, EVE, ROOT, make_settings
from tests.dash import client, login, mcp_call, post
from tests.office_files import minimal_xlsx
from tests.test_agent_roles import error_text, role_call, save_role
from tests.test_drops import _send
from tests.test_drops import setup as setup  # noqa: F401 - the drops fixture
from tests.test_paging import mcp as mcp  # noqa: F401 - the MCP fixture
from tests.test_paging import ok, refused

# ---- a trashed file gets "trashed", not an approval request ---------------------------


@pytest.fixture
def owner(p2_app):
    c = client(p2_app)
    login(c)
    assert post(c, "/grant", file_id="proj").status_code == 303
    return c


def test_a_trashed_file_in_the_allowed_items_says_so_and_files_no_request(
    owner, p2_app, world
) -> None:
    requests = p2_app.state.dashboard.requests
    world.files["proj-notes"].trashed = True
    # Drive trashes what is inside a trashed folder too.
    world.files["proj-sub"].trashed = True
    world.files["proj-deep-doc"].trashed = True
    for file_id in ("proj-notes", "proj-deep-doc"):
        out = mcp_call(owner, "read_file", file_id=file_id)
        assert out["isError"] is True
        assert out["structuredContent"]["error"] == "trashed", file_id
        assert "trash" in out["structuredContent"]["message"]
    asked = mcp_call(owner, "request_access", description="notes", reason="r", file_id="proj-notes")
    assert asked["isError"] is True and asked["structuredContent"]["error"] == "trashed"
    assert requests.recent() == []
    # Outside the allowed items, a trashed file says nothing about being in the trash.
    world.files["priv-secret"].trashed = True
    outside = mcp_call(owner, "read_file", file_id="priv-secret")["structuredContent"]
    assert outside["error"] != "trashed" and "trash" not in str(outside)


def test_the_guard_tells_a_trashed_item_from_one_outside(drive, clock) -> None:
    guard = ScopeGuard(drive, ROOT, ttl=60, clock=clock)
    with pytest.raises(TrashedError):
        guard.assert_in_scope("trashed-txt")
    assert not guard.is_in_scope("trashed-txt")
    drive.files["outside-file"].trashed = True
    with pytest.raises(OutOfScopeError):
        guard.assert_in_scope("outside-file")


# ---- request_access after a denial is an error ----------------------------------------


def test_request_access_after_a_denial_is_an_error(p2_app) -> None:
    c = client(p2_app)
    login(c)
    first = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    assert post(c, first["approval_url"].removeprefix(BASE_URL) + "/deny").status_code == 303
    out = mcp_call(c, "request_access", description="payroll", reason="r", file_id="priv-secret")
    assert out["isError"] is True
    assert out["structuredContent"]["error"] == "access_denied"
    assert out["structuredContent"]["status"] == "denied"


# ---- list_drops says when there are more ------------------------------------------------


def test_list_drops_pages_and_says_when_it_is_cut_short(setup) -> None:  # noqa: F811
    _app, owner_c, eve = setup
    for n in range(3):
        assert _send(eve, name=f"cv-{n}.pdf")["isError"] is False
    post(owner_c, "/drops/allow", person=EVE, what="assistants", on="1")
    first = mcp_call(owner_c, "list_drops", max_results=2)["structuredContent"]
    assert len(first["drops"]) == 2 and first["truncated"] is True
    rest = mcp_call(owner_c, "list_drops", max_results=2, page_token=first["next_page_token"])[
        "structuredContent"
    ]
    assert len(rest["drops"]) == 1 and rest["truncated"] is False
    assert "next_page_token" not in rest
    names = {d["name"] for d in first["drops"] + rest["drops"]}
    assert names == {"cv-0.pdf", "cv-1.pdf", "cv-2.pdf"}
    forged = mcp_call(owner_c, "list_drops", page_token="abc.def")
    assert forged["isError"] is True


# ---- UTF-16 and Latin-1 text ------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "encoding"),
    [
        ("Grüße, naïve café".encode("utf-16"), "utf-16-le"),
        ("Grüße, naïve café".encode("utf-16-be"), "utf-16-be"),
        ("Grüße, naïve café".encode("utf-16-le"), "utf-16-le"),
        ("Grüße, naïve café".encode("latin-1"), "windows-1252"),
        ("﻿Grüße, naïve café".encode(), None),
    ],
)
def test_text_files_in_other_encodings_read_as_text(drive, service, data, encoding) -> None:
    drive.add("enc-txt", "enc.txt", "text/plain", [ROOT], data)
    result = service.read_file("enc-txt")
    assert result["content"] == "Grüße, naïve café"
    assert result.get("encoding") == encoding


def test_decoding_keeps_binary_out_and_mostly_utf8_as_utf8() -> None:
    assert decode_text(b"abc\x00def") is None
    assert decode_text(bytes(range(256)) * 4) is None
    assert decode_text("Grüße ünd".encode() + b"\xff") == ("Grüße ünd�", "utf-8")
    # A multi-byte character cut by the size cap is dropped, not turned into Latin-1.
    assert decode_text("Grüße".encode()[:3]) == ("Gr", "utf-8")


# ---- U13: the top level is sorted and paged ----------------------------------------------


def test_the_top_level_is_paged_past_500(drive, clock, settings, monkeypatch) -> None:
    from scoped_drive_mcp import service as service_module

    ids = [f"top-{n:03d}" for n in range(7)]
    for n, file_id in enumerate(ids):
        drive.add(file_id, f"Item {6 - n}", FOLDER_MIME if n % 2 else "text/plain", [])
    guard = ScopeGuard(drive, None, ttl=60, clock=clock, allowlist=lambda: dict.fromkeys(ids, ""))
    svc = DriveService(drive, guard, settings)
    whole = svc.list_folder(None, max_results=500)
    assert whole["truncated"] is False and len(whole["files"]) == 7
    pages, offset = [], 0
    while True:
        page = svc.list_folder(None, max_results=3, offset=offset)
        pages.append(page["files"])
        if not page["truncated"]:
            break
        offset += len(page["files"])
    assert [f["id"] for p in pages for f in p] == [f["id"] for f in whole["files"]]
    assert [len(p) for p in pages] == [3, 3, 1]
    # Over the cap, the listing says so instead of claiming it is whole.
    monkeypatch.setattr(service_module, "MAX_TOP_LEVEL", 5)
    capped = svc.list_folder(None, max_results=500)
    assert capped["truncated"] is True and "search_files" in capped["note"]


def test_the_top_level_continues_with_a_page_token(owner) -> None:
    for file_id in ("loose-doc", "loose-two"):
        assert post(owner, "/grant", file_id=file_id).status_code == 303
    first = mcp_call(owner, "list_folder", max_results=2)["structuredContent"]
    assert [f["id"] for f in first["files"]] == ["proj", "loose-doc"]  # folders first
    assert first["truncated"] is True
    rest = mcp_call(owner, "list_folder", max_results=2, page_token=first["next_page_token"])
    assert [f["id"] for f in rest["structuredContent"]["files"]] == ["loose-two"]
    assert rest["structuredContent"]["truncated"] is False


# ---- U14: search says when it hit the folder cap ----------------------------------------


def test_search_says_when_it_stopped_at_the_folder_cap(drive, clock, settings) -> None:
    capped = DriveService(
        drive, ScopeGuard(drive, ROOT, ttl=60, clock=clock, max_folders=2), settings
    )
    result = capped.search_files("plan")
    assert result["folder_limit_reached"] is True and "list_folder" in result["note"]
    whole = DriveService(drive, ScopeGuard(drive, ROOT, ttl=60, clock=clock), settings)
    assert "folder_limit_reached" not in whole.search_files("plan")


# ---- U15: download_file goes on from a byte offset ------------------------------------


def test_download_file_continues_from_a_byte_offset(drive, service) -> None:
    data = bytes(range(256)) * 20  # 5,120 bytes; the test server returns 4,096 at a time
    drive.add("big-bin", "big.bin", "application/octet-stream", [ROOT], data)
    first = service.download_file("big-bin")
    assert first["truncated"] is True and first["next_byte_offset"] == 4096
    rest = service.download_file("big-bin", byte_offset=first["next_byte_offset"])
    assert rest["truncated"] is False and rest["byte_offset"] == 4096
    got = base64.b64decode(first["content_base64"]) + base64.b64decode(rest["content_base64"])
    assert got == data
    past = service.download_file("big-bin", byte_offset=len(data))
    assert past["byte_count"] == 0 and "past the end" in past["note"]
    for bad in (-1, True, "4096"):
        with pytest.raises(InvalidInputError):
            service.download_file("big-bin", byte_offset=bad)
    # The share check runs on every part.
    with pytest.raises(Exception, match="not shared"):
        service.download_file("outside-file", byte_offset=10)


def test_the_read_to_the_end_note_names_a_tool_that_can_go_on() -> None:
    assert "byte_offset" in paging.READ_TO_THE_END
    # OneDrive's bytes come a part at a time too, from its own service and not from Drive.
    assert 'download_file with service="onedrive"' in paging.READ_TO_THE_END_ONEDRIVE
    for note in (paging.READ_TO_THE_END_NOTION,):
        assert "download_file" not in note and "export_file" not in note


def test_download_file_takes_byte_offset_over_mcp(mcp, drive) -> None:  # noqa: F811
    drive.add("big-bin", "big.bin", "application/octet-stream", ["sub-a"], b"x" * 5000)
    part = ok(mcp("viewer", "download_file", file_id="big-bin", byte_offset=4096))
    assert part["byte_count"] == 904 and part["byte_offset"] == 4096
    bad = refused(mcp("viewer", "download_file", file_id="big-bin", byte_offset=-1))
    assert bad["error"] == "invalid_input"


# ---- U16 ---------------------------------------------------------------------------------


def test_upload_file_takes_base64_wrapped_across_lines(drive, service) -> None:
    data = b"line-wrapped upload " * 10
    wrapped = base64.encodebytes(data).decode()
    assert "\n" in wrapped.strip()
    made = service.upload_file(
        "w.bin", "application/octet-stream", content_base64=wrapped, parent_id=ROOT
    )
    assert drive.files[made["id"]].content == data
    with pytest.raises(InvalidInputError, match="limit"):
        service.upload_file(
            "big.bin", "application/octet-stream", content_base64="QUFB\n" * 5000, parent_id=ROOT
        )


def test_a_sheet_cut_in_a_tab_points_to_next_offset_when_there_is_one(drive, guard) -> None:
    workbook = minimal_xlsx(
        [["short"]],
        sheet="First",
        more=[("Second", [["x" * 50] for _ in range(40)]), ("Third", [["later tab"]])],
    )
    drive.add("sheet-tabs", "Bookings", "application/vnd.google-apps.spreadsheet", [ROOT])
    drive.files["sheet-tabs"].exports[XLSX_MIME] = workbook
    small = DriveService(drive, guard, make_settings(max_bytes=100_000, max_chars=1000))
    result = small.read_file("sheet-tabs")
    assert result["next_offset"] == 1000
    assert "'Second'" in result["note"] and "next_offset" in result["note"]
    assert "not shown" not in result["note"]
    text, part = result["content"], result
    while "next_offset" in part:
        part = small.read_file("sheet-tabs", offset=part["next_offset"])
        text += part["content"]
    assert "later tab" in text


@pytest.fixture
def role_owner(p2_app):
    c = client(p2_app)
    login(c)
    for file_id in ("proj", "loose-doc"):
        assert post(c, "/grant", file_id=file_id).status_code == 303
    assert save_role(c, "Writer", "editor", "proj", "loose-doc").status_code == 303
    return c


def test_a_named_role_has_export_and_chunked_uploads_inside_its_own_items(role_owner) -> None:
    assert {"export_file", "save_export", "start_upload", "finish_upload"} <= AGENT_ROLE_TOOLS
    exported = role_call(role_owner, "writer", "export_file", file_id="loose-doc", format="txt")
    assert exported["isError"] is False, exported
    data = b"%PDF-1.4 role upload"
    args = {
        "name": "r.pdf",
        "mime_type": "application/pdf",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    started = role_call(role_owner, "writer", "start_upload", parent_id="proj", **args)
    assert started["isError"] is False, started
    upload_id = started["structuredContent"]["upload_id"]
    sent = role_call(
        role_owner,
        "writer",
        "append_chunk",
        upload_id=upload_id,
        index=0,
        content_base64=base64.b64encode(data).decode(),
    )
    assert sent["isError"] is False, sent
    done = role_call(role_owner, "writer", "finish_upload", upload_id=upload_id)
    assert done["isError"] is False, done
    # Still only inside the role's items, and never into another person's folder.
    outside = role_call(role_owner, "writer", "start_upload", parent_id="priv", **args)
    assert outside["structuredContent"]["error"] == "role_scope"
    shared = role_call(
        role_owner, "writer", "start_upload", parent_id="proj", owner="eve@example.com", **args
    )
    assert "not available through a named role" in error_text(shared)
    # The level still applies: a read-only connection through the role cannot upload.
    read_only = role_call(
        role_owner, "writer", "start_upload", as_level="viewer", parent_id="proj", **args
    )
    assert read_only["isError"] is True


def test_binary_with_no_nul_bytes_is_not_read_as_windows_1252() -> None:
    """Review of #170: bytes that are not UTF-8 fell through to Windows-1252 as text even
    when most of them were control characters."""
    from scoped_drive_mcp.service import decode_text

    controls = bytes(b for b in range(1, 32) if b not in b"\t\n\r") + bytes(range(0x80, 0xA0))
    blob = (controls + b"\xff\xfeAB") * 200
    assert decode_text(blob) is None
    assert decode_text("Grüße, naïve café".encode("latin-1")) == (
        "Grüße, naïve café",
        "windows-1252",
    )
