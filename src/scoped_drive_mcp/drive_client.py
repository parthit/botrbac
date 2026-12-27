"""Google credentials and a thin Drive v3 wrapper.

The rest of the server only talks to the `DriveClient` protocol, so tests can
swap in an in-memory fake. The bot-facing wrapper deliberately exposes no way to
change parents, permissions or to permanently delete anything: `create` and
`update` only forward whitelisted metadata keys and never pass
addParents/removeParents. Permission calls exist only on `GoogleOwnerDriveClient`,
which the dashboard uses with the owner's own credentials.
"""

import io
import logging
import random
import re
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any, Protocol

from .config import Settings
from .jsontext import json_object
from .observability import upstream_call
from .request_memo import DRIVE_SIGN_IN, forget, recall

logger = logging.getLogger("scoped_drive_mcp.drive_client")

# googleapiclient logs a warning with the full request URL before each retry, and a list
# request's URL holds the search text (`q=`) and file ids. Keep the warning and the
# host; drop the rest of the URL.
_GOOGLE_URL = re.compile(r"https://([A-Za-z0-9.-]+\.googleapis\.com)\S*")


class _RedactGoogleUrls(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - logging reports a bad line itself
            return True
        redacted = _GOOGLE_URL.sub(r"https://\1/…", message)
        if redacted != message:
            record.msg, record.args = redacted, None
        return True


for _name in ("googleapiclient.http", "googleapiclient.discovery"):
    logging.getLogger(_name).addFilter(_RedactGoogleUrls())

# Per-file access: Google lets this app open only files the person picked in the Google
# Picker and files the app created. Google enforces that, so a leaked token or a bug in
# this server cannot reach the rest of the Drive. The allowlist narrows it further.
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
DRIVE_SCOPE = DRIVE_FILE_SCOPE
# Everything a token may carry: drive.file plus the identity scopes sign-in uses. Anything
# else (drive.readonly, drive.metadata.readonly, drive.photos.readonly, cloud-platform,
# full Drive, ...) reaches past the files a person picked, so the token is refused.
ACCEPTABLE_SCOPES = frozenset(
    {
        DRIVE_FILE_SCOPE,
        "openid",
        "email",
        "profile",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
    }
)


def scopes_acceptable(scopes: str | Iterable[str] | None) -> bool:
    """True for a stored or granted scope list this server may use.

    It has to include drive.file and nothing outside `ACCEPTABLE_SCOPES`: an allowlist,
    so a new or unexpected wide scope is refused rather than let through. A record with
    no scope list predates the stamp and could be a full-Drive token, so it is not
    acceptable either.
    """
    if scopes is None:
        return False
    granted = set(scopes.split() if isinstance(scopes, str) else scopes)
    return DRIVE_FILE_SCOPE in granted and granted <= ACCEPTABLE_SCOPES


TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 - public endpoint, not a secret

FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
GOOGLE_APPS_PREFIX = "application/vnd.google-apps."
# Google's limit for a one-request (multipart) upload; larger ones are resumable.
SIMPLE_UPLOAD_BYTES = 5 * 1024 * 1024
# How long one request waits on Google. It is tried up to three times (DRIVE_RETRIES), and
# all three must fit in the function’s time limit (maxDuration in vercel.json).
DRIVE_TIMEOUT_SECONDS = 30
DRIVE_RETRIES = 2

# `description`, `appProperties` and (legacy) `properties` only carry who wrote a file (a
# paired person's assistant writing into a folder shared with them); they never move a file
# or change who sees it.
CREATE_METADATA_KEYS = frozenset(
    {"name", "mimeType", "parents", "description", "properties", "appProperties"}
)
UPDATE_METADATA_KEYS = frozenset({"name", "trashed", "properties", "appProperties"})


class DriveNotFoundError(Exception):
    """The file does not exist or the identity cannot see it."""


class DriveAccessError(Exception):
    """Drive refused a list because this sign-in cannot run it."""


class DriveNoAnswerError(OSError):
    """Google did not answer a Drive request. Its text is what an assistant is told.
    `maybe_done`: the request made a new file, and Google may have done so all the same."""

    def __init__(self, maybe_done: bool = False):
        self.maybe_done = maybe_done
        super().__init__(DRIVE_CREATE_UNSURE if maybe_done else DRIVE_NO_ANSWER)


DRIVE_NO_ANSWER = "Google Drive did not answer. Try again in a moment."
DRIVE_CREATE_UNSURE = (
    "Google Drive did not answer, so the new file may or may not be there. Look in the folder "
    "(list_folder) before you create it again, or there may be two."
)


# What the Google library raises when the network, not Google, ended a request.
_NO_ANSWER = (TimeoutError, ConnectionError, ssl.SSLError)


class DriveExportTooLargeError(Exception):
    """Drive will not export this file in the asked format (its export limit is 10 MB)."""


def drive_field_mask(fields: str) -> str:
    """Request shortcut targets explicitly.

    `files.list` rejects a bare `shortcutDetails` object. `files.get` accepts the
    same `shortcutDetails(targetId)` mask and still returns the target id.
    """
    return re.sub(r"shortcutDetails(?!\()", "shortcutDetails(targetId)", fields)


def _http_status(exc: BaseException) -> int | None:
    status = getattr(getattr(exc, "resp", None), "status", None)
    return status if isinstance(status, int) else None


# Google's reasons for a 403 that means "slow down", not "you cannot see this".
_RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})


def _rate_limited(exc: BaseException) -> bool:
    """A 429, or a 403 whose reason is a rate limit. googleapiclient retries these on a
    single request (num_retries), but a batch request's parts are never retried."""
    status = _http_status(exc)
    if status == 429:
        return True
    if status != 403:
        return False
    try:
        data = json_object(getattr(exc, "content", b"") or b"{}")
        error = data.get("error") or {}
        reasons = {str(e.get("reason")) for e in error.get("errors") or [] if isinstance(e, dict)}
        for detail in error.get("details") or []:
            if isinstance(detail, dict) and detail.get("reason"):
                reasons.add(str(detail["reason"]))
    except (ValueError, AttributeError, TypeError):
        return False
    return bool(reasons & _RATE_LIMIT_REASONS) or any(
        r.upper() == "RATE_LIMIT_EXCEEDED" for r in reasons
    )


def drive_not_connected_message(base_url: str | None = None) -> str:
    """What an assistant is told when its person has no Google Drive connection stored."""
    where = f" ({base_url.rstrip('/')}/connect)" if base_url else ""
    return (
        "Google Drive is not connected for this account, so there is nothing to read yet. "
        f"Ask your human to open Connections on the Bot RBAC dashboard{where}, connect Google "
        "Drive under Services, then try again."
    )


# What an assistant is told when Google refuses to renew the stored connection. The same
# thing the Files page says under "Reconnect Google Drive" (templates/browse.html).
DRIVE_CONNECTION_ENDED = (
    "Google ended this account's Google Drive connection, or the Google client settings "
    "changed, so nothing can be read. Ask your human to open Connections on the Bot RBAC "
    "dashboard, reconnect Google Drive under Services, then try again."
)


# What an assistant is told when Google's sign-in service did not answer while renewing
# the connection. Nothing is wrong with the connection itself.
DRIVE_UNAVAILABLE = (
    "Google did not answer while renewing the Google Drive connection. Nothing needs "
    "reconnecting: try again in a minute."
)


def _refresh_error(exc: BaseException) -> bool:
    # Looked up, not imported: the Google libraries load lazily to keep a cold start
    # short, and a RefreshError can only exist once google.auth.exceptions is loaded.
    module = sys.modules.get("google.auth.exceptions")
    refresh_error = getattr(module, "RefreshError", None)
    return isinstance(refresh_error, type) and isinstance(exc, refresh_error)


def is_connection_ended(exc: BaseException) -> bool:
    """Whether Google refused to renew this person's Drive connection, so only connecting
    again fixes it. Google ends a connection after 7 days while the Google Cloud app is in
    Testing, and whenever the person removes the app from their Google Account. A wrong or
    rotated client secret (`invalid_client`) is refused the same way. A refresh that
    failed only because Google's token service was down or busy (a 5xx or 429 that
    google-auth retried and gave up on, marked `retryable`) is not: see
    `is_drive_unavailable`."""
    return _refresh_error(exc) and not getattr(exc, "retryable", False)


def is_drive_unavailable(exc: BaseException) -> bool:
    """Whether renewing the Drive connection failed only for now (Google's token service
    answered 5xx or 429), so trying again later fixes it."""
    return _refresh_error(exc) and bool(getattr(exc, "retryable", False))


OWNER_NOT_SIGNED_IN = drive_not_connected_message()
BOT_NOT_CONNECTED = OWNER_NOT_SIGNED_IN


class BotNotConnectedError(Exception):
    """No refresh token for the signed-in user (neither env var nor dashboard sign-in)."""

    def __init__(self, detail: str = "", user_message: str = BOT_NOT_CONNECTED):
        super().__init__(detail or user_message)
        self.user_message = user_message


class DriveClient(Protocol):
    def get_file(self, file_id: str, fields: str) -> dict[str, Any]: ...

    def list_files(
        self,
        q: str,
        fields: str,
        page_size: int,
        page_token: str | None = None,
        order_by: str | None = None,
    ) -> dict[str, Any]: ...

    def export(self, file_id: str, mime_type: str) -> bytes: ...

    def download(self, file_id: str, max_bytes: int, start: int = 0) -> bytes:
        """Return at most `max_bytes` bytes of the file's content, from byte `start`."""
        ...

    def create(
        self,
        metadata: dict[str, Any],
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]: ...

    def update(
        self,
        file_id: str,
        metadata: dict[str, Any] | None,
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]: ...


class OwnerDriveClient(DriveClient, Protocol):
    def delete_permission(self, file_id: str, permission_id: str) -> None: ...


def check_create_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    extra = set(metadata) - CREATE_METADATA_KEYS
    if extra:
        raise ValueError(f"refusing to send metadata keys {sorted(extra)}")
    parents = metadata.get("parents")
    if not isinstance(parents, list) or len(parents) != 1:
        raise ValueError("create needs exactly one parent")
    return dict(metadata)


def check_update_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Only rename and trash are allowed; `parents` and anything else is rejected."""
    metadata = dict(metadata or {})
    extra = set(metadata) - UPDATE_METADATA_KEYS
    if extra:
        raise ValueError(f"refusing to send metadata keys {sorted(extra)}")
    return metadata


def oauth_credentials(
    settings: Settings,
    refresh_token: str,
    on_refresh: Callable[[str, bool], None] | None = None,
) -> Any:
    """Credentials whose every access token is limited to `drive.file`, as Google confirms.

    Each refresh asks Google for `drive.file` only, so even an older refresh token that
    carries the full Drive scope is used only for per-file access. After each refresh the
    scopes Google says it granted are checked: if they include anything beyond drive.file
    and the sign-in scopes (`ACCEPTABLE_SCOPES`), or Google did not say, the refresh fails
    and no Drive call is made.

    The refresh runs on a private copy, so a token that fails the check is never set on
    these (shared) credentials, not even for a moment.

    `on_refresh(refresh_token, ended)` is told how each refresh went: `ended` is True when
    Google refused to renew the connection (see `is_connection_ended`), False when it
    renewed it. A failure that is only for now (Google busy) is not reported. Whatever the
    callback raises is logged and ignored: it never changes the Drive call's outcome.
    """
    from google.auth import exceptions
    from google.oauth2.credentials import Credentials

    def report(token: str | None, ended: bool) -> None:
        if on_refresh is None or not token:
            return
        try:
            on_refresh(token, ended)
        except Exception:  # noqa: BLE001 - a status note must not fail the Drive call
            logger.warning("could not record how the Drive connection refresh went", exc_info=True)

    class PickedFilesCredentials(Credentials):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._refresh_lock = threading.Lock()

        def refresh(self, request: Any) -> None:
            # Refresh a private copy and check it before anything changes here: these
            # credentials are shared by every thread of a GoogleDriveClient, so a new
            # token must never be visible on them until its scopes have passed.
            stale = self.token
            with self._refresh_lock:
                if self.token is not None and self.token != stale and self.valid:
                    # Another thread refreshed while this one waited (parallel Drive
                    # lookups all see the same expired token). That token passed the
                    # scope check below, so use it instead of asking Google again. A
                    # refresh after a 401 still goes ahead: its token has not changed.
                    return
                trial = Credentials(
                    token=None,
                    refresh_token=self.refresh_token,
                    client_id=self.client_id,
                    client_secret=self.client_secret,
                    token_uri=self.token_uri,
                    scopes=self.scopes,
                )
                used = self.refresh_token
                try:
                    trial.refresh(request)
                except exceptions.RefreshError as exc:
                    if is_connection_ended(exc):
                        report(used, True)
                    raise
                if not scopes_acceptable(trial.granted_scopes or ()):
                    # Drop the old token as well: this sign-in no longer refreshes to
                    # a narrow one, so no further Drive call should go out on it.
                    self.token = None
                    # Refused here, not by Google, but the same way out: only connecting
                    # again with per-file access fixes it, so the card asks for that.
                    report(used, True)
                    raise exceptions.RefreshError(
                        "Google returned a token wider than drive.file; refusing to use it"
                    )
                report(used, False)
                self._granted_scopes = trial.granted_scopes
                self._id_token = trial.id_token
                if trial.refresh_token:
                    self._refresh_token = trial.refresh_token
                self.expiry = trial.expiry
                self.token = trial.token

    assert settings.google_oauth_client_id is not None
    assert settings.google_oauth_client_secret is not None
    return PickedFilesCredentials(
        token=None,
        refresh_token=refresh_token,
        client_id=settings.google_oauth_client_id.get_secret_value(),
        client_secret=settings.google_oauth_client_secret.get_secret_value(),
        token_uri=TOKEN_URI,
        scopes=[DRIVE_FILE_SCOPE],
    )


def _execute_create(request: Any) -> Any:
    """Send a request that makes a new file. The Google library sends any request again
    after a timeout; a create that Google was only slow to answer would then make the file
    twice. So this one is sent again only when Google answered that it did not do it."""
    from googleapiclient.errors import HttpError

    if getattr(request, "resumable", None) is not None:
        # A large file goes to an upload session of its own. The library repeats the call
        # that opens the session, which makes no file, and never the bytes themselves.
        return request.execute(num_retries=DRIVE_RETRIES)
    tried = 0
    while True:
        try:
            return request.execute(num_retries=0)
        except HttpError as exc:
            status = _http_status(exc)
            if status in (502, 504):
                # A gateway in front of Drive gave up waiting: the same as no answer.
                raise DriveNoAnswerError(maybe_done=True) from None
            busy = _rate_limited(exc) or status in (500, 503)
            if not busy or tried == DRIVE_RETRIES:
                raise
        tried += 1
        time.sleep(random.random() * 2**tried)  # noqa: S311 - spreads the tries out


# Google's limit on the calls in one batch request.
BATCH_GET_LIMIT = 100


class GoogleDriveClient:
    """Drive v3 client. Builds one discovery service per thread (httplib2 is not thread-safe)."""

    def __init__(self, credentials: Any):
        self._credentials = credentials
        self._local = threading.local()
        # Set once Google has refused `corpora=allDrives` for this sign-in and the same
        # list then worked without it. A drive.file token is always refused, so asking
        # again on every list would spend a round trip to be told the same thing.
        self._all_drives_refused = False

    def _service(self) -> Any:
        service = getattr(self._local, "service", None)
        if service is None:
            from google_auth_httplib2 import AuthorizedHttp
            from googleapiclient.discovery import build
            from googleapiclient.http import build_http

            http = build_http()
            http.timeout = DRIVE_TIMEOUT_SECONDS
            service = build(
                "drive",
                "v3",
                http=AuthorizedHttp(self._credentials, http=http),
                cache_discovery=False,
            )
            self._local.service = service
        return service

    @staticmethod
    def _execute(request: Any, creates: bool = False) -> Any:
        from googleapiclient.errors import HttpError

        try:
            with upstream_call("drive"):  # timed for the request's metric line
                if creates:
                    return _execute_create(request)
                return request.execute(num_retries=DRIVE_RETRIES)
        except _NO_ANSWER:
            raise DriveNoAnswerError(maybe_done=creates) from None
        except HttpError as exc:
            if exc.resp is not None and exc.resp.status == 404:
                raise DriveNotFoundError(str(exc.resp.status)) from None
            # The error's text includes the request URL, and a list request's URL holds
            # the search text (`q=`) and file ids. Whoever logs this error logs its
            # text, so the URL is dropped here; the status and Google's reason stay.
            exc.uri = None
            raise

    def get_file(self, file_id: str, fields: str) -> dict[str, Any]:
        from googleapiclient.errors import HttpError

        files = self._service().files()
        try:
            return self._execute(
                files.get(
                    fileId=file_id,
                    fields=drive_field_mask(fields),
                    supportsAllDrives=True,
                )
            )
        except HttpError as exc:
            # drive.file hides a file this app has never opened. Google uses 404 or 403
            # for that, and callers already treat "not visible" as missing.
            if _http_status(exc) == 403:
                raise DriveNotFoundError("403") from None
            raise

    def get_files(
        self, file_ids: list[str], fields: str
    ) -> dict[str, dict[str, Any] | None | Exception]:
        """`get_file` for many ids in one round trip (Drive's batch endpoint).

        Each id maps to its metadata, None when this sign-in cannot see it (as `get_file`
        raises DriveNotFoundError), or the error that one lookup got, so one failure does
        not lose the other answers. A failure of the batch request itself is raised.

        Google throttles parts of a batch (429, or 403 with a rate-limit reason) and the
        batch is not retried, so those are errors, never "not visible": callers ask for
        them again one at a time, where get_file retries.
        """
        ids = list(dict.fromkeys(file_ids))
        out: dict[str, dict[str, Any] | None | Exception] = {}
        if not ids:
            return out
        service = self._service()
        files = service.files()
        mask = drive_field_mask(fields)

        def answered(request_id: str, response: Any, exception: Exception | None) -> None:
            # Request ids are positions in `ids`, not the Drive ids themselves, so
            # nothing about an id's characters can confuse the batch's part headers.
            file_id = ids[int(request_id)]
            if exception is None:
                out[file_id] = response
            elif _http_status(exception) in (403, 404) and not _rate_limited(exception):
                out[file_id] = None
            else:
                # As in _execute: the error's text would include the request URL.
                if hasattr(exception, "uri"):
                    exception.uri = None
                out[file_id] = exception

        for start in range(0, len(ids), BATCH_GET_LIMIT):
            batch = service.new_batch_http_request(callback=answered)
            for index in range(start, min(start + BATCH_GET_LIMIT, len(ids))):
                batch.add(
                    files.get(fileId=ids[index], fields=mask, supportsAllDrives=True),
                    request_id=str(index),
                )
            try:
                batch.execute()
            except _NO_ANSWER:
                raise DriveNoAnswerError from None
        return out

    def list_files(
        self,
        q: str,
        fields: str,
        page_size: int,
        page_token: str | None = None,
        order_by: str | None = None,
    ) -> dict[str, Any]:
        from googleapiclient.errors import HttpError

        files = self._service().files()
        # corpora=allDrives needs the full Drive scope. A drive.file sign-in is rejected
        # (403, sometimes 400). Listing again without corpora still returns files this
        # app created or the user picked, including shared-drive files opened that way.
        common = {
            "q": q,
            "fields": f"nextPageToken, files({drive_field_mask(fields)})",
            "pageSize": page_size,
            "pageToken": page_token,
            "spaces": "drive",
            "includeItemsFromAllDrives": True,
            "supportsAllDrives": True,
        }
        if order_by:
            common["orderBy"] = order_by

        def run(extra: dict[str, Any]) -> dict[str, Any]:
            return self._execute(files.list(**common, **extra))

        if not self._all_drives_refused:
            try:
                return run({"corpora": "allDrives"})
            except HttpError as exc:
                if _http_status(exc) not in (400, 403):
                    raise
        try:
            listed = run({})
        except HttpError as again:
            if _http_status(again) in (400, 403):
                raise DriveAccessError(
                    "Google Drive refused to list files for this sign-in"
                ) from None
            raise
        # The same list worked without allDrives, so it was the corpus Google refused
        # (not the query). Later lists on this client skip the refused attempt.
        self._all_drives_refused = True
        return listed

    def export(self, file_id: str, mime_type: str) -> bytes:
        from googleapiclient.errors import HttpError

        files = self._service().files()
        try:
            return self._execute(files.export(fileId=file_id, mimeType=mime_type))
        except HttpError as exc:
            if _http_status(exc) == 403 and b"exportSizeLimitExceeded" in (exc.content or b""):
                raise DriveExportTooLargeError(mime_type) from None
            raise

    def download(self, file_id: str, max_bytes: int, start: int = 0) -> bytes:
        files = self._service().files()
        request = files.get_media(fileId=file_id, supportsAllDrives=True)
        request.headers["Range"] = f"bytes={start}-{start + max_bytes - 1}"
        from googleapiclient.errors import HttpError

        try:
            data = self._execute(request)
        except HttpError as exc:
            # 416 Range Not Satisfiable is what Drive returns for an empty file (or a
            # start past the end).
            if exc.resp is not None and exc.resp.status == 416:
                return b""
            raise
        return data[:max_bytes]

    @staticmethod
    def _media(content: bytes | None, content_mime: str | None) -> Any:
        if content is None:
            return None
        from googleapiclient.http import MediaIoBaseUpload

        # Google takes at most 5 MB in a one-request upload; larger files use a resumable
        # upload (execute() sends it in one piece and handles the protocol).
        return MediaIoBaseUpload(
            io.BytesIO(content),
            mimetype=content_mime or "application/octet-stream",
            resumable=len(content) > SIMPLE_UPLOAD_BYTES,
        )

    def create(
        self,
        metadata: dict[str, Any],
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]:
        files = self._service().files()
        return self._execute(
            files.create(
                body=check_create_metadata(metadata),
                media_body=self._media(content, content_mime),
                fields=fields,
                supportsAllDrives=True,
            ),
            creates=True,
        )

    def update(
        self,
        file_id: str,
        metadata: dict[str, Any] | None,
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]:
        files = self._service().files()
        return self._execute(
            files.update(
                fileId=file_id,
                body=check_update_metadata(metadata),
                media_body=self._media(content, content_mime),
                fields=fields,
                supportsAllDrives=True,
            )
        )


class GoogleOwnerDriveClient(GoogleDriveClient):
    """The owner's Drive, used only by the dashboard (browse, grant, revoke)."""

    def delete_permission(self, file_id: str, permission_id: str) -> None:
        permissions = self._service().permissions()
        self._execute(
            permissions.delete(fileId=file_id, permissionId=permission_id, supportsAllDrives=True)
        )


def get_files_from(
    client: Any, file_ids: list[str], fields: str
) -> dict[str, dict[str, Any] | None | Exception]:
    """`client.get_files`, or one `get_file` at a time on a client that has no batch
    (a test double). Answers as `GoogleDriveClient.get_files` does: the metadata, None
    when this sign-in cannot see the file, or the error that one lookup got."""
    many = getattr(client, "get_files", None)
    if many is not None:
        return dict(many(file_ids, fields))
    out: dict[str, dict[str, Any] | None | Exception] = {}
    for file_id in dict.fromkeys(file_ids):
        try:
            out[file_id] = client.get_file(file_id, fields)
        except DriveNotFoundError:
            out[file_id] = None
        except Exception as exc:  # noqa: BLE001 - reported per id, as the batch does
            out[file_id] = exc
    return out


class LazyBotDriveClient:
    """DriveClient for the signed-in user, whose refresh token is looked up on use.

    The env var GOOGLE_OAUTH_REFRESH_TOKEN wins; otherwise the token stored by
    dashboard sign-in is used (re-read at most every `ttl` seconds).
    """

    def __init__(
        self,
        env_token: str | None,
        stored_token: Callable[[], str | None],
        factory: Callable[[str], DriveClient],
        ttl: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        not_connected_message: str = BOT_NOT_CONNECTED,
    ):
        self._not_connected_message = not_connected_message
        self._env_token = env_token
        self._stored_token = stored_token
        self._factory = factory
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._checked: tuple[float, str | None] | None = None
        self._client: tuple[str, DriveClient] | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._checked = None

    def current_token(self) -> str | None:
        if self._env_token:
            return self._env_token
        now = self._clock()
        with self._lock:
            if self._checked is not None and self._checked[0] > now:
                return self._checked[1]
        token = self._stored_token()
        with self._lock:
            self._checked = (now + self._ttl, token)
        return token

    def ensure_connected(self) -> None:
        """Raise BotNotConnectedError when there is no sign-in to use. Calls nothing at
        Google: whether the sign-in still works is learned on the first real call."""
        self._inner()

    def _inner(self) -> DriveClient:
        token = self.current_token()
        if not token:
            raise BotNotConnectedError(
                "the bot account is not connected", self._not_connected_message
            )
        with self._lock:
            if self._client is not None and self._client[0] == token:
                return self._client[1]
        client = self._factory(token)
        with self._lock:
            self._client = (token, client)
        return client

    def get_file(self, file_id: str, fields: str) -> dict[str, Any]:
        return self._inner().get_file(file_id, fields)

    def get_files(
        self, file_ids: list[str], fields: str
    ) -> dict[str, dict[str, Any] | None | Exception]:
        return get_files_from(self._inner(), file_ids, fields)

    def list_files(
        self,
        q: str,
        fields: str,
        page_size: int,
        page_token: str | None = None,
        order_by: str | None = None,
    ) -> dict[str, Any]:
        return self._inner().list_files(q, fields, page_size, page_token, order_by)

    def export(self, file_id: str, mime_type: str) -> bytes:
        return self._inner().export(file_id, mime_type)

    def download(self, file_id: str, max_bytes: int, start: int = 0) -> bytes:
        return self._inner().download(file_id, max_bytes, start)

    def create(
        self,
        metadata: dict[str, Any],
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]:
        return self._inner().create(check_create_metadata(metadata), content, content_mime, fields)

    def update(
        self,
        file_id: str,
        metadata: dict[str, Any] | None,
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]:
        return self._inner().update(
            file_id, check_update_metadata(metadata), content, content_mime, fields
        )


class RoutingDriveClient:
    """Sends each Drive call to the admin's client or to that person's own Drive.

    Tests that inject one Drive client keep using it for the admin and for API tokens.
    Any other actor resolves their own sign-in refresh token and builds a client with
    `bot_drive_factory`. A missing sign-in is the same error the dashboard already shows.
    """

    def __init__(
        self,
        admin_client: DriveClient,
        admin_email: str | None,
        token_for: Callable[[str], str | None],
        factory: Callable[[str], DriveClient],
        not_connected_message: str = OWNER_NOT_SIGNED_IN,
        *,
        strict: bool = False,
    ):
        self._admin = admin_client
        # With `strict` a call with no actor set raises, instead of using the admin's Drive.
        self._strict = strict
        self._not_connected_message = not_connected_message
        self._admin_email = admin_email
        self._token_for = token_for
        self._factory = factory
        self._lock = threading.Lock()
        self._clients: dict[str, tuple[str, DriveClient]] = {}

    def invalidate(self, email: str | None = None) -> None:
        forget(DRIVE_SIGN_IN)
        with self._lock:
            if email is None or email == self._admin_email:
                self._clients.clear()
            else:
                self._clients.pop(email, None)
        inner = getattr(self._admin, "invalidate", None)
        if (email is None or email == self._admin_email) and callable(inner):
            inner()

    def ensure_connected(self) -> None:
        """Raise BotNotConnectedError when the caller has no Drive sign-in. Calls nothing
        at Google (see LazyBotDriveClient.ensure_connected)."""
        client = self._client()
        check = getattr(client, "ensure_connected", None)
        if callable(check):
            check()

    def _client(self) -> DriveClient:
        from .auth import current_actor, require_actor

        actor = require_actor() if self._strict else current_actor.get()
        if not actor or actor == self._admin_email:
            return self._admin
        # One read of the stored sign-in per request and account, not one per Drive call
        # (request_memo.py). The next request reads it again. "Not connected" is never
        # kept, so connecting takes effect on the very next call.
        token = recall((DRIVE_SIGN_IN, "token", actor), lambda: self._token_for(actor), keep=bool)
        if not token:
            raise BotNotConnectedError("Google Drive is not connected", self._not_connected_message)
        with self._lock:
            cached = self._clients.get(actor)
            if cached is not None and cached[0] == token:
                return cached[1]
        client = self._factory(token)
        with self._lock:
            self._clients[actor] = (token, client)
        return client

    def get_file(self, file_id: str, fields: str) -> dict[str, Any]:
        return self._client().get_file(file_id, fields)

    def get_files(
        self, file_ids: list[str], fields: str
    ) -> dict[str, dict[str, Any] | None | Exception]:
        """Many lookups on one resolved client: one sign-in read and one Drive request."""
        return get_files_from(self._client(), file_ids, fields)

    def list_files(
        self,
        q: str,
        fields: str,
        page_size: int,
        page_token: str | None = None,
        order_by: str | None = None,
    ) -> dict[str, Any]:
        return self._client().list_files(q, fields, page_size, page_token, order_by)

    def export(self, file_id: str, mime_type: str) -> bytes:
        return self._client().export(file_id, mime_type)

    def download(self, file_id: str, max_bytes: int, start: int = 0) -> bytes:
        return self._client().download(file_id, max_bytes, start)

    def create(
        self,
        metadata: dict[str, Any],
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]:
        return self._client().create(metadata, content, content_mime, fields)

    def update(
        self,
        file_id: str,
        metadata: dict[str, Any] | None,
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]:
        return self._client().update(file_id, metadata, content, content_mime, fields)
