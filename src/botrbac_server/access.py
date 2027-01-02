"""Access requests: created when a tool is denied because of scope (never because of role),
or explicitly through the `request_access` tool. The owner approves or denies them on the
dashboard at APP_BASE_URL/requests/<id>.

Storage (all keys expire after 7 days):
- `req:<id>`           the request as JSON
- `req:pending:<file>` id of the pending request for that file (dedupe). A OneDrive item's
                       keys use `onedrive:<item id>` in place of `<file>`, here and below
- `requests:index`     newest-first list of request ids (capped)
- `requests:pending`   ids that are still pending, so the nav count is not a scan of the history
- `req:denied:<file>:<assistant>`  "<request id> <unix time>" of that assistant's last denied
                       request for that file; expires after DENIAL_WINDOW
- `req:denied-cleared:<file>`  unix time the owner last changed that file's access; a denial
                       older than this no longer holds; expires after DENIAL_WINDOW

A denial holds for DENIAL_WINDOW (24 hours) for the same file and the same assistant (the
token or connection name on the request): asking again in that time returns the denied
request instead of opening a new one, so a "no" does not come straight back to the owner
as a fresh request. The hold ends early when the owner changes that file's entry on Access
(Allow or Remove), and another assistant asking for the same file is still a new request.
"""

import contextlib
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from .jsontext import json_object, record_of
from .onedrive.client import normalize_item_id
from .scope import ForbiddenError, InvalidInputError, TrashedError, validate_drive_id
from .store import KeyValueStore, read_many, utc_now
from .store.change import change_key

logger = logging.getLogger(__name__)

REQUEST_TTL = 7 * 24 * 3600
DENIAL_WINDOW = 24 * 3600
INDEX_KEY = "requests:index"
PENDING_INDEX = "requests:pending"
PENDING_READY = "requests:pending_ready"
INDEX_MAX = 300
# Requests read from the store in one round trip (AccessRequests.get_many).
READ_BATCH = 50
# Requests one connected app may have waiting at once (MAX_PENDING_REQUESTS).
MAX_PENDING_PER_APP = 50
# Whole-server keys (not per person): request id -> the account it belongs to. They let
# "this link is for a different account" be answered with one read instead of looking
# through every account.
OWNER_INDEX = "reqowner:"
MAX_TEXT = 500

# Where the requested item lives. Older requests have no source: they are Drive ones.
SOURCE_DRIVE = "drive"
SOURCE_ONEDRIVE = "onedrive"

PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"

_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{22,64}\Z")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def new_request_id() -> str:
    return secrets.token_urlsafe(24)  # 192 bits


def validate_request_id(value: Any) -> str:
    if not isinstance(value, str) or not _REQUEST_ID.fullmatch(value):
        raise InvalidInputError("request_id is not a valid access request id")
    return value


def clean_text(value: Any, what: str, *, required: bool) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise InvalidInputError(f"{what} must not be empty")
        return None
    if not isinstance(value, str):
        raise InvalidInputError(f"{what} must be a string")
    value = _CONTROL_CHARS.sub(" ", value).strip()
    if len(value) > MAX_TEXT:
        raise InvalidInputError(f"{what} must be at most {MAX_TEXT} characters")
    return value


@dataclass
class AccessRequest:
    id: str
    file_id: str | None
    file_name: str | None
    description: str | None
    tool: str
    token_name: str | None
    reason: str | None
    status: str = PENDING
    created_at: str = field(default_factory=utc_now)
    decided_at: str | None = None
    granted_id: str | None = None
    granted_name: str | None = None
    source: str = SOURCE_DRIVE
    # The item's Drive type when the request was filed (a folder allows everything in it).
    # None for requests filed before this was kept, or when Drive did not say.
    mime_type: str | None = None
    # Which connection asked (audit.app_tag), as the server knew it from the call: two apps
    # may register the same name. None for an API token, and for requests from before this
    # was kept, which are told apart by `token_name` as they always were.
    app: str | None = None

    @property
    def is_onedrive(self) -> bool:
        return self.source == SOURCE_ONEDRIVE

    @property
    def asker(self) -> str | None:
        """The assistant that asked, as its calls are known (auth.assistant_tag). None for a
        connected app's request from before the connection was kept: nobody can say which."""
        from .audit import token_tag

        if self.app:
            return self.app
        name = self.token_name or ""
        return token_tag(name) if name and not name.startswith("oauth:") else None

    @property
    def one_click(self) -> bool:
        """Whether a list may offer Approve in one click (the Inbox and the Requests page).

        Only for a pending request whose file was found in this person's own Drive, so the row
        names exactly what Approve allows. A folder allows everything in it, now and later, and
        a shortcut is approved through what it points to: those go to the request's own page,
        which offers the choices. So does one that cannot be given to its asker alone."""
        # Imported here: drive_client pulls in Google's client, which this module avoids.
        from .drive_client import FOLDER_MIME, SHORTCUT_MIME

        return bool(
            self.status == PENDING
            and self.asker
            and self.file_id
            and self.file_name
            and not self.is_onedrive
            and self.mime_type not in (FOLDER_MIME, SHORTCUT_MIME)
        )

    def one_click_confirm(self, who: str) -> str:
        """What one-click Approve says it allows (the type may not have been recorded)."""
        allowed = (
            "This allows only this one item, not the folder it is in."
            if self.mime_type
            # Filed before the type was kept: say what a folder would mean.
            else "If it is a folder, everything in it is allowed too, now and later."
        )
        return f"Allow “{self.file_name}” for {who}? {allowed} Your other assistants don’t get it."

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "AccessRequest":
        return record_of(cls, json_object(raw))


def _slot(file_id: str, source: str = SOURCE_DRIVE) -> str:
    """The id used in this request's store keys: OneDrive items are kept apart from Drive."""
    return f"onedrive:{file_id}" if source == SOURCE_ONEDRIVE else file_id


def _pending_key(slot: str, app: str | None) -> str:
    """Where the request waiting for an item is noted, one per app that asked for it."""
    return f"req:pending:{slot}" + (f":app:{app}" if app else "")


def _caller_app() -> str | None:
    """The tag of the connected app making this call, from its token. None for an API token
    (it has no connection of its own) and on the dashboard."""
    from .audit import app_tag
    from .auth import current_principal

    principal = current_principal.get()
    return app_tag(principal.grant_id) if principal and principal.grant_id else None


def _denied_key(file_id: str, token_name: str | None, app: str | None = None) -> str:
    if app:
        return f"req:denied:{file_id}:app:{app}"
    # An assistant with no name (rare) still gets its own slot, apart from named ones. The
    # name is hashed so any characters in it are safe inside a key.
    actor = hashlib.sha256((token_name or "-").encode()).hexdigest()[:24]
    return f"req:denied:{file_id}:{actor}"


def _cleared_key(file_id: str) -> str:
    return f"req:denied-cleared:{file_id}"


class AccessRequests:
    def __init__(
        self,
        store: KeyValueStore,
        clock: Callable[[], float] = time.time,
        on_create: Callable[[str], None] | None = None,
    ):
        self.store = store
        self.clock = clock
        # Told each new request id, so the server can note whose it is (see OWNER_INDEX).
        self.on_create = on_create
        # Told each request the person has just approved or denied, once that is saved.
        self.on_decide: Callable[[AccessRequest], None] | None = None

    def recent_denial(
        self,
        file_id: str,
        token_name: str | None,
        source: str = SOURCE_DRIVE,
        app: str | None = None,
    ) -> AccessRequest | None:
        """The request the owner denied for this file and app within DENIAL_WINDOW. A
        denial from before requests named their app holds for every app of that name."""
        slot = _slot(file_id, source)
        if app is not None:
            own = self._denial(slot, _denied_key(slot, token_name, app))
            if own is not None:
                return own
        return self._denial(slot, _denied_key(slot, token_name))

    def _denial(self, file_id: str, key: str) -> AccessRequest | None:
        raw = self.store.get(key)
        if not raw:
            return None
        rid, _, when = raw.partition(" ")
        try:
            denied_at = float(when)
            fresh = self.clock() - denied_at < DENIAL_WINDOW
            cleared = self.store.get(_cleared_key(file_id))
            if fresh and cleared is not None and float(cleared) >= denied_at:
                fresh = False
        except ValueError:
            fresh = False
        req = self.get(rid) if fresh else None
        if req is None or req.status != DENIED:
            self.store.delete(key)
            return None
        return req

    def clear_denials(self, file_id: str, source: str = SOURCE_DRIVE) -> None:
        """The owner changed this file's access, so earlier denials no longer hold."""
        self.store.set(
            _cleared_key(_slot(file_id, source)), f"{self.clock():.3f}", ex=DENIAL_WINDOW
        )

    def get(self, request_id: str) -> AccessRequest | None:
        try:
            validate_request_id(request_id)
        except InvalidInputError:
            return None
        raw = self.store.get(f"req:{request_id}")
        if not raw:
            return None
        try:
            return AccessRequest.from_json(raw)
        except (ValueError, TypeError):
            return None

    def get_many(self, request_ids: list[str]) -> dict[str, AccessRequest | None]:
        """`get` for each id, READ_BATCH of them per store round trip instead of one each.
        The lists these ids come from are read on every dashboard page (the nav count).

        The result has one entry per distinct id, in the order the ids were given (a
        repeated id keeps its first place). An id that is not a request id, is not
        stored or cannot be read maps to None, as `get` returns for it."""
        ids = list(dict.fromkeys(request_ids))
        valid: list[str] = []
        for rid in ids:
            with contextlib.suppress(InvalidInputError):
                validate_request_id(rid)
                valid.append(rid)
        found: dict[str, AccessRequest] = {}
        for start in range(0, len(valid), READ_BATCH):
            chunk = valid[start : start + READ_BATCH]
            raws = read_many(self.store, [(f"req:{rid}", None) for rid in chunk])
            for rid, raw in zip(chunk, raws, strict=True):
                if raw:
                    with contextlib.suppress(ValueError, TypeError):
                        found[rid] = AccessRequest.from_json(raw)
        return {rid: found.get(rid) for rid in ids}

    def save(self, req: AccessRequest) -> None:
        self.store.set(f"req:{req.id}", req.to_json(), ex=REQUEST_TTL)

    def _describe(self, req: AccessRequest, description: str) -> AccessRequest:
        """`req` with a description, unless it has one or was decided meanwhile."""
        now = req

        def described(raw: str | None) -> str | None:
            nonlocal now
            try:
                fresh = AccessRequest.from_json(raw) if raw else None
            except (ValueError, TypeError):
                return None
            if fresh is None:
                return None
            now = fresh
            if fresh.status != PENDING or fresh.description:
                return None
            fresh.description = description
            return fresh.to_json()

        change_key(self.store, f"req:{req.id}", described)
        return now

    def pending_for(
        self,
        file_id: str,
        source: str = SOURCE_DRIVE,
        app: str | None = None,
        token_name: str | None = None,
    ) -> AccessRequest | None:
        """The request waiting for this item from the same app. One from before requests
        named their app is matched by the app's name."""
        slot = _slot(file_id, source)
        for key in dict.fromkeys((_pending_key(slot, app), _pending_key(slot, None))):
            rid = self.store.get(key)
            req = self.get(rid) if rid else None
            if req is None or req.status != PENDING:
                continue
            if app is None or req.app == app or (req.app is None and req.token_name == token_name):
                return req
        return None

    def create(
        self,
        *,
        tool: str,
        token_name: str | None,
        reason: str | None,
        file_id: str | None = None,
        file_name: str | None = None,
        description: str | None = None,
        max_pending: int | None = None,
        source: str = SOURCE_DRIVE,
        mime_type: Callable[[], str | None] | None = None,
        app: str | None = None,
    ) -> tuple[AccessRequest, bool]:
        """Create a pending request, or return this app's pending one for `file_id`.
        Returns (request, created). Raises TooManyPending when `max_pending` requests
        from this app are already waiting: nothing is saved then. `mime_type` is asked
        only when a new request is saved."""
        if file_id is not None:
            existing = self.pending_for(file_id, source, app, token_name)
            if existing is not None:
                # An assistant that hit a refusal can say afterwards what the item is, so
                # the approval page names it in words (Google does not tell us its name).
                # Only the app that filed the request may label it, and only while it is
                # still waiting: re-read it so a decision made meanwhile is not saved over.
                if description and not existing.description and existing.token_name == token_name:
                    existing = self._describe(existing, description)
                return existing, False
        if max_pending is not None and self.pending_from(token_name, app) >= max_pending:
            raise TooManyPending(max_pending)
        req = AccessRequest(
            id=new_request_id(),
            file_id=file_id,
            file_name=file_name,
            description=description,
            tool=tool,
            token_name=token_name,
            reason=reason,
            source=source,
            mime_type=mime_type() if mime_type is not None else None,
            app=app,
        )
        self.save(req)
        if file_id is not None:
            self.store.set(_pending_key(_slot(file_id, source), app), req.id, ex=REQUEST_TTL)
        self.store.lpush(INDEX_KEY, req.id)
        self.store.ltrim(INDEX_KEY, 0, INDEX_MAX - 1)
        self.store.lpush(PENDING_INDEX, req.id)
        # Same cap as the history list, so the nav badge never counts (and re-reads on
        # every page) more requests than the Requests page can show.
        self.store.ltrim(PENDING_INDEX, 0, INDEX_MAX - 1)
        if self.on_create is not None:
            try:
                self.on_create(req.id)
            except Exception:  # the request itself is saved; only the hint is missing
                logger.warning("request owner index not written", exc_info=True)
        return req, True

    def decide(
        self,
        req: AccessRequest,
        status: str,
        *,
        granted_id: str | None = None,
        granted_name: str | None = None,
    ) -> AccessRequest:
        req.status = status
        req.decided_at = utc_now()
        req.granted_id = granted_id
        req.granted_name = granted_name
        self.save(req)
        slot = _slot(req.file_id, req.source) if req.file_id is not None else None
        if slot is not None and self.store.get(_pending_key(slot, req.app)) == req.id:
            self.store.delete(_pending_key(slot, req.app))
        if status != PENDING:
            self.store.lrem(PENDING_INDEX, req.id)
        if status == DENIED and slot is not None:
            self.store.set(
                _denied_key(slot, req.token_name, req.app),
                f"{req.id} {self.clock():.3f}",
                ex=DENIAL_WINDOW,
            )
        if status != PENDING and self.on_decide is not None:
            self.on_decide(req)
        return req

    def pending_from(self, token_name: str | None, app: str | None = None) -> int:
        """How many waiting requests this app filed. Read only when it files another. One
        that names no app counts for every app of that name."""
        count = 0
        for req in self.get_many(self.store.lrange(PENDING_INDEX, 0, -1)).values():
            if req is None or req.status != PENDING:
                continue
            if req.app == app if app and req.app else req.token_name == token_name:
                count += 1
        return count

    def pending_count(self, ready: bool | None = None) -> int:
        """How many requests are still waiting. One list read, then one batched read of
        the waiting ids (READ_BATCH per round trip).

        The whole history list (up to INDEX_MAX) is walked once per tenant, the first time
        this is asked, so a waiting request saved before that list existed is still counted.
        Later calls do not walk it. `ready`: whether that was done, when the caller read it.
        """
        if ready is None:
            ready = self.store.get(PENDING_READY) is not None
        if not ready:
            seen = set(self.store.lrange(PENDING_INDEX, 0, -1))
            for rid in self.store.lrange(INDEX_KEY, 0, INDEX_MAX - 1):
                if rid in seen:
                    continue
                req = self.get(rid)
                if req is not None and req.status == PENDING:
                    self.store.lpush(PENDING_INDEX, rid)
                    seen.add(rid)
            self.store.set(PENDING_READY, "1")
        count = 0
        for rid, req in self.get_many(self.store.lrange(PENDING_INDEX, 0, -1)).items():
            if req is None or req.status != PENDING:
                self.store.lrem(PENDING_INDEX, rid)
                continue
            count += 1
        return count

    def recent(self, limit: int = 100) -> list[AccessRequest]:
        out: list[AccessRequest] = []
        ids = list(dict.fromkeys(self.store.lrange(INDEX_KEY, 0, INDEX_MAX - 1)))
        # A batch at a time, so a long history is not read past `limit` live requests.
        for start in range(0, len(ids), READ_BATCH):
            for req in self.get_many(ids[start : start + READ_BATCH]).values():
                if req is not None:
                    out.append(req)
                if len(out) >= limit:
                    return out
        return out


class TooManyPending(Exception):
    """An app already has as many requests waiting as it is allowed."""

    def __init__(self, limit: int):
        super().__init__(f"{limit} requests are already waiting")
        self.limit = limit


class AccessService:
    """What the MCP tools see: build `access_required` payloads and the two request tools."""

    def __init__(
        self,
        requests: AccessRequests,
        app_base_url: str,
        guard: Any,
        peek_name: Any,
        *,
        probe: Callable[[str], tuple[str, str | None]] | None = None,
        sharer_of: Callable[[str], str | None] | None = None,
        limited_sign_in: Callable[[], bool] | None = None,
        max_pending: int | None = MAX_PENDING_PER_APP,
        onedrive_allowed: Callable[[str], bool] | None = None,
        notify: Callable[[AccessRequest], Any] | None = None,
        item_kind: Callable[[str], str | None] | None = None,
    ):
        # Told each request this service files (never one that was already waiting), so
        # the person can be emailed its link (notify.py).
        self.notify = notify
        # item_kind(file_id) -> the Drive item's mimeType, or None. Asked once when a new
        # request for a named Drive item is saved, so the Inbox can tell a folder (which
        # allows everything in it) from a single file.
        self.item_kind = item_kind
        # OneDrive, when offered: whether an item is allowed or inside an allowed folder.
        # It asks OneDrive, so only request_access with an id calls it; a refused tool call
        # (onedrive_denial) files its request without any OneDrive call.
        self.onedrive_allowed = onedrive_allowed
        # One app's waiting requests are capped, so it cannot bury the Requests page.
        self.max_pending = max_pending
        self.requests = requests
        self.app_base_url = app_base_url.rstrip("/")
        self.guard = guard
        self.peek_name = peek_name
        # probe(file_id) -> ("found", name) | ("missing", None) | ("unknown", None).
        # Without it every denial files a request.
        self.probe = probe
        # The paired person who shares file_id with this caller, if any (external.py).
        self.sharer_of = sharer_of
        # True when the stored sign-in only covers some files (drive.file): a file this
        # app cannot see may still exist, and the approval page can pick it.
        self.limited_sign_in = limited_sign_in

    def _file(self, **fields: Any) -> AccessRequest:
        """File a request, or return the one already waiting for that item. Only a new
        one is passed to `notify`, so asking twice does not email the person twice."""
        file_id = fields.get("file_id")
        kind = self.item_kind
        if (
            kind is not None
            and file_id
            and fields.get("file_name")
            and fields.get("source", SOURCE_DRIVE) == SOURCE_DRIVE
        ):
            fields["mime_type"] = lambda: kind(file_id)
        req, created = self.requests.create(
            max_pending=self.max_pending, app=_caller_app(), **fields
        )
        if created and self.notify is not None:
            try:
                self.notify(req)
            except Exception:  # the request is saved and its link is in the answer
                logger.warning("access request notification failed", exc_info=True)
        return req

    def approval_url(self, request_id: str) -> str:
        return f"{self.app_base_url}/requests/{request_id}"

    def _payload(self, req: AccessRequest) -> dict[str, Any]:
        out: dict[str, Any] = {
            "error": "access_required",
            "request_id": req.id,
            "approval_url": self.approval_url(req.id),
            "file_id": req.file_id,
            "message": (
                "This item is not on your human's Allowed list. Show your human this approval link "
                f"and ask them to approve access: {self.approval_url(req.id)} . After they "
                "approve, retry the same call (or check with check_access_request using "
                "request_id)."
            ),
        }
        if not req.description:
            # Not decided by whether the name was found: that would tell a file this
            # sign-in can open from a made-up id.
            out["message"] += (
                " If you know what it is, call request_access with this file_id and a short "
                "description so your human knows what they are approving."
            )
        if req.is_onedrive:
            out["service"] = SOURCE_ONEDRIVE
            out["message"] = (
                "That OneDrive item is not allowed for assistants, or does not exist. Show "
                f"your human this approval link: {self.approval_url(req.id)} . If they approve, "
                "retry the same call (or check with check_access_request using request_id)."
            )
        return out

    def _denied_payload(self, req: AccessRequest) -> dict[str, Any]:
        return {
            "error": "access_denied",
            "status": DENIED,
            "request_id": req.id,
            "file_id": req.file_id,
            "message": (
                "Your human denied access to this item. Do not retry it or ask again. "
                "Tell your human you cannot open it. If they change their mind, they can "
                "allow it themselves on the dashboard."
            ),
        }

    def _lookup(self, file_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """(payload, name). A payload means no request should be filed for this id: the
        person cannot approve something that is not in their Drive."""
        if self.probe is None:
            return None, self.peek_name(file_id)
        state, name = self.probe(file_id)
        if state != "missing":
            return None, name
        # Who shares the file is part of "Shared with me": an app the owner switched that
        # off for (or a named role, or a call with no caller) is not told.
        from .auth import current_principal
        from .policy import may_call_now

        owner = None
        if self.sharer_of is not None and may_call_now(current_principal.get(), "read_shared_file"):
            try:
                owner = self.sharer_of(file_id)
            except Exception:  # noqa: BLE001 - the answer only leaves the sharer out
                owner = None
        if owner:
            return {
                "error": "shared_with_you",
                "file_id": file_id,
                "owner": owner,
                "message": (
                    f"This file is not in your human's own Drive. {owner} shares it with them "
                    f'through a pairing. Use read_file(service="shared", owner="{owner}", '
                    f'file_id="{file_id}") or download_file with the same service and owner. '
                    "No approval is needed, and none was requested."
                ),
            }, None
        if self.limited_sign_in is not None and self.limited_sign_in():
            return None, None
        return {
            "error": "not_found",
            "file_id": file_id,
            "message": (
                "No file with this id is in your human's Google Drive, or their account cannot "
                "open it, so there is nothing to approve and no approval link was created. "
                "Check the id with search_files or list_folder, or call request_access "
                "without file_id and describe what you need."
            ),
        }, None

    def handle_denial(self, file_id: str, tool: str, token_name: str | None) -> dict[str, Any]:
        """Called by the policy wrapper when a tool is denied because of scope.

        A recent denial for the same file and assistant is returned as is: no new
        request is opened (see DENIAL_WINDOW). Ids that cannot be approved here (not in
        the person's Drive, or shared by a paired person) file no request either."""
        denied = self.requests.recent_denial(file_id, token_name, app=_caller_app())
        if denied is not None:
            return self._denied_payload(denied)
        unreachable, name = self._lookup(file_id)
        if unreachable is not None:
            return unreachable
        try:
            req = self._file(
                tool=tool,
                token_name=token_name,
                reason=f"{tool} was refused because the item is not shared with the assistant",
                file_id=file_id,
                file_name=name,
            )
        except TooManyPending as exc:
            return self._too_many(exc.limit, file_id)
        return self._payload(req)

    def onedrive_denial(
        self, item_id: str, tool: str, token_name: str | None
    ) -> dict[str, Any] | None:
        """A OneDrive item was refused. File a request for it, or None to keep the refusal.

        Unlike a Drive id, an item that does not exist files a request too, without asking
        OneDrive: an assistant can't tell a missing item from one that is not allowed
        (docs/onedrive.md). The owner sees on the approval page whether it exists."""
        clean = normalize_item_id(item_id)
        if clean is None or self.onedrive_allowed is None:
            return None
        denied = self.requests.recent_denial(clean, token_name, SOURCE_ONEDRIVE, _caller_app())
        if denied is not None:
            return self._denied_payload(denied)
        try:
            req = self._file(
                tool=tool,
                token_name=token_name,
                reason=f"{tool} was refused because the item is not shared with the assistant",
                file_id=clean,
                source=SOURCE_ONEDRIVE,
            )
        except TooManyPending as exc:
            return self._too_many(exc.limit, clean)
        return self._payload(req)

    def _too_many(self, limit: int, file_id: str | None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "error": "too_many_requests",
            "message": (
                f"This app already has {limit} access requests waiting for your human, so no "
                "new one was created and there is no approval link. Ask your human to approve "
                "or deny the waiting requests on the dashboard's Requests page, then try again."
            ),
        }
        if file_id:
            out["file_id"] = file_id
        return out

    def request_access(
        self,
        description: str,
        reason: str,
        file_id: str | None,
        *,
        token_name: str | None,
        service: str = "google_drive",
    ) -> dict[str, Any]:
        description_clean = clean_text(description, "description", required=True)
        reason_clean = clean_text(reason, "reason", required=True)
        if service == SOURCE_ONEDRIVE:
            return self._request_onedrive(description_clean, reason_clean, file_id, token_name)
        if service != "google_drive":
            raise InvalidInputError('service must be "google_drive" or "onedrive"')
        if file_id is not None and file_id != "":
            validate_drive_id(file_id)
            try:
                self.guard.assert_in_scope(file_id)
            except TrashedError:
                # In the trash inside the scope: approving a request would not help.
                raise
            except (ForbiddenError, InvalidInputError):
                pass
            else:
                return {
                    "status": "already_allowed",
                    "file_id": file_id,
                    "message": "You already have access to this item.",
                }
            denied = self.requests.recent_denial(file_id, token_name, app=_caller_app())
            if denied is not None:
                return self._denied_payload(denied)
        else:
            file_id = None
        name = None
        if file_id is not None:
            unreachable, name = self._lookup(file_id)
            if unreachable is not None:
                return {"status": unreachable.pop("error"), **unreachable}
        try:
            req = self._file(
                tool="request_access",
                token_name=token_name,
                reason=reason_clean,
                file_id=file_id,
                file_name=name,
                description=description_clean,
            )
        except TooManyPending as exc:
            refused = self._too_many(exc.limit, file_id)
            return {"status": refused.pop("error"), **refused}
        return self._waiting(req)

    def _waiting(self, req: AccessRequest) -> dict[str, Any]:
        return {
            "status": req.status,
            "request_id": req.id,
            "approval_url": self.approval_url(req.id),
            "message": (
                "Show your human this link so they can approve or deny the request: "
                f"{self.approval_url(req.id)} . Then call check_access_request with request_id."
            ),
        }

    def _request_onedrive(
        self,
        description: str | None,
        reason: str | None,
        file_id: str | None,
        token_name: str | None,
    ) -> dict[str, Any]:
        if self.onedrive_allowed is None:
            raise InvalidInputError("OneDrive is not set up on this server")
        clean = None
        if file_id:
            clean = normalize_item_id(file_id)
            if clean is None:
                raise InvalidInputError("file_id must be a OneDrive item id")
            if self.onedrive_allowed(clean):
                return {
                    "status": "already_allowed",
                    "file_id": clean,
                    "message": "You already have access to this item.",
                }
            denied = self.requests.recent_denial(clean, token_name, SOURCE_ONEDRIVE, _caller_app())
            if denied is not None:
                return self._denied_payload(denied)
        try:
            req = self._file(
                tool="request_access",
                token_name=token_name,
                reason=reason,
                file_id=clean,
                description=description,
                source=SOURCE_ONEDRIVE,
            )
        except TooManyPending as exc:
            refused = self._too_many(exc.limit, clean)
            return {"status": refused.pop("error"), **refused}
        return self._waiting(req)

    def check_access_request(self, request_id: str) -> dict[str, Any]:
        validate_request_id(request_id)
        req = self.requests.get(request_id)
        if req is None:
            return {"request_id": request_id, "status": "not_found"}
        out: dict[str, Any] = {"request_id": req.id, "status": req.status, "file_id": req.file_id}
        if req.is_onedrive:
            out["service"] = SOURCE_ONEDRIVE
        if req.status == APPROVED:
            out["granted_id"] = req.granted_id
            out["granted_name"] = req.granted_name
            if req.granted_id:
                label = f"\u201c{req.granted_name}\u201d" if req.granted_name else "the item"
                lister = "list_folder"
                if req.is_onedrive:
                    lister += ' with service="onedrive"'
                out["message"] = (
                    f"Approved. Your human shared {label} (id {req.granted_id}) with you. "
                    f"Retry your call; if they shared a folder, use {lister} and that id "
                    "as folder_id."
                )
            else:
                out["message"] = "Approved. Retry your call."
        elif req.status == DENIED:
            out["message"] = "Your human denied this request. Do not retry it."
        else:
            out["message"] = "Still waiting for your human. Remind them of the approval link."
            out["approval_url"] = self.approval_url(req.id)
        return out
