"""Constants and small pure helpers the page modules share with dashboard.py.

Nothing here imports dashboard.py, so both it and the page modules can import this.
Values that tests patch on dashboard.py (BROWSE_PAGE_SIZE, SEARCH_LOOKUPS,
SHARED_SEARCH_LIMIT) stay there and reach the pages through the Kit.
"""

import logging
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from ..drive_client import (
    FOLDER_MIME,
    SHORTCUT_MIME,
    DriveNotFoundError,
)
from ..drop_storage import PIECE_BYTES
from ..grants import OWNER_FIELDS
from ..policy import PayloadToolError
from ..store import page_reads

logger = logging.getLogger("botrbac_server.dashboard")

# The dashboard's session cookie. A request without it has no session at all. Over HTTPS
# it carries the `__Host-` prefix: the browser then keeps it only for this exact host,
# Secure and with Path=/, so a sibling subdomain cannot set one for it (a planted session
# would sign the person in as someone else). Plain-HTTP localhost cannot use the prefix.
SESSION_COOKIE = "sdm_session"
SECURE_SESSION_COOKIE = "__Host-sdm_session"
SESSION_COOKIES = (SECURE_SESSION_COOKIE, SESSION_COOKIE)


def session_cookie_name(secure: bool) -> str:
    return SECURE_SESSION_COOKIE if secure else SESSION_COOKIE


SESSION_MAX_AGE = 8 * 3600
STATE_MAX_AGE = 600

ACTIVITY_PAGE = 50
# Drive lookups for names the activity page cannot find in the person's own lists.
ACTIVITY_LOOKUPS = 10
MAX_BREADCRUMBS = 25

_LOGIN_HINT = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+\Z")

# Files sent from the dashboard. Vercel refuses request bodies over 4.5 MB, so the form
# stays under it; an assistant's send_file has the larger MAX_BYTES limit.
DROP_UPLOAD_LIMIT = 4_000_000
DROP_UPLOAD_MB = DROP_UPLOAD_LIMIT // 1_000_000
# Room for the form's other fields and the multipart framing around the file.
DROP_FORM_OVERHEAD = 64_000
# With JavaScript, the page sends a larger file in pieces of this size (drop_storage), one
# request each, so every request stays under Vercel's 4.5 MB limit.
DROP_PIECE_LIMIT = PIECE_BYTES
# Files listed under "Sent to you" on the Shared with me page.
DROPS_SHOWN = 50

# Name matches shown for one Browse search. More than this and the page says to narrow it.
SEARCH_PAGE = 100
# Item ids in "Shared with me" links. Drive ids fit; other sources must too.
_SHARED_ID = re.compile(r"[A-Za-z0-9_.:\-]{1,200}")


class OwnerNotConnectedError(Exception):
    """Signed in, but Google Drive is not connected yet (send them to /connect)."""


# Drive lookups a page makes side by side, where the Drive client cannot send them as one
# batch (the tests' fake Drive, or a batch request that failed). One pool for the process,
# so its threads and their Drive connections are reused between requests.
DRIVE_LOOKUP_WORKERS = 8
_drive_pool = ThreadPoolExecutor(DRIVE_LOOKUP_WORKERS, thread_name_prefix="drive-lookup")

# Store reads a page makes while it waits on another service (Notion, Graph, X): the
# allowlist it shows, read while that service answers instead of before it.
_beside_pool = ThreadPoolExecutor(8, thread_name_prefix="page-read")


def beside[T](fn: Callable[[], T]) -> "Future[T]":
    """Start `fn` on another thread, in this request's context (the signed-in person,
    the request memo), and return its Future. The caller must take `.result()` (or wait
    for it) before it returns, so nothing outlives the request."""
    return _beside_pool.submit(copy_context().run, fn)


# Store reads a page starts together before it is built (`warm`). Its own pool: a read
# started here may itself use `beside`, and one pool waiting on itself could stall.
_warm_pool = ThreadPoolExecutor(16, thread_name_prefix="page-warm")


def warm(*reads: Callable[[], Any]) -> None:
    """Make these store reads side by side and wait for them all. Nothing is returned:
    while a page is being built each store key is read once (store/page_reads.py), so
    the page finds the answers where it always asked for them, without waiting for one
    after another. Only reads that change nothing belong here. One that fails is left
    for the page to make, and report, itself. Outside a page this does nothing."""
    if not page_reads.active() or not reads:
        return
    if len(reads) == 1:
        futures = []
        last = reads[0]
    else:
        futures = [_warm_pool.submit(copy_context().run, read) for read in reads[:-1]]
        last = reads[-1]
    try:
        last()
    except Exception:  # noqa: BLE001 - the page makes the read again and reports it
        logger.debug("a page read made ahead failed", exc_info=True)
    for future in futures:
        try:
            future.result()
        except Exception:  # noqa: BLE001 - as above
            logger.debug("a page read made ahead failed", exc_info=True)


Meta = dict[str, Any] | None | Exception


def fetch_metas(drive: Any, ids: list[str], fields: str) -> dict[str, Meta]:
    """files.get(`fields`) for each id, together: one batch request when the client has
    `get_files`, otherwise side by side on the pool. None for not found, else the error a
    lookup raised, so one failure does not lose the other answers."""
    ids = list(dict.fromkeys(ids))
    found: dict[str, Meta] = {}
    many = getattr(drive, "get_files", None)
    if many is not None and len(ids) > 1:
        try:
            found = dict(many(ids, fields))
        except Exception as exc:
            # The batch request itself failed. Ask one by one instead, which also says
            # which lookups (if any) are the problem.
            logger.warning("Drive batch lookup failed (%s)", type(exc).__name__)
            found = {}
    # Ids the batch did not answer, or answered with an error: a batch's parts are not
    # retried (Google throttles some of a large batch), so each is asked for again on
    # its own, where get_file retries.
    rest = [fid for fid in ids if fid not in found or isinstance(found[fid], Exception)]

    def one(fid: str) -> Meta:
        try:
            return drive.get_file(fid, fields=fields)
        except DriveNotFoundError:
            return None
        except Exception as exc:  # noqa: BLE001 - handed back, for the caller to raise
            return exc

    if len(rest) == 1:
        found[rest[0]] = one(rest[0])
    elif rest:
        found.update(zip(rest, _drive_pool.map(one, rest), strict=True))
    return found


def fetch_parents(drive: Any, ids: list[str]) -> dict[str, Meta]:
    """files.get("id,parents") for each id, together (see fetch_metas)."""
    return fetch_metas(drive, ids, "id,parents")


# Folder metadata is kept for at most this many folders per person.
FOLDER_MEMO_MAX = 2000


class FolderMemo:
    """Folders one person's Files pages looked up in Drive, kept for a short time.

    Rows on Files show which folders they sit in, and many rows (and the next page the
    person opens) sit in the same folders. Remembering a folder's name and parent for a
    moment means each is asked for once, not on every page.

    It holds only what that person's own Drive sign-in returned, one memo per person and
    per connection (DashboardContext.folder_memo), and it is display data: what an
    assistant may open is decided elsewhere (scope.py), with its own cache of the same
    length. Only folders Drive returned are kept. "Not visible" never is, because picking
    an item is what makes it visible and the page right after must show that; nor are
    errors.
    """

    def __init__(self, ttl: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._kept: dict[str, tuple[float, dict[str, Any]]] = {}

    def get(self, file_id: str) -> dict[str, Any] | None:
        """The metadata, while it is still fresh. None means ask Drive."""
        if self.ttl <= 0:
            return None
        with self._lock:
            kept = self._kept.get(file_id)
            if kept is None:
                return None
            if kept[0] <= self._clock():
                del self._kept[file_id]
                return None
            return kept[1]

    def put(self, file_id: str, meta: dict[str, Any]) -> None:
        if self.ttl <= 0:
            return
        with self._lock:
            if len(self._kept) >= FOLDER_MEMO_MAX:
                self._kept.clear()
            self._kept[file_id] = (self._clock() + self.ttl, meta)

    def clear(self) -> None:
        with self._lock:
            self._kept.clear()


def lookup_folders(
    drive: Any, memo: FolderMemo, ids: list[str], fields: str = OWNER_FIELDS
) -> dict[str, Meta]:
    """Metadata for `ids`: from the memo where it is fresh, the rest from Drive together."""
    out: dict[str, Meta] = {}
    missing: list[str] = []
    for fid in dict.fromkeys(ids):
        kept = memo.get(fid)
        if kept is not None:
            out[fid] = kept
        else:
            missing.append(fid)
    if missing:
        for fid, meta in fetch_metas(drive, missing, fields).items():
            out[fid] = meta
            if isinstance(meta, dict):
                memo.put(fid, meta)
    return out


WAKE_HOME = "/connections#assistants"
LIST_FIELDS = OWNER_FIELDS + ",modifiedTime"
COVER_CHECK_LIMIT = 25
# The action bar on Files and Sharing. Each item is one Drive lookup at most, run in turn,
# so a batch stays well inside one function call.
# Files, Allowed: the types its filter offers. "other" is everything not named here.
ALLOWED_KINDS = {
    "folder": "application/vnd.google-apps.folder",
    "doc": "application/vnd.google-apps.document",
    "sheet": "application/vnd.google-apps.spreadsheet",
    "slides": "application/vnd.google-apps.presentation",
    "pdf": "application/pdf",
    "other": "",
}
# The types the named kinds cover; "other" is everything else.
NAMED_KINDS = frozenset(mime for kind, mime in ALLOWED_KINDS.items() if kind != "other")
# Who can use allowed items (Files, Allowed): every assistant, chosen roles, or no role.
AUDIENCE_ACTIONS = {
    "audience_everyone": "everyone",
    "audience_roles": "roles",
    "audience_none": "none",
}
BATCH_ACTIONS = ("allow", "remove", "share", "unshare", "forget", *AUDIENCE_ACTIONS)
BATCH_LIMIT = 50
# Setting who can use items asks Drive nothing, so a whole list can go at once.
AUDIENCE_LIMIT = 1000
# How each app role is named on the consent page and in Settings.
ROLE_LABELS = {
    "viewer": "Read only",
    "editor": "Read and edit",
    "admin": "Full (read, edit and trash)",
}


def _end_of_day(day: str) -> str | None:
    """A date from the Sharing form ("2026-12-31") as the last second of that day, UTC,
    in the same ISO form as utc_now() so the two compare as strings."""
    day = day.strip()
    if not day:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError(day)
    date.fromisoformat(day)
    return f"{day}T23:59:59+00:00"


def _dupes(rows: list[dict[str, Any]]) -> set[str]:
    seen: dict[str, int] = {}
    for row in rows:
        key = str(row.get("name") or "").strip().casefold()
        seen[key] = seen.get(key, 0) + 1
    return {name for name, n in seen.items() if n > 1}


def icon_kind(mime: str) -> str:
    """Which small icon a row gets: folder, doc, sheet, slides, pdf, image, video, file."""
    if mime == FOLDER_MIME:
        return "folder"
    if mime == SHORTCUT_MIME:
        return "shortcut"
    if mime.endswith(".document") or "wordprocessing" in mime or mime == "application/msword":
        return "doc"
    if (
        mime.endswith(".spreadsheet")
        or "spreadsheetml" in mime
        or mime
        in (
            "application/vnd.ms-excel",
            "text/csv",
        )
    ):
        return "sheet"
    if mime.endswith(".presentation") or "presentationml" in mime or "powerpoint" in mime:
        return "slides"
    if mime == "application/pdf":
        return "pdf"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    return "file"


def normalize_page_token(value: str | None) -> str | None:
    """Keep an opaque Drive page token.

    Google's tokens are not a fixed alphabet (`~`, `!`, `*`, `|` all show up).
    Drop only blank, huge, or control-character values so a real Next link
    still addresses the same page.
    """
    if not value or len(value) > 1024:
        return None
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in value):
        return None
    return value


def browse_href(
    folder: str,
    *,
    q: str | None,
    request_id: str | None,
    page: str | None,
    prev: list[str],
) -> str:
    pairs: list[tuple[str, str]] = []
    if q:
        pairs.append(("q", q))
    else:
        pairs.append(("folder", folder or "root"))
        if page:
            pairs.append(("page", page))
        for item in prev:
            pairs.append(("prev", item))
    if request_id:
        pairs.append(("request", request_id))
    return "/files?" + urlencode(pairs)


def browse_pager(
    folder: str,
    *,
    q: str | None,
    request_id: str | None,
    page: str | None,
    prev: list[str],
    next_token: str | None,
) -> dict[str, str | None]:
    """Previous/Next links. Drive tokens are not reversible, so the previous stack is in the URL."""
    prev_href = None
    if page and not q:
        if prev:
            prev_href = browse_href(
                folder, q=None, request_id=request_id, page=prev[-1], prev=prev[:-1]
            )
        else:
            prev_href = browse_href(folder, q=None, request_id=request_id, page=None, prev=[])
    next_href = None
    if next_token and not q:
        nxt_prev = [*prev, page] if page else list(prev)
        next_href = browse_href(
            folder, q=None, request_id=request_id, page=next_token, prev=nxt_prev
        )
    return {"prev_href": prev_href, "next_href": next_href}


def shared_href(view: str, source: str, owner: str, item_id: str | None = None) -> str:
    """Link inside "Shared with me". view is "browse", "open" or "download"."""
    pairs = [("source", source), ("owner", owner)]
    if item_id:
        pairs.append(("id", item_id))
    return f"/shared/{view}?" + urlencode(pairs)


def attachment_disposition(filename: str) -> str:
    """Content-Disposition for a download. The name was typed by another person."""
    # Direction and invisible characters (category Cf) go too: "invoice\u202efdp.exe" shows
    # as a PDF. So do line separators and anything else that is not a printable character.
    cleaned = (
        "".join(
            ch
            for ch in filename
            if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp", "Cs") and ch not in '"\\/;'
        ).strip()[:200]
        or "download"
    )
    ascii_name = cleaned.encode("ascii", "ignore").decode("ascii").strip() or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(cleaned, safe='')}"


# A pick for a request that somebody answered, or that ended, meanwhile.
REQUEST_OVER = "That request was already decided, or has expired. Nothing was allowed."


# The request page's "How long?": form value -> (days, words). Anything else: until removed.
APPROVE_FOR = {"1": (1, "1 day"), "7": (7, "7 days")}


def approval_end(form: Mapping[str, str]) -> tuple[str | None, str]:
    """When an approval ends (ISO UTC, None: when the person removes it), and " for 1 day"."""
    chosen = APPROVE_FOR.get(form.get("for") or "")
    if chosen is None:
        return None, ""
    days, words = chosen
    end = datetime.now(UTC) + timedelta(days=days)
    return end.isoformat(timespec="seconds"), f" for {words}"


def approved_text(name: str, who: str, how_long: str = "") -> str:
    return (
        f"Approved: “{name}” is on your Allowed list for {who}{how_long}. Ask the assistant to try "
        "again. To take it back: Files, Allowed."
    )


def describe_mime(mime: str) -> str:
    known = {
        FOLDER_MIME: "Folder",
        "onedrive/folder": "Folder",
        "onedrive/package": "Notebook",
        SHORTCUT_MIME: "Shortcut",
        "application/vnd.google-apps.document": "Google Doc",
        "application/vnd.google-apps.spreadsheet": "Google Sheet",
        "application/vnd.google-apps.presentation": "Google Slides",
        "application/vnd.google-apps.form": "Google Form",
        "application/vnd.google-apps.drawing": "Google Drawing",
        "application/pdf": "PDF",
        "application/msword": "Word",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word",
        "application/vnd.ms-excel": "Excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "Excel",
        "application/vnd.ms-powerpoint": "PowerPoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": "PowerPoint",
        "application/rtf": "Rich text",
        "application/zip": "ZIP",
        "application/json": "JSON",
        "text/csv": "CSV",
    }
    if mime in known:
        return known[mime]
    if mime.startswith("image/"):
        return "Image"
    if mime.startswith("text/"):
        return "Text"
    if mime.startswith("video/"):
        return "Video"
    if mime.startswith("audio/"):
        return "Audio"
    sub = mime.rsplit("/", 1)[-1]
    # Vendor types like "vnd.foo.bar-baz" mean nothing to a person and break narrow layouts.
    return sub if sub and len(sub) <= 16 and not sub.startswith(("vnd.", "x-")) else "File"


def for_owner(exc: PayloadToolError, fallback: str) -> str:
    """A service's refusal as the dashboard says it. The same text goes to assistants, where
    it asks them to pass a step on; here the reader is the person who takes that step."""
    text = str(exc.payload.get("message") or fallback)
    text = re.sub(r"\bAsk (?:your human|them) to (\w)", lambda m: m[1].upper(), text)
    return text.replace("for this person", "").replace("  ", " ").replace(" .", ".")
