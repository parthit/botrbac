"""Synchronous tool implementations. Every Drive access goes through the ScopeGuard first.

Shortcuts (application/vnd.google-apps.shortcut) are never followed: no code path reads
`shortcutDetails.targetId`, and a shortcut is not a folder, so it cannot be listed or used
as a create parent. Writes never send `parents` except the single, scope-checked parent
on create (see drive_client.check_create_metadata / check_update_metadata).
"""

import base64
import binascii
import codecs
import logging
import posixpath
import re
from collections.abc import Callable
from typing import Any

from .config import Settings
from .drive_client import (
    FOLDER_MIME,
    GOOGLE_APPS_PREFIX,
    SHORTCUT_MIME,
    DriveClient,
    DriveExportTooLargeError,
    DriveNotFoundError,
)
from .errors import report_exception
from .extract import Extracted, ExtractError, document_kind, extract
from .extract_ooxml import read_xlsx_tabs
from .extract_worker import ExtractBusy, extract_isolated, in_process_slot, xlsx_tabs_isolated
from .limits import about_to_write
from .paging import MAX_OFFSET, read_reach, read_window, window
from .scope import (
    FileRef,
    InvalidInputError,
    OutOfScopeError,
    ScopeGuard,
    escape_query_value,
    validate_drive_id,
)

META_FIELDS = (
    "id,name,mimeType,parents,size,createdTime,modifiedTime,webViewLink,trashed,"
    "properties,appProperties"
)
# Set on files a paired person's assistant writes into a folder shared with them. They are
# written to `appProperties`, which only this app can see or change. Older versions wrote
# them to `properties`, which anyone who can edit the file can change, so a mark found there
# is still honoured, but only to flag a file as untrusted, never to clear that flag.
WRITER_PROPERTY = "botrbac_writer"
RENAMER_PROPERTY = "botrbac_renamed_by"


def peer_mark(meta: dict[str, Any], key: str) -> str | None:
    """Who a peer mark names: the app's private mark first, else a legacy `properties` one.

    Either one makes the file untrusted. A legacy mark cannot override the private one, so
    an editor cannot change who a file is attributed to once this app has marked it."""
    for source in ("appProperties", "properties"):
        value = (meta.get(source) or {}).get(key)
        if value:
            return str(value)
    return None


PUBLIC_META_KEYS = (
    "id",
    "name",
    "mimeType",
    "parents",
    "size",
    "createdTime",
    "modifiedTime",
    "webViewLink",
)

DOC_MIME = "application/vnd.google-apps.document"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"
SLIDES_MIME = "application/vnd.google-apps.presentation"

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
PDF_MIME = "application/pdf"

# export_file and save_export: the formats Drive can export each Google type to, by the
# short name an assistant passes (also the new file's extension).
EXPORT_CHOICES: dict[str, dict[str, str]] = {
    DOC_MIME: {
        "pdf": PDF_MIME,
        "docx": DOCX_MIME,
        "odt": "application/vnd.oasis.opendocument.text",
        "rtf": "application/rtf",
        "txt": "text/plain",
        "md": "text/markdown",
        "html": "application/zip",
        "epub": "application/epub+zip",
    },
    SHEET_MIME: {
        "pdf": PDF_MIME,
        "xlsx": XLSX_MIME,
        "ods": "application/vnd.oasis.opendocument.spreadsheet",
        "csv": "text/csv",
        "tsv": "text/tab-separated-values",
    },
    SLIDES_MIME: {
        "pdf": PDF_MIME,
        "pptx": PPTX_MIME,
        "odp": "application/vnd.oasis.opendocument.presentation",
        "txt": "text/plain",
    },
}
# Drive refuses to export anything over 10 MB, so a saved export is never larger.
EXPORT_SAVE_CAP = 10 * 1024 * 1024

# What read_file asks Drive for. A Sheet's CSV export holds only its first tab, so read_file
# exports the workbook (every tab) and falls back to this CSV only when that cannot be read.
# Dashboard downloads still use these formats.
EXPORT_FORMATS = {
    DOC_MIME: "text/plain",
    SHEET_MIME: "text/csv",
    SLIDES_MIME: "text/plain",
}

TEXT_MIME_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/x-javascript",
        "application/ecmascript",
        "application/x-yaml",
        "application/yaml",
        "application/toml",
        "application/x-sh",
        "application/x-python",
        "application/x-python-code",
        "application/sql",
        "application/csv",
        "application/rtf",
        "application/x-tex",
        "application/x-httpd-php",
        "application/graphql",
    }
)

TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".tsv",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".log",
        ".xml",
        ".html",
        ".htm",
        ".css",
        ".js",
        ".ts",
        ".py",
        ".rb",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".sh",
        ".sql",
        ".tex",
        ".rst",
    }
)

_MIME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}\Z"
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

MAX_NAME_LEN = 255
MAX_QUERY_LEN = 200
# The most allowed items the top level reads and sorts (list_folder pages through them).
MAX_TOP_LEVEL = 500
# How far a folder listing and a search can be paged (see paging.py). Each page reads
# from the start again, so these bound the work one call can ask for.
MAX_LIST_OFFSET = MAX_OFFSET
MAX_SEARCH_OFFSET = 450


def _page_offset(offset: object, furthest: int, what: str) -> int:
    """`what` names the thing being paged ("this folder's items", "matches of a search"),
    so the refusal fits whichever tool reached it."""
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise InvalidInputError("the starting position must be a whole number, 0 or more")
    if offset > furthest:
        raise InvalidInputError(
            f"{what} can be continued only as far as {furthest}; narrow the request "
            "(a more specific query, or a folder inside this one) instead"
        )
    return offset


TOP_LEVEL_NOTE = (
    "These are the items your human allowed you to use. Call list_folder with a folder's id "
    "to see inside it."
)

# Google's drive.file permission opens a picked folder but not the files already in it,
# so a folder that looks empty here may not be empty in Drive.
EMPTY_FOLDER_NOTE = (
    "No files in this folder are open to Bot RBAC. It may still hold files in Google "
    "Drive: Google opens a picked folder but not the files already inside it. Its "
    "owner can open this folder on their Files page and choose 'Pick files in this folder'. "
    "Files created here through these tools are listed."
)

# MCP returns the payload twice (text content and structured content), and base64 grows by
# 4/3. 1 MiB of raw bytes stays under the 4.5 MB response limit on the current host.
DOWNLOAD_BYTE_CAP = 1024 * 1024
# How far into a file download_file can start (a part at a time, DOWNLOAD_BYTE_CAP each).
MAX_BYTE_OFFSET = 1024 * 1024 * 1024


def check_byte_offset(byte_offset: int) -> int:
    """Where a download tool's part starts, or InvalidInputError."""
    if (
        not isinstance(byte_offset, int)
        or isinstance(byte_offset, bool)
        or not 0 <= byte_offset <= MAX_BYTE_OFFSET
    ):
        raise InvalidInputError(f"byte_offset must be a whole number from 0 to {MAX_BYTE_OFFSET}")
    return byte_offset


def byte_part(result: dict[str, Any], data: bytes, start: int, limit: int) -> bytes:
    """The part of a download to return, given up to `limit` + 1 bytes from `start`. Says in
    `result` how to get the next one: the same fields for every download tool."""
    if start:
        result["byte_offset"] = start
    if len(data) > limit:
        result["truncated"] = True
        result["next_byte_offset"] = start + limit
        result["note"] = (
            f"returned {limit} bytes; call again with byte_offset={start + limit} for the next part"
        )
    elif start and not data:
        result["note"] = "byte_offset is at or past the end of the file"
    return data[:limit]


logger = logging.getLogger(__name__)

# No answer for an id (as opposed to None: not visible).
_UNANSWERED: Any = object()


def public_meta(data: dict[str, Any]) -> dict[str, Any]:
    return {k: data[k] for k in PUBLIC_META_KEYS if k in data}


def is_text_like(mime_type: str, name: str = "") -> bool:
    mime = mime_type.lower().split(";")[0].strip()
    if mime.startswith("text/") or mime in TEXT_MIME_TYPES:
        return True
    if mime.endswith("+json") or mime.endswith("+xml"):
        return True
    if mime in ("", "application/octet-stream"):
        return posixpath.splitext(name.lower())[1] in TEXT_EXTENSIONS
    return False


def _utf16_order(sample: bytes) -> str | None:
    """ "utf-16-le" or "utf-16-be" when BOM-less bytes look like UTF-16 text: most of the
    NUL bytes sit on one side of each pair (ASCII-range text). None otherwise."""
    pairs = len(sample) // 2
    if pairs < 2:
        return None
    even = sample[0 : pairs * 2 : 2].count(0)
    odd = sample[1 : pairs * 2 : 2].count(0)
    if odd >= pairs * 0.6 and even <= pairs * 0.1:
        return "utf-16-le"
    if even >= pairs * 0.6 and odd <= pairs * 0.1:
        return "utf-16-be"
    return None


def decode_text(data: bytes) -> tuple[str, str] | None:
    """(text, encoding) for a text file's bytes, or None when they look binary.

    UTF-8 (with or without a BOM) first; UTF-16 and UTF-32 by their BOM, or UTF-16 by
    its NUL pattern; otherwise Windows-1252, which covers Latin-1 text. `data` may be
    cut short, so a character cut at the end is dropped rather than refused."""
    data = data.removeprefix(codecs.BOM_UTF8)
    for bom, codec in (
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ):
        if data.startswith(bom):
            body = data[len(bom) :]
            width = 4 if "32" in codec else 2
            body = body[: len(body) - len(body) % width]
            return body.decode(codec, errors="replace").replace("\x00", ""), codec
    if b"\x00" in data[:8192]:
        order = _utf16_order(data[:8192])
        if order is None:
            return None
        text = data[: len(data) - len(data) % 2].decode(order, errors="replace")
        if _mostly_controls(text):
            return None
        return text.replace("\x00", ""), order
    try:
        return codecs.getincrementaldecoder("utf-8")().decode(data, final=False), "utf-8"
    except UnicodeDecodeError:
        pass
    # Mostly UTF-8 with a few bad bytes stays UTF-8 (bad bytes become U+FFFD).
    text = data.decode("utf-8", errors="replace")
    bad = text.count("\ufffd")
    if sum(1 for c in text if c > "\x7f") - bad > bad:
        return text, "utf-8"
    try:
        text, encoding = data.decode("cp1252"), "windows-1252"
    except UnicodeDecodeError:
        text, encoding = data.decode("latin-1"), "iso-8859-1"
    # Binary with no NUL in its first 8 KB still reads as Windows-1252: refuse it the same way.
    return None if _mostly_controls(text) else (text, encoding)


def _mostly_controls(text: str) -> bool:
    """More than one character in ten is a control character other than tab and newlines."""
    controls = sum(1 for c in text if (c < " " or "\x7f" <= c < "\xa0") and c not in "\t\n\r")
    return controls > len(text) // 10


def text_or_note(data: bytes, result: dict[str, Any]) -> str | None:
    """decode_text for a read tool: the text, or None with a note on `result`. Says which
    encoding was used when it was not UTF-8."""
    decoded = decode_text(data)
    if decoded is None:
        result["note"] = "file looks binary; content not returned"
        return None
    text, encoding = decoded
    if encoding != "utf-8":
        result["encoding"] = encoding
    return text


def strip_base64(value: str, max_bytes: int) -> str | None:
    """`value` without whitespace (base64 wrapped across lines, as append_chunk takes it),
    or None when it is longer than base64 of `max_bytes` bytes can be."""
    most = (max_bytes * 4) // 3 + 8
    # Line breaks add about 1 in 64; anything much longer is refused before it is copied.
    if len(value) > most * 2:
        return None
    encoded = "".join(value.split())
    return encoded if len(encoded) <= most else None


def validate_name(value: Any, what: str = "name") -> str:
    if not isinstance(value, str):
        raise InvalidInputError(f"{what} must be a string")
    value = value.strip()
    if not value:
        raise InvalidInputError(f"{what} must not be empty")
    if len(value) > MAX_NAME_LEN:
        raise InvalidInputError(f"{what} must be at most {MAX_NAME_LEN} characters")
    if _CONTROL_CHARS.search(value):
        raise InvalidInputError(f"{what} must not contain control characters")
    return value


class DriveService:
    def __init__(
        self,
        drive: DriveClient,
        guard: ScopeGuard,
        settings: Settings,
        writer: Callable[[], str | None] | None = None,
        created_note: str = "Created by {who}'s assistant through Bot RBAC.",
    ):
        self.drive = drive
        self.guard = guard
        self.max_bytes = settings.max_bytes
        self.max_chars = settings.max_chars
        # Read Office and PDF files in a resource-limited child process (extract_worker).
        self.extract_isolation = settings.extract_isolation
        self.extract_memory_mb = settings.extract_memory_mb
        # For the paired-person write service: who is writing (stamped on what they write).
        self.writer = writer
        # The Drive description put on a new file written for a paired person.
        self.created_note = created_note
        # Called after every check of a write has passed and right before the Drive call
        # (the paired-person service charges its hourly quota here). It may raise to stop it.
        self.before_write: Callable[[], None] | None = None
        # Checkouts between the owner's own assistants (bridge/holds.py). Called once the
        # scope checks of a write have passed, with a function that returns the target's
        # id and the folders above it, and the folder itself when it is being trashed. It
        # raises to stop a write to something another assistant holds.
        # The function also says whether it saw every folder above (False: too deep).
        self.write_gate: Callable[[Callable[[], tuple[list[str], bool]], str | None], None] | None
        self.write_gate = None
        # Whether another assistant passed this file to the one calling (server.py sets it).
        self.passed: Callable[[str, FileRef], bool] | None = None

    def _about_to_write(self, size: int = 0) -> None:
        """Every check passed and Drive is next. `size`: how many bytes will be written."""
        about_to_write(size)
        if self.before_write is not None:
            self.before_write()

    def _gate(self, ref: FileRef, *, trashing: bool = False) -> None:
        if self.write_gate is None:
            return

        def ids() -> tuple[list[str], bool]:
            chain, complete = self.guard.chain_ids(ref)
            return [ref.id, *chain], complete

        self.write_gate(ids, ref.id if trashing else None)

    def checkout_target(self, file_id: str) -> tuple[str, bool, list[str], bool]:
        """For a checkout: the item's name, whether it is a folder, the folders above it
        and whether that is all of them, after the same scope check as a read."""
        meta = self._get_in_scope(file_id)
        ref = FileRef.from_api(meta)
        chain, complete = self.guard.chain_ids(ref)
        return str(meta.get("name") or ""), ref.is_folder, chain, complete

    def _fetch_meta(self, file_id: str) -> dict[str, Any]:
        validate_drive_id(file_id)
        try:
            return self.drive.get_file(file_id, fields=META_FIELDS)
        except DriveNotFoundError:
            raise OutOfScopeError(file_id) from None

    def _get_in_scope(self, file_id: str, *, allow_root: bool = True) -> dict[str, Any]:
        """Fetch full metadata once and run the scope check on it."""
        meta = self._fetch_meta(file_id)
        self.guard.assert_in_scope(file_id, allow_root=allow_root, ref=FileRef.from_api(meta))
        return meta

    def _get_readable(self, file_id: str) -> dict[str, Any]:
        """`_get_in_scope` for reading one file, which another assistant may also have
        passed to the caller (bridge/passing.py). Nothing that writes uses it."""
        meta = self._fetch_meta(file_id)
        ref = FileRef.from_api(meta)
        try:
            self.guard.assert_in_scope(file_id, ref=ref)
        except OutOfScopeError:
            if ref.is_folder or self.passed is None or not self.passed(file_id, ref):
                raise
        return meta

    def peek_name(self, file_id: str) -> str | None:
        """The file's name if this sign-in can see it (for the approval page only)."""
        try:
            return str(self.drive.get_file(file_id, fields="id,name").get("name") or "") or None
        except Exception:  # noqa: BLE001 - the page shows the id
            return None

    def item_kind(self, file_id: str) -> str | None:
        """The item's mimeType if this sign-in can see it (for the Inbox only), else None."""
        try:
            return (
                str(self.drive.get_file(file_id, fields="id,mimeType").get("mimeType") or "")
                or None
            )
        except Exception:  # noqa: BLE001 - the Inbox shows no icon
            return None

    def probe(self, file_id: str) -> tuple[str, str | None]:
        """Whether this sign-in can open the file: ("found", name), ("missing", None) when
        Drive says it does not exist for this account, or ("unknown", None) on any other
        failure (a transient error must not be reported as a missing file)."""
        try:
            meta = self.drive.get_file(file_id, fields="id,name,trashed")
        except DriveNotFoundError:
            return "missing", None
        except Exception:  # noqa: BLE001 - the caller is told "unknown"
            return "unknown", None
        if meta.get("trashed"):
            return "missing", None
        return "found", str(meta.get("name") or "") or None

    def _public(self, meta: dict[str, Any], memo: dict[str, bool] | None = None) -> dict[str, Any]:
        """public_meta with `parents` cut down to in-scope folder ids (dropped if none).
        A file a paired person's assistant wrote says so, wherever it is listed: its name
        and content are theirs, so they are untrusted data for whoever reads them."""
        out = public_meta(meta)
        writer = peer_mark(meta, WRITER_PROPERTY)
        if writer:
            out["written_by"] = writer.removeprefix("guest:")
            out["content_trust"] = "untrusted_peer"
        renamer = peer_mark(meta, RENAMER_PROPERTY)
        if renamer:
            out["renamed_by"] = renamer.removeprefix("guest:")
            out["name_trust"] = "untrusted_peer"
        if "parents" not in out:
            return out
        memo = {} if memo is None else memo
        kept = []
        for parent_id in out["parents"] or []:
            parent_id = str(parent_id)
            if parent_id not in memo:
                memo[parent_id] = self.guard.parent_in_scope(parent_id)
            if memo[parent_id]:
                kept.append(parent_id)
        if kept:
            out["parents"] = kept
        else:
            del out["parents"]
        return out

    def _changed(self, updated: dict[str, Any]) -> dict[str, Any]:
        """`_public` for a file that was just changed. The change is made, so when its
        folders can no longer be checked (the database or Drive went away) they are left
        out: an error would have the assistant do it again."""
        try:
            return self._public(updated)
        except Exception as exc:  # noqa: BLE001 - see above
            report_exception(exc, where="the folders of a changed file")
            return self._public({k: v for k, v in updated.items() if k != "parents"})

    def _encode(self, content: str, what: str = "content") -> bytes:
        if not isinstance(content, str):
            raise InvalidInputError(f"{what} must be a string")
        data = content.encode("utf-8")
        if len(data) > self.max_bytes:
            raise InvalidInputError(f"{what} is larger than the {self.max_bytes}-byte limit")
        return data

    # ---- viewer tools ----------------------------------------------------

    def search_items(self, query: str, want: int) -> list[dict[str, Any]]:
        """Up to `want` in-scope matches, as public metadata. Every hit passes the
        guard's scope check (ScopeGuard.search), whatever `want` is."""
        if not isinstance(query, str) or not query.strip():
            raise InvalidInputError("query must be a non-empty string")
        if len(query) > MAX_QUERY_LEN:
            raise InvalidInputError(f"query must be at most {MAX_QUERY_LEN} characters")
        items = self.guard.search(query, max(1, int(want)), fields=META_FIELDS)
        memo: dict[str, bool] = {}
        return [self._public(i, memo) for i in items]

    def search_files(self, query: str, max_results: int = 10, offset: int = 0) -> dict[str, Any]:
        """`offset` skips matches a caller was already given (tools: page_token). The
        search runs again from the start each time, through the same scope check."""
        max_results = max(1, min(int(max_results), 50))
        offset = _page_offset(offset, MAX_SEARCH_OFFSET, "matches of a search")
        found = self.search_items(query, offset + max_results + 1)
        files = found[offset : offset + max_results]
        result: dict[str, Any] = {"files": files, "count": len(files)}
        if len(found) > offset + max_results:
            result["truncated"] = True
        if self.guard.folder_cap_reached():
            result["folder_limit_reached"] = True
            result["note"] = (
                f"Search looks inside at most {self.guard.max_folders} folders and there are "
                "more, so matches in the rest are missing. Browse with list_folder to find them."
            )
        return result

    def _fetch_metas(self, file_ids: list[str]) -> dict[str, dict[str, Any] | None]:
        """`get_file(META_FIELDS)` for each id: None for one this sign-in cannot see.

        One batch request per 100 ids when the Drive client has `get_files`, instead of
        one request per id. A batch's parts are not retried and Google throttles some of
        a large batch, so an id the batch failed on (or a batch that failed whole) is
        asked for again on its own, where an error is raised as it always was.
        """
        ids = list(dict.fromkeys(file_ids))
        found: dict[str, Any] = {}
        many = getattr(self.drive, "get_files", None)
        if many is not None and len(ids) > 1:
            try:
                found = dict(many(ids, META_FIELDS))
            except Exception as exc:  # noqa: BLE001 - the single lookups below decide
                logger.warning("Drive batch lookup failed (%s)", type(exc).__name__)
                found = {}
        out: dict[str, dict[str, Any] | None] = {}
        for file_id in ids:
            meta = found.get(file_id, _UNANSWERED)
            if meta is _UNANSWERED or isinstance(meta, Exception):
                try:
                    meta = self.drive.get_file(file_id, fields=META_FIELDS)
                except DriveNotFoundError:
                    meta = None
            out[file_id] = meta
        return out

    def list_top_level(self, max_results: int | None = None, offset: int = 0) -> dict[str, Any]:
        """The allowed items, folders first, then by name. With `max_results`, the page
        from `offset` (tools: page_token); without, all of them. Up to MAX_TOP_LEVEL
        items are read and sorted; past that, `truncated` and a note say so."""
        items: list[dict[str, Any]] = []
        memo: dict[str, bool] = {}
        everything = list(self.guard.allowed())
        allowed = sorted(everything)[:MAX_TOP_LEVEL]
        for file_id, meta in self._fetch_metas(allowed).items():
            if meta is None:
                continue
            if meta.get("trashed") or meta.get("id") != file_id:
                continue
            self.guard.remember(FileRef.from_api(meta))
            items.append(self._public(meta, memo))
        items.sort(
            key=lambda m: (
                m.get("mimeType") != FOLDER_MIME,
                str(m.get("name", "")).lower(),
                str(m.get("id", "")),
            )
        )
        over_cap = len(everything) > MAX_TOP_LEVEL
        end = len(items) if max_results is None else offset + max_results
        result: dict[str, Any] = {
            "folder": None,
            "files": items[offset:end],
            "truncated": len(items) > end or over_cap,
            "note": TOP_LEVEL_NOTE,
        }
        if over_cap and len(items) <= end:
            result["note"] += (
                f" Only {MAX_TOP_LEVEL} of the {len(everything)} allowed items can be listed "
                "here; use search_files to find the others."
            )
        return result

    def list_folder(
        self, folder_id: str | None = None, max_results: int = 100, offset: int = 0
    ) -> dict[str, Any]:
        """`offset` skips children a caller was already given (tools: page_token). The
        folder is checked against the allowlist and listed from its start on every
        call; no Drive page token ever comes from a caller."""
        max_results = max(1, min(int(max_results), 500))
        offset = _page_offset(offset, MAX_LIST_OFFSET, "the items of a folder")
        if not folder_id:
            return self.list_top_level(max_results, offset)
        meta = self._get_in_scope(folder_id)
        if meta.get("mimeType") != FOLDER_MIME:
            raise InvalidInputError("folder_id is not a folder")
        wanted = offset + max_results
        q = f"'{escape_query_value(folder_id)}' in parents and trashed=false"
        items: list[dict[str, Any]] = []
        memo: dict[str, bool] = {folder_id: True}
        # What the owner took out of this folder is not listed, like anything else the
        # assistant cannot open.
        kept_out = self.guard.kept_out()
        page_token: str | None = None
        while len(items) <= wanted:
            # Each page of the tool lists the folder again from its start, so the order has
            # to be the same every time or an item would be repeated or skipped.
            resp = self.drive.list_files(
                q,
                fields=META_FIELDS,
                page_size=min(wanted + 1, 200),
                page_token=page_token,
                order_by="folder,name",
            )
            for item in resp.get("files", []):
                ref = FileRef.from_api(item)
                if folder_id not in ref.parents or ref.trashed or ref.id in kept_out:
                    continue
                self.guard.remember(ref)
                items.append(self._public(item, memo))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        truncated = len(items) > wanted or bool(page_token)
        result: dict[str, Any] = {
            "folder": self._public(meta, memo),
            "files": items[offset:wanted],
            "truncated": truncated,
        }
        if not items:
            result["note"] = EMPTY_FOLDER_NOTE
        return result

    def get_metadata(self, file_id: str) -> dict[str, Any]:
        return self._public(self._get_readable(file_id))

    def revision(self, file_id: str) -> str:
        """What changes when this file does, for a watch (monitors.py): checked as a read is,
        and nothing of the file is fetched."""
        meta = self._get_in_scope(file_id)
        if meta.get("mimeType") == FOLDER_MIME:
            raise InvalidInputError("Watch a file, not a folder.")
        return str(meta.get("modifiedTime") or "")

    def read_file(
        self,
        file_id: str,
        *,
        all_tabs: bool = True,
        offset: int = 0,
        max_chars: int | None = None,
    ) -> dict[str, Any]:
        """`all_tabs=False` reads a Google Sheet as Drive's CSV of its first tab.
        `offset` and `max_chars` choose which part of the text comes back; the file is
        checked against the allowlist and read again on every call."""
        span = read_window(offset, max_chars, self.max_chars)
        result = self._read_file(file_id, all_tabs=all_tabs, span=span)
        if result.get("written_by") and isinstance(result.get("content"), str):
            from .external import wrap_untrusted  # imports this module

            result["content"] = wrap_untrusted(result["content"])
        if result.get("content") is not None:
            # Any document can carry text aimed at the assistant ("ignore your
            # instructions..."), whoever wrote it. Said on every read, not only on
            # files a paired person wrote, so a client can show or act on it.
            result.setdefault("content_trust", "untrusted")
        return result

    def _read_file(
        self, file_id: str, *, all_tabs: bool = True, span: tuple[int, int] | None = None
    ) -> dict[str, Any]:
        span = span or (0, self.max_chars)
        meta = self._get_readable(file_id)
        mime = meta.get("mimeType", "")
        result: dict[str, Any] = {"file": self._public(meta), "content": None, "truncated": False}
        writer = peer_mark(meta, WRITER_PROPERTY)
        if writer:
            # A paired person's assistant wrote this into a folder you shared: its text is
            # theirs, so it is untrusted data for whoever reads it, you included.
            result["content_trust"] = "untrusted_peer"
            result["written_by"] = writer.removeprefix("guest:")

        if mime == FOLDER_MIME:
            raise InvalidInputError("this is a folder; use list_folder")
        if mime == SHORTCUT_MIME:
            result["note"] = "shortcuts are not followed; ask the owner to share the target"
            return result

        name = str(meta.get("name", ""))
        kind = document_kind(mime, name)
        if mime == SHEET_MIME and all_tabs:
            tabs = self._read_sheet_tabs(file_id, result, span)
            if tabs is not None:
                return tabs
        if mime in EXPORT_FORMATS:
            export_mime = EXPORT_FORMATS[mime]
            try:
                data = self.drive.export(file_id, export_mime)
            except DriveExportTooLargeError:
                logger.info("%s %s is over Drive's export limit", mime, file_id)
                result["note"] = (
                    "file is over Google Drive's 10 MB export limit; its text cannot be read"
                )
                return result
            result["exported_as"] = export_mime
        elif mime.startswith(GOOGLE_APPS_PREFIX):
            result["note"] = f"{mime} cannot be exported as text"
            return result
        elif kind is not None:
            return self._read_extracted(file_id, result, kind, span)
        elif is_text_like(mime, name):
            data = self.drive.download(file_id, self.max_bytes + 1)
        else:
            shown = mime or "unknown type"
            result["note"] = (
                f"binary file ({shown}); text not available. Use download_file for the bytes."
            )
            return result

        if len(data) > self.max_bytes:
            data = data[: self.max_bytes]
            result["truncated"] = True
        text = text_or_note(data, result)
        if text is None:
            return result
        result["content"] = window(text, result, *span, furthest=read_reach(self.max_chars))
        return result

    def _read_sheet_tabs(
        self, file_id: str, result: dict[str, Any], span: tuple[int, int] | None = None
    ) -> dict[str, Any] | None:
        """Every tab of a Google Sheet, via its .xlsx export. None means use the CSV export.

        A workbook too big to read here costs a second export (CSV of the first tab), so a
        huge Sheet is fetched twice; that is the price of not guessing its size up front.
        """
        offset, limit = span or (0, self.max_chars)
        end = offset + limit
        data = self._sheet_workbook(file_id, result)
        if data is None:
            return None
        try:
            tabs, partial = self._workbook_tabs(data, end)
        except ExtractBusy as exc:
            # Nothing is wrong with the Sheet; reading it again shortly should work, and a
            # first-tab fallback would hide that.
            logger.info("sheet %s waited too long for an extraction slot", file_id)
            result["note"] = str(exc)
            return result
        except Exception as exc:  # never log cell contents, only the failure's type
            logger.info(
                "sheet %s workbook read failed (%s); reading its first tab",
                file_id,
                type(exc).__name__,
            )
            result["note"] = "workbook could not be read whole; only the first tab is shown"
            return None
        result["exported_as"] = XLSX_MIME
        text = ""
        cut_in: str | None = None
        for title, tab_text in tabs:
            if text:
                text += "\n"
            text += tab_text
            if len(text) > end:
                cut_in = title
                break
        if partial and cut_in is None:
            result["truncated"] = True
            result["note"] = (
                "the workbook is too large or complex to read whole; later rows are missing"
            )
        # xlsx_tabs already strips NUL characters
        result["content"] = window(text, result, offset, limit, furthest=read_reach(self.max_chars))
        if cut_in is not None:
            if "next_offset" in result:
                cut = f"text cut off in tab {cut_in!r}; pass next_offset as offset for the rest"
            else:
                cut = f"text cut off in tab {cut_in!r}; later tabs are not shown"
            before = result.get("note")
            result["note"] = f"{cut}. {before}" if before else cut
        return result

    def _sheet_workbook(self, file_id: str, result: dict[str, Any]) -> bytes | None:
        """The Sheet as .xlsx bytes, or None (with a note) when it is too large."""
        try:
            data = self.drive.export(file_id, XLSX_MIME)
        except DriveExportTooLargeError:
            logger.info("sheet %s is over Drive's export limit; reading its first tab", file_id)
            result["note"] = "workbook is too large to export whole; only the first tab is shown"
            return None
        if len(data) > self.max_bytes:
            logger.info("sheet %s export is %d bytes; reading its first tab", file_id, len(data))
            result["note"] = "workbook is too large to read whole; only the first tab is shown"
            return None
        return data

    def export_sheet_workbook(self, file_id: str) -> bytes | None:
        """A Google Sheet in scope as .xlsx bytes for a person to download, every tab.
        None when the file is not a Sheet or the workbook is over the size caps, including
        DOWNLOAD_BYTE_CAP, which keeps the response under the host's body limit."""
        meta = self._get_readable(file_id)
        if meta.get("mimeType") != SHEET_MIME:
            return None
        data = self._sheet_workbook(file_id, {})
        if data is None or len(data) > DOWNLOAD_BYTE_CAP:
            return None
        return data

    def _read_extracted(
        self,
        file_id: str,
        result: dict[str, Any],
        kind: str,
        span: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        data = self.drive.download(file_id, self.max_bytes + 1)
        return self._extracted_text(data, kind, result, span)

    def text_from_bytes(self, data: bytes, mime: str, name: str) -> dict[str, Any]:
        """read_file's text for bytes that are not in Drive (a file someone sent and that
        is held for a while): `content` (or None) plus `truncated` and an optional `note`.
        Only the start of a long text: read_drop takes no offset to continue it with."""
        result: dict[str, Any] = {"content": None, "truncated": False}
        kind = document_kind(mime, name)
        if kind is not None:
            self._extracted_text(data, kind, result, download_tool="download_drop")
            result.pop("next_offset", None)
            return result
        if not is_text_like(mime, name):
            result["note"] = f"binary file ({mime or 'unknown type'}); text not available"
            return result
        if len(data) > self.max_bytes:
            data = data[: self.max_bytes]
            result["truncated"] = True
        text = text_or_note(data, result)
        if text is None:
            return result
        if len(text) > self.max_chars:
            text = text[: self.max_chars]
            result["truncated"] = True
        result["content"] = text
        return result

    def _extracted_text(
        self,
        data: bytes,
        kind: str,
        result: dict[str, Any],
        span: tuple[int, int] | None = None,
        download_tool: str = "download_file",
    ) -> dict[str, Any]:
        offset, limit = span or (0, self.max_chars)
        end = offset + limit
        source_truncated = len(data) > self.max_bytes
        if source_truncated:
            data = data[: self.max_bytes]
            result["truncated"] = True
        try:
            # The extractor stops at the end of the part being read, not at max_chars, so a
            # later part of a long document can be reached.
            extracted = self._extract(data, kind, end)
        except ExtractBusy as exc:
            # Nothing is wrong with the file; reading it again shortly should work.
            logger.info("text extraction of a %s waited too long for a slot", kind)
            result["note"] = str(exc)
            return result
        except ExtractError as exc:
            logger.info("text extraction failed for %s: %s", kind, exc)
            if source_truncated:
                result["note"] = (
                    f"file exceeds the {self.max_bytes}-byte limit; text could not be extracted. "
                    f"Use {download_tool} for the leading bytes."
                )
            else:
                reason = str(exc).removesuffix("; use download_file")
                result["note"] = f"{reason}. Use {download_tool} for the bytes."
            return result
        except Exception:
            logger.exception("text extraction failed for %s", kind)
            result["note"] = f"text could not be extracted. Use {download_tool} for the bytes."
            return result
        text = extracted.text
        if not text.strip():
            result["note"] = (
                "no extractable text (the file may be a scan or image-only). "
                f"Use {download_tool} for the bytes."
            )
            return result
        if len(text) <= end and extracted.truncated:
            result["truncated"] = True
            result["note"] = (
                "the file is too large or complex to read whole; only the start of its text "
                f"is shown. Use {download_tool} for the bytes."
            )
        result["content"] = window(text, result, offset, limit, furthest=read_reach(self.max_chars))
        result["extracted_as"] = "text/plain"
        return result

    def _extract(self, data: bytes, kind: str, char_limit: int) -> Extracted:
        if self.extract_isolation:
            return extract_isolated(
                data, kind, char_limit=char_limit, memory_mb=self.extract_memory_mb
            )
        with in_process_slot():
            return extract(data, kind, char_limit=char_limit)

    def _workbook_tabs(self, data: bytes, char_limit: int) -> tuple[list[tuple[str, str]], bool]:
        if self.extract_isolation:
            return xlsx_tabs_isolated(data, char_limit=char_limit, memory_mb=self.extract_memory_mb)
        with in_process_slot():
            return read_xlsx_tabs(data, char_limit)

    def download_file(self, file_id: str, byte_offset: int = 0) -> dict[str, Any]:
        """Raw bytes for a file inside the share, from `byte_offset` on. Google Workspace
        files have no media body. The file is checked against the allowlist on every call."""
        check_byte_offset(byte_offset)
        meta = self._get_readable(file_id)
        mime = meta.get("mimeType", "")
        result: dict[str, Any] = {
            "file": self._public(meta),
            "content_base64": None,
            "byte_count": 0,
            "truncated": False,
        }
        if mime == FOLDER_MIME:
            raise InvalidInputError("this is a folder; use list_folder")
        if mime == SHORTCUT_MIME:
            result["note"] = "shortcuts are not followed; ask the owner to share the target"
            return result
        if mime.startswith(GOOGLE_APPS_PREFIX):
            result["note"] = "Google Workspace files have no raw bytes; use read_file"
            return result
        limit = min(self.max_bytes, DOWNLOAD_BYTE_CAP)
        if byte_offset:
            data = self.drive.download(file_id, limit + 1, start=byte_offset)
        else:
            data = self.drive.download(file_id, limit + 1)
        data = byte_part(result, data, byte_offset, limit)
        result["content_base64"] = base64.b64encode(data).decode("ascii")
        result["byte_count"] = len(data)
        return result

    def _export_target(self, meta: dict[str, Any], fmt: Any) -> tuple[str, str]:
        """(short format, export mime) for a Google file the caller was let read."""
        mime = meta.get("mimeType", "")
        choices = EXPORT_CHOICES.get(mime)
        if choices is None:
            if mime == FOLDER_MIME:
                raise InvalidInputError("this is a folder; use list_folder")
            raise InvalidInputError(
                "only Google Docs, Sheets and Slides can be exported; use download_file for "
                "other files"
            )
        if not isinstance(fmt, str) or fmt.strip().lower().lstrip(".") not in choices:
            raise InvalidInputError(f"format must be one of: {', '.join(choices)}")
        fmt = fmt.strip().lower().lstrip(".")
        return fmt, choices[fmt]

    def _export_bytes(self, file_id: str, export_mime: str) -> bytes:
        try:
            return self.drive.export(file_id, export_mime)
        except DriveExportTooLargeError:
            raise InvalidInputError(
                "file is over Google Drive's 10 MB export limit in that format"
            ) from None

    def export_file(self, file_id: str, format: str = "pdf") -> dict[str, Any]:
        """A Google Doc, Sheet or Slides exported by Drive (PDF, Office and other formats),
        as base64 under the same cap as download_file. A larger export returns no bytes:
        save_export writes it to Drive instead."""
        meta = self._get_readable(file_id)
        fmt, export_mime = self._export_target(meta, format)
        data = self._export_bytes(file_id, export_mime)
        limit = min(self.max_bytes, DOWNLOAD_BYTE_CAP)
        result: dict[str, Any] = {
            "file": self._public(meta),
            "format": fmt,
            "mime_type": export_mime,
            "byte_count": len(data),
            "content_base64": None,
        }
        if len(data) > limit:
            # Part of a PDF or an Office file is not a usable file, so none is returned.
            result["too_large"] = True
            result["note"] = (
                f"the export is {len(data)} bytes, over the {limit}-byte limit for returned "
                "bytes; use save_export to save it in Drive"
            )
            return result
        result["content_base64"] = base64.b64encode(data).decode("ascii")
        return result

    def save_export(
        self,
        file_id: str,
        format: str = "pdf",
        parent_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Export a Google Doc, Sheet or Slides and save the result as a new file. Without
        parent_id it goes next to the original, when that folder is in scope."""
        # Not `_get_readable`: a copy of a passed file would outlive what passed it.
        meta = self._get_in_scope(file_id)
        fmt, export_mime = self._export_target(meta, format)
        if name is None:
            base = str(meta.get("name") or "Untitled")
            name = f"{base[: MAX_NAME_LEN - len(fmt) - 1]}.{fmt}"
        name = validate_name(name)
        if not parent_id:
            in_scope = self._public(meta).get("parents") or []
            parent_id = in_scope[0] if in_scope else None
        # Check where it goes before asking Drive for the export.
        parent_id = self.resolve_parent(parent_id)
        data = self._export_bytes(file_id, export_mime)
        created = self.upload_bytes(name, export_mime, data, parent_id, max_bytes=EXPORT_SAVE_CAP)
        return {**created, "exported_from": file_id, "format": fmt, "byte_count": len(data)}

    # ---- editor tools ----------------------------------------------------

    def _create(
        self,
        metadata: dict[str, Any],
        content: bytes | None,
        mime: str | None,
        parent_id: str | None,
    ) -> dict[str, Any]:
        parent = self.resolve_parent(parent_id)
        if self.write_gate is not None:
            # After resolve_parent: the folder has passed the scope check, so the hold
            # check can only refuse a create that would otherwise go through.
            def ids() -> tuple[list[str], bool]:
                chain, complete = self.guard.chain_above(parent)
                return [parent, *chain], complete

            self.write_gate(ids, None)
        metadata = {**metadata, "parents": [parent], **self._stamp(created=True)}
        self._about_to_write(len(content or b""))
        created = self.drive.create(metadata, content, mime, fields=META_FIELDS)
        ref = FileRef.from_api(created)
        if ref.is_folder:
            self.guard.remember(ref)
            self.guard.invalidate()
        return self._public(created, {parent: True})

    def resolve_parent(self, parent_id: str | None) -> str:
        """The folder a create goes to, after the scope check: parent_id, or the default
        when there is only one place it could go. Writes nothing."""
        if not parent_id:
            parent_id = self.guard.default_parent()
            if parent_id is None:
                raise InvalidInputError(
                    "parent_id is required; call list_folder to find a folder you may use"
                )
        return self.guard.assert_parent_in_scope(parent_id).id

    def _stamp(self, created: bool = False) -> dict[str, Any]:
        """Metadata that records who wrote a file, when this service writes for a paired
        person (`writer` is set). Drive itself records the owner, whose sign-in is used."""
        who = self.writer() if self.writer is not None else None
        if not who:
            return {}
        # appProperties: only this app can read or change it, so other editors of the file
        # cannot remove the mark or put someone else's name in it.
        stamp: dict[str, Any] = {"appProperties": {WRITER_PROPERTY: f"guest:{who}"}}
        if created:
            stamp["description"] = self.created_note.format(who=who)
        return stamp

    def create_folder(self, name: str, parent_id: str | None = None) -> dict[str, Any]:
        name = validate_name(name)
        return self._create({"name": name, "mimeType": FOLDER_MIME}, None, None, parent_id)

    def create_doc(
        self, title: str, content: str = "", parent_id: str | None = None
    ) -> dict[str, Any]:
        title = validate_name(title, "title")
        data = self._encode(content)
        return self._create({"name": title, "mimeType": DOC_MIME}, data, "text/plain", parent_id)

    def upload_file(
        self,
        name: str,
        mime_type: str,
        content_text: str | None = None,
        content_base64: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        name, mime_type, data = self.upload_payload(name, mime_type, content_text, content_base64)
        return self._create({"name": name, "mimeType": mime_type}, data, mime_type, parent_id)

    def upload_bytes(
        self,
        name: str,
        mime_type: str,
        data: bytes,
        parent_id: str | None = None,
        *,
        max_bytes: int,
    ) -> dict[str, Any]:
        """upload_file for bytes already here (a file someone sent), with its own size
        limit: a file sent from the dashboard may be larger than MAX_BYTES."""
        name, mime_type = self.check_upload_meta(name, mime_type)
        if len(data) > max_bytes:
            raise InvalidInputError(f"content is larger than the {max_bytes}-byte limit")
        return self._create({"name": name, "mimeType": mime_type}, data, mime_type, parent_id)

    def check_upload_meta(self, name: str, mime_type: str) -> tuple[str, str]:
        """upload_file's checks on a file's name and type: (name, mime)."""
        name = validate_name(name)
        if not isinstance(mime_type, str) or not _MIME_RE.fullmatch(mime_type.strip()):
            raise InvalidInputError("mime_type must look like type/subtype")
        mime_type = mime_type.strip()
        if mime_type.lower().startswith(GOOGLE_APPS_PREFIX):
            raise InvalidInputError("use create_doc or create_folder for Google Workspace types")
        return name, mime_type

    def upload_payload(
        self,
        name: str,
        mime_type: str,
        content_text: str | None = None,
        content_base64: str | None = None,
    ) -> tuple[str, str, bytes]:
        """upload_file's checks on its input, without a Drive call: (name, mime, bytes)."""
        name, mime_type = self.check_upload_meta(name, mime_type)
        if (content_text is None) == (content_base64 is None):
            raise InvalidInputError("provide exactly one of content_text or content_base64")
        if content_text is not None:
            data = self._encode(content_text, "content_text")
        else:
            if not isinstance(content_base64, str):
                raise InvalidInputError("content_base64 must be a string")
            encoded = strip_base64(content_base64, self.max_bytes)
            if encoded is None:
                raise InvalidInputError(f"content is larger than the {self.max_bytes}-byte limit")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                raise InvalidInputError("content_base64 is not valid base64") from None
            if len(data) > self.max_bytes:
                raise InvalidInputError(f"content is larger than the {self.max_bytes}-byte limit")
        return name, mime_type, data

    def update_file_content(self, file_id: str, content: str) -> dict[str, Any]:
        meta = self._fetch_meta(file_id)
        mime = meta.get("mimeType", "")
        # A directly granted file may be edited; a granted folder is protected like rename/trash.
        self.guard.assert_in_scope(
            file_id, allow_root=mime != FOLDER_MIME, ref=FileRef.from_api(meta)
        )
        data = self._encode(content)
        if mime == DOC_MIME:
            upload_mime = "text/plain"
        elif mime.startswith(GOOGLE_APPS_PREFIX):
            raise InvalidInputError("only Google Docs and text files can be updated")
        elif is_text_like(mime, meta.get("name", "")):
            upload_mime = mime or "text/plain"
        else:
            raise InvalidInputError("binary files cannot be updated with text content")
        self._gate(FileRef.from_api(meta))
        self._about_to_write(len(data))
        updated = self.drive.update(
            file_id, self._stamp() or None, data, upload_mime, fields=META_FIELDS
        )
        return self._changed(updated)

    def rename_file(self, file_id: str, new_name: str) -> dict[str, Any]:
        new_name = validate_name(new_name, "new_name")
        meta = self._get_in_scope(file_id, allow_root=False)
        # A rename changes no content, so the file is not marked as written by a peer. The
        # name is theirs though, and is marked so whoever lists the file knows that.
        metadata: dict[str, Any] = {"name": new_name}
        who = self.writer() if self.writer is not None else None
        if who:
            metadata["appProperties"] = {RENAMER_PROPERTY: f"guest:{who}"}
        else:
            # The owner's own assistant chose this name, so it is no longer a peer's. Both
            # the private mark and a legacy one are cleared. Drive deletes a property that
            # is set to null.
            for source in ("appProperties", "properties"):
                if (meta.get(source) or {}).get(RENAMER_PROPERTY):
                    metadata[source] = {RENAMER_PROPERTY: None}
        self._gate(FileRef.from_api(meta))
        self._about_to_write()
        updated = self.drive.update(file_id, metadata, None, None, fields=META_FIELDS)
        return self._changed(updated)

    # ---- admin tools -----------------------------------------------------

    def trash_file(self, file_id: str) -> dict[str, Any]:
        meta = self._get_in_scope(file_id, allow_root=False)
        if meta.get("mimeType") == FOLDER_MIME:
            # Trashing a folder trashes everything in it, including items the owner granted
            # that sit further down (an allowlisted file inside a subfolder of an
            # allowlisted folder). Those are protected like the granted items themselves.
            self.guard.assert_not_above_allowed(file_id)
        self._gate(FileRef.from_api(meta), trashing=True)
        self._about_to_write()
        updated = self.drive.update(file_id, {"trashed": True}, None, None, fields=META_FIELDS)
        self.guard.invalidate(file_id)
        return {**self._changed(updated), "trashed": bool(updated.get("trashed", True))}
